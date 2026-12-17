import logging
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, Optional, Set, Tuple
from urllib.parse import urlparse
import requests

try:
    import config as _config
except ImportError:
    _config = None

logger = logging.getLogger(__name__)


def _env_or_config(key: str, default: str = "") -> str:
    """Read strictly from environment variables first, falling back to config only if present."""
    env_val = os.environ.get(key)
    if env_val is not None and str(env_val).strip() != "":
        return str(env_val).strip()
    if _config is not None:
        cfg_val = getattr(_config, key, None)
        if cfg_val is not None and str(cfg_val).strip() != "":
            return str(cfg_val).strip()
    return default


def _env_int(key: str, default: int) -> int:
    raw = _env_or_config(key, "")
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(key: str, default: float) -> float:
    raw = _env_or_config(key, "")
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


TELEBIRR_TX_RE = re.compile(
    r"(?:transaction\s*(?:no|number|id)|receipt\s*(?:no|number|id)|tx\s*id|ref(?:erence)?)[:#\- ]*([A-Z0-9]{8,16})",
    re.IGNORECASE,
)
TELEBIRR_URL_RE = re.compile(
    r"https?://transactioninfo\.ethiotelecom\.et/receipt/([A-Z0-9]+)",
    re.IGNORECASE,
)
CBE_FT_RE = re.compile(r"\b(FT[A-Z0-9]{8,16})\b", re.IGNORECASE)
CBE_VAT_RECEIPT_RE = re.compile(
    r"VAT\s*Receipt\s*No\.?[:#\- ]*([A-Z0-9_-]{5,32})",
    re.IGNORECASE,
)
CBE_REF_INVOICE_RE = re.compile(
    r"(?:Reference\s*No\.?(?:\s*\(VAT\s*Invoice\s*No\.?\))?|VAT\s*Invoice\s*No\.?|Invoice\s*No\.?)[:#\- ]*([A-Z0-9_-]{5,32})",
    re.IGNORECASE,
)
CBE_JSON_REF_RE = re.compile(
    r"""["']?(?:referenceNo|reference_no|vatInvoiceNo|vat_invoice_no|invoiceNo|invoice_no|transactionReference|transaction_reference|vatReceiptNo|vat_receipt_no|ftNumber|ft_number)["']?\s*[:=]\s*["']([A-Za-z0-9_-]{5,32})["']""",
    re.IGNORECASE,
)
CBE_FULL_URL_RE = re.compile(
    r"(https?://(?:apps\.cbe\.com\.et:8880/\S+|mbr[ei]+c[ei]+pt\.cbe\.com\.et/\S+))",
    re.IGNORECASE,
)
CBE_VAT_RE = re.compile(
    r"VAT(?:\s*\(15%[^)]*\))?(?:\s*of\s*service\s*charge)?(?:\s*(?:ETB|Birr))?[:#\- ]*([0-9]+(?:\.[0-9]{1,2})?)",
    re.IGNORECASE,
)
TELEBIRR_TOKEN_RE = re.compile(r"\b([A-Z]{2,5}[A-Z0-9]{6,12})\b")
TRANSFERRED_AMOUNT_RE = re.compile(
    r"(?:transferred\s+amount[:#\- ]*|transferred\s+)(?:ETB|Birr)?\s*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{1,2})|[0-9]+(?:\.[0-9]{1,2})?)\s*(?:ETB|Birr)?",
    re.IGNORECASE,
)
AMOUNT_RE = re.compile(
    r"(?:transferred\s+ETB|(?:settled|transferred|paid|total)\s*amount|amount)?[:#\- ]*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{1,2})|[0-9]+(?:\.[0-9]{1,2})?)\s*(?:ETB|Birr)\b",
    re.IGNORECASE,
)

# Shared session for TCP connection reuse (significantly reduces latency on repeated calls)
_HTTP_SESSION: Optional[requests.Session] = None


def _get_http_session() -> requests.Session:
    global _HTTP_SESSION
    if _HTTP_SESSION is None:
        sess = requests.Session()
        adapter = requests.adapters.HTTPAdapter(pool_connections=10, pool_maxsize=20, max_retries=0)
        sess.mount("https://", adapter)
        sess.mount("http://", adapter)
        _HTTP_SESSION = sess
    return _HTTP_SESSION


