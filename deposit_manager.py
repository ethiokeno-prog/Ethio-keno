import hashlib
import io
import re
import ssl
import threading
import time
import urllib.parse
import urllib.request
from typing import Callable, Dict, List, Optional, Tuple

from config import (
    ADMIN_USERNAME,
    MAX_DEPOSIT_ETB,
    MIN_DEPOSIT_ETB,
    PAYMENT_ACCOUNTS,
)
from payment_validator import PaymentValidator
from security import (
    check_deposit_rate_limit,
    compute_perceptual_hash,
    find_similar_image_db,
    get_fraud_status_db,
    inspect_screenshot_authenticity,
    is_receipt_used_db,
    log_security_event,
    record_fraud_strike_db,
    record_verified_deposit_db,
    scan_qr_from_image_bytes,
)

DEPOSIT_LOCK = threading.RLock()
PAYMENT_VALIDATOR = PaymentValidator()
VERIFIED_RECEIPTS: Dict[str, dict] = {}
USED_IMAGE_HASHES: Dict[str, dict] = {}
PENDING_DEPOSITS: List[dict] = []


def extract_receipt_url(raw_text: str) -> str:
    m = re.search(r"https?://\S+", raw_text or "")
    if not m:
        return ""
    return m.group(0).strip().rstrip('.,;"\'<>')


def extract_transaction_id(raw_text: str, bank: str) -> str:
    txt = (raw_text or "").strip()
    if not txt:
        return ""
    up = txt.upper()

    standalone_long_digits = re.findall(r"\d{17,22}", up)
    if standalone_long_digits:
        return standalone_long_digits[0]

    ft_matches = re.findall(r"FT[A-Z0-9]{8,14}", up)
    if ft_matches:
        return ft_matches[0]

    ft_loose = re.findall(r"FT[\s:_-]*([A-Z0-9]{8,14})", up)
    if ft_loose:
        clean_ft = "FT" + re.sub(r"[^A-Z0-9]", "", ft_loose[0])
        if 10 <= len(clean_ft) <= 16:
            return clean_ft

    url_id = re.search(r"(?:receipt|id|trx|txnid|ref)[=/:\s]+([A-Z0-9]{8,16})", txt, re.IGNORECASE)
    if url_id:
        return url_id.group(1).upper()

    tb_matches = re.findall(r"[A-Z0-9]{8,16}", up)
    for tok in tb_matches:
        if any(c.isalpha() for c in tok) and any(c.isdigit() for c in tok):
            if not tok.startswith("1000") and not tok.startswith("09"):
                return tok

    stripped_tok = re.sub(r"[^A-Z0-9]", "", up)
    if 8 <= len(stripped_tok) <= 22:
        return stripped_tok
    return ""


def _check_amount_and_owner_in_text(text_blob: str, bank: str, expected_amount: float) -> Tuple[bool, str]:
    acct_info = PAYMENT_ACCOUNTS[bank]
    expected_acct = acct_info["account_number"]
    owner_tokens = [t.lower() for t in acct_info["account_name"].split() if len(t) >= 3]
    low = (text_blob or "").lower()

    acct_or_name_ok = (
        (expected_acct in text_blob)
        or (expected_acct[-4:] in text_blob and any(tok in low for tok in owner_tokens))
        or any(tok in low for tok in owner_tokens)
    )
    if not acct_or_name_ok:
        return False, f"የተቀባዩ ስም ወይም አካውንት ({acct_info['account_name']} / {expected_acct}) በደረሰኙ ላይ አልተረጋገጠም።"

    amt_candidates = [
        f"{expected_amount:.2f}",
        f"{expected_amount:,.2f}",
        f"{int(expected_amount)}.00" if expected_amount.is_integer() else "",
        f"{int(expected_amount)} etb" if expected_amount.is_integer() else "",
        f"etb {expected_amount:.2f}",
        f"etb {int(expected_amount)}" if expected_amount.is_integer() else "",
        f"{expected_amount:g} etb",
    ]
    if not any(a and a in low for a in amt_candidates):
        return False, f"የክፍያ መጠኑ ከ{expected_amount:.2f} ETB ጋር አይመሳሰልም።"

    return True, "OK"


