"""
Zero-PII Decoupling Vault & Presidio PII Engine for Felix Payments & Transit Agent.

Protects sensitive customer, card, financial, and personal identifiable information (PII)
before any prompt reaches an external LLM provider, and re-hydrates surrogate tokens
for authorized internal users and tool execution.

Architecture:
1. Primary Engine: Microsoft Presidio (`presidio-analyzer` + `presidio-anonymizer`)
   configured explicitly with lightweight `en_core_web_sm` spaCy NER (~150-250MB RAM,
   safe for 512MB containers) plus custom transit/payment/Indian-PII PatternRecognizers.
2. Resilient Fallback: Priority-ordered, overlap-free deterministic regex engine when
   Presidio or spaCy is not installed in the runtime environment.
3. Domain Allow-List & Surrogate Shield: Prevents false-positive redaction of metro
   stations, issuer banks, media types, decline codes, SQL keywords, or existing
   `{{ENTITY_REF_n}}` surrogate tokens.
4. Column Deny-List & SQL Result Sanitization: Blocks querying raw forbidden PII columns
   and automatically tokenizes returned PII cells.
"""

from __future__ import annotations

import logging
import re
import threading
import uuid
from collections import deque
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any, Callable, Deque, Dict, List, Optional, Pattern, Set, Tuple

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Column Deny-List (kept backward-compatible with existing security tests)
# ---------------------------------------------------------------------------
FORBIDDEN_COLUMNS: Set[str] = {
    "card_number",
    "pan",
    "full_pan",
    "cvv",
    "cvc",
    "cvv2",
    "pin",
    "password",
    "secret",
    "api_key",
    "token",
    "ssn",
    "tax_id",
    "customer_email",
    "email",
    "phone",
    "phone_number",
    "card_ref",
}

FORBIDDEN_COLUMNS_REGEX: Pattern[str] = re.compile(
    r"\b(" + "|".join(sorted(re.escape(c) for c in FORBIDDEN_COLUMNS)) + r")\b",
    re.IGNORECASE,
)

# Global bounded audit log shared across sessions for /api/privacy/audit
GLOBAL_PRIVACY_AUDIT: Deque[Dict[str, Any]] = deque(maxlen=300)

# ---------------------------------------------------------------------------
# Domain Allow-List & Existing Token Shield (Never redact these terms)
# ---------------------------------------------------------------------------
DOMAIN_ALLOW_LIST: Set[str] = {
    # Metro stations
    "sagar central",
    "tech park",
    "airport road",
    "old market",
    "riverside",
    "university",
    # Issuer banks
    "godavari bank",
    "kaveri bank",
    "narmada bank",
    "tapti bank",
    "hdfc bank",
    "icici bank",
    "state bank of india",
    "sbi",
    "axis bank",
    "kotak bank",
    # Transit media, payment networks & agent names
    "ncmc",
    "rupay",
    "rupay ncmc",
    "smrc",
    "smrc metro",
    "qr",
    "token",
    "visa",
    "mastercard",
    "amex",
    "felix",
    # Decline / status codes
    "svc_not_created",
    "read_timeout",
    "insuff_offline_bal",
    "card_blocked",
    "token_invalid",
    "insufficient_funds",
    "issuer_timeout",
    "do_not_honor",
    "expired_card",
    "approved",
    "declined",
}

EXISTING_TOKEN_REGEX: Pattern[str] = re.compile(r"\{\{[A-Z_]+_\d+\}\}")

# ---------------------------------------------------------------------------
# Regex Patterns (used both for fallback engine & Presidio PatternRecognizers)
# ---------------------------------------------------------------------------
EMAIL_REGEX: Pattern[str] = re.compile(
    r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b"
)

# UPI IDs (e.g. rahul@okicici, 9876543210@ybl, user.name@paytm) — only handles
# common UPI PSP suffixes or handles that don't end with standard TLDs like .com/.org
UPI_REGEX: Pattern[str] = re.compile(
    r"\b[A-Za-z0-9._\-]{2,}@(?:okicici|okhdfcbank|okaxis|oksbi|ybl|ibl|axl|paytm|apl|upi|icici|hdfcbank|sbi|kotak|fbl|barodampay|waaxis|wahdfcbank|waicici|wasbi|jio|airtel|freecharge|pingpay|indus|federal)\b",
    re.IGNORECASE,
)

# UUID transaction / correlation IDs
UUID_REGEX: Pattern[str] = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)