@dataclass
class VerificationResult:
    decision: str = "pending"
    status: str = ""
    reference: str = ""
    amount: Optional[float] = None
    verified_amount: Optional[float] = None
    reason: str = ""
    provider: str = "telebirr"
    receiver: str = ""
    request_id: str = ""
    raw: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        norm_decision = (self.decision or self.status or "pending").strip().lower()
        if norm_decision in ("approve", "approved"):
            norm_decision = "approved"
        elif norm_decision in ("reject", "rejected", "decline", "declined"):
            norm_decision = "rejected"
        else:
            norm_decision = "pending"
        self.decision = norm_decision
        self.status = norm_decision

        if self.verified_amount is None and self.amount is not None:
            self.verified_amount = self.amount
        elif self.amount is None and self.verified_amount is not None:
            self.amount = self.verified_amount

    def get(self, key: str, default: Any = None) -> Any:
        if key == "status":
            return self.status
        if key == "decision":
            return self.decision
        return getattr(self, key, default)

    def __getitem__(self, key: str) -> Any:
        val = self.get(key, _MISSING)
        if val is _MISSING:
            raise KeyError(key)
        return val


_MISSING = object()


def _normalize_cbe_text(text: str) -> str:
    if not text:
        return ""
    joined = re.sub(
        r"(cbe\.com)\s*\n\s*(\.et/)",
        lambda m: f"{m.group(1)}{m.group(2)}",
        text,
        flags=re.IGNORECASE,
    )
    joined = re.sub(
        r"(mbr[ei]+c[ei]+pt\.cbe\.com\.et/)\s*\n\s*",
        lambda m: m.group(1),
        joined,
        flags=re.IGNORECASE,
    )
    return re.sub(r"[ \t]+", " ", joined)


def _is_cbe_message(text: str, method: Optional[str] = None) -> bool:
    if method and str(method).strip().lower() == "cbe":
        return True
    cleaned = _normalize_cbe_text(text or "")
    lower = cleaned.lower()
    if CBE_FT_RE.search(cleaned) or CBE_VAT_RECEIPT_RE.search(cleaned) or CBE_REF_INVOICE_RE.search(cleaned):
        return True
    if CBE_FULL_URL_RE.search(cleaned):
        return True
    if any(
        token in lower
        for token in (
            "commercial bank of ethiopia",
            "banking with cbe",
            "cbe.com.et",
            "with cbe.",
            "vat receipt no",
            "vat invoice no",
            "transferred amount",
        )
    ):
        return True
    return False


def _extract_cbe_invoice_or_ref(blob: str) -> str:
    if not blob:
        return ""
    inv_match = CBE_REF_INVOICE_RE.search(blob)
    if inv_match:
        return inv_match.group(1).strip().upper()
    vat_rec_match = CBE_VAT_RECEIPT_RE.search(blob)
    if vat_rec_match:
        return vat_rec_match.group(1).strip().upper()
    json_match = CBE_JSON_REF_RE.search(blob)
    if json_match:
        return json_match.group(1).strip().upper()
    ft_match = CBE_FT_RE.search(blob)
    if ft_match:
        return ft_match.group(1).strip().upper()
    return ""


def _extract_cbe_reference(text: str) -> str:
    cleaned = _normalize_cbe_text(text or "")
    return _extract_cbe_invoice_or_ref(cleaned)


def _extract_cbe_url(text: str) -> str:
    cleaned = _normalize_cbe_text(text or "")
    if not cleaned:
        return ""
    match = CBE_FULL_URL_RE.search(cleaned)
    if not match:
        return ""
    return match.group(1).strip().rstrip(".,;)")


def extract_telebirr_reference(text: str) -> str:
    if not text:
        return ""

    url_match = TELEBIRR_URL_RE.search(text)
    if url_match:
        return url_match.group(1).strip().upper()

    labeled_match = TELEBIRR_TX_RE.search(text)
    if labeled_match:
        return labeled_match.group(1).strip().upper()

    for token_match in TELEBIRR_TOKEN_RE.finditer(text.upper()):
        candidate = token_match.group(1).strip()
        if any(ch.isdigit() for ch in candidate) and any(ch.isalpha() for ch in candidate):
            return candidate

    return ""


