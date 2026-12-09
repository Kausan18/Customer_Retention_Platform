# Customer Support Agent — V1 Fix Sprint Tracking

**Source of truth:** `Audit.md` in project knowledge (CSA_V1_Audit_Findings_v2.md)
**Sprint goal:** Fix all 16 findings before V2 build begins
**OS:** Windows, PowerShell
**Test command (backend only):**
```powershell
pytest tests/test_agent_router.py tests/test_router.py tests/test_guardrails.py tests/test_auth_sessions.py -v
```
**Note:** `test_frontend_chat.py` and all `test_frontend_*.py` files are excluded from checkpoints — Streamlit frontend is being abandoned in favour of Next.js.

---

## Day 1 — COMPLETED ✅

**Date:** 2026-11-29
**Result:** 43/43 passed, 6 warnings (all datetime.utcnow deprecation — deferred to Day 3 F-12)

### Fixes applied

#### F-15 — `/auth/logout` broken (CRITICAL)
**File:** `app/main.py`
**What:** `def logout(request):` had no type annotation. FastAPI treated `request` as a required query parameter, returning 422 on every real logout call. Tokens were never invalidated — sessions lived forever.
**Fix:** Changed to `def logout(request: Request):` and removed the inline `from fastapi import Request` inside the function body (already imported at module level).
**Regression test added:** `test_logout_route_invalidates_token` in `tests/test_auth_sessions.py` — calls `POST /auth/logout` via TestClient, asserts 200 and that `get_customer_id(token)` returns None afterwards.

#### F-16 — `/debug/eligible-refund` live in production
**File:** `app/main.py`
**What:** Undocumented debug endpoint exposing raw financial data (customer_id, refundable amount, inspection status) gated only by loopback IP check. No auth, no feature flag.
**Fix:** Wrapped the entire route registration in `if os.environ.get("ENABLE_DEBUG_ROUTES") == "1":` so it never registers in any environment that doesn't explicitly opt in.

#### F-6 — Dead `detect_category.py` and its tests
**Files deleted:**
- `frontend/utils/detect_category.py` — zero production imports, superseded by `app/agents/router.py classify_intent()`
- `tests/test_detect_category.py` — only tested the dead detector
**File replaced:**
- `tests/test_policy_routing.py` → `tests/test_ticket_routing.py` — kept the 2 tests covering real production behaviour (`tickets.start_run()` policy intercept and damaged-item 409), deleted the 5 tests that called `detect_category` directly

#### F-1 + F-10 — Dead `return` in `_handle_message()`, `_is_order_selection_reply()` never called
**File:** `frontend/pages/chat.py`
**What:** A stray `return` inside the `AWAITING_CONFIRMATION` block made the entire new-intent-clearing code unreachable. `_is_order_selection_reply()` was fully implemented but never called — every message during a paused order-placement run, including policy questions and greetings, was forwarded unconditionally to `_handle_add_to_cart()`.
**Fix:** Added `if _is_order_selection_reply(prompt):` gate before `_handle_add_to_cart()`. Non-selection messages now fall through, clear the paused state, and route normally. Removed the stray `return` and dead block.

#### F-11 — `validate_selection_node` prompt doesn't anchor to customer's literal reply
**File:** `app/agents/order_placement.py`
**What:** The LLM fallback prompt in `validate_selection_node` didn't quote the customer's exact reply, so the model answered unrelated questions (e.g. policy questions forwarded by the F-1 bug) instead of setting `needs_clarification=True`.
**Fix:** Added `The customer said exactly: "{customer_reply}".` to the `[TASK]` section with an explicit instruction: if the reply is not a product selection, set `needs_clarification` to true and use a fixed clarification message.

#### Infrastructure — pytest path resolution
**Files added:** `conftest.py` (repo root), updated `pyproject.toml` with `pythonpath = ["."]`
**What:** pytest couldn't find `app` or `frontend` modules on Windows because the repo root wasn't on `sys.path`.
**Fix:** Root-level `conftest.py` with `sys.path.insert(0, str(Path(__file__).resolve().parent))` and `pythonpath = ["."]` in `pyproject.toml`.

### Day 1 checkpoint result
```
43 passed, 6 warnings in 10.00s
```
- `test_agent_router.py` — 6 passed
- `test_router.py` — 6 passed
- `test_guardrails.py` — 25 passed
- `test_auth_sessions.py` — 4 passed (including new F-15 regression)

---

## Day 2 — IN PROGRESS

