"""Shared pure-Python complaint theme & keyword matching rules for Felix Transit."""

from typing import Dict, List, Tuple

THEME_OWNER_MAP: Dict[str, str] = {
    "top_up_not_reflected": "Issuer bank",
    "first_use_not_activated": "Issuer bank",
    "card_not_read": "AFC vendor",
    "qr_or_token": "SMRC app",
    "staff_awareness": "SMRC station ops",
    "refund_or_double_deduction": "SMRC finance",
    "non_gate_feature_request": "SMRC customer care",
    "positive_feedback": "SMRC customer care",
    "other": "SMRC customer care",
}

THEME_LABELS: Dict[str, str] = {
    "top_up_not_reflected": "Top-up not reflected / low balance",
    "first_use_not_activated": "First use / wallet not activated",
    "card_not_read": "Card not read / slow reader / retaps",
    "qr_or_token": "QR / app issues",
    "staff_awareness": "Staff / info / signage / helpline",
    "refund_or_double_deduction": "Fare deduction / refund",
    "non_gate_feature_request": "Non-gate / feature request",
    "positive_feedback": "Positive feedback",
    "other": "Other / general",
}

ALLOWED_THEMES: Tuple[str, ...] = tuple(THEME_OWNER_MAP.keys())

COMPLAINT_KEYWORD_RULES: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    (
        "positive_feedback",
        ("worked smoothly", "good job", "much faster than queueing"),
    ),
    (
        "non_gate_feature_request",
        ("lift at", "parking payment", "trip history", "add a feature"),
    ),
    (
        "first_use_not_activated",
        (
            "brand new",
            "never used",
            "naya card",
            "pehli baar",
            "first day",
            "very first try",
            "on day one",
            "received card last week",
            "separate registration",
            "activate the metro wallet",
            "service not available",
            "first time at",
            "counter to 'activate'",
        ),
    ),
    (
        "staff_awareness",
        (
            "nobody knew",
            "no clue",
            "help desk",
            "security guard",
            "helpline",
            "no signage",
        ),
    ),
    (
        "top_up_not_reflected",
        (
            "recharge",
            "topped up",
            "top-up",
            "top up",
            "added rs",
            "weekend top-up",
            "online top-up",
            "loaded money online",
            "balance in bank app",
            "paisa kat gaya",
            "shown as pending",
            "insufficient balance",
            "insufficient funds",
            "low balance bol raha",
            "old balance",
        ),
    ),
    (
        "refund_or_double_deduction",
        (
            "refund",
            "deducted twice",
            "two deductions",
            "charged maximum fare",
            "balance still reduced",
            "amount deducted but gate did not open",
        ),
    ),
    (
        "card_not_read",
        (
            "hardly read",
            "read error",
            "hold the card still",
            "tap 5 times",
            "3-4 taps",
            "tap karo",
            "very slow",
            "keep beeping error",
            "reject my card randomly",
            "readers",
        ),
    ),
    (
        "qr_or_token",
        ("qr", "app login otp", "otp takes too long", "token"),
    ),
    (
        "staff_awareness",
        ("no idea", "where is this written", "nobody told me", "customer care room, which was closed"),
    ),
)


def match_complaint_keywords(text: str) -> Tuple[str, List[str]]:
    """Return (theme, matched_keywords) using deterministic English + Hinglish rules."""
    low = (text or "").lower()
    for theme, keywords in COMPLAINT_KEYWORD_RULES:
        hits = [kw for kw in keywords if kw in low]
        if hits:
            return theme, hits
    return "other", []


def keyword_classify_text(text: str) -> str:
    """Deterministic English + Hinglish keyword classifier for commuter complaints."""
    theme, _ = match_complaint_keywords(text)
    return theme
