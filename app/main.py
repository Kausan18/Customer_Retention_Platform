from __future__ import annotations

import csv
import hmac
import json
import os
import re
import secrets
import sqlite3
from ipaddress import ip_address
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from app.api import tickets, runs, approvals
from app.auth.session import create_session, invalidate_session, require_session
from app.db.database import fetch_one, get_connection
from app.schemas.user import SignupRequest, SignupResponse
from app.tools.catalog_tools import place_order
from app.services.gemini_client import GeminiChatClient, call_gemini
from app.services.rate_limiter import rate_limiter
from app.tools.policy_tools import search_policy_tool
import hmac, os
from pydantic import BaseModel, Field


from app.guardrails.input_screener import (
    GuardrailDecision,
    clean_response,
    inspect_request,
    inspect_response,
    is_supported_question,
)

ROOT = Path(__file__).resolve().parent.parent
CSV_FILE = ROOT / "data" / "customer_shopping_data.csv" / "customer_shopping_data.csv"
DATABASE_FILE = ROOT / "data" / "customer_shopping.sqlite3"
LOG_FILE = ROOT / "logs" / "guardrail_audit.jsonl"
ENV_FILE = ROOT / ".env"
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
DEFAULT_GEMINI_TIMEOUT_SECONDS = 120
EXPECTED_CSV_COLUMNS = (
    "invoice_no",
    "customer_id",
    "gender",
    "age",
    "category",
    "quantity",
    "price",
    "payment_method",
    "invoice_date",
    "shopping_mall",
)


def load_environment(path: Path = ENV_FILE) -> None:
    """Load KEY=value entries from .env without overriding existing environment."""
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if not separator or not key.strip():
            continue
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        os.environ.setdefault(key, value)


def prompt_demo_pin() -> str:
    """Read the PIN using standard terminal input, which works in VS Code terminals."""
    return input("Demo PIN [1234]: ").strip()


POLICY_KEYWORDS = {
    # Refund-related
    "refund", "refunds", "money back", "reimbursement", "reimburse",
    "refund window", "refund policy", "refund eligible", "refund eligibility",

    # Return-related
    "return", "returns", "returning", "send back", "ship back",
    "return window", "return policy", "return process", "return status",
    "received", "return received",

    # Exchange-related
    "exchange", "exchanges", "swap", "swapping", "replace", "replacement",
    "exchange window", "exchange policy", "exchange eligible",
    "different item", "another item", "switch",

    # Stock and availability
    "stock", "out of stock", "in stock", "available", "availability",
    "not available", "unavailable",

    # Inspection-related
    "inspection", "inspect", "inspected", "passed inspection",
    "failed inspection", "inspection status", "inspection result",

    # Damaged item
    "damaged", "damage", "broken", "defective", "faulty", "fault",
    "not working", "doesnt work", "doesn't work", "stopped working",
    "photo", "evidence", "proof", "image", "picture",

    # Shipping and delay
    "delay", "delayed", "delays", "late", "overdue", "shipping delay",
    "shipping", "shipment", "delivery delay", "not delivered", "missing",
    "estimated delivery", "expected delivery", "tracking",

    # Approval and process
    "approval", "approve", "approved", "reviewer", "review",
    "how long", "how do i", "what happens", "what is the process",
    "steps", "procedure", "process",

    # Eligibility and conditions
    "eligible", "eligibility", "qualify", "qualified", "conditions",
    "requirements", "criteria", "allowed", "can i", "am i",

    # Policy general
    "policy", "policies", "rule", "rules", "terms", "guideline", "guidelines",
    "window", "days", "deadline", "time limit", "within",

    # Compensation and resolution
    "compensation", "compensate", "store credit", "credit",
    "resolution", "resolve", "resolved", "outcome",

    # Escalation
    "escalate", "escalation", "human", "supervisor", "manager",
}