def extract_amount(text: str) -> Optional[float]:
    if not text:
        return None
    transferred_match = TRANSFERRED_AMOUNT_RE.search(text)
    if transferred_match:
        try:
            return float(transferred_match.group(1).replace(",", ""))
        except ValueError:
            pass

    match = AMOUNT_RE.search(text)
    if not match:
        return None
    try:
        return float(match.group(1).replace(",", ""))
    except ValueError:
        return None


def extract_vat(text: str) -> Optional[float]:
    if not text:
        return None
    match = CBE_VAT_RE.search(text)
    if not match:
        return None
    try:
        return float(match.group(1).replace(",", ""))
    except ValueError:
        return None


def _digits_only(value: Any) -> str:
    if value is None:
        return ""
    return re.sub(r"\D+", "", str(value))


def _account_matches(expected: str, actual: str) -> bool:
    if not expected or not actual:
        return True
    if "*" in str(actual) or "*" in str(expected):
        exp_digits = _digits_only(expected)
        act_digits = _digits_only(actual)
        if len(exp_digits) >= 4 and len(act_digits) >= 4:
            if exp_digits[-4:] != act_digits[-4:]:
                return False
        return True

    exp_digits = _digits_only(expected)
    act_digits = _digits_only(actual)
    if not exp_digits or not act_digits:
        return True
    if exp_digits == act_digits:
        return True
    min_len = min(len(exp_digits), len(act_digits))
    if min_len >= 7 and (act_digits.endswith(exp_digits[-7:]) or exp_digits.endswith(act_digits[-7:])):
        return True
    return False


def _normalize_used_refs(used_references: Optional[Iterable[str]]) -> Set[str]:
    if not used_references:
        return set()
    return {str(ref).strip().upper() for ref in used_references if ref and str(ref).strip()}


def _unwrap_verify_et_payload(raw_json: Dict[str, Any]) -> Dict[str, Any]:
    merged: Dict[str, Any] = dict(raw_json) if isinstance(raw_json, dict) else {}
    for container_key in ("data", "verification", "result", "receipt", "transaction"):
        nested = merged.get(container_key)
        if isinstance(nested, dict):
            for k, v in nested.items():
                merged.setdefault(k, v)
            for inner_key in ("verification", "data", "receipt", "transaction"):
                inner = nested.get(inner_key)
                if isinstance(inner, dict):
                    for k, v in inner.items():
                        merged.setdefault(k, v)
    return merged


def _extract_request_id(record: Dict[str, Any]) -> str:
    for key in ("requestId", "request_id", "verificationId", "verification_id", "jobId", "job_id", "id"):
        val = record.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return ""


def _extract_status(record: Dict[str, Any]) -> str:
    for key in (
        "processingStatus",
        "processing_status",
        "verificationStatus",
        "verification_status",
        "transactionStatus",
        "transaction_status",
        "paymentStatus",
        "payment_status",
        "status",
        "state",
    ):
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip().lower()
    return ""


def _extract_amount(record: Dict[str, Any]) -> Optional[float]:
    for key in (
        "amount",
        "settledAmount",
        "settled_amount",
        "transferredAmount",
        "transferred_amount",
        "totalAmount",
        "total_amount",
        "value",
    ):
        val = record.get(key)
        if val is None or isinstance(val, bool):
            continue
        try:
            if isinstance(val, (int, float)):
                val_f = float(val)
                return val_f if val_f > 0 else None
            cleaned = re.sub(r"[^0-9.]", "", str(val))
            if cleaned:
                val_f = float(cleaned)
                return val_f if val_f > 0 else None
        except ValueError:
            continue
    return None


