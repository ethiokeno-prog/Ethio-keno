import hashlib
import re
import time
from typing import Callable, Dict, Optional, Tuple

from config import MAX_DEPOSIT_ETB, MIN_DEPOSIT_ETB, PAYMENT_ACCOUNTS
from security import (
    check_deposit_rate_limit,
    get_fraud_status_db,
    is_receipt_used_db,
    record_fraud_strike_db,
)

DEPOSIT_LOCK = __import__("threading").RLock()
PENDING_DEPOSITS: Dict[str, dict] = {}
USED_IMAGE_HASHES: set = set()
VERIFIED_RECEIPTS: set = set()

OFFICIAL_RECEIPT_DOMAINS = (
    "transactioninfo.ethiotelecom.et",
    "ethiotelecom.et",
    "telebirr",
    "cbe.com.et",
    "apps.cbe.com.et",
    "commercialbankethiopia",
)

ALLOWED_RECIPIENT_TOKENS = (
    "enyachew amerga",
    "enyachew",
    "እንያቸው አሜርጋ",
    "እንያቸው",
)


def extract_receipt_url(text: str) -> str:
    if not text:
        return ""
    match = re.search(r"https?://[^\s<>'\"]+", text, re.IGNORECASE)
    return match.group(0).strip().rstrip(".,;)") if match else ""


def extract_transaction_id(text: str, bank: str = "") -> str:
    if not text:
        return ""
    url = extract_receipt_url(text)
    if url:
        q_match = re.search(r"[?&](?:id|tx|txid|trx|ref|reference)=([A-Za-z0-9_-]{6,32})", url, re.IGNORECASE)
        if q_match:
            return q_match.group(1).upper()
        path_match = re.search(r"/([A-Z0-9]{8,24})(?:[/?#]|$)", url, re.IGNORECASE)
        if path_match:
            return path_match.group(1).upper()

    ft_match = re.search(r"\b(FT[A-Z0-9]{8,16})\b", text, re.IGNORECASE)
    if ft_match:
        return ft_match.group(1).upper()

    id_match = re.search(
        r"(?:transaction\s*(?:id|no|number)|receipt\s*(?:no|number)|ref(?:erence)?\s*(?:no|id)?|የክፍያ\s*ቁጥር)\s*[:#\-]?\s*([A-Z0-9]{7,24})",
        text,
        re.IGNORECASE,
    )
    if id_match:
        return id_match.group(1).upper()

    token_match = re.search(r"\b([A-Z0-9]{9,18})\b", text.upper())
    if token_match:
        cand = token_match.group(1)
        if not cand.isdigit() or len(cand) >= 10:
            return cand
    return ""


def parse_amounts_from_text(text: str) -> Tuple[Optional[float], Optional[float], Optional[float]]:
    def _extract_num(pattern: str) -> Optional[float]:
        m = re.search(pattern, text or "", re.IGNORECASE)
        if not m:
            return None
        try:
            return float(m.group(1).replace(",", "").strip())
        except ValueError:
            return None

    total_paid = _extract_num(
        r"(?:total\s*(?:paid|amount|debited)|settled\s*amount|ጠቅላላ\s*(?:የተከፈለ|መጠን))\s*[:\-]?\s*([0-9]{1,7}(?:,[0-9]{3})*(?:\.[0-9]{1,2})?)"
    )
    service_charge = _extract_num(
        r"(?:service\s*(?:fee|charge)|transaction\s*fee|vat|ሰርቪስ\s*ቻርጅ|ቻርጅ)\s*[:\-]?\s*([0-9]{1,7}(?:,[0-9]{3})*(?:\.[0-9]{1,2})?)"
    )
    net_amt = _extract_num(
        r"(?:transaction\s*amount|credited\s*amount|transferred\s*amount|amount|የተላከ\s*መጠን|መጠን)\s*[:\-]?\s*([0-9]{1,7}(?:,[0-9]{3})*(?:\.[0-9]{1,2})?)"
    )

    if total_paid is not None and service_charge is not None and net_amt is None:
        net_amt = round(total_paid - service_charge, 2)
    elif net_amt is not None and service_charge is not None and total_paid is None:
        total_paid = round(net_amt + service_charge, 2)
    elif total_paid is not None and net_amt is not None and service_charge is None:
        service_charge = round(max(0.0, total_paid - net_amt), 2)

    return net_amt, service_charge, total_paid


def is_official_receipt_url(url: str) -> bool:
    if not url:
        return False
    low = url.lower()
    return any(domain in low for domain in OFFICIAL_RECEIPT_DOMAINS)


def has_expected_recipient(text: str) -> bool:
    low = (text or "").lower()
    return any(tok in low for tok in ALLOWED_RECIPIENT_TOKENS)


def is_receipt_expired(text: str, max_age_seconds: int = 86400) -> bool:
    date_match = re.search(r"\b(20\d{2}-\d{2}-\d{2}|\d{2}/\d{2}/20\d{2})\b", text or "")
    if not date_match:
        return False
    raw_d = date_match.group(1)
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            parsed = time.strptime(raw_d, fmt)
            ts = time.mktime(parsed)
            if (time.time() - ts) > max_age_seconds:
                return True
        except Exception:
            continue
    return False