def _is_policy_question(text: str) -> bool:
    lower = text.lower()
    has_policy_keyword = any(kw in lower for kw in POLICY_KEYWORDS)
    has_order_id = bool(re.search(r"\bord_\d+\b", lower))
    return has_policy_keyword and not has_order_id


def answer_policy_question(question: str) -> str:
    result = search_policy_tool(question)
    if not result.get("success") or not result.get("passages"):
        return "I don't have policy information for that question."
    passages_text = "\n\n".join(
        f"[{p['document']} / {p['section']}]\n{p['content']}"
        for p in result["passages"]
    )
    prompt = (
        "You are a customer support agent. Answer the customer's question using "
        "only the policy passages below. Do not add any facts not present in the "
        "passages. If the passages do not answer the question, say so.\n\n"
        f"Customer question: {question}\n\n"
        f"Policy passages:\n{passages_text}\n\n"
        "Answer:"
    )
    #return call_gemini(prompt)
    return clean_response(call_gemini(prompt))


class ShoppingDatabase:
    """Keep a local SQLite copy of the CSV and return only customer-scoped summaries."""

    def __init__(self, csv_path: Path, database_path: Path) -> None:
        self.csv_path = csv_path
        database_path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(database_path)
        self.connection.row_factory = sqlite3.Row
        try:
            self._refresh_from_csv()
        except (OSError, csv.Error, KeyError, TypeError, ValueError, sqlite3.Error):
            self.connection.close()
            raise

    def _refresh_from_csv(self) -> None:
        if not self.csv_path.is_file():
            raise FileNotFoundError(f"Customer dataset not found: {self.csv_path}")

        source = self.csv_path.stat()
        source_mtime = str(source.st_mtime_ns)
        source_size = str(source.st_size)
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS purchases ("
            "customer_id TEXT NOT NULL, category TEXT NOT NULL, "
            "quantity INTEGER NOT NULL, price REAL NOT NULL, "
            "payment_method TEXT NOT NULL, shopping_mall TEXT NOT NULL)"
        )
        self.connection.execute(
            "CREATE INDEX IF NOT EXISTS purchases_customer_id "
            "ON purchases(customer_id)"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS dataset_metadata "
            "(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        metadata = dict(
            self.connection.execute(
                "SELECT key, value FROM dataset_metadata"
            ).fetchall()
        )
        if (
            metadata.get("source_mtime_ns") == source_mtime
            and metadata.get("source_size") == source_size
        ):
            return

        with self.csv_path.open(encoding="utf-8-sig", newline="") as csv_file:
            reader = csv.DictReader(csv_file)
            if tuple(reader.fieldnames or ()) != EXPECTED_CSV_COLUMNS:
                raise ValueError(
                    "Customer CSV columns do not match the expected dataset schema."
                )
            try:
                self.connection.execute("BEGIN")
                self.connection.execute("DELETE FROM purchases")
                self.connection.executemany(
                    "INSERT INTO purchases VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        (
                            row["customer_id"],
                            row["category"],
                            int(row["quantity"]),
                            float(row["price"]),
                            row["payment_method"],
                            row["shopping_mall"],
                        )
                        for row in reader
                    ),
                )
                self.connection.executemany(
                    "INSERT OR REPLACE INTO dataset_metadata(key, value) "
                    "VALUES (?, ?)",
                    (
                        ("source_mtime_ns", source_mtime),
                        ("source_size", source_size),
                    ),
                )
                self.connection.commit()
            except (KeyError, TypeError, ValueError, sqlite3.Error):
                self.connection.rollback()
                raise

    def customer_exists(self, customer_id: str) -> bool:
        return (
            self.connection.execute(
                "SELECT 1 FROM purchases WHERE customer_id = ? LIMIT 1",
                (customer_id,),
            ).fetchone()
            is not None
        )

    def permitted_context(self, customer_id: str) -> dict[str, Any]:
        """Aggregate only the authenticated customer's purchases."""
        totals = self.connection.execute(
            "SELECT COUNT(*) AS purchase_count, "
            "COALESCE(SUM(quantity), 0) AS units_purchased, "
            "COALESCE(SUM(price), 0) AS total_spend, "
            "COALESCE(AVG(price), 0) AS average_purchase_value "
            "FROM purchases WHERE customer_id = ?",
            (customer_id,),
        ).fetchone()
        context: dict[str, Any] = {
            "purchase_count": totals["purchase_count"],
            "units_purchased": totals["units_purchased"],
            "total_spend": round(totals["total_spend"], 2),
            "average_purchase_value": round(totals["average_purchase_value"], 2),
        }
        for field, result_key in (
            ("category", "spend_by_category"),
            ("payment_method", "spend_by_payment_method"),
            ("shopping_mall", "spend_by_mall"),
        ):
            rows = self.connection.execute(
                f"SELECT {field}, COUNT(*) AS purchase_count, "
                "COALESCE(SUM(quantity), 0) AS units_purchased, "
                "COALESCE(SUM(price), 0) AS total_spend "
                f"FROM purchases WHERE customer_id = ? GROUP BY {field} "
                "ORDER BY total_spend DESC",
                (customer_id,),
            ).fetchall()
            context[result_key] = [
                {
                    "name": row[field],
                    "purchase_count": row["purchase_count"],
                    "units_purchased": row["units_purchased"],
                    "total_spend": round(row["total_spend"], 2),
                }
                for row in rows
            ]
        return context

    def close(self) -> None:
        self.connection.close()


