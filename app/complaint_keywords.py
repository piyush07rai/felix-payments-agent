"""Shared pure-Python complaint theme & keyword matching rules for Felix Transit."""

from typing import Dict, List, Tuple

THEME_OWNER_MAP: Dict[str, str] = {
    "top_up_not_reflected": "Issuer bank",
    "first_use_not_activated": "Issuer bank",
    "card_not_read": "AFC vendor",
    "refund_or_double_deduction": "SMRC finance",
    "staff_awareness": "SMRC station ops",
    "qr_or_token": "SMRC app",
    "other": "SMRC customer care",
}

THEME_LABELS: Dict[str, str] = {
    "top_up_not_reflected": "Top-Up Not Reflected",
    "first_use_not_activated": "First Use Not Activated",
    "card_not_read": "Card Not Read / Slow Gate",
    "refund_or_double_deduction": "Refund / Double Deduction",
    "staff_awareness": "Staff Awareness & Signage",
    "qr_or_token": "QR / App / Token Issue",
    "other": "Other / General",
}

ALLOWED_THEMES: Tuple[str, ...] = tuple(THEME_OWNER_MAP.keys())

COMPLAINT_KEYWORD_RULES: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    (
        "qr_or_token",
        ("qr", "app login otp", "otp takes too long", "token"),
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
        "staff_awareness",
        (
            "nobody knew",
            "no clue",
            "no idea",
            "help desk",
            "security guard",
            "helpline",
            "no signage",
            "where is this written",
            "nobody told me",
            "customer care room, which was closed",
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
