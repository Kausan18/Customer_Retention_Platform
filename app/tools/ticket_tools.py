"""
Write tool for ticket status updates. Called at the end of every
graph (all 5 workflows), success or failure path.
"""

import json
from datetime import datetime, timezone
from app.db.database import fetch_one, execute
from app.guardrails.response_grounder import ground_response, GroundingContext
from app.services.audit import log_event


_SAFE_FALLBACK = (
    "We've recorded an update on your request. A member of our support team "
    "will follow up if anything further is needed."
)


def update_ticket(
    ticket_id: str,
    status: str,
    note: str,
    customer_id: str,
    tool_results: dict | None = None,
    run_id: str | None = None,
) -> dict:
    """
    Updates a ticket's status and summary note. Ownership-checked:
    a ticket_id alone does not grant write access.

    F-4: before the note is written, it is passed through the response
    grounder (Guardrail 5). tool_results lets callers supply the payment/
    order data the grounder checks claims against; callers that don't pass
    it still get the foreign-customer-ID check for free.
    """
    row = fetch_one(
        "SELECT id FROM tickets WHERE id = ? AND customer_id = ?",
        (ticket_id, customer_id),
    )
    if row is None:
        return {
            "success": False,
            "error_code": "TICKET_NOT_FOUND",
            "retryable": False,
            "message": "No ticket found for this customer with that ID.",
        }

    context = GroundingContext(
        authenticated_customer_id=customer_id,
        tool_results=tool_results or {},
    )
    decision = ground_response(note, context)

    final_note = note
    if decision.action == "BLOCK":
        final_note = _SAFE_FALLBACK
        log_event(
            run_id,
            "system",
            "response_grounding_blocked",
            json.dumps({"reason": decision.reason, "ticket_id": ticket_id}),
        )

    now = datetime.now(timezone.utc).isoformat()
    execute(
        "UPDATE tickets SET status = ?, summary = ?, updated_at = ? WHERE id = ?",
        (status, final_note, now, ticket_id),
    )

    return {"success": True, "ticket_id": ticket_id, "status": status}