class AuditLogger:
    def log(self, customer_id: str, event: str, outcome: str, reason: str) -> None:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "customer_id": customer_id,
            "event": event,
            "outcome": outcome,
            "reason": reason,
        }
        with LOG_FILE.open("a", encoding="utf-8") as log_file:
            log_file.write(json.dumps(entry) + "\n")


@dataclass(frozen=True)
class AuthenticatedSession:
    customer_id: str
    token: str


class ShoppingChatbot:
    def __init__(
        self,
        api_key: str,
        model: str,
        csv_path: Path = CSV_FILE,
        database_path: Path = DATABASE_FILE,
        demo_pin: str = "1234",
        gemini_timeout_seconds: int = DEFAULT_GEMINI_TIMEOUT_SECONDS,
    ) -> None:
        if not demo_pin or not demo_pin.isascii():
            raise ValueError("DEMO_PIN must be non-empty ASCII text.")
        self.data = ShoppingDatabase(csv_path, database_path)
        self.demo_pin = demo_pin
        self.audit = AuditLogger()
        self.limiter = rate_limiter
        self.client = GeminiChatClient(api_key, model, gemini_timeout_seconds)
        self._sessions: dict[str, str] = {}

    def login(self, customer_id: str, pin: str) -> AuthenticatedSession | None:
        normalized_id = customer_id.strip().upper()
        if not self.data.customer_exists(normalized_id):
            return None
        if not pin.isascii() or not hmac.compare_digest(pin, self.demo_pin):
            return None
        token = secrets.token_urlsafe(32)
        self._sessions[token] = normalized_id
        return AuthenticatedSession(normalized_id, token)

    def logout(self, session: AuthenticatedSession) -> None:
        self._sessions.pop(session.token, None)

    def answer(
        self, session: AuthenticatedSession, prompt: str
    ) -> tuple[GuardrailDecision, str]:
        customer_id = self._sessions.get(session.token)
        if customer_id is None or customer_id != session.customer_id:
            return (
                GuardrailDecision("BLOCK", "", "authentication_required"),
                "Please log in before asking about purchase data.",
            )

        decision = inspect_request(prompt, customer_id)
        self.audit.log(customer_id, "input_screen", decision.action, decision.reason)
        if decision.action == "BLOCK":
            return decision, "I can't help with that request."
        if _is_policy_question(decision.text):
            response = answer_policy_question(decision.text)
            self.audit.log(customer_id, "policy_question", "answered", "policy_rag_path")
            return decision, response
        if not is_supported_question(decision.text):
            self.audit.log(customer_id, "request_validation", "BLOCK", "unsupported_topic")
            return (
                GuardrailDecision("BLOCK", "", "unsupported_topic"),
                "I can answer questions about your purchase totals, categories, "
                "payment methods, or shopping malls.",
            )
        if not self.limiter.check(customer_id):
            self.audit.log(customer_id, "rate_limit", "BLOCK", "rate_limit_exceeded")
            return (
                GuardrailDecision("BLOCK", "", "rate_limit_exceeded"),
                "Too many requests. Please wait before trying again.",
            )

        response = self.client.answer(
            decision.text,
            self.data.permitted_context(customer_id),
        )
        response = clean_response(response)
        if inspect_response(response):
            self.audit.log(
                customer_id, "output_check", "BLOCK", "possible_sensitive_data"
            )
            return (
                GuardrailDecision("BLOCK", "", "possible_sensitive_data"),
                "I can't display that information.",
            )

        self.audit.log(customer_id, "chat_request", decision.action, "response_checked")
        return decision, response