# Custom prefixed transaction IDs like TXN-1234567890 or TXN_987654321
TXN_CUSTOM_REGEX: Pattern[str] = re.compile(
    r"\bTXN[-_][A-Za-z0-9]{6,24}\b",
    re.IGNORECASE,
)

# Transit masked card refs like XXXX52D0, xxxx1234, ****52D0
TRANSIT_CARD_REF_REGEX: Pattern[str] = re.compile(
    r"(?:(?<=\W)|^)(?:X{4,12}|\*{4,12})[A-Z0-9]{4}(?=\W|$)",
    re.IGNORECASE,
)

# Full 13-19 digit PAN / payment card numbers (spaces or dashes allowed)
CARD_REGEX: Pattern[str] = re.compile(
    r"\b(?:\d[ -]*?){13,19}\b"
)

# US SSN (XXX-XX-XXXX)
SSN_REGEX: Pattern[str] = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")

# Indian PAN Card (ABCDE1234F)
IN_PAN_REGEX: Pattern[str] = re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b")

# Indian Aadhaar (12 digits as XXXX XXXX XXXX or XXXX-XXXX-XXXX)
IN_AADHAAR_REGEX: Pattern[str] = re.compile(
    r"\b[2-9][0-9]{3}[\s-][0-9]{4}[\s-][0-9]{4}\b"
)

# Phone numbers: Indian (+91 98765 43210, +91-9876543210, 9876543210) & US/Intl
PHONE_REGEX: Pattern[str] = re.compile(
    r"(?:\+91[\s\-]?[6-9]\d{4}[\s\-]?\d{5}\b"
    r"|(?<![A-Za-z0-9\-_])[6-9]\d{9}(?![A-Za-z0-9\-_])"
    r"|(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}\b)"
)

# IPv4 Addresses
IP_REGEX: Pattern[str] = re.compile(
    r"\b(?:(?:25[0-5]|2[0-4]\d|[01]?\d\d?)\.){3}(?:25[0-5]|2[0-4]\d|[01]?\d\d?)\b"
)

# IBAN
IBAN_REGEX: Pattern[str] = re.compile(
    r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b"
)

# ---------------------------------------------------------------------------
# Entity Type -> Surrogate Token Prefix Mapping
# ---------------------------------------------------------------------------
ENTITY_TO_PREFIX: Dict[str, str] = {
    "CREDIT_CARD": "CARD_REF",
    "TRANSIT_CARD_REF": "CARD_REF",
    "CARD_REF": "CARD_REF",
    "TXN_UUID": "TXN_REF",
    "TXN_CUSTOM_ID": "TXN_REF",
    "TXN_REF": "TXN_REF",
    "EMAIL_ADDRESS": "EMAIL_REF",
    "EMAIL_REF": "EMAIL_REF",
    "PHONE_NUMBER": "PHONE_REF",
    "PHONE_REF": "PHONE_REF",
    "US_SSN": "SSN_REF",
    "SSN_REF": "SSN_REF",
    "PERSON": "USER_REF",
    "USER_REF": "USER_REF",
    "IN_PAN": "PAN_REF",
    "PAN_REF": "PAN_REF",
    "IN_AADHAAR": "AADHAAR_REF",
    "AADHAAR_REF": "AADHAAR_REF",
    "UPI_ID": "UPI_REF",
    "UPI_REF": "UPI_REF",
    "IP_ADDRESS": "IP_REF",
    "IP_REF": "IP_REF",
    "IBAN_CODE": "IBAN_REF",
    "IBAN_REF": "IBAN_REF",
}

SUPPORTED_PRESIDIO_ENTITIES: List[str] = [
    "CREDIT_CARD",
    "TRANSIT_CARD_REF",
    "TXN_UUID",
    "TXN_CUSTOM_ID",
    "EMAIL_ADDRESS",
    "UPI_ID",
    "IN_PAN",
    "IN_AADHAAR",
    "PHONE_NUMBER",
    "US_SSN",
    "PERSON",
    "IP_ADDRESS",
    "IBAN_CODE",
]

