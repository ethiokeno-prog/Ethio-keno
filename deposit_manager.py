import datetime
import hashlib
import html
import inspect
import ipaddress
import json
import os
import re
import socket
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from typing import Any, Callable, Dict, List, Optional, Tuple

import security as _security_mod
from config import ADMIN_USERNAME, PAYMENT_ACCOUNTS
from security import is_receipt_used_db, log_security_event

DEPOSIT_LOCK = threading.Lock()
PENDING_DEPOSITS: Dict[str, dict] = {}
USED_IMAGE_HASHES: Dict[str, dict] = {}
VERIFIED_RECEIPTS: Dict[str, dict] = {}

_DB_INIT_LOCK = threading.Lock()
_DB_INITIALIZED_PATH: Optional[str] = None

_ALLOWED_RECEIPT_HOSTS: Dict[str, Tuple[int, ...]] = {
    "apps.cbe.com.et": (100, 443, 80),
    "mbreciept.cbe.com.et": (80, 443),
    "mbreceipt.cbe.com.et": (80, 443),
    "transactioninfo.ethiotelecom.et": (80, 443),
}

_STOP_WORDS = {
    "TELEBIRR", "ETHIOTELECOM", "TRANSACTION", "CONFIRMED", "COMPLETED",
    "SUCCESSFUL", "REFERENCE", "RECEIPT", "ACCOUNT", "BALANCE", "TRANSFER",
    "TRANSFERRED", "PAYMENT", "COMMERCIAL", "ETHIOPIA", "SERVICE", "CUSTOMER",
    "MESSAGE", "DETAILS", "INVOICE", "AMOUNT", "NUMBER", "STATUS", "MOBILE", "BANKING",
}

_RECEIVER_KEYWORDS = (
    "to", "receiver", "recipient", "beneficiary", "credited",
    "credit account", "credited account", "receiver account", "receiver no",
    "payee", "ወደ", "ተቀባይ",
)

_MAX_RESPONSE_BYTES = 4 * 1024 * 1024

ALLOWED_RECIPIENT_NAMES = (
    "enyachew amerga habite",
    "enyachew amerga",
    "enyachew",
    "እንያቸው አሜርጋ",
    "እንያቸው አመርጋ",
    "እንያቸው",
    "1000682528641",
    "0944123088",
    "251944123088",
    "3088",
    "3180",
)
DEPOSIT_BONUS_MIN_ETB = 200.0
DEPOSIT_BONUS_RATE = 0.10


def _get_guard_db_path() -> str:
    env_path = (os.environ.get("DEPOSIT_GUARD_DB_PATH") or "").strip()
    if env_path:
        return env_path
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "deposit_guard.sqlite3")


def _ensure_guard_db() -> sqlite3.Connection:
    global _DB_INITIALIZED_PATH
    db_path = _get_guard_db_path()
    parent = os.path.dirname(os.path.abspath(db_path))
    if parent and not os.path.exists(parent):
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=15.0, isolation_level=None)
    with _DB_INIT_LOCK:
        if _DB_INITIALIZED_PATH != db_path:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS used_receipts ("
                "proof_key TEXT PRIMARY KEY, tx_id TEXT NOT NULL, user_id TEXT NOT NULL, "
                "bank TEXT NOT NULL, amount REAL NOT NULL, created_at REAL NOT NULL)"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_used_receipts_tx_id ON used_receipts(tx_id)")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS used_image_hashes ("
                "img_hash TEXT PRIMARY KEY, proof_key TEXT NOT NULL, user_id TEXT NOT NULL, created_at REAL NOT NULL)"
            )
            _DB_INITIALIZED_PATH = db_path
    return conn


def _call_optional_security(func_name: str, *args, **kwargs):
    fn = getattr(_security_mod, func_name, None)
    if not callable(fn):
        return None
    try:
        sig = inspect.signature(fn)
        params = list(sig.parameters.values())
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
        has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        if has_var_kw:
            return fn(*args, **kwargs)
        filtered_kw = {k: v for k, v in kwargs.items() if k in sig.parameters}
        if has_var_pos:
            return fn(*args, **filtered_kw)
        pos_cap = sum(
            1 for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        )
        return fn(*args[:pos_cap], **filtered_kw)
    except Exception:
        return None


def _canonical_proof_key(tx_id: str) -> str:
    clean = re.sub(r"[^A-Z0-9]", "", (tx_id or "").strip().upper())
    if not clean:
        return ""
    if clean.startswith("FT") and len(clean) >= 18:
        return clean[:12]
    return clean


def _normalize_eth_phone_or_acct(digits: str) -> str:
    d = re.sub(r"\D", "", digits or "")
    if len(d) == 12 and d.startswith("2519"):
        return "0" + d[3:]
    if len(d) == 9 and d.startswith("9"):
        return "0" + d
    return d


def _assert_public_host(host: str) -> None:
    if not host:
        raise ValueError("Untrusted receipt host")
    clean_host = host.strip("[]")
    try:
        ip_obj = ipaddress.ip_address(clean_host)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        ):
            raise ValueError("Blocked non-public IP")
        return
    try:
        infos = socket.getaddrinfo(clean_host, None)
    except OSError as exc:
        raise urllib.error.URLError(f"DNS resolution failed: {exc}") from exc
    if not infos:
        raise urllib.error.URLError("Empty DNS response")
    for info in infos:
        addr = info[4][0].split("%")[0]
        resolved_ip = ipaddress.ip_address(addr)
        if (
            resolved_ip.is_private
            or resolved_ip.is_loopback
            or resolved_ip.is_link_local
            or resolved_ip.is_multicast
            or resolved_ip.is_reserved
            or resolved_ip.is_unspecified
        ):
            raise ValueError("Blocked non-public resolved IP")


def _is_allowed_receipt_url(url: str, allow_custom_api: bool = False) -> bool:
    if not url:
        return False
    try:
        parsed = urllib.parse.urlsplit(url.strip())
    except Exception:
        return False
    host_chk = (parsed.hostname or "").lower()
    is_official_host = host_chk in (
        "apps.cbe.com.et",
        "mbreciept.cbe.com.et",
        "mbreceipt.cbe.com.et",
        "transactioninfo.ethiotelecom.et",
    )
    if parsed.scheme.lower() not in ("https", "http") or (
        parsed.scheme.lower() == "http" and not is_official_host
    ):
        if allow_custom_api:
            custom_api = (os.environ.get("TX_VERIFY_API_URL") or "").strip()
            if custom_api and url.startswith(custom_api):
                return parsed.scheme.lower() in ("http", "https")
        return False
    if parsed.username or parsed.password:
        return False
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    if allow_custom_api:
        custom_api = (os.environ.get("TX_VERIFY_API_URL") or "").strip()
        if custom_api:
            c_parsed = urllib.parse.urlsplit(custom_api)
            if (
                host == (c_parsed.hostname or "").lower()
                and parsed.port == c_parsed.port
                and parsed.path.startswith(c_parsed.path or "/")
            ):
                return True
    allowed_ports = _ALLOWED_RECEIPT_HOSTS.get(host)
    if not allowed_ports:
        return False
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    if port not in allowed_ports:
        return False
    if host == "transactioninfo.ethiotelecom.et" and "/receipt/" not in (parsed.path or "").lower():
        return False
    return True


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        abs_url = urllib.parse.urljoin(req.full_url, newurl)
        if not _is_allowed_receipt_url(abs_url, allow_custom_api=False):
            raise ValueError(f"Blocked unsafe redirect: {abs_url}")
        parsed = urllib.parse.urlsplit(abs_url)
        _assert_public_host(parsed.hostname or "")
        return super().redirect_request(req, fp, code, msg, headers, abs_url)