def _extract_receiver(record: Dict[str, Any]) -> str:
    for key in (
        "receiverAccount",
        "receiver_account",
        "creditedPartyAccountNo",
        "credited_party_account_no",
        "settlementAccount",
        "settlement_account",
        "receiverPhone",
        "receiver_phone",
        "toAccount",
        "to_account",
        "payeeAccount",
        "payee_account",
        "payee",
        "receiver",
    ):
        val = record.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return ""


def _extract_verified_reference(record: Dict[str, Any]) -> str:
    for key in (
        "referenceNo",
        "reference_no",
        "vatInvoiceNo",
        "vat_invoice_no",
        "invoiceNo",
        "invoice_no",
        "transactionNumber",
        "transaction_number",
        "transactionReference",
        "transaction_reference",
        "receiptNo",
        "receipt_no",
        "ftNumber",
        "ft_number",
        "reference",
    ):
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            candidate = val.strip().upper()
            if not candidate.startswith("HTTP"):
                return candidate
    for v in record.values():
        if isinstance(v, str):
            m = CBE_FT_RE.search(v)
            if m:
                return m.group(1).strip().upper()
    return ""


def _base_verify_url(verify_url: str) -> str:
    parsed = urlparse(verify_url)
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return "https://verify.et"


def _poll_verify_et_request(
    base_url: str,
    request_id: str,
    headers: Dict[str, str],
    max_attempts: int = 3,
    interval_sec: float = 0.8,
) -> Optional[Dict[str, Any]]:
    """Fast, bounded polling so the bot never hangs or starves button/command handlers."""
    poll_url = f"{base_url}/api/verify/{request_id}"
    session = _get_http_session()
    last_record: Optional[Dict[str, Any]] = None
    deadline = time.monotonic() + _env_float("VERIFY_ET_MAX_POLL_SEC", 4.5)

    for _ in range(max_attempts):
        if time.monotonic() >= deadline:
            break
        remaining = max(0.05, min(interval_sec, deadline - time.monotonic()))
        time.sleep(remaining)
        try:
            resp = session.get(poll_url, headers=headers, timeout=4)
        except requests.RequestException:
            continue
        if resp.status_code >= 400 and resp.status_code != 202:
            continue
        try:
            body = resp.json() if resp.content else {}
        except ValueError:
            continue
        if not isinstance(body, dict):
            continue
        record = _unwrap_verify_et_payload(body)
        last_record = record
        status = _extract_status(record)
        if status and status not in ("queued", "pending", "processing", "in_progress", "running", "accepted"):
            return record
    return last_record


