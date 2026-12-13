# Customer Support Agent — V1 Audit Findings, File Map & Pre-V2 Backend Plan

**Audit date:** 2026-11-27 (v2 — supersedes the first pass; this version adds a second code-read sweep over the API layer, a per-file fix map, and the V2 backend API contract that Next.js will eventually connect to)

**Scope:** Full static read of every backend and frontend module in the uploaded repo, live execution of the full test suite (dependencies installed, DB seeded, `sentence_transformers` stubbed where needed to get real imports working), and a direct runtime check of every HTTP endpoint in `app/main.py` using FastAPI's `TestClient` — not just reading the code, actually calling the routes.

**Why v2 exists:** you asked me to re-verify completeness, attach file paths to every issue, and add the V2 API contract since we're building the full backend (V1 fixes + V2 architecture) before touching Next.js. This version does all three. One genuinely new, previously-unknown bug turned up in this second pass (`/auth/logout` is completely broken) — see F-15.

---

## 0. Test suite — current state (unchanged from v1 pass, included for completeness)

| File | Result |
|---|---|
| test_agent_router.py | 8 passed |
| test_auth_sessions.py | 3 passed |
| test_cart_continuation.py | 1 passed, 2 errors — needs live server |
| test_catalog_search.py | 3 passed, 2 failed (F-2, F-7) |
| test_detect_category.py | 23 passed, 1 failed (dead-code test, F-6) |
| test_eligibility.py | 0 collected — stale |
| test_exchange_workflow.py | needs real `sentence_transformers` |
| test_frontend_app.py | needs real `sentence_transformers` |
| test_frontend_auth_pages.py | 5 passed |
| test_frontend_chat.py | 11 passed, 5 failed (F-1) |
| test_frontend_components.py | 3 passed |
| test_frontend_fixes.py | 10 passed |
| test_frontend_payment.py | 3 passed |
| test_frontend_reviewer.py | 3 passed |
| test_frontend_utils.py | 32 passed |
| test_guardrails.py | 25 passed |
| test_ineligible_workflows.py | needs real `sentence_transformers` |
| test_order_and_refund_flow.py | 4 passed |
| test_order_placement.py | 6 passed |
| test_policy_routing.py | needs real `sentence_transformers` |
| test_refund_eligibility_routing.py | 2 failed — needs live server |
| test_response_chain.py | needs real `sentence_transformers` |
| test_retrieval.py | needs real `sentence_transformers` |
| test_router.py | 6 passed |
| test_schema_redesign.py | 16 passed + 12 subtests |
| test_session_utils.py | 2 passed |
| test_tool_ledger_records.py | 3 passed |
| test_tools.py / test_workflows.py | 0 collected — stale/empty |

**Current DB schema (verified by querying the seeded SQLite file directly):**
`action_proposals, addresses, approvals, audit_events, exchange_items, exchanges, order_items, orders, payment_transactions, payments, policy_chunks, policy_documents, product_catalog, refunds, return_items, returns, shipments, tickets, users, workflow_runs`

**Current live HTTP surface (verified by reading `app/main.py` + the three routers, not just the original V1 plan — this repo has evolved past the original 8-endpoint plan):**

| Method | Path | Defined in |
|---|---|---|
| POST | `/auth/login` | `app/main.py` |
| POST | `/auth/reviewer-login` | `app/main.py` |
| POST | `/auth/logout` | `app/main.py` — **broken, see F-15** |
| POST | `/auth/signup` | `app/main.py` |
| POST | `/cart/validate` | `app/main.py` |
| POST | `/orders` | `app/main.py` |
| GET | `/health` | `app/main.py` |
| GET | `/debug/eligible-refund` | `app/main.py` — **debug-only, see F-16** |
| POST | `/tickets` | `app/api/tickets.py` |
| POST | `/tickets/{ticket_id}/runs` | `app/api/tickets.py` |
| GET | `/runs/{run_id}` | `app/api/runs.py` |
| GET | `/runs/{run_id}/events` | `app/api/runs.py` |
| POST | `/runs/{run_id}/messages` | `app/api/runs.py` |
| GET | `/approvals` | `app/api/approvals.py` |
| POST | `/approvals/{approval_id}/decision` | `app/api/approvals.py` |