# ---------------------------------------------------------------------------
# Utility Helpers
# ---------------------------------------------------------------------------
def _luhn_check(digits: str) -> bool:
    """Validate a numeric string using the Luhn checksum algorithm."""
    if not digits.isdigit() or not (13 <= len(digits) <= 19):
        return False
    total = 0
    reverse_digits = digits[::-1]
    for idx, ch in enumerate(reverse_digits):
        n = int(ch)
        if idx % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def mask_card_preview(card_str: str) -> str:
    """Return a non-sensitive preview of a card number or card_ref."""
    s = str(card_str or "").strip()
    if len(s) >= 8 and (s.upper().startswith("XXXX") or s.startswith("****")):
        return f"****{s[-4:]}"
    digits = re.sub(r"\D", "", s)
    if len(digits) >= 13:
        return f"****-****-****-{digits[-4:]}"
    if len(s) > 4:
        return f"****{s[-4:]}"
    return "****"


def mask_bin(bin_str: Any) -> str:
    """Mask bank BIN values consistently for audit logs."""
    s = str(bin_str or "").strip()
    if not s:
        return "****"
    return f"{s[:4]}**" if len(s) >= 6 else "****"


def _mask_preview_for_entity(prefix: str, value: str) -> str:
    """Generate a safe masked audit preview for any entity type."""
    v = str(value or "").strip()
    if prefix == "CARD_REF":
        return mask_card_preview(v)
    if prefix == "EMAIL_REF" and "@" in v:
        local, domain = v.split("@", 1)
        head = local[:2] if len(local) >= 2 else "*"
        return f"{head}***@{domain}"
    if prefix == "UPI_REF" and "@" in v:
        local, psp = v.split("@", 1)
        return f"{local[:2]}***@{psp}"
    if prefix == "PHONE_REF":
        digits = re.sub(r"\D", "", v)
        return f"***-***-{digits[-4:]}" if len(digits) >= 4 else "***"
    if prefix == "TXN_REF":
        return f"{v[:6]}...{v[-4:]}" if len(v) > 12 else f"{v[:3]}***"
    if prefix in {"SSN_REF", "PAN_REF", "AADHAAR_REF"}:
        return f"***{v[-4:]}" if len(v) >= 4 else "***"
    if prefix == "USER_REF":
        parts = v.split()
        return " ".join(f"{p[0]}***" for p in parts if p) or "U***"
    if prefix == "IP_REF":
        parts = v.split(".")
        return f"{parts[0]}.{parts[1]}.*.*" if len(parts) == 4 else "***"
    return f"***{v[-3:]}" if len(v) >= 4 else "***"


def _is_allow_listed(candidate: str) -> bool:
    """Check whether matched text is a protected domain term or already tokenized."""
    cleaned = re.sub(r"\s+", " ", candidate.strip()).lower()
    if not cleaned:
        return True
    if cleaned in DOMAIN_ALLOW_LIST:
        return True
    if EXISTING_TOKEN_REGEX.fullmatch(candidate.strip()):
        return True
    return False


# ---------------------------------------------------------------------------
# Microsoft Presidio Singleton Loader (Lightweight en_core_web_sm)
# ---------------------------------------------------------------------------
_ENGINE_LOCK = threading.Lock()
_ENGINE_INITIALIZED = False
_PRESIDIO_ANALYZER: Any = None
_PRESIDIO_ANONYMIZER: Any = None
_OPERATOR_CONFIG_CLS: Any = None
_PRESIDIO_STATUS: Dict[str, Any] = {
    "presidio_available": False,
    "engine": "regex_fallback",
    "spacy_model": None,
    "init_error": None,
}