def _verify_via_verify_et(
    bank: str,
    transaction_input: str,
    expected_acct: str = "",
) -> Dict[str, Any]:
    tx_val = (transaction_input or "").strip()
    if not tx_val:
        return {"outcome": "rejected", "reason": f"Missing {bank.upper()} transaction reference or link."}

    api_key = _env_or_config("VERIFY_ET_API_KEY", "")
    if not api_key:
        return {"outcome": "pending", "reason": "VERIFY_ET_API_KEY is not set in environment."}

    url = _env_or_config("VERIFY_ET_URL", "https://verify.et/api/verify") or "https://verify.et/api/verify"
    base_url = _base_verify_url(url)
    session = _get_http_session()

    headers = {
        "Content-Type": "application/json",
        "x-api-key": api_key,
        "Idempotency-Key": f"winbingo-{bank}-{uuid.uuid4().hex[:14]}",
    }
    payload: Dict[str, Any] = {
        "bank": bank,
        "transactionNumber": tx_val,
    }
    if expected_acct:
        payload["settlementAccount"] = expected_acct

    wait_ms = _env_int("VERIFY_ET_WAIT_MS", 3000)
    req_timeout = _env_float("VERIFY_ET_TIMEOUT_SEC", 6.0)

    try:
        resp = session.post(
            url,
            params={"waitMs": wait_ms},
            json=payload,
            headers=headers,
            timeout=req_timeout,
        )
    except requests.RequestException as exc:
        logger.warning("[VERIFY_ET_%s] request error: %s", bank.upper(), exc)
        return {
            "outcome": "pending",
            "reference": "" if tx_val.lower().startswith("http") else tx_val.upper(),
            "reason": "Verification service timed out. Please try again in a moment.",
        }

    try:
        body = resp.json() if resp.content else {}
    except ValueError:
        body = {}

    logger.info(
        "[VERIFY_ET_%s] status=%s body=%r",
        bank.upper(),
        resp.status_code,
        str(body)[:300],
    )

    fallback_ref = "" if tx_val.lower().startswith("http") else tx_val.upper()

    if resp.status_code in (400, 404, 422):
        msg = (body.get("message") if isinstance(body, dict) else "") or "Invalid or non-existent receipt."
        lower_msg = str(msg).lower()
        if any(tok in lower_msg for tok in ("invalid", "not exist", "non-existent", "not found", "failed", "fake", "reversed")):
            return {
                "outcome": "rejected",
                "reference": fallback_ref,
                "reason": str(msg),
            }
        return {
            "outcome": "rejected",
            "reference": fallback_ref,
            "reason": str(msg),
        }

    if resp.status_code >= 400 and resp.status_code != 202:
        return {
            "outcome": "pending",
            "reference": fallback_ref,
            "reason": f"Verify.ET HTTP {resp.status_code}: {body.get('message') if isinstance(body, dict) else resp.text[:160]}",
        }

    record = _unwrap_verify_et_payload(body if isinstance(body, dict) else {})
    request_id = _extract_request_id(record)
    status = _extract_status(record)

    if resp.status_code == 202 or status in ("queued", "pending", "processing", "in_progress", "running", "accepted"):
        if request_id:
            polled = _poll_verify_et_request(
                base_url=base_url,
                request_id=request_id,
                headers={"x-api-key": api_key},
                max_attempts=3,
                interval_sec=0.8,
            )
            if polled:
                record = polled
                status = _extract_status(record)

    resolved_ref = _extract_verified_reference(record) or fallback_ref

    if status in ("queued", "pending", "processing", "in_progress", "running", "accepted"):
        return {
            "outcome": "pending",
            "reference": resolved_ref,
            "request_id": request_id,
            "reason": "Verification still processing. Please tap verify again in a few seconds.",
        }

    rejected_tokens = ("failed", "fail", "rejected", "reject", "cancelled", "canceled", "reversed", "invalid", "not_found", "not found", "error")
    if any(tok in status for tok in rejected_tokens):
        return {
            "outcome": "rejected",
            "reference": resolved_ref,
            "request_id": request_id,
            "reason": f"Invalid or non-existent {bank.upper()} receipt ({status}).",
        }

    if isinstance(body, dict) and body.get("success") is False:
        msg = str(body.get("message") or f"Invalid or non-existent {bank.upper()} transaction.")
        return {
            "outcome": "rejected",
            "reference": resolved_ref,
            "request_id": request_id,
            "reason": msg,
        }

    completed_tokens = ("completed", "complete", "success", "successful", "verified", "approved", "paid", "settled")
    if not any(tok in status for tok in completed_tokens):
        return {
            "outcome": "rejected",
            "reference": resolved_ref,
            "request_id": request_id,
            "reason": f"Unconfirmed or invalid {bank.upper()} receipt ('{status or 'unknown'}').",
        }

    amount = _extract_amount(record)
    receiver = _extract_receiver(record)

    if expected_acct and receiver and not _account_matches(expected_acct, receiver):
        return {
            "outcome": "rejected",
            "reference": resolved_ref,
            "amount": amount,
            "receiver": receiver,
            "request_id": request_id,
            "reason": f"Receiver account '{receiver}' does not match expected {bank.upper()} account.",
        }

    if amount is None:
        return {
            "outcome": "rejected",
            "reference": resolved_ref,
            "receiver": receiver,
            "request_id": request_id,
            "reason": "Could not verify a valid transaction amount on receipt.",
        }

    return {
        "outcome": "approved",
        "reference": resolved_ref,
        "amount": amount,
        "receiver": receiver,
        "request_id": request_id,
        "raw": record,
    }