Notably **absent** from the live surface, even though the frontend needs them conceptually: no `GET /orders/{id}` (order detail), no `GET /orders` (order history list), no `GET /catalog` or `/catalog/search` (standalone product browse outside a workflow run), no `GET /tickets` (ticket history list). These gaps matter directly for the Next.js contract in Section 4.

---

## 1. Issues — each with exact file(s) to fix, consolidated and re-verified

### F-1. Context loss: any message during a paused order_placement run gets force-routed to the paused graph
**Files to fix:**
- `frontend/pages/chat.py` — `_handle_message()` (remove dead `return`, wire in the selection check before forwarding), `_is_order_selection_reply()` (already written, just needs to be called)
- `app/agents/router.py` — `classify_intent()` (skip the LLM call entirely when `_is_order_selection_reply` already matches)

**Root cause (re-verified):** in `_handle_message()`,
```python
if st.session_state.get(session.AWAITING_CONFIRMATION, False):
    _handle_add_to_cart(prompt)
    return
    # everything below is unreachable
    st.session_state[session.AWAITING_CONFIRMATION] = False
    ...
```
Every message — policy question, greeting, unrelated request — gets unconditionally forwarded into the paused order-placement graph as if it were a product selection, because the clearing/re-routing logic after the `return` never executes.

**Confirmed failing test:** `tests/test_frontend_chat.py::test_new_intent_clears_paused_run_before_creating_ticket` (and 4 siblings in the same file).

**Fix:** see v1 doc — gate the forward-to-paused-run behavior on `_is_order_selection_reply(prompt)` or an obvious new-intent signal; restore the dead block so genuinely new intents clear the paused state properly.

---

### F-2. Product count in `present_options_node` is left to the LLM's discretion ("toys → 1 result" bug)
**Files to fix:**
- `app/agents/order_placement.py` — `present_options_node()`

**Root cause (re-verified):** `products = state["catalog_results"][:5]` then the prompt says "present up to 3 of the most relevant" — advisory, not enforced. Nothing validates the returned count.

**Fix:** slice deterministically in code (`top_products = catalog_results[:3]`), pass only those to the prompt, validate count + ID match on the response, don't let the LLM choose which/how many.

---

### F-3. Refund and Return are conflated; no return-initiation path exists; the system tells customers to do something it can't do
**Files to fix:**
- `app/agents/router.py` — classifier categories (no `return` category exists)
- `frontend/utils/detect_category.py` — folds return phrases into `refund` (also see F-6, this file is being deleted anyway)
- `app/agents/refund_workflow.py` — `explain_ineligible_node()`, the `NO_RETURN_FOUND` message literally says "Please initiate a return first" with no workflow to do so
- `app/tools/order_tools.py` — needs a new `create_return_request()` write tool if we want the self-healing fix (currently only has read tools: `get_order`, `get_recent_orders`, `get_shipment`, `get_payment_status`, `get_return_status`)

**Fix (V1-safe, cheap):** reword the `NO_RETURN_FOUND` message to not promise a flow that doesn't exist, OR add `create_return_request(order_id)` and call it as a side effect so the refund request itself creates the missing `returns` row with `status='requested'`.
**Fix (proper, V2):** a real `return_initiation` workflow — already flagged as the missing 6th graph in the brainstorming session.

---