def _init_presidio_once() -> None:
    """Attempt one-time thread-safe initialization of Microsoft Presidio."""
    global _ENGINE_INITIALIZED, _PRESIDIO_ANALYZER, _PRESIDIO_ANONYMIZER, _OPERATOR_CONFIG_CLS, _PRESIDIO_STATUS
    if _ENGINE_INITIALIZED:
        return
    with _ENGINE_LOCK:
        if _ENGINE_INITIALIZED:
            return
        try:
            from presidio_analyzer import AnalyzerEngine, Pattern as PresidioPattern, PatternRecognizer
            from presidio_analyzer.nlp_engine import NlpEngineProvider
            from presidio_anonymizer import AnonymizerEngine
            from presidio_anonymizer.entities import OperatorConfig

            nlp_configuration = {
                "nlp_engine_name": "spacy",
                "models": [{"lang_code": "en", "model_name": "en_core_web_sm"}],
            }
            nlp_engine = NlpEngineProvider(nlp_configuration=nlp_configuration).create_engine()
            analyzer = AnalyzerEngine(nlp_engine=nlp_engine, supported_languages=["en"])

            # Register custom transit, payment, and Indian-PII recognizers
            custom_recognizers = [
                PatternRecognizer(
                    supported_entity="TRANSIT_CARD_REF",
                    patterns=[
                        PresidioPattern(
                            name="transit_card_ref",
                            regex=TRANSIT_CARD_REF_REGEX.pattern,
                            score=0.95,
                        )
                    ],
                ),
                PatternRecognizer(
                    supported_entity="TXN_UUID",
                    patterns=[
                        PresidioPattern(
                            name="txn_uuid",
                            regex=UUID_REGEX.pattern,
                            score=0.95,
                        )
                    ],
                ),
                PatternRecognizer(
                    supported_entity="TXN_CUSTOM_ID",
                    patterns=[
                        PresidioPattern(
                            name="txn_custom_id",
                            regex=TXN_CUSTOM_REGEX.pattern,
                            score=0.95,
                        )
                    ],
                ),
                PatternRecognizer(
                    supported_entity="IN_PAN",
                    patterns=[
                        PresidioPattern(
                            name="indian_pan",
                            regex=IN_PAN_REGEX.pattern,
                            score=0.85,
                        )
                    ],
                    context=["pan", "tax", "kyc", "card", "income"],
                ),
                PatternRecognizer(
                    supported_entity="IN_AADHAAR",
                    patterns=[
                        PresidioPattern(
                            name="indian_aadhaar",
                            regex=IN_AADHAAR_REGEX.pattern,
                            score=0.85,
                        )
                    ],
                    context=["aadhaar", "aadhar", "uid", "kyc"],
                ),
                PatternRecognizer(
                    supported_entity="UPI_ID",
                    patterns=[
                        PresidioPattern(
                            name="upi_handle",
                            regex=UPI_REGEX.pattern,
                            score=0.95,
                        )
                    ],
                    context=["upi", "vpa", "pay", "refund"],
                ),
                PatternRecognizer(
                    supported_entity="PHONE_NUMBER",
                    patterns=[
                        PresidioPattern(
                            name="indian_mobile",
                            regex=r"(?:\+91[\s\-]?[6-9]\d{4}[\s\-]?\d{5}\b|(?<![A-Za-z0-9\-_])[6-9]\d{9}(?![A-Za-z0-9\-_]))",
                            score=0.80,
                        )
                    ],
                    context=["phone", "mobile", "call", "contact", "number"],
                ),
            ]
            for rec in custom_recognizers:
                analyzer.registry.add_recognizer(rec)

            _PRESIDIO_ANALYZER = analyzer
            _PRESIDIO_ANONYMIZER = AnonymizerEngine()
            _OPERATOR_CONFIG_CLS = OperatorConfig
            _PRESIDIO_STATUS = {
                "presidio_available": True,
                "engine": "microsoft_presidio",
                "spacy_model": "en_core_web_sm",
                "init_error": None,
            }
            logger.info("Zero-PII Vault initialized with Microsoft Presidio (en_core_web_sm).")
        except Exception as exc:
            _PRESIDIO_ANALYZER = None
            _PRESIDIO_ANONYMIZER = None
            _OPERATOR_CONFIG_CLS = None
            _PRESIDIO_STATUS = {
                "presidio_available": False,
                "engine": "regex_fallback",
                "spacy_model": None,
                "init_error": str(exc),
            }
            logger.warning("Presidio unavailable (%s); using hardened regex fallback.", exc)
        finally:
            _ENGINE_INITIALIZED = True


def _get_presidio_engines() -> Tuple[Any, Any, Any]:
    """Return `(analyzer, anonymizer, OperatorConfig)` or `(None, None, None)`."""
    if not _ENGINE_INITIALIZED:
        _init_presidio_once()
    return _PRESIDIO_ANALYZER, _PRESIDIO_ANONYMIZER, _OPERATOR_CONFIG_CLS


def get_engine_info() -> Dict[str, Any]:
    """Return current active PII engine metadata without crashing if unloaded."""
    _get_presidio_engines()
    return dict(_PRESIDIO_STATUS)