def main() -> None:
    load_environment()
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key or api_key == "your_gemini_api_key_here":
        raise SystemExit(
            "Add your Gemini API key to .env as GEMINI_API_KEY=your_key, then run app.py."
        )

    model = os.environ.get("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip()
    demo_pin = os.environ.get("DEMO_PIN", "1234")
    try:
        gemini_timeout_seconds = int(
            os.environ.get(
                "GEMINI_TIMEOUT_SECONDS",
                str(DEFAULT_GEMINI_TIMEOUT_SECONDS),
            )
        )
    except ValueError as error:
        raise SystemExit("GEMINI_TIMEOUT_SECONDS must be a positive integer.") from error
    if gemini_timeout_seconds <= 0:
        raise SystemExit("GEMINI_TIMEOUT_SECONDS must be a positive integer.")
    chatbot = ShoppingChatbot(
        api_key,
        model,
        demo_pin=demo_pin,
        gemini_timeout_seconds=gemini_timeout_seconds,
    )
    session: AuthenticatedSession | None = None

    print("CUSTOMER SHOPPING ASSISTANT — Gemini chatbot")
    print("Log in with a customer ID from the CSV and the demo PIN.")
    print("Only per-customer purchase summaries are sent to Gemini.")
    try:
        while True:
            if session is None:
                try:
                    customer_id = input("Customer ID (or /quit): ").strip()
                    if customer_id.lower() in {"/quit", "/exit"}:
                        break
                    pin = prompt_demo_pin()
                except (EOFError, KeyboardInterrupt):
                    print("\nExiting.")
                    break
                session = chatbot.login(customer_id, pin)
                if session is None:
                    print("Login failed. Check the customer ID and demo PIN.")
                    continue
                print(f"[DEMO LOGIN] Signed in as {session.customer_id}.")
                print("Type /help for commands or /logout to switch customers.")
                continue

            try:
                prompt = input(f"\n[{session.customer_id}] You: ").strip()
            except (EOFError, KeyboardInterrupt):
                print("\nExiting.")
                break
            if not prompt:
                continue
            if prompt.lower() in {"/quit", "/exit"}:
                break
            if prompt.lower() == "/logout":
                chatbot.logout(session)
                session = None
                print("Logged out.")
                continue
            if prompt.lower() == "/help":
                print(
                    "Ask about your purchase totals, categories, payment methods, "
                    "or shopping malls."
                )
                continue

            try:
                decision, response = chatbot.answer(session, prompt)
            except RuntimeError as error:
                chatbot.audit.log(
                    session.customer_id, "llm_request", "ERROR", "api_request_failed"
                )
                print(f"[ERROR] {error}")
                continue
            print(f"[{decision.action}] {response}")
            if decision.action == "SANITIZE":
                print("(Input was normalized before it was sent to the model.)")
    finally:
        chatbot.data.close()
    print("Goodbye.")

load_environment(Path(__file__).resolve().parent.parent / ".env")
app = FastAPI(title="Customer Support Agent", version="1.0.0")
app.include_router(tickets.router)
app.include_router(runs.router)
app.include_router(approvals.router)


if os.environ.get("ENABLE_DEBUG_ROUTES") == "1":

    @app.get("/debug/eligible-refund")
    def debug_eligible_refund(request: Request):
        client = request.client

        try:
            is_loopback = (
                client is not None
                and ip_address(client.host).is_loopback
            )
        except ValueError:
            is_loopback = False

        if not is_loopback:
            raise HTTPException(
                status_code=404,
                detail="Not found."
            )

        order = fetch_one(
            """
            SELECT
                o.id AS order_id,
                o.customer_id,
                p.amount_minor - p.refunded_minor AS refundable_minor,
                o.delivered_at,
                r.status AS return_status,
                r.inspection_status
            FROM orders AS o
            JOIN payments AS p ON p.order_id = o.id
            JOIN returns AS r ON r.order_id = o.id
            WHERE o.status = 'delivered'
              AND datetime(o.delivered_at) >= datetime('now', '-30 days')
              AND datetime(o.delivered_at) <= datetime('now')
              AND p.status IN ('paid', 'partially_refunded')
              AND p.refunded_minor < p.amount_minor
              AND r.status IN ('received', 'inspecting', 'passed')
              AND r.inspection_status = 'passed'
            ORDER BY datetime(o.delivered_at) DESC, o.id
            LIMIT 1
            """
        )

        if order is None:
            return JSONResponse(
                status_code=404,
                content={"error": "no eligible order found"},
            )

        return order



class LoginRequest(BaseModel):
    customer_id: str
    pin: str


class CartItemRequest(BaseModel):
    product_id: str
    quantity: int = Field(gt=0, strict=True)


class OrderRequest(BaseModel):
    items: list[CartItemRequest]
    payment_method: str


class CartValidationRequest(BaseModel):
    items: list[CartItemRequest]


@app.post("/auth/signup", response_model=SignupResponse)
def signup(body: SignupRequest) -> SignupResponse:
    user_id = f"usr_{uuid4().hex[:8]}"
    address_id = f"adr_{uuid4().hex[:8]}"
    now = datetime.now(timezone.utc).isoformat()

    try:
        with get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT id FROM users WHERE email = ?", (body.email,)
            ).fetchone()
            if existing is not None:
                raise HTTPException(
                    status_code=409,
                    detail="An account with this email already exists",
                )

            row = conn.execute(
                "SELECT MAX(customer_id) FROM users WHERE role = 'customer'"
            ).fetchone()
            max_customer_id = row[0]
            next_number = int(max_customer_id[1:]) + 1 if max_customer_id else 1
            customer_id = f"C{str(next_number).zfill(6)}"

            conn.execute(
                "INSERT INTO users "
                "(id, customer_id, name, email, phone, pin, role, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'customer', ?)",
                (
                    user_id,
                    customer_id,
                    body.name,
                    body.email,
                    body.phone,
                    body.pin,
                    now,
                ),
            )
            conn.execute(
                "INSERT INTO addresses "
                "(id, user_id, label, line1, line2, city, state, pincode, is_default) "
                "VALUES (?, ?, 'Home', ?, ?, ?, ?, ?, 1)",
                (
                    address_id,
                    user_id,
                    body.address_line1,
                    body.address_line2,
                    body.city,
                    body.state,
                    body.pincode,
                ),
            )
    except sqlite3.Error:
        raise HTTPException(
            status_code=500,
            detail="Account creation failed. Please try again.",
        )

    return SignupResponse(
        customer_id=customer_id,
        name=body.name,
        message=(
            "Account created successfully. Your customer ID is "
            f"{customer_id}. Use this to log in."
        ),
    )