### F-4. Response grounder is fully unwired — confirmed via grep, zero live call sites
**Files to fix:**
- `app/guardrails/response_grounder.py` — `ground_response()` exists, correct, tested in isolation, **called nowhere else**
- `app/tools/ticket_tools.py` — `update_ticket()` is the single correct choke point to wire it into (every graph's terminal node already calls this)

**Fix:** call `ground_response()` inside `update_ticket()` right before the DB write, for any status transition that includes a `note`/`summary` destined for the customer. One change, all five graphs get the guardrail.

---

### F-5. Ineligible-refund/exchange explanations never cite the retrieved policy passage
**Files to fix:**
- `app/agents/refund_workflow.py` — `explain_ineligible_node()`
- `app/agents/exchange_workflow.py` — `explain_ineligible_node()`

**Root cause (re-verified):** both nodes return one of N hardcoded strings keyed by `error_code`, never reading `state["policy_passages"]` even though `retrieve_policy_node` already populated it earlier in the same graph.

**Fix:** append `f" (See {policy_passages[0]['document']}:{policy_passages[0]['section']}.)"` to the existing hardcoded string when `policy_passages` is non-empty. No new LLM call, keeps the deterministic safety property, satisfies the citation requirement.

---

### F-6. Dead, disagreeing second intent classifier
**Files to delete:**
- `frontend/utils/detect_category.py` (confirmed zero production imports anywhere in `app/` or `frontend/pages|components`)
- `tests/test_detect_category.py`
- `tests/test_policy_routing.py` (uses `detect_category`; confirm no other coverage lives in this file before deleting — if it has live-router coverage too, keep that part and only strip the dead-code assertions)

**Why:** two independent classifiers exist (`detect_category` keyword-based, `classify_intent` LLM-based in `app/agents/router.py`), only one is live, and the dead one has internally-inconsistent tests that have been generating false "failures" for multiple sessions.

---

### F-7. `search_catalog`'s category-name fallback ignores an already-applied category filter
**Files to fix:**
- `app/tools/catalog_tools.py` — `search_catalog()`

**Fix:** only run the broader category-name fallback query when the caller did **not** already supply `category=`. If a category was specified and zero keyword matches exist within it, that's a legitimate empty result, not a trigger for a second, unscoped search.

---

### F-8. Integration tests for cross-workflow/session scenarios exist, require a live server, wrong port, not separated from unit tests
**Files to fix / move:**
- `tests/test_cart_continuation.py` → move to `tests/integration/`, fix port 8080 → 8000, add `@pytest.mark.integration`
- `tests/test_refund_eligibility_routing.py` → same treatment
- New: `pytest.ini` or `pyproject.toml` `[tool.pytest.ini_options]` with `markers = ["integration"]` and default `addopts = "-m 'not integration'"`
- New: `tests/integration/test_cross_workflow_session.py` — the actually-missing test: place an order (pause) → ask a policy question → confirm original selection → start a refund on a different order in the same session → assert no state bleeds between the two

---

### F-9. No conversational history passed to any LLM call, anywhere, frontend or backend
**Files to fix:**
- `frontend/utils/session.py` — `MESSAGES` is stored but never read outside chat-bubble rendering
- `app/agents/router.py` — `classify_intent()` takes only the current message, no history parameter
- `frontend/pages/chat.py` — call site would need to pass the last 1–2 messages through

**Fix (V1-safe partial mitigation):** pass the last 1–2 turns into the `classify_intent` prompt as light context. **Full fix is V2's conversation layer** (see Section 3).

---

### F-10. `_is_order_selection_reply()` exists, correctly implemented, never called
**File:** `frontend/pages/chat.py` — dead function, wire into F-1's fix. (Listed separately because it's a distinct, easy, high-leverage fact: the fix for F-1 is partly already written.)

---

### F-11. `validate_selection_node` prompt doesn't anchor the model to the customer's literal reply
**File:** `app/agents/order_placement.py` — `validate_selection_node()`

**Evidence:** `tests/test_catalog_search.py::test_ambiguous_selection_prompts_again_then_returns_cart_item` expects the prompt to contain `If they ask a question, say "<their literal text>"` — this isn't in the current prompt. Directly related to F-1's step 3 (ungrounded Gemini answers when a non-selection message is forwarded).

**Fix:** echo the customer's exact reply into the clarification instruction so the model's fallback response stays anchored to "I didn't understand your reply" rather than answering unrelated questions.

---

### F-12. Minor hygiene
- **`tests/test_frontend_fixes.py`** (and siblings) install a fake `sentence_transformers` stub into `sys.modules` with no teardown, breaking later-collected test files in the same pytest process (`ValueError: sentence_transformers.__spec__ is None`). Fix: fixture with teardown, or install the real package in the dev/test environment.
- **`tests/test_eligibility.py`, `tests/test_tools.py`, `tests/test_workflows.py`** collect zero tests — confirm whether these should hold real coverage; currently provide none.
- **`datetime.utcnow()`** used in `app/auth/session.py` and `frontend/utils/session.py` — deprecated, will hard-break on a future Python version. Global replace with `datetime.now(timezone.utc)`.
- Port inconsistency: integration tests use 8080, everything else (docs, build log, other tests) uses 8000.

---

### F-13. (merged into F-12 above in v1; kept numbering stable — intentionally skipped here, see F-12)

