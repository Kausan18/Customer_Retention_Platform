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

## Session 17 — V1 Fix Sprint Day 2 (COMPLETED ✅)

**F-2 FIXED** — `app/agents/order_placement.py` `present_options_node`
Products sliced to `[:3]` deterministically in code (was `[:5]` with an advisory
"up to 3" left to the LLM in the prompt). Prompt reworded to "present ALL of
these, in this exact order — do not omit any, do not add any". Added a
zero-products validation after the existing product-ID membership check.

**F-7 FIXED** — `app/tools/catalog_tools.py` `search_catalog`
Category-name fallback query now gated behind
`if not products and query and not category:`. Previously ran even when the
caller supplied `category=`, silently ignoring it and searching all categories.

**F-4 FIXED** — `app/tools/ticket_tools.py` `update_ticket`
Now calls `ground_response()` (via a `GroundingContext` built from
`customer_id` + optional `tool_results`) before the DB write. On `BLOCK`, the
note is replaced with a safe fallback and a `response_grounding_blocked` audit
event is logged (`json.dumps` payload). Signature extended with optional
`tool_results: dict | None = None` and `run_id: str | None = None` — backward
compatible; callers that don't pass them still work but get weaker grounding
(foreign-customer-ID check only, no amount/payment checks).

**F-5 FIXED** — `app/agents/refund_workflow.py` + `app/agents/exchange_workflow.py`,
`explain_ineligible_node` in both
After building the message from the `error_code` dict, appends
`(See {document}:{section}.)` from `state["policy_passages"][0]` when
non-empty. No new LLM call — deterministic string append only.

**F-3 FIXED** — `app/agents/refund_workflow.py` `explain_ineligible_node`
`NO_RETURN_FOUND` message reworded from "Please initiate a return first"
(promised a flow that doesn't exist) to directing the customer to contact
support to arrange the return.

**Follow-on fix (not in original Audit.md list, required by F-4):**
`update_ticket_node` and `handle_error_node` in BOTH `refund_workflow.py` and
`exchange_workflow.py` updated to pass `run_id=state["run_id"]` on every
`update_ticket()` call; `update_ticket_node` in both also passes
`tool_results={"payment": ..., "order": ...}` so the grounder has real data
for refund/exchange confirmation checks. Without this, F-4's wiring would've
silently gotten `run_id=None` and empty `tool_results` on the two financial
workflows — the ones where grounding matters most.

**Day 2 checkpoint:**
43/43 passed. 6 warnings — same `datetime.utcnow()` deprecation as Day 1,
still deferred to Day 3 (F-12).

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


## Day 3 — COMPLETED ✅

**Date:** 2026-12-13
**Result:** All Day 3 targets closed. Full re-verification of all 16
Audit.md findings against current source — see build_log.md Session 18
for the complete verification table and four additional bugs found
during this day's work.

### F-8 — Integration test separation
Moved `test_cart_continuation.py` and `test_refund_eligibility_routing.py`
to `tests/integration/`, fixed port 8080→8000, added `pytest.mark.integration`
markers, configured `pyproject.toml` default exclusion. Wrote
`tests/integration/test_cross_work_flow_session.py` — the actual missing
"workflows interleaved in one session" test.

### F-12 — Hygiene
`datetime.utcnow()` → `datetime.now(timezone.utc)` in `app/auth/session.py`
and `frontend/utils/session.py`. Deleted genuinely-empty `test_tools.py`/
`test_workflows.py`. Renamed `test_eligibility.py` → `scripts/check_eligibility.py`
(it was a CLI tool, not a test suite — the `test_` filename was hiding that).

### Regression caught: F-1 pattern reappeared
`chat.py`'s `AWAITING_CONFIRMATION` block had an unconditional `return`
outside the `_is_order_selection_reply` gate again — identical bug shape
to the original F-1, reintroduced sometime between Day 1 and Day 3. Fixed
by moving `return` inside the gate. This is why Day 3 did a full
re-verification pass instead of trusting prior-session notes — see
build_log.md Session 18.

### F-10 extended
`_CART_ADDITION_KEYWORDS` was dead (defined, never referenced). Wired into
`_is_order_selection_reply` via `_matches_any`.

### Bugs found during Day 3, not in original 16
1. Gemini `.env` not loaded in bare pytest processes that don't import
   `app.main` — fixed via `conftest.py` calling `load_environment()`.
2. FK constraint ordering missing in two test cleanup fixtures — fixed
   with the same approvals→action_proposals→workflow_runs→tickets delete
   chain already proven in `test_response_chain.py`.
3. `OrderConfirmationOutput.clarification_message` rejected Gemini's
   non-deterministic `null` return — real latent production bug (not test
   flakiness), fixed with a `mode="before"` validator coercing `None`→`""`.
   Verified across 4 consecutive integration runs since the bug is
   probabilistic.
4. `test_schema_redesign.py` catalog counts didn't exclude
   `scripts/seed_test_customers.py`'s fixture products — fixed with
   `NOT LIKE 'prod_test_%'` filter on both count queries.

### Day 3 checkpoint result

Unit suite: all green
Integration suite: 6 passed, 0 failed (4 consecutive runs)


### All 16 Audit.md findings: resolved or deferred
F-1 through F-8, F-10 through F-12, F-15, F-16 — resolved.
F-9 — explicitly deferred to V2 (full conversation-session layer), per plan.

**V1 Fix Sprint: closed. Zero open blockers. Proceeding to V2 backend.**