@app.post("/cart/validate")
def validate_cart(
    body: list[CartItemRequest] | CartValidationRequest,
    customer_id: str = Depends(require_session),
):
    items = body.items if isinstance(body, CartValidationRequest) else body
    validated_items = []
    grand_total_minor = 0

    for item in items:
        product = fetch_one(
            "SELECT id, name, category, price_minor, in_stock "
            "FROM product_catalog WHERE id = ?",
            (item.product_id,),
        )
        if product is None:
            return JSONResponse(
                status_code=400,
                content={
                    "success": False,
                    "error_code": "PRODUCT_NOT_FOUND",
                    "product_id": item.product_id,
                    "message": f"Product {item.product_id} not found",
                },
            )
        if not product["in_stock"]:
            return JSONResponse(
                status_code=400,
                content={
                    "success": False,
                    "error_code": "OUT_OF_STOCK",
                    "product_id": item.product_id,
                    "product_name": product["name"],
                    "message": f"{product['name']} is out of stock",
                },
            )

        line_total_minor = product["price_minor"] * item.quantity
        grand_total_minor += line_total_minor
        validated_items.append(
            {
                "product_id": product["id"],
                "product_name": product["name"],
                "category": product["category"],
                "quantity": item.quantity,
                "price_minor": product["price_minor"],
                "line_total_minor": line_total_minor,
            }
        )

    return {
        "items": validated_items,
        "grand_total_minor": grand_total_minor,
    }