def calculate_deposit_bonus(net_amount: float) -> float:
    amt = round(float(net_amount), 2)
    if amt >= 200.0:
        return round(amt * 0.10, 2)
    return 0.0


class DepositController:
    def __init__(self, notify_admin_fn: Optional[Callable] = None) -> None:
        self.notify_admin_fn = notify_admin_fn

    def verify_and_commit_deposit(
        self,
        user_id: str,
        amount: float,
        bank: str,
        text: str,
        username: str = "",
        credit_callback: Optional[Callable] = None,
    ) -> Tuple[bool, str, bool]:
        uid = str(user_id)
        _, banned = get_fraud_status_db(uid)
        if banned:
            return False, "በተደጋጋሚ የማጭበርበር ሙከራ በማድረግዎ ከቦቱ ታግደዋል።", False

        if not check_deposit_rate_limit(uid):
            return False, "በአጭር ጊዜ ውስጥ ብዙ የዲፖዚት ሙከራ አድርገዋል። እባክዎ ትንሽ ቆይተው ይሞክሩ።", False

        clean_text = (text or "").strip()
        if not clean_text or len(clean_text) < 25:
            return False, "እባክዎ ሙሉውን የቴሌብር ወይም የንግድ ባንክ SMS ከሊንኩ (https://...) ጋር ያስገቡ።", False

        receipt_url = extract_receipt_url(clean_text)
        if not receipt_url:
            strike_cnt, is_ban = record_fraud_strike_db(uid, "Missing official receipt URL in SMS")
            return (
                False,
                "የደረሰኝ ሊንክ (https://...) አልተገኘም። ሙሉውን የክፍያ SMS ከሊንኩ ጋር ይላኩ።",
                True,
            )

        if not is_official_receipt_url(receipt_url):
            strike_cnt, is_ban = record_fraud_strike_db(uid, f"Unofficial receipt URL: {receipt_url}")
            return (
                False,
                "ያልተፈቀደ ወይም የሐሰት የደረሰኝ ሊንክ ተልኳል። ኦፊሴላዊውን የቴሌብር/CBE ሊንክ ብቻ ይጠቀሙ።",
                True,
            )

        if is_receipt_expired(clean_text):
            record_fraud_strike_db(uid, "Expired / old receipt date")
            return False, "የቆየ ወይም ያለፈበት ደረሰኝ አይቀበልም።", True

        if not has_expected_recipient(clean_text):
            acct = PAYMENT_ACCOUNTS.get(bank) or PAYMENT_ACCOUNTS.get("Telebirr") or {}
            expected_name = acct.get("account_name", "Enyachew Amerga")
            record_fraud_strike_db(uid, f"Recipient mismatch (expected {expected_name})")
            return (
                False,
                f"ክፍያው የተላከው ለትክክለኛው ተቀባይ ({expected_name}) አይደለም።",
                True,
            )

        tx_id = extract_transaction_id(clean_text, bank)
        proof_key = tx_id or hashlib.sha256(clean_text.encode("utf-8")).hexdigest()[:16].upper()

        with DEPOSIT_LOCK:
            if proof_key in VERIFIED_RECEIPTS or is_receipt_used_db(proof_key):
                record_fraud_strike_db(uid, f"Duplicate receipt reuse: {proof_key}")
                return False, f"ይህ ደረሰኝ ({proof_key}) ከዚህ በፊት ጥቅም ላይ ውሏል።", True

            parsed_net, _, _ = parse_amounts_from_text(clean_text)
            effective_net = round(float(parsed_net if parsed_net and parsed_net > 0 else amount), 2)

            if effective_net < MIN_DEPOSIT_ETB or effective_net > MAX_DEPOSIT_ETB:
                return (
                    False,
                    f"የዲፖዚት መጠን ከ{MIN_DEPOSIT_ETB:.0f} ETB እስከ {MAX_DEPOSIT_ETB:.0f} ETB መሆን አለበት።",
                    False,
                )

            bonus_etb = calculate_deposit_bonus(effective_net)
            total_credit = round(effective_net + bonus_etb, 2)

            VERIFIED_RECEIPTS.add(proof_key)
            PENDING_DEPOSITS[proof_key] = {
                "user_id": uid,
                "username": username,
                "bank": bank,
                "net_amount": effective_net,
                "bonus_amount": bonus_etb,
                "total_credited": total_credit,
                "receipt_url": receipt_url,
                "verified_at": time.time(),
            }

            if credit_callback:
                credit_callback(uid, total_credit, proof_key, bank)

            if bonus_etb > 0:
                msg = (
                    f"ዲፖዚት ተረጋግጧል! የተጣራ ገቢ: {effective_net:.2f} ETB + 10% ቦነስ: "
                    f"+{bonus_etb:.2f} ETB = ጠቅላላ +{total_credit:.2f} ETB ተጨምሯል።"
                )
            else:
                msg = f"ዲፖዚት ተረጋግጧል! +{total_credit:.2f} ETB ወደ ባላንስዎ ተጨምሯል።"
            return True, msg, False