# ---------------------------------------------------------------------------
# PrivacyVault
# ---------------------------------------------------------------------------
class PrivacyVault:
    """Session-scoped reversible PII vault supporting Microsoft Presidio & regex fallback."""

    def __init__(self, session_id: Optional[str] = None) -> None:
        self.session_id: str = session_id or str(uuid.uuid4())[:8]
        self.created_at: str = datetime.now(timezone.utc).isoformat()
        self.token_to_real: Dict[str, str] = {}
        self.real_to_token: Dict[str, str] = {}
        self.entity_types: Dict[str, str] = {}
        self.counters: Dict[str, int] = {}
        self.audit_log: List[Dict[str, Any]] = []

    def get_or_create_token(
        self,
        entity_type: str,
        real_value: str,
        masked_preview: Optional[str] = None,
        source: str = "auto",
    ) -> str:
        """Create or retrieve a stable session-local surrogate token like `{{CARD_REF_1}}`."""
        prefix = ENTITY_TO_PREFIX.get(entity_type, entity_type)
        raw = str(real_value)
        if not raw:
            return raw

        # Never double-tokenize an existing surrogate token
        if EXISTING_TOKEN_REGEX.fullmatch(raw.strip()):
            return raw

        if raw in self.real_to_token:
            return self.real_to_token[raw]

        self.counters[prefix] = self.counters.get(prefix, 0) + 1
        idx = self.counters[prefix]
        token = f"{{{{{prefix}_{idx}}}}}"

        self.real_to_token[raw] = token
        self.token_to_real[token] = raw
        self.entity_types[token] = prefix

        preview = masked_preview or _mask_preview_for_entity(prefix, raw)
        engine_name = get_engine_info().get("engine", "regex_fallback")
        event = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "session_id": self.session_id,
            "entity_type": prefix,
            "surrogate_token": token,
            "masked_preview": preview,
            "action": "SCRUBBED",
            "source": source,
            "engine": engine_name,
        }
        self.audit_log.append(event)
        GLOBAL_PRIVACY_AUDIT.append(event)
        return token

    def tokenize_text(self, text: str, source: str = "inbound_prompt") -> str:
        """Scrub PII in `text` via Presidio (primary) or deterministic fallback regexes."""
        if not text or not isinstance(text, str):
            return text or ""

        analyzer, anonymizer, operator_cls = _get_presidio_engines()
        if analyzer is not None and anonymizer is not None and operator_cls is not None:
            return self._tokenize_with_presidio(
                text=text,
                source=source,
                analyzer=analyzer,
                anonymizer=anonymizer,
                operator_cls=operator_cls,
            )
        return self._tokenize_with_regex_fallback(text=text, source=source)

    def _tokenize_with_presidio(
        self,
        text: str,
        source: str,
        analyzer: Any,
        anonymizer: Any,
        operator_cls: Any,
    ) -> str:
        """Run Presidio Analyzer + conflict filtering + custom-operator Anonymizer."""
        # Spans of existing surrogate tokens must never be re-analyzed or overwritten
        protected_spans: List[Tuple[int, int]] = [
            (m.start(), m.end()) for m in EXISTING_TOKEN_REGEX.finditer(text)
        ]

        raw_results = analyzer.analyze(
            text=text,
            entities=SUPPORTED_PRESIDIO_ENTITIES,
            language="en",
            allow_list=list(DOMAIN_ALLOW_LIST),
        )

        # Keep valid, non-allowlisted, non-protected spans
        filtered: List[Any] = []
        for res in raw_results:
            if any(not (res.end <= ps or res.start >= pe) for ps, pe in protected_spans):
                continue
            snippet = text[res.start : res.end]
            if _is_allow_listed(snippet):
                continue
            # Validate CREDIT_CARD with Luhn check to avoid corrupting non-card long numbers
            if res.entity_type == "CREDIT_CARD":
                digits = re.sub(r"\D", "", snippet)
                if not _luhn_check(digits):
                    continue
            # Prevent PERSON false positives on lowercase single words or short tokens
            if res.entity_type == "PERSON":
                cleaned = snippet.strip()
                if len(cleaned) < 3 or cleaned.isupper() or any(ch.isdigit() for ch in cleaned):
                    continue
            filtered.append(res)

        if not filtered:
            return text

        # Resolve overlapping spans deterministically (higher score, then longer span, earlier start)
        filtered.sort(key=lambda r: (-r.score, -(r.end - r.start), r.start))
        non_overlapping: List[Any] = []
        for cand in filtered:
            if any(not (cand.end <= kept.start or cand.start >= kept.end) for kept in non_overlapping):
                continue
            non_overlapping.append(cand)

        if not non_overlapping:
            return text

        def _make_operator(ent_type: str) -> Any:
            prefix = ENTITY_TO_PREFIX.get(ent_type, ent_type)

            def _replace(val: str) -> str:
                return self.get_or_create_token(prefix, val, source=source)

            return operator_cls("custom", {"lambda": _replace})

        operators: Dict[str, Any] = {
            res.entity_type: _make_operator(res.entity_type)
            for res in non_overlapping
        }
        result = anonymizer.anonymize(
            text=text,
            analyzer_results=non_overlapping,
            operators=operators,
        )
        return result.text

    def _tokenize_with_regex_fallback(self, text: str, source: str = "inbound_prompt") -> str:
        """Priority-ordered, overlap-free regex PII scanner used when Presidio is unavailable."""
        protected_spans: List[Tuple[int, int]] = [
            (m.start(), m.end()) for m in EXISTING_TOKEN_REGEX.finditer(text)
        ]
        # Each tuple: (start, end, prefix, matched_text)
        chosen_spans: List[Tuple[int, int, str, str]] = []

        def _overlaps(s: int, e: int) -> bool:
            if any(not (e <= ps or s >= pe) for ps, pe in protected_spans):
                return True
            return any(not (e <= cs or s >= ce) for cs, ce, _, _ in chosen_spans)

        # Ordered by specificity so UPI handles are caught before generic EMAIL,
        # TXN IDs before PHONE, and Luhn CARDs / Aadhaar before shorter numeric patterns.
        scanners: List[Tuple[Pattern[str], str, Optional[Callable[[str], bool]]]] = [
            (UPI_REGEX, "UPI_REF", None),
            (EMAIL_REGEX, "EMAIL_REF", None),
            (UUID_REGEX, "TXN_REF", None),
            (TXN_CUSTOM_REGEX, "TXN_REF", None),
            (TRANSIT_CARD_REF_REGEX, "CARD_REF", None),
            (CARD_REGEX, "CARD_REF", lambda val: _luhn_check(re.sub(r"\D", "", val))),
            (IN_AADHAAR_REGEX, "AADHAAR_REF", None),
            (IN_PAN_REGEX, "PAN_REF", None),
            (SSN_REGEX, "SSN_REF", None),
            (PHONE_REGEX, "PHONE_REF", None),
            (IP_REGEX, "IP_REF", None),
            (IBAN_REGEX, "IBAN_REF", None),
        ]

        for pattern, prefix, validator in scanners:
            for match in pattern.finditer(text):
                start, end = match.span()
                snippet = match.group(0)
                if _overlaps(start, end):
                    continue
                if _is_allow_listed(snippet):
                    continue
                if validator is not None and not validator(snippet):
                    continue
                chosen_spans.append((start, end, prefix, snippet))

        if not chosen_spans:
            return text

        # Apply replacements right-to-left using original offsets, but register tokens left-to-right
        chosen_spans.sort(key=lambda item: item[0])
        tokens_by_span: Dict[int, str] = {}
        for start, _, prefix, snippet in chosen_spans:
            tokens_by_span[start] = self.get_or_create_token(prefix, snippet, source=source)

        out = text
        for start, end, _, _ in reversed(chosen_spans):
            out = out[:start] + tokens_by_span[start] + out[end:]
        return out

    def desanitize_query(self, query: str) -> str:
        """Replace surrogate tokens inside SQL/tool parameters back with real values."""
        if not query or not isinstance(query, str) or not self.token_to_real:
            return query or ""
        out = query
        for token in sorted(self.token_to_real.keys(), key=len, reverse=True):
            if token in out:
                out = out.replace(token, self.token_to_real[token])
        return out

    def check_deny_list(self, query: str) -> Tuple[bool, Optional[str]]:
        """Block direct queries referencing forbidden raw PII columns."""
        if not query or not isinstance(query, str):
            return False, None
        match = FORBIDDEN_COLUMNS_REGEX.search(query)
        if match:
            col = match.group(1)
            return (
                True,
                f"Security Policy Violation: Direct access to restricted column '{col}' is blocked by the Zero-PII Vault.",
            )
        return False, None

    def sanitize_sql_result(
        self, columns: List[str], rows: List[List[Any]]
    ) -> Tuple[List[str], List[List[Any]]]:
        """Scrub forbidden columns and inline PII from SQL query result sets."""
        if not columns or not rows:
            return columns, rows

        col_types: Dict[int, Optional[str]] = {}
        for idx, col_name in enumerate(columns):
            lower = str(col_name).lower()
            if "email" in lower:
                col_types[idx] = "EMAIL_REF"
            elif "card_ref" in lower or "card_number" in lower or lower in {"pan", "full_pan"}:
                col_types[idx] = "CARD_REF"
            elif "phone" in lower or "mobile" in lower:
                col_types[idx] = "PHONE_REF"
            elif "upi" in lower or "vpa" in lower:
                col_types[idx] = "UPI_REF"
            elif "aadhaar" in lower or "aadhar" in lower:
                col_types[idx] = "AADHAAR_REF"
            elif "txn_id" in lower or "transaction_id" in lower:
                col_types[idx] = "TXN_REF"
            elif "ssn" in lower:
                col_types[idx] = "SSN_REF"
            elif "ip_addr" in lower or lower == "ip":
                col_types[idx] = "IP_REF"
            elif "iban" in lower:
                col_types[idx] = "IBAN_REF"
            elif lower in {"customer_name", "passenger_name", "user_name", "full_name"}:
                col_types[idx] = "USER_REF"
            else:
                col_types[idx] = None

        sanitized_rows: List[List[Any]] = []
        for row in rows:
            new_row: List[Any] = []
            for idx, val in enumerate(row):
                if val is None:
                    new_row.append(None)
                    continue
                val_str = str(val)
                if EXISTING_TOKEN_REGEX.fullmatch(val_str.strip()):
                    new_row.append(val)
                    continue
                explicit_type = col_types.get(idx)
                if explicit_type:
                    tok = self.get_or_create_token(explicit_type, val_str, source="sql_result")
                    new_row.append(tok)
                else:
                    scrubbed = self.tokenize_text(val_str, source="sql_result")
                    new_row.append(scrubbed)
            sanitized_rows.append(new_row)

        return columns, sanitized_rows

    def rehydrate_text(self, text: str) -> str:
        """Restore surrogate tokens in LLM responses back to original values for the user."""
        if not text or not isinstance(text, str) or not self.token_to_real:
            return text or ""
        out = text
        for token in sorted(self.token_to_real.keys(), key=len, reverse=True):
            if token in out:
                out = out.replace(token, self.token_to_real[token])
        return out

    def get_audit_summary(self) -> Dict[str, Any]:
        """Return token counts and masked previews for this session."""
        return {
            "session_id": self.session_id,
            "created_at": self.created_at,
            "engine": get_engine_info().get("engine", "regex_fallback"),
            "tokens_issued": len(self.token_to_real),
            "by_entity_type": dict(self.counters),
            "events": list(self.audit_log),
        }