def verify_telebirr_via_verify_et(reference: str) -> Dict[str, Any]:
    ref = (reference or "").strip().upper()
    expected_acct = (
        _env_or_config("EXPECTED_TELEBIRR_ACCOUNT", "")
        or _env_or_config("TELEBIRR_NUMBER", "")
    )
    return _verify_via_verify_et(bank="telebirr", transaction_input=ref, expected_acct=expected_acct)


def verify_cbe_via_verify_et(text: str, reference: str = "") -> Dict[str, Any]:
    cleaned_text = _normalize_cbe_text(text or "")
    receipt_url = _extract_cbe_url(cleaned_text)
    explicit_ref = (reference or "").strip().upper() or _extract_cbe_invoice_or_ref(cleaned_text)
    tx_input = receipt_url or explicit_ref

    expected_acct = (
        _env_or_config("EXPECTED_CBE_ACCOUNT", "")
        or _env_or_config("CBE_ACCOUNT_NUMBER", "")
    )
    res = _verify_via_verify_et(bank="cbe", transaction_input=tx_input, expected_acct=expected_acct)
    if not res.get("reference") and explicit_ref:
        res["reference"] = explicit_ref
    return res


def evaluate_telebirr_deposit(
    message_text: str,
    expected_amount: Optional[float] = None,
    used_references: Optional[Iterable[str]] = None,
) -> VerificationResult:
    reference = extract_telebirr_reference(message_text)
    if not reference:
        return VerificationResult(
            decision="rejected",
            reference="",
            amount=expected_amount,
            verified_amount=expected_amount,
            reason="Invalid receipt: could not detect a Telebirr transaction number or link.",
            provider="telebirr",
        )

    used_set = _normalize_used_refs(used_references)
    if reference in used_set:
        return VerificationResult(
            decision="rejected",
            reference=reference,
            amount=expected_amount,
            verified_amount=expected_amount,
            reason=f"Transaction reference '{reference}' has already been used.",
            provider="telebirr",
        )

    result = verify_telebirr_via_verify_et(reference)
    outcome = result.get("outcome", "rejected")
    verified_amount = result.get("amount")

    if outcome == "rejected":
        return VerificationResult(
            decision="rejected",
            reference=reference,
            amount=verified_amount,
            verified_amount=verified_amount,
            reason=result.get("reason", "Invalid or non-existent Telebirr receipt."),
            provider="telebirr",
            receiver=result.get("receiver", ""),
            request_id=result.get("request_id", ""),
            raw=result.get("raw") or {},
        )

    if outcome != "approved" or verified_amount is None:
        return VerificationResult(
            decision="pending",
            reference=reference,
            amount=verified_amount,
            verified_amount=verified_amount,
            reason=result.get("reason", "Verification temporarily busy. Please try again."),
            provider="telebirr",
            receiver=result.get("receiver", ""),
            request_id=result.get("request_id", ""),
            raw=result.get("raw") or {},
        )

    if expected_amount is not None and abs(float(verified_amount) - float(expected_amount)) > 0.01:
        return VerificationResult(
            decision="rejected",
            reference=reference,
            amount=float(verified_amount),
            verified_amount=float(verified_amount),
            reason=f"Amount mismatch: receipt shows {verified_amount} ETB vs expected {expected_amount} ETB.",
            provider="telebirr",
            receiver=result.get("receiver", ""),
            request_id=result.get("request_id", ""),
            raw=result.get("raw") or {},
        )

    return VerificationResult(
        decision="approved",
        reference=reference,
        amount=float(verified_amount),
        verified_amount=float(verified_amount),
        reason="Verified via Verify.ET.",
        provider="telebirr",
        receiver=result.get("receiver", ""),
        request_id=result.get("request_id", ""),
        raw=result.get("raw") or {},
    )


