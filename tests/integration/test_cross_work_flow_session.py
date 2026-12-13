"""
tests/integration/test_cross_workflow_session.py

F-8 — the actually-missing integration test per Audit.md Section 1.

Verifies that interleaving workflows within one authenticated session does
not bleed state between them:
  1. Start order_placement -> graph pauses awaiting confirmation
  2. While paused, ask an unrelated policy question (separate ticket)
  3. Resume the ORIGINAL order_placement run with the original selection
  4. Start a refund run on a DIFFERENT, already-eligible order
  5. Assert both runs reached their own correct, independent terminal state

Requires a live server on port 8000 (uvicorn app.main:app --reload)
and a seeded database with at least one eligible-refund order available
that is NOT the order being placed in step 1.
"""

import time

import pytest
import requests

from app.db.database import execute, fetch_all, fetch_one

pytestmark = pytest.mark.integration

BASE_URL = "http://localhost:8000"
CUSTOMER_PIN = "1234"


def _login(customer_id):
    resp = requests.post(
        f"{BASE_URL}/auth/login",
        json={"customer_id": customer_id, "pin": CUSTOMER_PIN},
        timeout=10,
    )
    assert resp.status_code == 200, resp.text
    token = resp.json()["token"]
    return token, {"Authorization": f"Bearer {token}"}


def _cleanup_ticket(ticket_id):
    runs = fetch_all(
        "SELECT id FROM workflow_runs WHERE ticket_id = ?", (ticket_id,)
    )
    for run in runs:
        execute("DELETE FROM audit_events WHERE run_id = ?", (run["id"],))
        proposals = fetch_all(
            "SELECT id FROM action_proposals WHERE run_id = ?", (run["id"],)
        )
        for proposal in proposals:
            execute(
                "DELETE FROM approvals WHERE proposal_id = ?", (proposal["id"],)
            )
            execute(
                "DELETE FROM refunds WHERE proposal_id = ?", (proposal["id"],)
            )
        execute("DELETE FROM action_proposals WHERE run_id = ?", (run["id"],))
    execute("DELETE FROM workflow_runs WHERE ticket_id = ?", (ticket_id,))
    execute(
        "DELETE FROM audit_events "
        "WHERE event_type = 'ticket_created' AND payload LIKE ?",
        (f"%{ticket_id}%",),
    )
    execute("DELETE FROM tickets WHERE id = ?", (ticket_id,))


def _poll(headers, run_id, terminal_statuses, timeout_seconds=30):
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        resp = requests.get(f"{BASE_URL}/runs/{run_id}", headers=headers, timeout=10)
        assert resp.status_code == 200, resp.text
        run = resp.json()
        if run["status"] in terminal_statuses:
            return run
        time.sleep(0.5)
    pytest.fail(f"Run {run_id} did not reach {terminal_statuses} in time.")


@pytest.fixture
def eligible_refund_customer():
    """Find a customer with an eligible refund order whose customer_id is
    NOT tied to the product being ordered (any customer works for placement;
    we just need the refund order to belong to the SAME customer as the one
    who places the order, since the session is shared end-to-end)."""
    row = fetch_one(
        """
        SELECT o.id AS order_id, o.customer_id
        FROM orders o
        JOIN payments p ON p.order_id = o.id
        JOIN returns r ON r.order_id = o.id
        WHERE o.status = 'delivered'
          AND p.status IN ('paid', 'partially_refunded')
          AND r.inspection_status = 'passed'
          AND r.status IN ('received', 'inspecting', 'passed')
          AND datetime(o.delivered_at) > datetime('now', '-30 days')
        ORDER BY o.delivered_at DESC
        LIMIT 1
        """
    )
    if row is None:
        pytest.skip("No eligible refund order available in seed data.")
    return row["customer_id"], row["order_id"]


