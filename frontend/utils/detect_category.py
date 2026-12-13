"""Deterministic category detection for customer messages."""

import re


def _normalize(message: str) -> str:
    return " ".join(re.sub(r"[\W_]+", " ", message.lower()).split())


def _contains_phrase(message: str, *phrases: str) -> bool:
    padded_message = f" {message} "
    return any(f" {phrase} " in padded_message for phrase in phrases)


def detect_category(message: str) -> str:
    """Return a supported ticket category, or ``unknown`` if unclear."""
    if not isinstance(message, str):
        return "unknown"

    text = _normalize(message)
    if not text:
        return "unknown"

    if _contains_phrase(text, "policy", "eligibility", "return window"):
        return "policy"

    if _contains_phrase(text, "refund", "money back", "reimburse"):
        return "refund"

    if _contains_phrase(text, "exchange", "swap"):
        return "exchange"

    if _contains_phrase(
        text,
        "damaged",
        "broken",
        "defective",
        "wrong item",
        "not working",
    ):
        return "damaged"

    if _contains_phrase(
        text,
        "where is",
        "track",
        "tracking",
        "shipment",
        "shipped",
        "package",
        "parcel",
        "delivery",
    ):
        return "order_tracking"

    if _contains_phrase(text, "order status", "payment status", "status of my order"):
        return "order_status"

    if re.fullmatch(r"(?:hi|hello|hey|good morning|good afternoon|good evening)", text):
        return "greeting"

    if re.search(
        r"\b(show me|browse|buy|get me|find me|look for|have a look|"
        r"i want to order|i want to buy|i would like to buy|i d like to buy|"
        r"i d like to order|i want|can i get|add to cart)\b",
        text,
    ):
        return "order_placement"

    return "unknown"