def evaluate_cbe_deposit(
    message_text: str,
    expected_amount: Optional[float] = None,
    used_references: Optional[Iterable[str]] = None,
) -> VerificationResult:
    cleaned = _normalize_cbe_text(message_text or "")
    ref = _extract_cbe_reference(cleaned)
    receipt_url = _extract_cbe_url(cleaned)
    sms_amt = extract_amount(cleaned)
    fallback_amt = sms_amt if sms_amt is not None else expected_amount

    if not ref and not receipt_url:
        return VerificationResult(
            decision="rejected",
            reference="",
            amount=fallback_amt,
            verified_amount=fallback_amt,
            reason="Invalid receipt: could not detect a CBE receipt link or Reference No. (FT...).",
            provider="cbe",
        )

    used_set = _normalize_used_refs(used_references)
    if ref and ref.upper() in used_set:
        return VerificationResult(
            decision="rejected",
            reference=ref,
            amount=fallback_amt,
            verified_amount=fallback_amt,
            reason=f"Transaction reference '{ref}' has already been used.",
            provider="cbe",
        )

    result = verify_cbe_via_verify_et(cleaned, ref)
    outcome = result.get("outcome", "rejected")
    verified_amount = result.get("amount")
    verified_ref = (result.get("reference") or ref or "").strip().upper()

    if verified_ref and verified_ref in used_set:
        return VerificationResult(
            decision="rejected",
            reference=verified_ref,
            amount=verified_amount if verified_amount is not None else fallback_amt,
            verified_amount=verified_amount,
            reason=f"Transaction reference '{verified_ref}' has already been used.",
            provider="cbe",
            receiver=result.get("receiver", ""),
            request_id=result.get("request_id", ""),
            raw=result.get("raw") or {},
        )

    if outcome == "rejected":
        return VerificationResult(
            decision="rejected",
            reference=verified_ref,
            amount=verified_amount if verified_amount is not None else fallback_amt,
            verified_amount=verified_amount,
            reason=result.get("reason", "Invalid or non-existent CBE receipt."),
            provider="cbe",
            receiver=result.get("receiver", ""),
            request_id=result.get("request_id", ""),
            raw=result.get("raw") or {},
        )

    if outcome != "approved" or verified_amount is None or not verified_ref:
        return VerificationResult(
            decision="pending",
            reference=verified_ref,
            amount=verified_amount if verified_amount is not None else fallback_amt,
            verified_amount=verified_amount,
            reason=result.get("reason", "Verification temporarily busy. Please try again."),
            provider="cbe",
            receiver=result.get("receiver", ""),
            request_id=result.get("request_id", ""),
            raw=result.get("raw") or {},
        )

    if expected_amount is not None and abs(float(verified_amount) - float(expected_amount)) > 0.01:
        return VerificationResult(
            decision="rejected",
            reference=verified_ref,
            amount=float(verified_amount),
            verified_amount=float(verified_amount),
            reason=f"Amount mismatch: receipt shows {float(verified_amount):.2f} ETB vs expected {float(expected_amount):.2f} ETB.",
            provider="cbe",
            receiver=result.get("receiver", ""),
            request_id=result.get("request_id", ""),
            raw=result.get("raw") or {},
        )

    return VerificationResult(
        decision="approved",
        reference=verified_ref,
        amount=float(verified_amount),
        verified_amount=float(verified_amount),
        reason="Verified via Verify.ET.",
        provider="cbe",
        receiver=result.get("receiver", ""),
        request_id=result.get("request_id", ""),
        raw=result.get("raw") or {},
    )


def evaluate_deposit_message(
    message_text: str,
    expected_amount: Optional[float] = None,
    used_references: Optional[Iterable[str]] = None,
    method: Optional[str] = None,
    **kwargs: Any,
) -> VerificationResult:
    text = (message_text or "").strip()
    if _is_cbe_message(text, method=method):
        return evaluate_cbe_deposit(
            text,
            expected_amount=expected_amount,
            used_references=used_references,
        )

    return evaluate_telebirr_deposit(
        text,
        expected_amount=expected_amount,
        used_references=used_references,
    )


def extract_payment_details(
    message_text: str,
    expected_amount: Optional[float] = None,
    method: Optional[str] = None,
) -> Tuple[str, str, Optional[float]]:
    text = (message_text or "").strip()

    if _is_cbe_message(text, method=method):
        provider = "cbe"
        reference = _extract_cbe_reference(text)
    else:
        provider = "telebirr"
        reference = extract_telebirr_reference(text)

    amount = extract_amount(text)
    if amount is None:
        amount = expected_amount

    return provider, reference, amount