def _fetch_safe_url(target: str, timeout: float = 12.0) -> Tuple[int, bytes, str]:
    is_custom = False
    custom_api = (os.environ.get("TX_VERIFY_API_URL") or "").strip()
    if custom_api and target.startswith(custom_api):
        is_custom = True
    if not _is_allowed_receipt_url(target, allow_custom_api=True):
        raise ValueError("Untrusted receipt URL")
    parsed = urllib.parse.urlsplit(target)
    if not is_custom:
        _assert_public_host(parsed.hostname or "")
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    req = urllib.request.Request(
        target,
        headers={
            "User-Agent": "Mozilla/5.0 (Linux; Android 13; Mobile) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36",
            "Accept": "application/pdf,text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        },
    )
    with opener.open(req, timeout=timeout) as resp:
        code = getattr(resp, "status", 200)
        ctype = (resp.headers.get("Content-Type") or "").lower()
        chunks: List[bytes] = []
        total = 0
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_RESPONSE_BYTES:
                raise ValueError("Receipt response too large")
            chunks.append(chunk)
        return code, b"".join(chunks), ctype


def detect_receipt_provider(url: str = "", text: str = "", bank: str = "") -> str:
    """Detect receipt provider: 'CBE', 'TELEBIRR', or 'UNKNOWN'."""
    u = (url or "").strip().lower()
    t = (text or "").strip().lower()
    b = (bank or "").strip().upper()

    if u:
        try:
            host = (urllib.parse.urlsplit(u).hostname or "").lower()
        except Exception:
            host = ""
        if host in ("mbreciept.cbe.com.et", "mbreceipt.cbe.com.et", "apps.cbe.com.et"):
            return "CBE"
        if host == "transactioninfo.ethiotelecom.et" or "/receipt/" in u:
            return "TELEBIRR"

    if re.search(r"\bDL[A-Z0-9]{6,22}\b", (t + " " + u).upper()):
        return "TELEBIRR"
    if re.search(r"\bFT[A-Z0-9]{8,22}\b", (t + " " + u).upper()):
        return "CBE"

    if "telebirr" in t or "ethiotelecom" in t:
        return "TELEBIRR"
    if "commercial bank of ethiopia" in t or "mbreciept.cbe.com.et" in t or "apps.cbe.com.et" in t:
        return "CBE"

    if b in ("TELEBIRR", "ETHIOTELECOM", "TB"):
        return "TELEBIRR"
    if b in ("CBE", "COMMERCIAL BANK", "COMMERCIAL BANK OF ETHIOPIA"):
        return "CBE"
    return "UNKNOWN"


def _unwrap_urls_in_text(text: str) -> str:
    if not text:
        return ""
    return re.sub(r"(https?://[^\s<>]+)\s*\n\s*([^\s<>]+)", r"\1\2", text)


def extract_receipt_url(text: str) -> str:
    """Extract official CBE / Telebirr receipt URL, ignoring feedback/survey links."""
    if not text:
        return ""
    unwrapped = _unwrap_urls_in_text(text)
    official_hosts = (
        "apps.cbe.com.et",
        "mbreciept.cbe.com.et",
        "mbreceipt.cbe.com.et",
        "transactioninfo.ethiotelecom.et",
    )
    fallback_url = ""
    for match in re.finditer(r"https?://[^\s<>]+", unwrapped, flags=re.IGNORECASE):
        candidate = match.group(0).strip().rstrip(".,;)]}>")
        if _is_allowed_receipt_url(candidate, allow_custom_api=False):
            host = (urllib.parse.urlsplit(candidate).hostname or "").lower()
            if host in official_hosts:
                return candidate
            if not fallback_url:
                fallback_url = candidate
    return fallback_url


def _is_valid_tx_candidate(token: str) -> bool:
    clean = (token or "").strip().upper()
    if len(clean) < 7 or len(clean) > 24:
        return False
    if clean in _STOP_WORDS:
        return False
    if not any(ch.isalpha() for ch in clean) or not any(ch.isdigit() for ch in clean):
        return False
    if re.fullmatch(r"(?:09|2519)\d+", clean):
        return False
    return True


def extract_transaction_id(text: str, bank: str = "CBE") -> str:
    if not text:
        return ""
    up = text.upper()
    m_ref_prefix = re.search(
        r"(?:REFERENCE\s*(?:NO\.?|NUMBER|ID)?(?:\s*\([^)]*\))?|REF(?:ERENCE)?\s*(?:NO\.?|NUMBER|ID)?|TRANSACTION\s*(?:ID|NO\.?|NUMBER)|RECEIPT\s*(?:ID|NO\.?|NUMBER)|TX\s*ID|INVOICE\s*(?:ID|NO\.?)|የግብይት\s*መለያ|ሪፈረንስ)[:\s#-]*((?:FT|DL|MB)[A-Z0-9]{6,22})\b",
        up,
    )
    if m_ref_prefix and _is_valid_tx_candidate(m_ref_prefix.group(1)):
        return m_ref_prefix.group(1)
    m_url_id = re.search(r"[?&]ID=((?:FT|DL|MB)[A-Z0-9]{6,22})\b", up)
    if m_url_id and _is_valid_tx_candidate(m_url_id.group(1)):
        return m_url_id.group(1)
    m_ft = re.search(r"\b(FT[A-Z0-9]{8,20})\b", up)
    if m_ft and _is_valid_tx_candidate(m_ft.group(1)):
        return m_ft.group(1)
    m_tb_url = re.search(r"TRANSACTIONINFO\.ETHIOTELECOM\.ET/RECEIPT/(DL[A-Z0-9_-]{6,24})", up)
    if m_tb_url:
        tb_cand = re.sub(r"[^A-Z0-9]", "", m_tb_url.group(1))
        if _is_valid_tx_candidate(tb_cand):
            return tb_cand
    m_dl = re.search(r"\b(DL[A-Z0-9]{6,20})\b", up)
    if m_dl and _is_valid_tx_candidate(m_dl.group(1)):
        return m_dl.group(1)
    m_mb = re.search(r"\b(MB[A-Z0-9]{6,22})\b", up)
    if m_mb and _is_valid_tx_candidate(m_mb.group(1)):
        return m_mb.group(1)
    m_ref_any = re.search(
        r"(?:REFERENCE\s*(?:NO\.?|NUMBER|ID)?(?:\s*\([^)]*\))?|REF(?:ERENCE)?\s*(?:NO\.?|NUMBER|ID)?|TRANSACTION\s*(?:ID|NO\.?|NUMBER)|RECEIPT\s*(?:ID|NO\.?|NUMBER)|TX\s*ID|INVOICE\s*(?:ID|NO\.?)|የግብይት\s*መለያ|ሪፈረንስ)[:\s#-]*([A-Z0-9_-]{7,26})\b",
        up,
    )
    if m_ref_any:
        cand = re.sub(r"[^A-Z0-9]", "", m_ref_any.group(1))
        if _is_valid_tx_candidate(cand):
            return cand
    m_tb_any = re.search(r"TRANSACTIONINFO\.ETHIOTELECOM\.ET/RECEIPT/([A-Z0-9_-]{6,24})", up)
    if m_tb_any:
        tb_cand = re.sub(r"[^A-Z0-9]", "", m_tb_any.group(1))
        if _is_valid_tx_candidate(tb_cand):
            return tb_cand
    return ""


def decode_qr_from_image_bytes(img_bytes: bytes) -> str:
    return ""


def extract_ocr_text_from_image_bytes(img_bytes: bytes) -> str:
    return ""


def _extract_pdf_text_stdlib(raw_bytes: bytes) -> str:
    pieces: List[str] = []
    for mod_name in ("pypdf", "PyPDF2"):
        try:
            import io

            mod = __import__(mod_name)
            reader = mod.PdfReader(io.BytesIO(raw_bytes))
            extracted = "\n".join((p.extract_text() or "") for p in reader.pages)
            if extracted.strip():
                return extracted
        except Exception:
            pass
    for stream_match in re.finditer(rb"stream[\r\n]+(.*?)[\r\n]+endstream", raw_bytes, flags=re.DOTALL):
        chunk = stream_match.group(1)
        data = chunk
        try:
            data = zlib.decompress(chunk)
        except Exception:
            pass
        text_chunk = data.decode("latin-1", errors="ignore")
        for lit in re.findall(r"\(([^()\\]*(?:\\.[^()\\]*)*)\)", text_chunk):
            cleaned = (
                lit.replace("\\(", "(")
                .replace("\\)", ")")
                .replace("\\\\", "\\")
                .replace("\\n", " ")
                .replace("\\r", " ")
            )
            if cleaned.strip():
                pieces.append(cleaned)
        for hex_str in re.findall(r"<([0-9A-Fa-f\s]{6,})>", text_chunk):
            hx = re.sub(r"\s+", "", hex_str)
            if len(hx) % 2 == 0:
                try:
                    raw_h = bytes.fromhex(hx)
                    if len(raw_h) % 2 == 0 and b"\x00" in raw_h:
                        decoded_u16 = raw_h.decode("utf-16-be", errors="ignore").strip()
                        if decoded_u16:
                            pieces.append(decoded_u16)
                    else:
                        decoded_a = raw_h.decode("latin-1", errors="ignore").strip()
                        if decoded_a and any(ch.isalnum() for ch in decoded_a):
                            pieces.append(decoded_a)
                except Exception:
                    pass
    return " ".join(pieces)


def _extract_text_from_response(raw_bytes: bytes, content_type: str = "") -> Tuple[str, Optional[dict]]:
    if not raw_bytes:
        return "", None
    if raw_bytes.lstrip().startswith(b"%PDF-") or "application/pdf" in (content_type or "").lower():
        pdf_text = _extract_pdf_text_stdlib(raw_bytes)
        return re.sub(r"\s+", " ", pdf_text).strip(), None
    text = raw_bytes.decode("utf-8", errors="ignore")
    stripped = text.strip()
    if stripped.startswith("{") or "application/json" in (content_type or "").lower():
        try:
            data = json.loads(stripped)
            if isinstance(data, dict):
                return json.dumps(data, ensure_ascii=False), data
        except Exception:
            pass
    no_scripts = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", " ", text, flags=re.IGNORECASE | re.DOTALL)
    no_tags = re.sub(r"<[^>]+>", " ", no_scripts)
    unescaped = html.unescape(no_tags)
    return re.sub(r"\s+", " ", unescaped).strip(), None


def _expected_account(bank: str) -> str:
    acct_info = (PAYMENT_ACCOUNTS or {}).get(bank) or {}
    return str(acct_info.get("account_number") or "").strip()


def _expected_account_name(bank: str) -> str:
    acct_info = (PAYMENT_ACCOUNTS or {}).get(bank) or {}
    return str(acct_info.get("account_name") or acct_info.get("name") or "").strip()


def _detect_receiver_accounts_in_text(text: str) -> List[str]:
    if not text:
        return []
    found: List[str] = []
    kw_pattern = "|".join(re.escape(k) for k in _RECEIVER_KEYWORDS)
    ctx_regex = re.compile(
        rf"(?:{kw_pattern})\s*[:\-]?\s*[^\d\n]{{0,55}}?(\b\d[\d*]{{3,16}}\d\b|\b(?:1000\d{{6,10}}|09\d{{8}}|2519\d{{8}})\b)",
        flags=re.IGNORECASE,
    )
    for m in ctx_regex.finditer(text):
        val = m.group(1).strip()
        if val and val not in found:
            found.append(val)
    if found:
        return found
    for m_masked in re.finditer(r"\b(\d[\d*]{3,16}\d)\b", text):
        val = m_masked.group(1)
        if "*" in val and val not in found:
            found.append(val)
    return found


def _extract_receiver_segment(text: str) -> str:
    if not text:
        return ""
    m = re.search(
        r"(?:to\s+(?:account|beneficiary|receiver|wallet|telebirr)|receiver\s*(?:account|name|no)?|beneficiary\s*(?:account|name)?|credited\s+to|ወደ\s*(?:አካውንት|ተቀባይ)?)(.+)",
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if m:
        return m.group(1)[:1200]
    return text


def _account_matches_expected(found_acct: str, expected_acct: str) -> bool:
    exp_digits = re.sub(r"\D", "", expected_acct or "")
    if not exp_digits or not found_acct:
        return False
    exp_norm = _normalize_eth_phone_or_acct(exp_digits)
    if "*" in found_acct:
        parts = [p for p in found_acct.split("*") if p.isdigit()]
        if not parts:
            return False
        prefix = parts[0]
        suffix = parts[-1] if len(parts) > 1 else ""
        candidates = [exp_digits]
        if exp_norm and exp_norm != exp_digits:
            candidates.append(exp_norm)
        if exp_digits.startswith("09") and len(exp_digits) == 10:
            candidates.append("251" + exp_digits[1:])
        for cand in candidates:
            if len(parts) == 1:
                if cand.startswith(prefix) or cand.endswith(prefix):
                    return True
            else:
                if cand.startswith(prefix) and cand.endswith(suffix):
                    return True
        return False
    found_digits = re.sub(r"\D", "", found_acct)
    if not found_digits:
        return False
    return found_digits == exp_digits or _normalize_eth_phone_or_acct(found_digits) == exp_norm


def _recipient_matches_allowed(text_blob: str) -> bool:
    low = (text_blob or "").lower()
    return any(name in low for name in ALLOWED_RECIPIENT_NAMES)


def _verify_receiver_in_text(text: str, bank: str, strict_require_presence: bool = False) -> Tuple[bool, str]:
    rec_seg = _extract_receiver_segment(text).lower()
    full_low = (text or "").lower()
    expected_acct = _expected_account(bank)
    candidates = _detect_receiver_accounts_in_text(rec_seg or text)
    exp_name_dyn = _expected_account_name(bank).lower()
    exp_acct_dyn = re.sub(r"\D", "", expected_acct)
    allowed_name_or_phone = bool(
        (exp_name_dyn and len(exp_name_dyn) >= 3 and (exp_name_dyn in rec_seg or exp_name_dyn in full_low))
        or (exp_acct_dyn and (exp_acct_dyn in re.sub(r"\D", "", rec_seg) or exp_acct_dyn in re.sub(r"\D", "", full_low)))
        or _recipient_matches_allowed(rec_seg)
        or _recipient_matches_allowed(full_low)
    )
    if allowed_name_or_phone:
        return True, ""
    if candidates and expected_acct:
        for cand in candidates:
            if _account_matches_expected(cand, expected_acct):
                return True, ""
        return False, f"ክፍያው ወደ ተቀባዩ አካውንት ({expected_acct}) አልገባም። የተላከው ወደ {candidates[0]} ነው።"
    if strict_require_presence:
        if exp_name_dyn and (exp_name_dyn in rec_seg or exp_name_dyn in full_low):
            return True, ""
        if expected_acct:
            exp_d = re.sub(r"\D", "", expected_acct)
            seg_d = re.sub(r"\D", "", rec_seg)
            full_d = re.sub(r"\D", "", full_low)
            if exp_d and (exp_d in seg_d or exp_d in full_d):
                return True, ""
            if len(exp_d) >= 4 and (exp_d[-4:] in seg_d or exp_d[-4:] in full_d):
                return True, ""
        return False, "በደረሰኙ ላይ የተቀባዩ ስም ወይም አካውንት በትክክል አልተረጋገጠም።"
    return True, ""


def _parse_amount_token(token: str) -> Optional[float]:
    if not token:
        return None
    cleaned = token.replace(",", "").strip()
    try:
        val = float(cleaned)
        return val if val > 0 else None
    except ValueError:
        return None


def _amount_matches_text(text: str, expected_amount: float) -> bool:
    if expected_amount <= 0 or not text:
        return False
    primary_regex = re.compile(
        r"(?:transferred\s*amount|settled\s*amount|amount\s*transferred|የተላከው\s*መጠን)\s*[:\-]?\s*(?:ETB|BIRR|ብር)?\s*(\d{1,3}(?:,\d{3})++|\d+)(?:\.(\d{1,2}))?\s*(?:ETB|BIRR|ብር)?",
        flags=re.IGNORECASE,
    )
    primary_values: List[float] = []
    for m in primary_regex.finditer(text):
        num_str = m.group(1) + ("." + m.group(2) if m.group(2) else "")
        val = _parse_amount_token(num_str)
        if val is not None:
            primary_values.append(val)
    if primary_values:
        return any(abs(v - expected_amount) <= 0.01 for v in primary_values)
    labeled_regex = re.compile(
        r"(?<!service\s)(?<!vat\s)(?<!commission\s)(?<!current\s)(?<!available\s)(?:paid\s*amount|total\s*paid|amount|total|መጠን)\s*[:\-]?\s*(?:ETB|BIRR|ብር)?\s*(\d{1,3}(?:,\d{3})++|\d+)(?:\.(\d{1,2}))?\s*(?:ETB|BIRR|ብር)?",
        flags=re.IGNORECASE,
    )
    labeled_values: List[float] = []
    for m in labeled_regex.finditer(text):
        num_str = m.group(1) + ("." + m.group(2) if m.group(2) else "")
        val = _parse_amount_token(num_str)
        if val is not None:
            labeled_values.append(val)
    if labeled_values:
        return any(abs(v - expected_amount) <= 0.01 for v in labeled_values)
    currency_regex = re.compile(
        r"(?:(?:ETB|BIRR|ብር)\s*(\d{1,3}(?:,\d{3})++|\d+)(?:\.(\d{1,2}))?|(?<![\d.,:/-])(\d{1,3}(?:,\d{3})++|\d+)(?:\.(\d{1,2}))?\s*(?:ETB|BIRR|ብር)\b)",
        flags=re.IGNORECASE,
    )
    currency_values: List[float] = []
    for m in currency_regex.finditer(text):
        int_part = m.group(1) or m.group(3)
        dec_part = m.group(2) or m.group(4)
        num_str = int_part + ("." + dec_part if dec_part else "")
        val = _parse_amount_token(num_str)
        if val is not None:
            currency_values.append(val)
    if currency_values:
        return any(abs(v - expected_amount) <= 0.01 for v in currency_values)
    etb_any = re.findall(
        r"(?:ETB|BIRR|ብር)\s*([0-9]+(?:,[0-9]{3})*(?:\.[0-9]{1,2})?)|([0-9]+(?:,[0-9]{3})*(?:\.[0-9]{1,2})?)\s*(?:ETB|BIRR|ብር)",
        text,
        flags=re.IGNORECASE,
    )
    for g1, g2 in etb_any:
        v = _parse_amount_token(g1 or g2)
        if v is not None and abs(v - expected_amount) <= 0.01:
            return True
    return False


def _receipt_date_is_fresh(text: str) -> bool:
    try:
        max_age_hours = float(os.environ.get("MAX_RECEIPT_AGE_HOURS") or "12.0")
    except ValueError:
        max_age_hours = 12.0
    if max_age_hours <= 0 or not text:
        return True
    now = datetime.datetime.now()
    parsed_dts: List[datetime.datetime] = []
    dt_regex = re.compile(
        r"\b(?:(20\d{2})[-/](\d{1,2})[-/](\d{1,2})|(\d{1,2})[-/](\d{1,2})[-/](20\d{2}))(?:[T,\s]+(\d{1,2}):(\d{2})(?::(\d{2}))?(?:\s*(AM|PM))?)?",
        flags=re.IGNORECASE,
    )
    for m in dt_regex.finditer(text):
        try:
            if m.group(1):
                yr, mon, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
            else:
                d1, d2, yr = int(m.group(4)), int(m.group(5)), int(m.group(6))
                if d1 > 12:
                    day, mon = d1, d2
                elif d2 > 12:
                    mon, day = d1, d2
                else:
                    day, mon = d1, d2
            hr = int(m.group(7)) if m.group(7) is not None else 0
            mn = int(m.group(8)) if m.group(8) is not None else 0
            sc = int(m.group(9)) if m.group(9) is not None else 0
            ampm = (m.group(10) or "").upper()
            if ampm == "PM" and hr < 12:
                hr += 12
            elif ampm == "AM" and hr == 12:
                hr = 0
            parsed_dts.append(datetime.datetime(yr, mon, day, hr, mn, sc))
        except ValueError:
            pass
    if not parsed_dts:
        return True
    newest = max(parsed_dts)
    if newest > (now + datetime.timedelta(minutes=30)):
        return False
    if ((now - newest).total_seconds() / 3600.0) > max_age_hours:
        return False
    return True


def _build_lookup_urls(clean_tx: str, bank: str, receipt_url: str) -> List[str]:
    targets: List[str] = []
    if receipt_url and _is_allowed_receipt_url(receipt_url, allow_custom_api=False):
        targets.append(receipt_url)
    custom_api = (os.environ.get("TX_VERIFY_API_URL") or "").strip()
    if custom_api and clean_tx:
        sep = "&" if "?" in custom_api else "?"
        api_u = f"{custom_api}{sep}tx_id={urllib.parse.quote(clean_tx)}&bank={urllib.parse.quote(bank or 'CBE')}"
        if api_u not in targets:
            targets.append(api_u)
    provider = detect_receipt_provider(url=receipt_url, text=clean_tx, bank=bank)
    if clean_tx and (clean_tx.startswith("FT") or clean_tx.startswith("DL") or clean_tx.startswith("MB")):
        cbe_url = f"https://apps.cbe.com.et:100/?id={urllib.parse.quote(clean_tx)}"
        tb_url = f"https://transactioninfo.ethiotelecom.et/receipt/{urllib.parse.quote(clean_tx)}"
        if provider == "TELEBIRR" or clean_tx.startswith("DL"):
            if tb_url not in targets:
                targets.append(tb_url)
        elif provider == "CBE" or clean_tx.startswith("FT") or clean_tx.startswith("MB"):
            if cbe_url not in targets:
                targets.append(cbe_url)
    return targets


def _is_receipt_used_persistent(tx_id: str, proof_key: str = "", img_hash: str = "") -> bool:
    for key in {k for k in (tx_id, proof_key) if k}:
        if key in VERIFIED_RECEIPTS or is_receipt_used_db(key):
            return True
    if img_hash and img_hash in USED_IMAGE_HASHES:
        return True
    conn = _ensure_guard_db()
    try:
        keys = [k for k in (proof_key, tx_id) if k]
        if keys:
            placeholders = ",".join("?" for _ in keys)
            cur = conn.execute(
                f"SELECT 1 FROM used_receipts WHERE proof_key IN ({placeholders}) OR tx_id IN ({placeholders}) LIMIT 1",
                keys + keys,
            )
            if cur.fetchone():
                return True
        if img_hash:
            cur = conn.execute("SELECT 1 FROM used_image_hashes WHERE img_hash = ? LIMIT 1", (img_hash,))
            if cur.fetchone():
                return True
    finally:
        conn.close()
    return False


def _commit_receipt_persistent(
    proof_key: str, tx_id: str, user_id: str, bank: str, amount: float, img_hash: str = ""
) -> bool:
    now = time.time()
    conn = _ensure_guard_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        keys = [k for k in (proof_key, tx_id) if k]
        if keys:
            placeholders = ",".join("?" for _ in keys)
            row = conn.execute(
                f"SELECT 1 FROM used_receipts WHERE proof_key IN ({placeholders}) OR tx_id IN ({placeholders}) LIMIT 1",
                keys + keys,
            ).fetchone()
            if row:
                conn.execute("ROLLBACK")
                return False
        if img_hash:
            row = conn.execute("SELECT 1 FROM used_image_hashes WHERE img_hash = ? LIMIT 1", (img_hash,)).fetchone()
            if row:
                conn.execute("ROLLBACK")
                return False
        canonical = proof_key or tx_id
        conn.execute(
            "INSERT INTO used_receipts (proof_key, tx_id, user_id, bank, amount, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (canonical, tx_id or canonical, str(user_id), bank, float(amount), now),
        )
        if img_hash:
            conn.execute(
                "INSERT INTO used_image_hashes (img_hash, proof_key, user_id, created_at) VALUES (?, ?, ?, ?)",
                (img_hash, canonical, str(user_id), now),
            )
        conn.execute("COMMIT")
    except sqlite3.IntegrityError:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        return False
    finally:
        conn.close()
    _call_optional_security("mark_receipt_used_db", proof_key or tx_id, user_id=user_id, bank=bank, amount=amount)
    if tx_id and tx_id != proof_key:
        _call_optional_security("mark_receipt_used_db", tx_id, user_id=user_id, bank=bank, amount=amount)
    record = {
        "tx_id": tx_id,
        "proof_key": proof_key,
        "user_id": str(user_id),
        "bank": bank,
        "amount": float(amount),
        "ts": now,
    }
    if proof_key:
        VERIFIED_RECEIPTS[proof_key] = record
    if tx_id:
        VERIFIED_RECEIPTS[tx_id] = record
    if img_hash:
        USED_IMAGE_HASHES[img_hash] = {"proof_key": proof_key or tx_id, "user_id": str(user_id), "ts": now}
    return True



def _extract_all_readable_text(raw_bytes: bytes, content_type: str = "") -> Tuple[str, Optional[dict]]:
    text_clean, jdata = _extract_text_from_response(raw_bytes, content_type)
    if jdata is not None:
        return text_clean, jdata
    raw_str = raw_bytes.decode("utf-8", errors="ignore")
    # Also keep text inside <title>, <p>, <td>, <th>, <div>, <span>, <li>, <label> if stripped
    extra_bits = re.findall(r">([^<>{}]{2,200})<", raw_str)
    merged = (text_clean + " " + " ".join(html.unescape(x).strip() for x in extra_bits)).strip()
    return re.sub(r"\s+", " ", merged), None


def _verify_cbe_receipt_content(
    body_text: str, json_data: Optional[dict], clean_tx: str, expected_amount: float, bank: str, receipt_url: str = ""
) -> Tuple[bool, str, str]:
    """Dedicated verification logic for Commercial Bank of Ethiopia (CBE) receipts."""
    low = body_text.lower()
    neg_status_re = re.compile(
        r"\bstatus\s*[:\-]?\s*(?:failed|cancelled|canceled|reversed|rejected|declined|pending|unpaid)\b",
        flags=re.IGNORECASE,
    )
    not_found_phrases = (
        "not found",
        "no record",
        "does not exist",
        "invalid transaction",
        "invalid receipt",
        "transaction failed",
        "payment failed",
    )
    if neg_status_re.search(body_text) or any(p in low for p in not_found_phrases):
        return False, "የንግድ ባንክ (CBE) ክፍያ አልተረጋገጠም ወይም አልተሳካም።", clean_tx
    if json_data is not None:
        if json_data.get("verified") is False or str(json_data.get("status") or "").lower() in (
            "failed", "rejected", "cancelled", "reversed", "not_found"
        ):
            return False, "የንግድ ባንክ (CBE) ክፍያ አልተሳካም።", clean_tx
    page_tx_id = extract_transaction_id(body_text, "CBE")
    url_slug = ""
    if receipt_url:
        try:
            path_part = (urllib.parse.urlsplit(receipt_url).path or "").strip("/")
            if path_part:
                url_slug = re.sub(r"[^A-Z0-9]", "", path_part.split("/")[-1].upper())
        except Exception:
            url_slug = ""
    live_tx_id = page_tx_id or clean_tx or url_slug
    if clean_tx and page_tx_id and _canonical_proof_key(clean_tx) != _canonical_proof_key(page_tx_id):
        return False, "በ CBE ደረሰኙ ላይ ያለው የትራንዛክሽን ቁጥር ከተላከው ጋር አይመሳሰልም።", live_tx_id
    if not any(m in low for m in ("ft", "commercial bank of ethiopia", "cbe", "transferred", "credited", "receiver", "payer", "success", "etb", "birr")):
        return False, "የ CBE ደረሰኙ የተጠናቀቀ ክፍያ መሆኑን ማረጋገጥ አልተቻለም።", live_tx_id
    if not _receipt_date_is_fresh(body_text):
        return False, "ይህ የ CBE ደረሰኝ ጊዜው ያለፈበት የቆየ ደረሰኝ ነው። እባክዎ አዲስ ክፍያ ፈጽመው ይላኩ።", live_tx_id
    ok_acct, acct_msg = _verify_receiver_in_text(body_text, bank or "CBE", strict_require_presence=True)
    if not ok_acct:
        return False, acct_msg or "የ CBE ክፍያ ወደ ትክክለኛው ተቀባይ አካውንት አልገባም።", live_tx_id
    if not _amount_matches_text(body_text, expected_amount):
        return False, f"የተላከው የ CBE ብር መጠን ከተጠየቀው {expected_amount:g} ብር ጋር አይመሳሰልም።", live_tx_id
    return True, "OK", live_tx_id


def _verify_telebirr_receipt_content(
    body_text: str, json_data: Optional[dict], clean_tx: str, expected_amount: float, bank: str
) -> Tuple[bool, str, str]:
    """Dedicated verification logic for Telebirr (Ethio telecom) receipts."""
    low = body_text.lower()
    neg_status_re = re.compile(
        r"\bstatus\s*[:\-]?\s*(?:failed|cancelled|canceled|reversed|rejected|declined|pending|unpaid)\b",
        flags=re.IGNORECASE,
    )
    not_found_phrases = (
        "not found",
        "no record",
        "does not exist",
        "invalid transaction",
        "invalid receipt",
        "transaction failed",
        "payment failed",
    )
    if neg_status_re.search(body_text) or any(p in low for p in not_found_phrases):
        return False, "የቴሌብር (Telebirr) ክፍያ አልተረጋገጠም ወይም አልተሳካም።", clean_tx
    if json_data is not None:
        if json_data.get("verified") is False or str(json_data.get("status") or "").lower() in (
            "failed", "rejected", "cancelled", "reversed", "not_found"
        ):
            return False, "የቴሌብር (Telebirr) ክፍያ አልተሳካም።", clean_tx
    live_tx_id = extract_transaction_id(body_text, "TELEBIRR") or clean_tx
    if not live_tx_id:
        return False, "የቴሌብር ደረሰኝ የትራንዛክሽን ቁጥር (DL...) አልተገኘም።", clean_tx
    if clean_tx and _canonical_proof_key(clean_tx) != _canonical_proof_key(live_tx_id):
        return False, "በቴሌብር ደረሰኙ ላይ ያለው የትራንዛክሽን ቁጥር ከተላከው ጋር አይመሳሰልም።", live_tx_id
    if not any(m in low for m in ("telebirr", "ethiotelecom", "completed", "transaction", "settled", "paid", "etb", "birr")):
        return False, "የቴሌብር ደረሰኙ የተጠናቀቀ ክፍያ መሆኑን ማረጋገጥ አልተቻለም።", live_tx_id
    if not _receipt_date_is_fresh(body_text):
        return False, "ይህ የቴሌብር ደረሰኝ ጊዜው ያለፈበት የቆየ ደረሰኝ ነው። እባክዎ አዲስ ክፍያ ፈጽመው ይላኩ።", live_tx_id
    ok_acct, acct_msg = _verify_receiver_in_text(body_text, bank or "TELEBIRR", strict_require_presence=True)
    if not ok_acct:
        return False, acct_msg or "የቴሌብር ክፍያ ወደ ትክክለኛው ተቀባይ አካውንት/ስም አልገባም።", live_tx_id
    if not _amount_matches_text(body_text, expected_amount):
        return False, f"የተላከው የቴሌብር ብር መጠን ከተጠየቀው {expected_amount:g} ብር ጋር አይመሳሰልም።", live_tx_id
    return True, "OK", live_tx_id


def verify_receipt_with_retry(
    tx_id: str,
    bank: str,
    receipt_url: str = "",
    combined_text: str = "",
    expected_amount: float = 0.0,
    max_wait_sec: float = 60.0,
    on_progress: Optional[Callable[[str], None]] = None,
) -> Tuple[bool, str, bool, str]:
    clean_tx = (tx_id or "").strip().upper()
    url_to_check = (receipt_url or "").strip()
    if expected_amount <= 0:
        return False, "የክፍያ መጠን ትክክል አይደለም።", False, clean_tx
    if not url_to_check:
        return False, "የደረሰኝ ሊንክ አልተገኘም። እባክዎ የክፍያ ደረሰኝ ሊንኩን ይላኩ።", False, clean_tx
    if not _is_allowed_receipt_url(url_to_check, allow_custom_api=False):
        return False, "የተላከው የደረሰኝ ሊንክ ትክክል አይደለም። እባክዎ ኦፊሴላዊ የደረሰኝ ሊንክ ይላኩ።", False, clean_tx
    if not clean_tx:
        clean_tx = extract_transaction_id(url_to_check, bank)
    provider = detect_receipt_provider(url=url_to_check, text=f"{combined_text} {clean_tx}", bank=bank)
    targets = _build_lookup_urls(clean_tx, bank, url_to_check)
    if not targets:
        return False, "የደረሰኝ ሊንኩን ማረጋገጥ አልተቻለም። እባክዎ ደግመው ይሞክሩ።", False, clean_tx

    if callable(on_progress):
        try:
            on_progress("⏳ ደረሰኙን ቬሪፋይ እያደረኩ ነው... እባክዎ ትንሽ ይጠብቁ፣ ሊንኩን ከፍቶ በመመርመር ላይ ነው።")
        except Exception:
            pass

    wait_budget = max(15.0, min(float(max_wait_sec or 60.0), 180.0))
    deadline = time.monotonic() + wait_budget
    last_reason = "ደረሰኙን ማረጋገጥ አልተቻለም። እባክዎ ትክክለኛ እና ያልተቀየረ ደረሰኝ ይላኩ።"
    spa_shell_detected = False
    attempt = 0

    while True:
        attempt += 1
        transient_seen = False
        for target in targets:
            try:
                code, raw_bytes, ctype = _fetch_safe_url(target, timeout=12.0)
                if code != 200 or not raw_bytes:
                    transient_seen = True
                    last_reason = f"የደረሰኝ ገጹ HTTP {code} መለሰ (በድጋሚ በመሞከር ላይ)።"
                    continue
                fetched_text, json_data = _extract_all_readable_text(raw_bytes, ctype)
                fetched_clean = (fetched_text or "").strip()
                has_meaningful_fetched = any(
                    k in fetched_clean.lower()
                    for k in ("payer", "receiver", "amount", "transferred", "telebirr", "cbe", "ft", "dl", "etb", "birr", "reference")
                )
                if not fetched_clean or not has_meaningful_fetched:
                    spa_shell_detected = True
                    transient_seen = True
                    last_reason = (
                        "ሊንኩ ተከፍቷል፤ ነገር ግን ከባንክ/ቴሌብር ገጹ የተሟላ የደረሰኝ መረጃ ማንበብ አልተቻለም። "
                        "ደረሰኙ ትክክለኛ መሆኑ ሳይረጋገጥ ባላንስ አይጨመርም።"
                    )
                    continue
                if json_data is not None and str(json_data.get("status") or "").strip().lower() == "pending":
                    transient_seen = True
                    last_reason = "ክፍያው በመጠባበቅ ላይ (ፔንዲንግ) ነው — በድጋሚ በመመርመር ላይ።"
                    continue
                target_provider = detect_receipt_provider(url=target, text=fetched_clean, bank=bank)
                effective_provider = provider if provider != "UNKNOWN" else target_provider
                if effective_provider == "TELEBIRR":
                    ok_p, msg_p, live_id = _verify_telebirr_receipt_content(
                        fetched_clean, json_data, clean_tx, expected_amount, bank
                    )
                else:
                    ok_p, msg_p, live_id = _verify_cbe_receipt_content(
                        fetched_clean, json_data, clean_tx, expected_amount, bank, receipt_url=url_to_check
                    )
                if ok_p:
                    return True, "OK", False, live_id
                return False, msg_p, False, live_id
            except urllib.error.HTTPError as e:
                if getattr(e, "code", 500) == 404:
                    return False, "ይህ ደረሰኝ በሲስተም አልተገኘም።", False, clean_tx
                transient_seen = True
                last_reason = f"የደረሰኝ ገጹን መክፈት አልተቻለም (HTTP {getattr(e, 'code', 'error')}) — በድጋሚ በመሞከር ላይ።"
            except (urllib.error.URLError, TimeoutError, socket.timeout, OSError):
                transient_seen = True
                last_reason = "የደረሰኝ ገጹ ከሰርቨር ጋር በመገናኘት ላይ ነው (ጊዜ ወሰደ) — በትዕግስት በድጋሚ በመሞከር ላይ።"
            except ValueError:
                return False, "የተላከው የደረሰኝ ሊንክ ትክክል አይደለም።", False, clean_tx
            except Exception:
                transient_seen = True
                last_reason = "የደረሰኝ ማረጋገጫ ሂደት በመካሄድ ላይ ነው — በድጋሚ በመሞከር ላይ።"

        now = time.monotonic()
        if now >= deadline:
            break
        if not transient_seen and attempt >= 2:
            break
        time.sleep(min(5.0, max(0.5, deadline - now)))

    if spa_shell_detected and last_reason == "ደረሰኙን ማረጋገጥ አልተቻለም። እባክዎ ትክክለኛ እና ያልተቀየረ ደረሰኝ ይላኩ።":
        last_reason = (
            "የደረሰኝ ገጹ ሙሉ መረጃ ስላልሰጠ ወይም ሊንኩ የተቀየረ/ያልተረጋገጠ ስለሆነ ክፍያው አልጸደቀም።"
        )
    return False, last_reason, False, clean_tx


def is_valid_full_receipt_text(raw_text: str) -> bool:
    if not raw_text or not isinstance(raw_text, str):
        return False
    return bool(extract_receipt_url(raw_text.strip()))


def _extract_net_amount_from_text(text_blob: str, fallback_amount: float) -> float:
    def _num(pat):
        m = re.search(pat, text_blob or "", flags=re.IGNORECASE)
        if not m:
            return None
        try:
            return float(m.group(1).replace(",", "").strip())
        except Exception:
            return None

    total_paid = _num(
        r"(?:total\s*(?:paid|amount)|settled\s*amount|total\s*debited|ጠቅላላ\s*(?:የተከፈለ|መጠን))\s*[:\-]?\s*([0-9]+(?:,[0-9]{3})*(?:\.[0-9]{1,2})?)"
    )
    service_charge = _num(
        r"(?:service\s*(?:fee|charge)|transaction\s*fee|vat|ሰርቪስ\s*ቻርጅ|ቻርጅ)\s*[:\-]?\s*([0-9]+(?:,[0-9]{3})*(?:\.[0-9]{1,2})?)"
    )
    net_amount = _num(
        r"(?:transaction\s*amount|credited\s*amount|transferred\s*amount|amount|የተላከ\s*መጠን|መጠን)\s*[:\-]?\s*([0-9]+(?:,[0-9]{3})*(?:\.[0-9]{1,2})?)"
    )
    if total_paid is not None and service_charge is not None and net_amount is None:
        net_amount = round(total_paid - service_charge, 2)
    elif net_amount is not None and service_charge is not None and total_paid is None:
        total_paid = round(net_amount + service_charge, 2)
    elif total_paid is not None and net_amount is not None and service_charge is None:
        service_charge = round(max(0.0, total_paid - net_amount), 2)
    if net_amount is not None and net_amount > 0:
        return round(net_amount, 2)
    return round(float(fallback_amount), 2)


def calculate_deposit_bonus(net_amount: float) -> Tuple[float, float]:
    base = round(float(net_amount), 2)
    bonus = round(base * DEPOSIT_BONUS_RATE, 2) if base >= DEPOSIT_BONUS_MIN_ETB else 0.0
    return bonus, round(base + bonus, 2)


def build_full_text_deposit_guide(bank: str, amount: float) -> str:
    acct = (PAYMENT_ACCOUNTS or {}).get(bank) or {}
    acct_no = acct.get("account_number") or ""
    acct_name = acct.get("account_name") or "እንያቸው አመርጋ (Enyachew Amerga)"
    src_label = "CBE" if (bank or "").upper() == "CBE" else "Telebirr"
    bonus_line = (
        f"🎁 200 ብር እና ከዚያ በላይ ስለሚያስገቡ +10% ({round(amount * 0.10, 2):g} ብር) ቦነስ ይጨመርልዎታል!"
        if amount >= DEPOSIT_BONUS_MIN_ETB
        else "💡 ማሳሰቢያ፡ 200 ብር እና ከዚያ በላይ ዲፖዚት ሲያደርጉ 10% ቦነስ ያገኛሉ (ለምሳሌ 200 ብር = +20 ብር፣ 500 ብር = +50 ብር)!"
    )
    return (
        f"✅ {amount:g} ብር — {src_label}\n"
        f"👤 ተቀባይ፡ {acct_name}\n"
        f"🔢 አካውንት፡ {acct_no}\n"
        f"{bonus_line}\n\n"
        f"መመሪያ፡\n"
        f"1. ብሩን ከላኩ በኋላ የደረሰዎትን የ {src_label} ደረሰኝ ሊንክ (https://...) ኮፒ ያድርጉ።\n"
        f"2. የደረሰኝ ሊንኩን (https://...) ብቻ እዚህ ፔስት (paste) አድርገው ይላኩ።"
    )


class DepositController:
    def __init__(
        self,
        credit_callback: Optional[Callable[..., Any]] = None,
        notify_admin_fn: Optional[Callable[..., Any]] = None,
        status_callback: Optional[Callable[..., Any]] = None,
        **kwargs,
    ):
        self.credit_callback = credit_callback
        self.notify_admin_fn = notify_admin_fn
        self.status_callback = status_callback or kwargs.get("on_status") or kwargs.get("on_progress")

    def _invoke_credit(self, cb: Optional[Callable[..., Any]], user_id: Any, amount: float, tx_id: str, bank: str):
        if not callable(cb):
            return
        try:
            sig = inspect.signature(cb)
            params = list(sig.parameters.values())
            if len(params) == 2:
                cb(user_id, amount)
            elif len(params) == 3:
                cb(user_id, amount, tx_id)
            else:
                cb(user_id, amount, tx_id, bank)
        except Exception:
            cb(user_id, amount)

    def _send_fraud_to_admin(
        self,
        user_id: Any,
        bank: str,
        amount: float,
        reason: str,
        raw_text: str = "",
        tx_id: str = "",
        receipt_url: str = "",
        username: str = "",
    ):
        _call_optional_security(
            "log_security_event",
            user_id,
            "deposit_fraud_forwarded_to_admin",
            f"tx={tx_id} bank={bank} reason={reason} raw={raw_text[:200]}",
            username=username,
        )
        if callable(self.notify_admin_fn):
            try:
                sig = inspect.signature(self.notify_admin_fn)
                kw = {
                    "user_id": str(user_id),
                    "bank": bank,
                    "amount": float(amount or 0.0),
                    "reason": f"{reason}\n👉 እርምጃ: ባላንስ አልተጨመረም፤ ሪጀክት (Reject) ወይም ተጠቃሚውን ለማስወገድ/ለመጠበቅ አድሚኑ ይወስናል።",
                    "raw_text": raw_text,
                    "tx_id": tx_id,
                    "receipt_url": receipt_url,
                }
                filtered = {k: v for k, v in kw.items() if k in sig.parameters}
                self.notify_admin_fn(**filtered)
            except Exception:
                pass

    def verify_and_commit_deposit(
        self,
        user_id: Any,
        amount: float = 0.0,
        bank: str = "CBE",
        text: str = "",
        image_bytes: Optional[bytes] = None,
        username: str = "",
        credit_callback: Optional[Callable[..., Any]] = None,
        max_wait_sec: float = 8.0,
        **kwargs,
    ) -> Tuple[bool, str, bool]:
        if amount <= 0 and "expected_amount" in kwargs:
            amount = float(kwargs["expected_amount"])
        if not text:
            text = str(kwargs.get("receipt_text") or kwargs.get("caption") or "")
        cb = credit_callback or kwargs.get("commit_fn") or kwargs.get("on_verified") or self.credit_callback
        raw_submitted = (text or "").strip()
        if (
            image_bytes
            or kwargs.get("img_bytes")
            or kwargs.get("raw_img_bytes")
            or kwargs.get("tg_photo_fid")
            or kwargs.get("screenshot_name")
        ):
            reason = "እባክዎ የደረሰኝ ሊንኩን ብቻ ይላኩ።"
            self._send_fraud_to_admin(
                user_id=user_id,
                bank=bank,
                amount=amount,
                reason=reason,
                raw_text=raw_submitted or "[Photo/Document Sent]",
                username=username,
            )
            return False, reason, False
        try:
            expected_amount = float(amount)
        except (TypeError, ValueError):
            reason = "የክፍያ መጠን ትክክል አይደለም።"
            self._send_fraud_to_admin(
                user_id=user_id, bank=bank, amount=0.0, reason=reason, raw_text=raw_submitted, username=username
            )
            return False, reason, False
        if expected_amount <= 0:
            reason = "የክፍያ መጠን ትክክል አይደለም።"
            self._send_fraud_to_admin(
                user_id=user_id,
                bank=bank,
                amount=expected_amount,
                reason=reason,
                raw_text=raw_submitted,
                username=username,
            )
            return False, reason, False
        img_hash = ""
        combined_text = raw_submitted
        raw_urls = re.findall(r"https?://[^\s<>]+", combined_text, flags=re.IGNORECASE)
        receipt_url = extract_receipt_url(combined_text)
        if not receipt_url:
            reason = (
                f"ትክክለኛ የደረሰኝ ሊንክ አልተገኘም። እባክዎ የ CBE ወይም Telebirr ደረሰኝ ሊንኩን ይላኩ።"
                if not raw_urls
                else f"የተላከው የደረሰኝ ሊንክ ትክክል አይደለም። እርዳታ ከፈለጉ @{ADMIN_USERNAME} ያነጋግሩ።"
            )
            self._send_fraud_to_admin(
                user_id=user_id,
                bank=bank,
                amount=expected_amount,
                reason=reason,
                raw_text=combined_text,
                receipt_url=raw_urls[0] if raw_urls else "",
                username=username,
            )
            return False, reason, False
        tx_id = extract_transaction_id(combined_text, bank)
        proof_key = _canonical_proof_key(tx_id) or (
            hashlib.sha256(receipt_url.encode("utf-8")).hexdigest()[:24] if receipt_url else ""
        )
        user_key = f"user:{user_id}"
        proof_lock_key = f"proof:{proof_key}" if proof_key else ""
        img_lock_key = f"img:{img_hash}" if img_hash else ""
        with DEPOSIT_LOCK:
            if (
                user_key in PENDING_DEPOSITS
                or (proof_lock_key and proof_lock_key in PENDING_DEPOSITS)
                or (img_lock_key and img_lock_key in PENDING_DEPOSITS)
            ):
                return (
                    False,
                    "⏳ ፔንዲንግ ላይ ነው — የቀደመው ደረሰኝዎ በመረጋገጥ ላይ ነው። እባክዎ ትንሽ ይጠብቁ።",
                    False,
                )
            if _is_receipt_used_persistent(tx_id, proof_key, img_hash):
                reason = "ይህ ደረሰኝ ቀድሞ ጥቅም ላይ ውሏል።"
                self._send_fraud_to_admin(
                    user_id=user_id,
                    bank=bank,
                    amount=expected_amount,
                    reason=reason,
                    raw_text=combined_text,
                    tx_id=tx_id,
                    receipt_url=receipt_url,
                    username=username,
                )
                return False, reason, False
            pending_entry = {"user_id": str(user_id), "proof_key": proof_key, "ts": time.time()}
            PENDING_DEPOSITS[user_key] = pending_entry
            if proof_lock_key:
                PENDING_DEPOSITS[proof_lock_key] = pending_entry
            if img_lock_key:
                PENDING_DEPOSITS[img_lock_key] = pending_entry
        try:
            prog_cb = kwargs.get("on_progress") or kwargs.get("status_callback") or self.status_callback
            def _emit_status(msg: str):
                if callable(prog_cb):
                    try:
                        sig = inspect.signature(prog_cb)
                        if len(sig.parameters) >= 2:
                            prog_cb(user_id, msg)
                        else:
                            prog_cb(msg)
                    except Exception:
                        pass

            effective_wait = max(float(max_wait_sec or 60.0), 45.0)
            ok, reason, _should_warn, verified_tx_id = verify_receipt_with_retry(
                tx_id=tx_id,
                bank=bank,
                receipt_url=receipt_url,
                combined_text=combined_text,
                expected_amount=expected_amount,
                max_wait_sec=effective_wait,
                on_progress=_emit_status,
            )
            if not ok:
                self._send_fraud_to_admin(
                    user_id=user_id,
                    bank=bank,
                    amount=expected_amount,
                    reason=reason,
                    raw_text=combined_text,
                    tx_id=verified_tx_id or tx_id,
                    receipt_url=receipt_url,
                    username=username,
                )
                return False, reason, False
            final_tx_id = (verified_tx_id or tx_id).strip().upper()
            final_proof_key = _canonical_proof_key(final_tx_id) or proof_key
            with DEPOSIT_LOCK:
                if _is_receipt_used_persistent(final_tx_id, final_proof_key, img_hash):
                    dup_reason = "ይህ ደረሰኝ ቀድሞ ጥቅም ላይ ውሏል።"
                    self._send_fraud_to_admin(
                        user_id=user_id,
                        bank=bank,
                        amount=expected_amount,
                        reason=dup_reason,
                        raw_text=combined_text,
                        tx_id=final_tx_id,
                        receipt_url=receipt_url,
                        username=username,
                    )
                    return False, dup_reason, False
                committed = _commit_receipt_persistent(
                    proof_key=final_proof_key or final_tx_id,
                    tx_id=final_tx_id or final_proof_key,
                    user_id=str(user_id),
                    bank=bank,
                    amount=expected_amount,
                    img_hash=img_hash,
                )
                if not committed:
                    dup_reason = "ይህ ደረሰኝ ቀድሞ ጥቅም ላይ ውሏል።"
                    self._send_fraud_to_admin(
                        user_id=user_id,
                        bank=bank,
                        amount=expected_amount,
                        reason=dup_reason,
                        raw_text=combined_text,
                        tx_id=final_tx_id,
                        receipt_url=receipt_url,
                        username=username,
                    )
                    return False, dup_reason, False
            net_credited = round(float(expected_amount), 2)
            bonus_etb, total_credited = calculate_deposit_bonus(net_credited)
            self._invoke_credit(cb, user_id, total_credited, final_tx_id or final_proof_key, bank)
            tx_label = final_tx_id or final_proof_key
            if bonus_etb > 0:
                return (
                    True,
                    f"✅ ስኬታማ! {net_credited:g} ብር ክፍያዎ ተረጋግጧል! +{bonus_etb:g} ብር (10% ቦነስ) ተጨምሮ በድምሩ {total_credited:g} ብር ወደ ባላንስዎ ገብቷል።\n🧾 ትራንዛክሽን ቁጥር: {tx_label}",
                    False,
                )
            return (
                True,
                f"✅ ስኬታማ! {total_credited:g} ብር ክፍያዎ በተሳካ ሁኔታ ተረጋግጦ ወደ ባላንስዎ ገብቷል!\n🧾 ትራንዛክሽን ቁጥር: {tx_label}",
                False,
            )
        finally:
            with DEPOSIT_LOCK:
                PENDING_DEPOSITS.pop(user_key, None)
                if proof_lock_key:
                    PENDING_DEPOSITS.pop(proof_lock_key, None)
                if img_lock_key:
                    PENDING_DEPOSITS.pop(img_lock_key, None)


DepositManager = DepositController