@app.post("/orders")
def create_order(
    body: OrderRequest,
    customer_id: str = Depends(require_session),
):
    result = place_order(
        customer_id,
        [item.model_dump() for item in body.items],
        body.payment_method,
    )
    return JSONResponse(
        status_code=201 if result.get("success") else 400,
        content=result,
    )


@app.post("/auth/login")
def login(body: LoginRequest):
    from fastapi import HTTPException, status as http_status
    import unicodedata

    customer_id = unicodedata.normalize("NFKC", body.customer_id.strip()).upper()
    pin = body.pin.strip()

    row = fetch_one(
        "SELECT id, customer_id, name, role FROM users "
        "WHERE customer_id = ? AND pin = ?",
        (customer_id, pin),
    )
    if row is None:
        raise HTTPException(
            status_code=http_status.HTTP_401_UNAUTHORIZED,
            detail="Invalid customer ID or PIN",
        )
    if row["role"] == "reviewer":
        raise HTTPException(
            status_code=http_status.HTTP_403_FORBIDDEN,
            detail="Use the reviewer login endpoint",
        )

    token = create_session(customer_id)
    return {"token": token, "customer_id": customer_id, "name": row["name"]}


@app.post("/auth/reviewer-login")
def reviewer_login(body: LoginRequest):
    from fastapi import HTTPException, status as http_status
    import unicodedata

    customer_id = unicodedata.normalize("NFKC", body.customer_id.strip()).upper()
    pin = body.pin.strip()
    row = fetch_one(
        "SELECT id, customer_id, name, role FROM users "
        "WHERE customer_id = ? AND pin = ? AND role = 'reviewer'",
        (customer_id, pin),
    )
    if row is None:
        raise HTTPException(
            status_code=http_status.HTTP_401_UNAUTHORIZED,
            detail="Invalid reviewer ID or PIN",
        )

    token = create_session(customer_id, role="reviewer")
    return {"token": token, "reviewer_id": customer_id, "name": row["name"]}


@app.post("/auth/logout")
def logout(request: Request):
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        invalidate_session(auth[7:])
    return {"status": "logged out"}


@app.get("/health")
def health():
    return {"status": "ok"}

if __name__ == "__main__":
    main()