# ---------------------------------------------------------------------------
# ContextVar Active Session Management
# ---------------------------------------------------------------------------
_ACTIVE_VAULT: ContextVar[Optional[PrivacyVault]] = ContextVar("_ACTIVE_VAULT", default=None)


def get_active_privacy_vault() -> PrivacyVault:
    """Return the active request's PrivacyVault, creating a default ephemeral one if needed."""
    vault = _ACTIVE_VAULT.get()
    if vault is None:
        vault = PrivacyVault(session_id="default")
        _ACTIVE_VAULT.set(vault)
    return vault


def set_active_privacy_vault(vault: PrivacyVault) -> Any:
    """Bind a PrivacyVault to the current async/thread context and return a reset token."""
    return _ACTIVE_VAULT.set(vault)


def reset_active_privacy_vault(token: Any) -> None:
    """Restore the previous PrivacyVault context binding."""
    _ACTIVE_VAULT.reset(token)


def get_global_privacy_status() -> Dict[str, Any]:
    """Return global Zero-PII Shield status, Presidio readiness, and audit summary."""
    engine_info = get_engine_info()
    events = list(GLOBAL_PRIVACY_AUDIT)
    by_entity: Dict[str, int] = {}
    for ev in events:
        et = ev.get("entity_type", "UNKNOWN")
        by_entity[et] = by_entity.get(et, 0) + 1

    return {
        "shield_active": True,
        "engine": engine_info["engine"],
        "presidio_available": engine_info["presidio_available"],
        "spacy_model": engine_info["spacy_model"],
        "init_error": engine_info["init_error"],
        "forbidden_columns": sorted(FORBIDDEN_COLUMNS),
        "total_tokens_issued": len(events),
        "total_global_scrub_events": len(events),
        "by_entity_type": by_entity,
        "recent_audit_events": events[-50:][::-1],
    }