**Target findings:** F-2, F-7, F-4, F-5, F-3

### F-2 — `present_options_node` product count left to LLM
**File:** `app/agents/order_placement.py`
**What:** `products = state["catalog_results"][:5]` then prompt says "present up to 3 of the most relevant" — the count is advisory, not enforced. LLM can return 1 result for a category with many matches ("toys → 1 result" bug).
**Fix:** Slice deterministically to 3 in code (`top_products = catalog_results[:3]`), pass only those 3 to the prompt, validate count on the response.

### F-7 — `search_catalog` category fallback ignores applied filter
**File:** `app/tools/catalog_tools.py`
**What:** When a caller supplies `category=` and no keyword matches exist within that category, `search_catalog` runs a second broader query ignoring the category filter — returns results from the wrong category.
**Fix:** Only run the broader fallback query when the caller did NOT supply `category=`. Empty result within a specified category is a legitimate empty result.

### F-4 — `response_grounder` fully unwired
**Files:** `app/guardrails/response_grounder.py` (no change), `app/tools/ticket_tools.py` (wire-in point)
**What:** `ground_response()` exists, is correctly implemented, is unit-tested, but is called nowhere in production. Every graph's terminal node calls `update_ticket()` — that's the single correct choke point.
**Fix:** Call `ground_response()` inside `update_ticket()` before the DB write for any call that includes a customer-facing note/summary.

### F-5 — Ineligible branch never cites retrieved policy
**Files:** `app/agents/refund_workflow.py`, `app/agents/exchange_workflow.py`
**What:** `explain_ineligible_node()` in both graphs returns hardcoded strings keyed by `error_code`, never reading `state["policy_passages"]` even though `retrieve_policy_node` already populated it.
**Fix:** Append `f" (See {policy_passages[0]['document']}:{policy_passages[0]['section']}.)"` to the existing hardcoded string when `policy_passages` is non-empty. No new LLM call.

### F-3 — `NO_RETURN_FOUND` tells customer to do something the system can't do
**File:** `app/agents/refund_workflow.py`
**What:** The `NO_RETURN_FOUND` error message says "Please initiate a return first" but there is no return-initiation workflow in V1.
**Fix:** Reword to "A return must be received and inspected before a refund can be issued. Please contact support to arrange a return." No false promises.

### Day 2 checkpoint (target)
```powershell
pytest tests/test_agent_router.py tests/test_router.py tests/test_guardrails.py tests/test_auth_sessions.py -v
```
Plus: manual test — submit a refund request for an ineligible order, verify the response includes a policy citation (document + section). Submit a request where the return hasn't been received, verify the response doesn't promise a return workflow.

---

## Day 3 — PLANNED

**Target findings:** F-8, F-12, full suite verification, build_log.md update

### F-8 — Integration tests mixed with unit tests, wrong port, no separation
**Files:** Move `tests/test_cart_continuation.py` and `tests/test_refund_eligibility_routing.py` → `tests/integration/`. Fix port 8080 → 8000. Add `@pytest.mark.integration`. Add default exclusion to `pyproject.toml`.

### F-12 — Hygiene
- `datetime.utcnow()` in `app/auth/session.py` and `frontend/utils/session.py` → `datetime.now(timezone.utc)`
- `tests/test_eligibility.py`, `tests/test_tools.py`, `tests/test_workflows.py` collect zero tests — confirm and either add coverage or delete
- `sentence_transformers` stub teardown in `tests/test_frontend_fixes.py` and siblings — add fixture teardown so the stub doesn't break later-collected test files in the same pytest process

### Day 3 checkpoint (target)
```powershell
# Unit suite
pytest tests/test_agent_router.py tests/test_router.py tests/test_guardrails.py tests/test_auth_sessions.py tests/test_ticket_routing.py -v

# Integration suite (requires live server on port 8000)
pytest tests/integration/ -m integration -v
```
Plus: append Session 16 entry to `build_log.md`.

---

## Deferred to V2 (not in this sprint)

- `PostgresSaver` replacing in-process `MemorySaver`
- Payment service idempotency store surviving restarts
- Three-specialist supervisor graph
- BM25/hybrid RAG
- Full conversation-session layer
- `return_initiation` as a 6th workflow
- `datetime.utcnow()` in `frontend/utils/session.py` (Streamlit file, being replaced by Next.js)
- GR-07/GR-08/GR-09 end-to-end coverage (requires injectable LLM interface)
- Server-Sent Events for run status polling