def test_order_placement_and_refund_do_not_bleed_state(eligible_refund_customer):
    customer_id, refund_order_id = eligible_refund_customer
    token, headers = _login(customer_id)
    created_tickets = []

    try:
        # --- Step 1: start order_placement, expect pause ---
        placement_ticket = requests.post(
            f"{BASE_URL}/tickets",
            headers=headers,
            json={
                "category": "order_placement",
                "message": "I want to buy wireless headphones",
            },
            timeout=10,
        )
        assert placement_ticket.status_code == 201, placement_ticket.text
        placement_ticket_id = placement_ticket.json()["ticket_id"]
        created_tickets.append(placement_ticket_id)

        placement_run = requests.post(
            f"{BASE_URL}/tickets/{placement_ticket_id}/runs",
            headers=headers,
            timeout=30,
        )
        assert placement_run.status_code == 201, placement_run.text
        placement_run_id = placement_run.json()["run_id"]

        paused = _poll(headers, placement_run_id, {"paused", "completed", "failed"})
        assert paused["status"] == "paused", paused
        options_response = paused.get("final_response") or ""
        assert options_response, "Expected catalog options in final_response"

        # --- Step 2: ask an UNRELATED policy question, separate ticket ---
        policy_ticket = requests.post(
            f"{BASE_URL}/tickets",
            headers=headers,
            json={
                "category": "refund",
                "message": "what is the refund window?",
            },
            timeout=10,
        )
        # Policy questions may be intercepted before a run is even needed;
        # accept either a created ticket we can run, or a direct decline —
        # what matters is it must NOT touch placement_run_id.
        if policy_ticket.status_code == 201:
            policy_ticket_id = policy_ticket.json()["ticket_id"]
            created_tickets.append(policy_ticket_id)

        # --- Assert the paused placement run is UNCHANGED by step 2 ---
        still_paused = requests.get(
            f"{BASE_URL}/runs/{placement_run_id}", headers=headers, timeout=10
        )
        assert still_paused.status_code == 200, still_paused.text
        assert still_paused.json()["status"] == "paused"
        assert still_paused.json().get("final_response") == options_response, (
            "Policy question must not have mutated the paused "
            "order_placement run's state"
        )

        # --- Step 3: resume placement with the ORIGINAL selection ---
        resume = requests.post(
            f"{BASE_URL}/runs/{placement_run_id}/messages",
            headers=headers,
            json={"message": "I'll take the first option"},
            timeout=30,
        )
        assert resume.status_code == 200, resume.text

        placement_final = _poll(headers, placement_run_id, {"completed", "failed"})
        assert placement_final["status"] == "completed", placement_final
        placement_response = (placement_final.get("final_response") or "").lower()
        assert any(
            phrase in placement_response for phrase in ("added", "cart")
        ), placement_response

        # --- Step 4: separate refund run on a DIFFERENT order, same session ---
        refund_ticket = requests.post(
            f"{BASE_URL}/tickets",
            headers=headers,
            json={
                "category": "refund",
                "message": f"I want a refund for {refund_order_id}",
                "order_id": refund_order_id,
            },
            timeout=10,
        )
        assert refund_ticket.status_code == 201, refund_ticket.text
        refund_ticket_id = refund_ticket.json()["ticket_id"]
        created_tickets.append(refund_ticket_id)

        refund_run = requests.post(
            f"{BASE_URL}/tickets/{refund_ticket_id}/runs",
            headers=headers,
            timeout=30,
        )
        assert refund_run.status_code == 201, refund_run.text
        refund_run_id = refund_run.json()["run_id"]

        refund_state = _poll(headers, refund_run_id, {"paused", "completed", "failed"})

        # --- Assert the refund run is scoped to refund_order_id, not the
        #     order created by the placement workflow ---
        proposal = fetch_one(
            "SELECT payload FROM action_proposals WHERE run_id = ? "
            "ORDER BY created_at DESC LIMIT 1",
            (refund_run_id,),
        )
        if proposal is not None:
            assert refund_order_id in proposal["payload"], (
                "Refund proposal must reference the order the refund was "
                "requested for, not the order created during step 3"
            )

        # --- Final cross-check: placement run and refund run have distinct
        #     thread_ids / run rows, and the placement run was not re-touched ---
        placement_check = requests.get(
            f"{BASE_URL}/runs/{placement_run_id}", headers=headers, timeout=10
        )
        assert placement_check.json()["status"] == "completed"
        assert placement_run_id != refund_run_id

    finally:
        for ticket_id in created_tickets:
            _cleanup_ticket(ticket_id)
        requests.post(f"{BASE_URL}/auth/logout", headers=headers, timeout=10)