---

### F-14. (was the `_is_order_selection_reply` finding in v1 — merged into F-10 for clarity; numbering kept stable, no content lost)

---

### F-15. **NEW — `/auth/logout` is completely non-functional**
**File:** `app/main.py`, the `logout()` route handler

**What I found by actually calling the route, not just reading it:**
```python
@app.post("/auth/logout")
def logout(request):
    from fastapi import Request
    auth = request.headers.get("Authorization", "")
    ...
```
The parameter `request` has **no type annotation**. FastAPI only knows to inject the actual `Request` object when the parameter is annotated `request: Request`. Without that annotation, FastAPI treats `request` as a required **query parameter** named `request`. Calling the endpoint as intended (`POST /auth/logout` with an `Authorization` header, no query string) returns:
```
422 {"detail":[{"type":"missing","loc":["query","request"],"msg":"Field required","input":null}]}
```
**Every single logout call currently fails.** Sessions are never invalidated through this endpoint — tokens remain valid indefinitely until process restart (since `create_session`/`invalidate_session` is an in-memory dict). This had not surfaced in any prior session's notes or build log and has no test coverage at all — `tests/test_auth_sessions.py` doesn't exercise the live HTTP route, only the underlying `session.py` functions directly.

**Fix:** `def logout(request: Request):` and remove the now-redundant inline `from fastapi import Request` (it's already imported at module level). One-line fix, but it's a real, currently-shipping bug and needs a regression test (`tests/test_api_logout.py` or added to `test_auth_sessions.py`) so it can't silently regress again.

---

### F-16. **NEW — `/debug/eligible-refund` is a live, undocumented debug endpoint in production code**
**File:** `app/main.py`

Returns raw joined order/payment/return data (customer_id, refundable amount, inspection status) for whichever order currently qualifies as eligible, gated only by a loopback-IP check (`client.host` must resolve as a loopback address). Verified via `TestClient` that the gate does work (`404 {"detail":"Not found."}` for a non-loopback-presenting client) — so it isn't actively exploitable from the current test harness — but it's a raw-data-exposing endpoint with no auth, no feature flag, and no mention in README/docs. It was clearly a developer convenience for finding test order IDs during manual curl sessions (matches the "canonical test data" hunting described across several build-log sessions).

**Fix:** either delete it before V2, or gate it behind an explicit `if os.environ.get("ENABLE_DEBUG_ROUTES") == "1":` conditional registration so it can never accidentally ship live, and document it as dev-only in the README if kept.

---

## 2. Consolidated fix list with every file touched

| Finding | Files to change |
|---|---|
| F-1 | `frontend/pages/chat.py`, `app/agents/router.py` |
| F-2 | `app/agents/order_placement.py` |
| F-3 | `app/agents/router.py`, `app/agents/refund_workflow.py`, `app/tools/order_tools.py` (new tool), `frontend/utils/detect_category.py` (deleted per F-6) |
| F-4 | `app/guardrails/response_grounder.py` (no change needed), `app/tools/ticket_tools.py` (wire-in point) |
| F-5 | `app/agents/refund_workflow.py`, `app/agents/exchange_workflow.py` |
| F-6 | delete `frontend/utils/detect_category.py`, `tests/test_detect_category.py`, parts of `tests/test_policy_routing.py` |
| F-7 | `app/tools/catalog_tools.py` |
| F-8 | move `tests/test_cart_continuation.py`, `tests/test_refund_eligibility_routing.py` → `tests/integration/`; new `pytest.ini`; new `tests/integration/test_cross_workflow_session.py` |
| F-9 | `frontend/utils/session.py`, `app/agents/router.py`, `frontend/pages/chat.py` |
| F-10 | `frontend/pages/chat.py` (wire-in only, same fix as F-1) |
| F-11 | `app/agents/order_placement.py` |
| F-12 | `tests/test_frontend_fixes.py` and siblings (teardown), `app/auth/session.py`, `frontend/utils/session.py` (datetime), stale test files (investigate/clean) |
| F-15 | `app/main.py` (`logout` route) + new regression test |
| F-16 | `app/main.py` (`/debug/eligible-refund`) |

**16 distinct findings, touching roughly 14 files.** Nothing here requires a schema change — every fix is logic-level. That's good news for the "no conflicts before V2" goal: none of this collides with the planned PostgreSQL migration, the multi-agent restructure, or pgvector. These are correctness bugs in the current logic, not architectural decisions V2 will need to undo.

---

## 3. Explicit answer to "are we sure this is everything before V2"

Re-reading the V2 plan against this finding list, here is the honest cross-check — things that could still bite us during the V2 build if left unaddressed now:

- **The state-contract problem** (different graphs using inconsistent key names, e.g. `return_record` vs `return_status`) was already fixed per Session 13's notes (`app/schemas/workflow_state.py` now has a real `OrderPlacementState` Pydantic model with named fields: `run_id, ticket_id, customer_id, customer_message, catalog_results, offered_product_ids, customer_selection, selected_product_id, quantity, ...`). **Verified this exists and is used** — this is good, it means one of the five original brainstormed concerns is actually already resolved in this codebase version and doesn't need to go into the 3-day plan again. Worth confirming the refund/exchange graphs have equally clean state models before V2 multi-agent work starts, since V2's three specialists will need to hand off structured state between each other — any graph still using ad-hoc dict keys instead of the Pydantic state model should be normalized first.
- **MemorySaver is still process-scoped** (confirmed, unchanged) — this is explicitly a V2 item (`PostgresSaver`), not something to fix now, but worth stating plainly: don't spend V1-fix time on it.
- **The mock payment service's idempotency store (`_idempotency_store` in `mock_services/payment_service.py`) is also process-scoped**, same category as MemorySaver — fine to leave for V2's reconciliation work.
- **Nothing in the current schema blocks the PostgreSQL migration.** All money fields are integer minor units throughout (verified across `payments`, `orders`, `refunds`, `product_catalog`). All primary keys are prefixed TEXT, which migrates cleanly. No float columns anywhere found.

So: yes, with F-1 through F-16 addressed, there is nothing else in the current backend that would conflict with or need to be undone during the V2 rebuild. The V2 work (PostgreSQL, pgvector, 3-specialist supervisor graph, idempotency keys, reconciliation loop) is additive on top of a corrected V1, not a rework of it.

---

## 4. Essential API endpoints for the eventual Next.js frontend

Per your instruction — **the full backend (V1 fixes + V2 architecture) gets built first, with no frontend work**. This section exists so the backend is built *toward* a known contract from the start, rather than needing endpoint changes later once Next.js development begins. Nothing here gets implemented until the backend is otherwise complete; this is the target shape to keep in mind while designing V2's routers.

### Auth
| Method | Path | Purpose | Notes |
|---|---|---|---|
| POST | `/auth/signup` | create customer account | exists, keep |
| POST | `/auth/login` | customer login | exists, keep |
| POST | `/auth/reviewer-login` | reviewer login | exists, keep |
| POST | `/auth/logout` | invalidate session | **exists but broken — fix is F-15, required before this list means anything** |
| GET | `/auth/me` | return current session's identity + role | **new** — Next.js needs a cheap way to rehydrate session state on page load/refresh without re-sending credentials |

### Conversation / ticket lifecycle
| Method | Path | Purpose | Notes |
|---|---|---|---|
| POST | `/tickets` | create a ticket | exists, keep |
| POST | `/tickets/{id}/runs` | start a workflow | exists, keep |
| GET | `/runs/{id}` | poll run status | exists, keep |
| GET | `/runs/{id}/events` | workflow timeline | exists, keep |
| POST | `/runs/{id}/messages` | resume a paused run | exists, keep |
| GET | `/tickets` | **new** — list the customer's own tickets (history view) | needed for any "past conversations" or support-history page |
| GET | `/tickets/{id}` | **new** — single ticket detail, including its runs | needed to reopen or review a past ticket |

**V2 addition worth designing for now:** a `GET /conversations/{session_id}` or similar, once the conversation layer exists, that returns the rolling context + active paused run in one call, so the Next.js frontend doesn't have to reconstruct session state client-side the way the Streamlit `st.session_state` hacks currently do. This is the cleanest fix for F-9 at the API contract level — the frontend should ask the backend "what's the current state of this conversation" rather than tracking it itself.

### Reviewer / approvals
| Method | Path | Purpose | Notes |
|---|---|---|---|
| GET | `/approvals` | pending approval queue | exists, keep |
| POST | `/approvals/{id}/decision` | approve/reject | exists, keep |
| GET | `/approvals/{id}` | **new** — single approval detail (evidence + policy citations), for a reviewer deep-link | currently only available bundled in the list response |

### Orders / catalog / cart
| Method | Path | Purpose | Notes |
|---|---|---|---|
| POST | `/cart/validate` | validate cart before payment | exists, keep |
| POST | `/orders` | place an order | exists, keep |
| GET | `/orders` | **new** — order history for the logged-in customer | currently has no listing endpoint at all |
| GET | `/orders/{id}` | **new** — single order detail (items, shipment, payment) | needed for an order-detail page; currently this data only surfaces inside a workflow run's state, not as a standalone fetch |
| GET | `/catalog` | **new** — browse/search products outside of any workflow | currently `search_catalog()` is only callable from inside the order_placement graph; a storefront-style browse page needs this as a plain endpoint, and this is also where the BM25/FTS5 catalog search (discussed earlier) should live once built |

### Policy / support content
| Method | Path | Purpose | Notes |
|---|---|---|---|
| GET | `/policies` | **new** — list available policy documents | useful for a help-center style page |
| POST | `/policies/search` | **new** — direct RAG query, outside a ticket | lets the frontend answer a policy question inline in chat without creating a ticket (matches the "policy questions shouldn't create tickets" decision from Session 10) |

### Operational
| Method | Path | Purpose | Notes |
|---|---|---|---|
| GET | `/health` | liveness check | exists, keep |
| GET | `/debug/eligible-refund` | dev-only | **remove or flag-gate before V2, see F-16 — never expose to Next.js** |

### Real-time considerations
A paused run currently requires polling `GET /runs/{id}`. For Next.js, either keep polling (simplest, fine for a portfolio demo) or add Server-Sent Events (`GET /runs/{id}/stream`) so the frontend gets pushed the resolved state instead of polling — FastAPI supports this natively and it's a nice, demonstrable addition, but it's optional and shouldn't block the V2 backend build.

---

## 5. 3-Day Build Plan (backend-only — no frontend work, per your instruction)

### Day 1 — Context, routing, and the two newly-found production bugs
1. `frontend/pages/chat.py` + `app/agents/router.py`: fix F-1 (dead `return`), wire in F-10 (`_is_order_selection_reply`), fix F-11 (anchor clarification prompt to literal reply).
2. `app/main.py`: fix F-15 (`/auth/logout` type annotation) — add a regression test immediately so this can't silently reappear.
3. `app/main.py`: resolve F-16 (`/debug/eligible-refund`) — flag-gate or remove.
4. Delete F-6 (`detect_category.py` + its dead tests).
5. Re-run `pytest tests/test_frontend_chat.py tests/test_agent_router.py tests/test_router.py -v` — all green.

**Checkpoint:** manual walkthrough — toys → confirm via return-policy aside → still able to confirm option 3 → logout actually invalidates the token (`401` on next authenticated call).

### Day 2 — Catalog ranking, guardrail wiring, policy citations, return/refund fix
1. `app/agents/order_placement.py`: fix F-2 (deterministic product slicing + count validation).
2. `app/tools/catalog_tools.py`: fix F-7 (category fallback scoping).
3. `app/tools/ticket_tools.py`: wire F-4 (`ground_response()` into `update_ticket()`).
4. `app/agents/refund_workflow.py`, `app/agents/exchange_workflow.py`: fix F-5 (policy citations in ineligible branch).
5. `app/agents/refund_workflow.py` + `app/tools/order_tools.py`: F-3 cheap fix (reword `NO_RETURN_FOUND`, optionally add `create_return_request()`).
6. Re-run `pytest tests/test_catalog_search.py tests/test_guardrails.py -v` — all green; add one direct unit test proving the grounder actually fires on a deliberately-leaky mock response.

**Checkpoint:** "show me toys" always returns exactly 3 options; ineligible refund response cites a policy section; a forced cross-customer-ID response gets replaced by the grounder.

### Day 3 — Integration test separation, full-suite verification, documentation
1. Create `tests/integration/`, move F-8's two files, fix port to 8000, add pytest markers and default exclusion.
2. Fix F-12 (`sys.modules` teardown, `datetime.utcnow()` replacement, investigate the three zero-collection test files).
3. Write the new `tests/integration/test_cross_workflow_session.py` — the actual "workflows tested together" test: order placement pause → policy aside → resume confirm → separate refund in same session → assert no bleed.
4. Start the real server against the seeded DB, run the full integration suite, run the full unit suite, record a clean pass/fail count as a new `build_log.md` session entry.
5. Update the README's known-limitations section to reflect what's now fixed vs. what's intentionally deferred to V2 (return-initiation workflow, MemorySaver, idempotency store persistence, BM25/hybrid retrieval, conversation layer).

**Checkpoint:** two documented, reproducible commands (`pytest tests/` for unit, `pytest tests/integration/ -m integration` with server up) both green, `build_log.md` updated, and this audit file's findings all marked resolved or explicitly deferred-to-V2 with a reason.

---

## 6. What's intentionally deferred to V2 (not in the 3-day plan, listed so nothing is forgotten)

- Full conversation-session architecture (rolling multi-turn context across *all* turns, not just the light 1–2-message mitigation in F-9)
- Dedicated `return_initiation` workflow as a first-class 6th graph
- BM25/FTS5 for catalog search and hybrid (BM25 + cosine) for policy RAG
- `PostgresSaver` replacing in-process `MemorySaver`
- Payment service idempotency store surviving process restarts (ties to PostgreSQL migration)
- The three-specialist supervisor graph restructure
- Fine-tuning or prompt-template (Template A/B) rework for natural-language response quality — separate workstream, doesn't block anything above
- Server-Sent Events for run status (nice-to-have for Next.js, not required)


## 2. Consolidated fix list — FINAL STATUS (updated 2026-12-13, post Day 3)

| Finding | Files changed | Status |
|---|---|---|
| F-1 | `frontend/pages/chat.py`, `app/agents/router.py` | ✅ Resolved (regressed once during sprint, re-fixed and verified — see build_log.md Session 18) |
| F-2 | `app/agents/order_placement.py` | ✅ Resolved |
| F-3 | `app/agents/router.py`, `app/agents/refund_workflow.py`, `app/tools/order_tools.py` | ✅ Resolved (cheap fix: reworded message) |
| F-4 | `app/tools/ticket_tools.py` | ✅ Resolved — verified `ground_response()` called unconditionally, safe fallback + audit on BLOCK |
| F-5 | `app/agents/refund_workflow.py`, `app/agents/exchange_workflow.py` | ✅ Resolved |
| F-6 | deleted `frontend/utils/detect_category.py`, `tests/test_detect_category.py` | ✅ Resolved |
| F-7 | `app/tools/catalog_tools.py` | ✅ Resolved |
| F-8 | `tests/integration/` (new dir), `pyproject.toml`, new `test_cross_work_flow_session.py` | ✅ Resolved |
| F-9 | — | ⏸ Deferred to V2 (full conversation-session layer) |
| F-10 | `frontend/pages/chat.py` | ✅ Resolved (extended: `_CART_ADDITION_KEYWORDS` wired in) |
| F-11 | `app/agents/order_placement.py` | ✅ Resolved |
| F-12 | `app/auth/session.py`, `frontend/utils/session.py`, `tests/test_tools.py` (deleted), `tests/test_workflows.py` (deleted), `tests/test_eligibility.py` → `scripts/check_eligibility.py` | ✅ Resolved |
| F-15 | `app/main.py` | ✅ Resolved |
| F-16 | `app/main.py` | ✅ Resolved |

**16 of 16 findings resolved or explicitly deferred. Zero open blockers
for V2.**

### Additional fixes made during the Day 3 sprint, not originally in this audit
See build_log.md Session 18, Step 5, for full detail:
1. `conftest.py` — Gemini `.env` loading in pytest processes
2. Two test cleanup fixtures — FK constraint ordering
3. `app/schemas/workflow_state.py` — `OrderConfirmationOutput` null tolerance (genuine latent prod bug)
4. `tests/test_schema_redesign.py` — catalog count test-fixture exclusion

None of these required schema changes or conflict with the planned V2
architecture (PostgreSQL migration, pgvector, 3-specialist supervisor
graph, idempotency persistence). Confirms Section 3's original conclusion
still holds: V2 work is additive on top of a corrected V1, not a rework.