def _extract_text_from_pdf_bytes(pdf_bytes: bytes) -> str:
    if not pdf_bytes:
        return ""
    try:
        import pypdf

        reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
        pages = [p.extract_text() or "" for p in reader.pages]
        joined = " ".join(pages)
        if len(joined.strip()) >= 20:
            return joined
    except Exception:
        pass
    streams = re.findall(rb"\(([^()\]{2,120})\)", pdf_bytes)
    parts = []
    for s in streams:
        try:
            parts.append(s.decode("latin-1", errors="ignore"))
        except Exception:
            pass
    return " ".join(parts)


def _query_bank_receipt_endpoints(bank: str, tx_valid: str, receipt_url: str = "") -> Tuple[bool, str, str]:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    urls_to_try = []
    if receipt_url:
        urls_to_try.append(receipt_url)
    if bank == "CBE" and tx_valid:
        urls_to_try.extend([
            f"https://apps.cbe.com.et:100/?id={urllib.parse.quote(tx_valid)}",
            f"https://apps.cbe.com.et/?id={urllib.parse.quote(tx_valid)}",
            f"https://www.cbe.com.et/?id={urllib.parse.quote(tx_valid)}",
        ])
    elif bank == "Telebirr" and tx_valid:
        urls_to_try.extend([
            f"https://transactioninfo.ethiotelecom.et/receipt/{urllib.parse.quote(tx_valid)}",
            f"https://transactioninfo.ethiotelecom.et/receipt/{urllib.parse.quote(tx_valid)}/",
        ])

    headers_list = [
        {
            "User-Agent": "Mozilla/5.0 (Linux; Android 13; SM-G998B) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9,am;q=0.8",
        },
        {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Accept": "*/*",
        },
    ]

    last_err = "No response from bank portal"
    for u in urls_to_try:
        for hdrs in headers_list:
            for _ in range(2):
                try:
                    req = urllib.request.Request(u, headers=hdrs)
                    with urllib.request.urlopen(req, timeout=8.0, context=ctx) as resp:
                        raw_bytes = resp.read(262144)
                        content_type = (resp.headers.get("Content-Type") or "").lower()
                        if b"%PDF" in raw_bytes[:16] or "pdf" in content_type:
                            pdf_txt = _extract_text_from_pdf_bytes(raw_bytes)
                            if len(pdf_txt.strip()) >= 25:
                                return True, pdf_txt, u
                        html_body = raw_bytes.decode("utf-8", errors="ignore")
                        clean_page = re.sub(r"<script[^>]*>.*?</script>", " ", html_body, flags=re.DOTALL | re.IGNORECASE)
                        clean_page = re.sub(r"<style[^>]*>.*?</style>", " ", clean_page, flags=re.DOTALL | re.IGNORECASE)
                        clean_page = re.sub(r"<[^>]+>", " ", clean_page)
                        clean_page = re.sub(r"\s+", " ", clean_page).strip()
                        if len(clean_page) >= 35:
                            return True, clean_page, u
                except Exception as exc:
                    last_err = str(exc)
                    time.sleep(0.35)
    return False, "", last_err


def fetch_and_verify_bank_receipt_live(
    bank: str,
    receipt_url: str,
    tx_id: str,
    expected_amount: float,
    combined_context: str = "",
) -> Tuple[str, str]:
    acct_info = PAYMENT_ACCOUNTS[bank]
    expected_acct = acct_info["account_number"]
    expected_owner_tokens = [t.lower() for t in acct_info["account_name"].split() if len(t) >= 3]
    today_iso = time.strftime("%Y-%m-%d")
    today_slash = time.strftime("%d/%m/%Y")
    today_alt = time.strftime("%d-%m-%Y")
    today_mon = time.strftime("%b %d, %Y").lower()

    tx_valid, tx_reason = PAYMENT_VALIDATOR.is_valid_format(tx_id, bank=bank)
    if tx_id and not tx_valid:
        return "REJECTED", tx_reason

    target_url = receipt_url
    if not target_url and bank == "CBE" and tx_valid:
        target_url = f"https://apps.cbe.com.et:100/?id={urllib.parse.quote(tx_reason)}"
    elif not target_url and bank == "Telebirr" and tx_valid:
        target_url = f"https://transactioninfo.ethiotelecom.et/receipt/{urllib.parse.quote(tx_reason)}"
    if not target_url:
        return "REJECTED", "ትክክለኛ የFT / Transaction ID ወይም የባንክ ደረሰኝ ሊንክ አልተገኘም።"

    url_low = target_url.lower()
    if bank == "CBE" and ("ethiotelecom" in url_low or "telebirr" in url_low):
        return "REJECTED", "የንግድ ባንክ (CBE) መርጠው የቴሌብር ደረሰኝ መላክ አይቻልም።"
    if bank == "Telebirr" and ("cbe.com.et" in url_low or "combanketh" in url_low):
        return "REJECTED", "ቴሌብር መርጠው የንግድ ባንክ (CBE) ደረሰኝ መላክ አይቻልም።"

    if combined_context and len(combined_context.strip()) > len(tx_reason or "") + 10:
        ctx_ok, ctx_err = _check_amount_and_owner_in_text(combined_context, bank, expected_amount)
        if not ctx_ok:
            return "REJECTED", f"ደረሰኙ የእርስዎ አካውንት ({acct_info['account_name']} / {expected_acct}) ወይም የ{expected_amount:.2f} ETB ክፍያ አይደለም ({ctx_err})።"

    ok_fetch, clean_page, fetch_detail = _query_bank_receipt_endpoints(bank, tx_reason, receipt_url)
    if not ok_fetch:
        return "REJECTED", f"በ{bank} Transaction Check ሲስተም ላይ '{tx_reason}' የተባለ ደረሰኝ ማረጋገጥ አልተቻለም ({fetch_detail})።"

    page_low = clean_page.lower()
    if len(clean_page) < 35 or any(w in page_low for w in ("not found", "invalid", "no record", "failed")):
        return "REJECTED", f"በ{bank} ሲስተም ላይ '{tx_reason}' የተባለ ትክክለኛ የክፍያ ደረሰኝ አልተገኘም።"

    acct_ok = (expected_acct in clean_page) or (
        expected_acct[-4:] in clean_page and any(tok in page_low for tok in expected_owner_tokens)
    )
    if not acct_ok:
        return "REJECTED", f"ይህ የFT / Transaction ID ({tx_reason}) የተላከው ወደ {acct_info['account_name']} ({expected_acct}) አይደለም።"

    date_ok = any(d in page_low for d in (today_iso, today_slash, today_alt, today_mon))
    if not date_ok:
        return "REJECTED", f"የደረሰኙ ቀን የዛሬ ({today_iso}) አይደለም። የቆየ ደረሰኝ አይሰራም።"

    amt_candidates = [
        f"{expected_amount:.2f}",
        f"{expected_amount:,.2f}",
        f"{int(expected_amount)} etb" if expected_amount.is_integer() else "",
        f"etb {expected_amount:.2f}",
        f"etb {int(expected_amount)}" if expected_amount.is_integer() else "",
    ]
    if not any(a and a in page_low for a in amt_candidates):
        return "REJECTED", f"በባንክ ደረሰኙ ላይ ያለው የብር መጠን ከ{expected_amount:.2f} ETB ጋር አይመሳሰልም።"

    page_tx = extract_transaction_id(clean_page, bank) or tx_reason
    page_ok, clean_page_tx = PAYMENT_VALIDATOR.is_valid_format(page_tx, bank=bank)
    if not page_ok:
        return "REJECTED", "የተገኘው Transaction ID ትክክለኛ አይደለም።"
    return "VERIFIED", clean_page_tx


class DepositController:
    """Centralized deposit security & lifecycle controller."""

    def __init__(self, notify_admin_fn: Optional[Callable] = None):
        self.notify_admin_fn = notify_admin_fn

    def _flag_fraud(
        self,
        user_id: str,
        bank: str,
        amount: float,
        customer_msg: str,
        admin_reason: str,
        raw_text: str = "",
        tx_id: str = "",
        receipt_url: str = "",
        tg_photo_fid: str = "",
    ) -> Tuple[str, str, dict]:
        strikes, banned = record_fraud_strike_db(user_id, admin_reason or customer_msg)
        if banned and self.notify_admin_fn:
            self.notify_admin_fn(
                user_id=user_id,
                bank=bank,
                amount=amount,
                reason=admin_reason or customer_msg,
                raw_text=raw_text,
                tx_id=tx_id,
                receipt_url=receipt_url,
                tg_photo_fid=tg_photo_fid,
                strike_count=strikes,
                banned=banned,
            )
            return (
                "REJECTED",
                f"🚫 በተደጋጋሚ የተሳሳተ ደረሰኝ በማቅረብዎ ከቦቱ ተወግደዋል። ድጋፍ ለማግኘት {ADMIN_USERNAME} ያነጋግሩ።",
                {"banned": True, "strikes": strikes},
            )
        return (
            "REJECTED",
            f"❌ {customer_msg} (ትክክል ካልሆነ ወይም ችግር ካለ {ADMIN_USERNAME} ያነጋግሩ)",
            {"banned": False, "strikes": strikes},
        )

    def verify_and_commit_deposit(
        self,
        user_id: str,
        bank: str,
        receipt_text: str,
        raw_img_bytes: bytes,
        screenshot_name: str,
        amount: float,
        tg_photo_fid: str = "",
    ) -> Tuple[str, str, dict]:
        uid = str(user_id)
        _, already_banned = get_fraud_status_db(uid)
        if already_banned:
            return (
                "REJECTED",
                f"🚫 በተደጋጋሚ ማጭበርበር/ስህተት ሙከራ ስላደረጉ ከቦቱ ተወግደዋል። {ADMIN_USERNAME} ያነጋግሩ።",
                {"banned": True},
            )

        if not check_deposit_rate_limit(uid):
            return self._flag_fraud(
                uid,
                bank,
                amount,
                "በአጭር ጊዜ ውስጥ ብዙ ሙከራ አድርገዋል፤ እባክዎ ትንሽ ቆይተው ይሞክሩ።",
                "Rate limit exceeded (>5 deposit attempts in 5 min)",
                receipt_text,
                tg_photo_fid=tg_photo_fid,
            )

        if bank not in PAYMENT_ACCOUNTS:
            return self._flag_fraud(
                uid, bank, amount, "የተሳሳተ የባንክ ምርጫ።", "Invalid bank selection", receipt_text, tg_photo_fid=tg_photo_fid
            )

        if amount < MIN_DEPOSIT_ETB or amount > MAX_DEPOSIT_ETB:
            return (
                "REJECTED",
                f"የተቀማጭ ገንዘብ መጠን ከ{int(MIN_DEPOSIT_ETB)} ETB እስከ {int(MAX_DEPOSIT_ETB)} ETB መሆን አለበት።",
                {},
            )

        raw_text = (receipt_text or "").strip()
        raw_lower = raw_text.lower()
        has_image = bool(raw_img_bytes)

        if not raw_text and not has_image:
            return self._flag_fraud(
                uid,
                bank,
                amount,
                "ባዶ ወይም ያልተሟላ የክፍያ መረጃ ተልኳል። የCBE ወይም የቴሌብር ሊንክ/Transaction ID ወይም ስክሪንሾት ይላኩ።",
                "Empty deposit submission",
                raw_text,
                tg_photo_fid=tg_photo_fid,
            )

        if bank == "CBE" and any(k in raw_lower for k in ("telebirr", "ethiotelecom", "0944123180")):
            return self._flag_fraud(
                uid,
                bank,
                amount,
                "CBE መርጠው የቴሌብር ደረሰኝ/ሊንክ ልከዋል። እባክዎ የCBE ደረሰኝ ወይም Transaction ID (FT...) ይላኩ።",
                "Cross-bank mismatch: CBE selected with Telebirr proof",
                raw_text,
                receipt_url=extract_receipt_url(raw_text),
                tg_photo_fid=tg_photo_fid,
            )
        if bank == "Telebirr" and any(k in raw_lower for k in ("cbe", "commercial bank", "1000682528641", "combanketh")):
            return self._flag_fraud(
                uid,
                bank,
                amount,
                "ቴሌብር መርጠው የCBE ደረሰኝ/ሊንክ ልከዋል። እባክዎ የቴሌብር ደረሰኝ ወይም Transaction ID ይላኩ።",
                "Cross-bank mismatch: Telebirr selected with CBE proof",
                raw_text,
                receipt_url=extract_receipt_url(raw_text),
                tg_photo_fid=tg_photo_fid,
            )

        if any(w in raw_lower for w in ("yesterday", "ትላንት", "ትናንት", "fake", "photoshop", "edited")):
            return self._flag_fraud(
                uid,
                bank,
                amount,
                "የቆየ ወይም የተቀየረ/ፎቶሾፕ ደረሰኝ ተቀባይነት የለውም። የዛሬውን ትክክለኛ ደረሰኝ ይላኩ።",
                "Suspicious/edited/old receipt keyword detected",
                raw_text,
                receipt_url=extract_receipt_url(raw_text),
                tg_photo_fid=tg_photo_fid,
            )

        sha_hex = ""
        phash_hex = ""
        decoded_qr = ""
        ocr_text = ""

        if has_image:
            img_ok, img_reason, ocr_text = inspect_screenshot_authenticity(raw_img_bytes)
            if not img_ok:
                return self._flag_fraud(
                    uid, bank, amount, img_reason, f"Screenshot check failed: {img_reason}", raw_text, tg_photo_fid=tg_photo_fid
                )
            sha_hex = hashlib.sha256(raw_img_bytes).hexdigest()
            phash_hex = compute_perceptual_hash(raw_img_bytes)
            dup_proof = find_similar_image_db(sha_hex, phash_hex, max_hamming=6)
            if dup_proof or sha_hex in USED_IMAGE_HASHES:
                dup_ref = dup_proof or "USED"
                return self._flag_fraud(
                    uid,
                    bank,
                    amount,
                    f"ይህ ስክሪንሾት ቀደም ሲል ጥቅም ላይ ውሏል (Duplicate — Ref: {dup_ref})። በድጋሚ መጠቀም አይቻልም።",
                    f"Duplicate screenshot in DB (Ref: {dup_ref})",
                    raw_text,
                    tx_id=dup_ref,
                    tg_photo_fid=tg_photo_fid,
                )
            decoded_qr = scan_qr_from_image_bytes(raw_img_bytes)
            if decoded_qr:
                qr_low = decoded_qr.lower()
                if bank == "CBE" and ("telebirr" in qr_low or "ethiotelecom" in qr_low):
                    return self._flag_fraud(
                        uid,
                        bank,
                        amount,
                        "ስክሪንሾቱ ላይ ያለው QR ኮድ የቴሌብር ነው፤ የመረጡት ግን CBE ነው።",
                        "QR code bank mismatch (Telebirr QR under CBE)",
                        raw_text,
                        receipt_url=extract_receipt_url(decoded_qr),
                        tg_photo_fid=tg_photo_fid,
                    )
                if bank == "Telebirr" and ("cbe" in qr_low or "combanketh" in qr_low):
                    return self._flag_fraud(
                        uid,
                        bank,
                        amount,
                        "ስክሪንሾቱ ላይ ያለው QR ኮድ የCBE ነው፤ የመረጡት ግን ቴሌብር ነው።",
                        "QR code bank mismatch (CBE QR under Telebirr)",
                        raw_text,
                        receipt_url=extract_receipt_url(decoded_qr),
                        tg_photo_fid=tg_photo_fid,
                    )

        combined_text = " | ".join(x for x in [decoded_qr, ocr_text, raw_text] if x)
        receipt_url = extract_receipt_url(combined_text)
        tx_id = extract_transaction_id(combined_text, bank)

        with DEPOSIT_LOCK:
            if tx_id:
                used_pv, _ = PAYMENT_VALIDATOR.is_used(tx_id)
                if used_pv or is_receipt_used_db(tx_id) or tx_id in VERIFIED_RECEIPTS:
                    return self._flag_fraud(
                        uid,
                        bank,
                        amount,
                        f"ይህ Transaction ID ({tx_id}) ቀደም ሲል በዳታቤዝ ተመዝግቦ ጥቅም ላይ ውሏል (Duplicate)።",
                        f"Duplicate Transaction ID in DB: {tx_id}",
                        raw_text,
                        tx_id=tx_id,
                        receipt_url=receipt_url,
                        tg_photo_fid=tg_photo_fid,
                    )
            if receipt_url:
                url_key = hashlib.sha256(receipt_url.encode("utf-8")).hexdigest()[:20].upper()
                url_proof_key = f"URL_{url_key}"
                if is_receipt_used_db(url_proof_key) or is_receipt_used_db(receipt_url):
                    return self._flag_fraud(
                        uid,
                        bank,
                        amount,
                        "ይህ የደረሰኝ ሊንክ ቀደም ሲል በዳታቤዝ ተመዝግቦ ጥቅም ላይ ውሏል (Duplicate Link)።",
                        f"Duplicate receipt link in DB: {receipt_url}",
                        raw_text,
                        tx_id=tx_id,
                        receipt_url=receipt_url,
                        tg_photo_fid=tg_photo_fid,
                    )

        meta = {
            "tx_id": tx_id,
            "qr_data": decoded_qr,
            "receipt_url": receipt_url,
            "sha_hex": sha_hex,
            "phash_hex": phash_hex,
        }

        if tx_id or receipt_url:
            status, info = fetch_and_verify_bank_receipt_live(
                bank, receipt_url, tx_id, amount, combined_context=combined_text
            )
            if status == "REJECTED":
                return self._flag_fraud(
                    uid,
                    bank,
                    amount,
                    info,
                    f"Bank/TX verification rejected: {info}",
                    raw_text,
                    tx_id=tx_id,
                    receipt_url=receipt_url,
                    tg_photo_fid=tg_photo_fid,
                )
            if status == "VERIFIED":
                final_tx = info.upper()
                with DEPOSIT_LOCK:
                    ok_pv, pv_msg = PAYMENT_VALIDATOR.check_and_save_ft(
                        final_tx, uid, amount=amount, bank=bank, commit=True
                    )
                    if not ok_pv or is_receipt_used_db(final_tx) or final_tx in VERIFIED_RECEIPTS:
                        return self._flag_fraud(
                            uid,
                            bank,
                            amount,
                            pv_msg or f"ይህ Transaction ID ({final_tx}) ቀደም ሲል በዳታቤዝ ተመዝግቧል (Duplicate)።",
                            f"Duplicate verified Transaction ID: {final_tx}",
                            raw_text,
                            tx_id=final_tx,
                            receipt_url=receipt_url,
                            tg_photo_fid=tg_photo_fid,
                        )
                    inserted = record_verified_deposit_db(
                        proof_key=final_tx,
                        user_id=uid,
                        bank=bank,
                        amount=amount,
                        receipt_date=time.strftime("%Y-%m-%d"),
                        raw_ref=raw_text,
                        sha_hex=sha_hex,
                        phash_hex=phash_hex,
                    )
                    if not inserted:
                        return self._flag_fraud(
                            uid,
                            bank,
                            amount,
                            f"ይህ Transaction ID ({final_tx}) አስቀድሞ ተመዝግቧል።",
                            f"Race duplicate prevented: {final_tx}",
                            raw_text,
                            tx_id=final_tx,
                            receipt_url=receipt_url,
                            tg_photo_fid=tg_photo_fid,
                        )
                    VERIFIED_RECEIPTS[final_tx] = {
                        "user_id": uid,
                        "bank": bank,
                        "amount": amount,
                        "qr_data": decoded_qr,
                        "date": time.strftime("%Y-%m-%d"),
                        "verified_at": time.time(),
                    }
                    if sha_hex:
                        USED_IMAGE_HASHES[sha_hex] = {"proof_key": final_tx, "verified_at": time.time()}
                    log_security_event("DEPOSIT_VERIFIED", user_id=uid, details=f"{bank} {amount:.2f} ETB Ref={final_tx}")
                meta["tx_id"] = final_tx
                return "VERIFIED", final_tx, meta

        return self._flag_fraud(
            uid,
            bank,
            amount,
            "የደረሰዎትን የባንክ SMS ጽሁፍ ሙሉውን Copy አድርገው ይላኩ ወይም ትክክለኛ የFT / Transaction ID ያስገቡ።",
            "Missing valid SMS / FT / Transaction ID",
            raw_text,
            tg_photo_fid=tg_photo_fid,
        )
