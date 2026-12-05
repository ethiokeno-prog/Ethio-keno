import hashlib
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from typing import Callable, Dict, Optional, Tuple

from config import ADMIN_USERNAME, PAYMENT_ACCOUNTS
from security import (
    is_receipt_used_db,
    log_security_event,
    record_fraud_strike_db,
)

DEPOSIT_LOCK = threading.Lock()
PENDING_DEPOSITS: Dict[str, dict] = {}
USED_IMAGE_HASHES: Dict[str, dict] = {}
VERIFIED_RECEIPTS: Dict[str, dict] = {}


def extract_receipt_url(text: str) -> str:
    if not text:
        return ""
    match = re.search(r"https?://[^\s<>\"']+", text, flags=re.IGNORECASE)
    return match.group(0).strip() if match else ""


def extract_transaction_id(text: str, bank: str = "CBE") -> str:
    if not text:
        return ""
    up = text.upper()

    m_url_id = re.search(r"[?&]id=(FT[A-Z0-9]{6,20})", up)
    if m_url_id:
        return m_url_id.group(1)

    m_tb_url = re.search(r"TRANSACTIONINFO\.ETHIOTELECOM\.ET/RECEIPT/([A-Z0-9]{6,20})", up)
    if m_tb_url:
        return m_tb_url.group(1)

    m_ft = re.search(r"\b(FT[A-Z0-9]{8,18})\b", up)
    if m_ft:
        return m_ft.group(1)

    m_lbl = re.search(
        r"(?:TRANSACTION\s*(?:ID|NO|NUMBER)|RECEIPT\s*(?:ID|NO)|TX\s*ID|REF)[:\s#-]*([A-Z0-9]{7,20})",
        up,
    )
    if m_lbl:
        return m_lbl.group(1)

    if (bank or "").upper() != "CBE":
        m_alnum = re.search(r"\b([A-Z0-9]{8,16})\b", up)
        if m_alnum:
            return m_alnum.group(1)

    return ""


def decode_qr_from_image_bytes(img_bytes: bytes) -> str:
    if not img_bytes:
        return ""
    try:
        import io
        from PIL import Image

        img = Image.open(io.BytesIO(img_bytes))
        try:
            from pyzbar.pyzbar import decode as pyzbar_decode

            for obj in pyzbar_decode(img):
                raw_data = (obj.data or b"").decode("utf-8", errors="ignore").strip()
                if raw_data:
                    return raw_data
        except Exception:
            pass

        try:
            import cv2
            import numpy as np

            arr = np.frombuffer(img_bytes, dtype=np.uint8)
            cv_img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
            if cv_img is not None:
                detector = cv2.QRCodeDetector()
                data, _, _ = detector.detectAndDecode(cv_img)
                if data and data.strip():
                    return data.strip()
        except Exception:
            pass
    except Exception:
        pass
    return ""


def extract_ocr_text_from_image_bytes(img_bytes: bytes) -> str:
    if not img_bytes:
        return ""
    try:
        import io
        from PIL import Image
        import pytesseract

        img = Image.open(io.BytesIO(img_bytes))
        txt = pytesseract.image_to_string(img) or ""
        return txt.strip()
    except Exception:
        return ""


def _expected_account(bank: str) -> str:
    acct_info = (PAYMENT_ACCOUNTS or {}).get(bank) or {}
    return str(acct_info.get("account_number") or "").strip()


def _detect_receiver_account_in_text(text: str) -> str:
    if not text:
        return ""
    m_masked = re.search(r"\b(\d[\d*]{3,16}\d)\b", text)
    if m_masked and "*" in m_masked.group(1):
        return m_masked.group(1)
    m_long = re.search(r"\b(1000\d{6,10}|09\d{8}|2519\d{8})\b", text)
    if m_long:
        return m_long.group(1)
    return ""


def _build_lookup_urls(clean_tx: str, bank: str, receipt_url: str) -> list:
    targets = []
    custom_api = (os.environ.get("TX_VERIFY_API_URL") or "").strip()
    if custom_api and clean_tx:
        sep = "&" if "?" in custom_api else "?"
        targets.append(
            f"{custom_api}{sep}tx_id={urllib.parse.quote(clean_tx)}&bank={urllib.parse.quote(bank or 'CBE')}"
        )
    if receipt_url:
        targets.append(receipt_url)
    if clean_tx:
        cbe_url = f"https://apps.cbe.com.et:100/?id={urllib.parse.quote(clean_tx)}"
        tb_url = f"https://transactioninfo.ethiotelecom.et/receipt/{urllib.parse.quote(clean_tx)}"
        if clean_tx.startswith("FT") or (bank or "").upper() == "CBE":
            for u in (cbe_url, tb_url):
                if u not in targets:
                    targets.append(u)
        else:
            for u in (tb_url, cbe_url):
                if u not in targets:
                    targets.append(u)
    return targets


def verify_receipt_with_retry(
    tx_id: str,
    bank: str,
    receipt_url: str = "",
    combined_text: str = "",
    expected_amount: float = 0.0,
    max_wait_sec: float = 90.0,
) -> Tuple[bool, str, bool]:
    clean_tx = (tx_id or "").strip().upper()
    url_to_check = (receipt_url or "").strip()
    expected_acct = _expected_account(bank)

    found_acct = _detect_receiver_account_in_text(combined_text)
    if expected_acct and found_acct:
        exp_digits = "".join(ch for ch in expected_acct if ch.isdigit())
        found_digits = "".join(ch for ch in found_acct if ch.isdigit())
        if "*" in found_acct:
            parts = [p for p in found_acct.split("*") if p.isdigit()]
            matched = True
            if parts:
                if len(parts) == 1:
                    matched = exp_digits.startswith(parts[0]) or exp_digits.endswith(parts[0])
                else:
                    matched = exp_digits.startswith(parts[0]) and exp_digits.endswith(parts[-1])
            if not matched:
                return (
                    False,
                    f"የተቀባይ አካውንት አልተመሳሰለም! የተላከው ወደ {found_acct} ነው እንጂ ወደ {expected_acct} አይደለም።",
                    True,
                )
        elif found_digits and exp_digits and found_digits != exp_digits:
            return (
                False,
                f"የተቀባይ አካውንት አልተመሳሰለም! የተላከው ወደ {found_acct} ነው እንጂ ወደ {expected_acct} አይደለም።",
                True,
            )

    targets = _build_lookup_urls(clean_tx, bank, url_to_check)
    if not targets:
        return (
            False,
            "ትክክለኛ የትራንዛክሽን መረጃ አልተገኘም። እባክዎ የደረሰኝ ስክሪንሾት (QR ያለበት)፣ ሙሉ SMS ኮፒ፣ FT / Transaction ID ወይም የደረሰኝ ሊንክ ይላኩ።",
            True,
        )

    deadline = time.monotonic() + max_wait_sec
    last_reason = f"በCBE እና በTelebirr ትራንዛክሽን ቼክ ላይ ({clean_tx}) ማረጋገጥ አልተቻለም።"
    last_should_warn = True

    while True:
        for target in targets:
            try:
                req = urllib.request.Request(
                    target,
                    headers={
                        "User-Agent": "Mozilla/5.0 (Linux; Android 13; Mobile) AppleWebKit/537.36",
                        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
                    },
                )
                with urllib.request.urlopen(req, timeout=10.0) as resp:
                    code = getattr(resp, "status", 200)
                    body = resp.read().decode("utf-8", errors="ignore")
                    low = body.lower()

                    if code == 200 and len(body.strip()) > 20:
                        not_found_markers = [
                            "not found",
                            "no record",
                            "does not exist",
                            "invalid transaction",
                            "invalid receipt",
                            "failed",
                            "error",
                        ]
                        if any(m in low for m in not_found_markers) and (
                            not clean_tx or clean_tx.lower() not in low
                        ):
                            last_reason = f"ትራንዛክሽን ({clean_tx}) በባንክ/ትራንዛክሽን ቼክ ላይ አልተገኘም ወይም የተሳሳተ ነው።"
                            last_should_warn = True
                            continue

                        has_tx_match = bool(clean_tx and clean_tx.lower() in low)
                        has_receipt_signals = any(
                            k in low
                            for k in [
                                "receipt",
                                "transaction",
                                "etb",
                                "birr",
                                "credited",
                                "paid",
                                "status",
                                "receiver",
                                "sender",
                            ]
                        )

                        # Fake/invalid FT IDs must never pass unless explicitly verified with genuine receipt details
                        if clean_tx and not has_tx_match:
                            last_reason = f"ትራንዛክሽን ({clean_tx}) በባንክ ደረሰኝ ቼክ ላይ አልተረጋገጠም።"
                            last_should_warn = True
                            continue

                        if has_tx_match and has_receipt_signals:
                            if expected_acct:
                                acct_low = expected_acct.lower()
                                digits_only = "".join(ch for ch in expected_acct if ch.isdigit())
                                if (acct_low not in low) and not (
                                    len(digits_only) >= 6 and digits_only in low
                                ):
                                    return (
                                        False,
                                        f"ትራንዛክሽን ({clean_tx}) ተገኝቷል፤ ነገር ግን የተቀባይ አካውንት ከ ({expected_acct}) ጋር አይመሳሰልም።",
                                        True,
                                    )

                            if expected_amount > 0:
                                amt_str_plain = f"{expected_amount:.0f}"
                                amt_str_dec = f"{expected_amount:.2f}"
                                if (amt_str_plain not in low) and (amt_str_dec not in low):
                                    return (
                                        False,
                                        f"የተላከው የገንዘብ መጠን ከገቡት {expected_amount:.2f} ETB ጋር አይመሳሰልም።",
                                        False,
                                    )

                            return True, f"Verified via {target}", False
            except Exception as exc:
                last_reason = f"የትራንዛክሽን ቼክ ላይ ማረጋገጥ አልተቻለም ({exc})።"
                last_should_warn = True

        if time.monotonic() >= deadline:
            break
        time.sleep(min(5.0, max(1.0, deadline - time.monotonic())))

    return False, f"ትራንዛክሽን ({clean_tx}) በጥልቅ ተጣርቷል፤ ነገር ግን አልተረጋገጠም — {last_reason}", last_should_warn


class DepositController:
    def __init__(self, notify_admin_fn: Optional[Callable] = None):
        self.notify_admin_fn = notify_admin_fn

    def verify_and_commit_deposit(
        self,
        user_id: str,
        bank: str,
        receipt_text: str = "",
        raw_img_bytes: bytes = b"",
        screenshot_name: str = "",
        amount: float = 0.0,
        tg_photo_fid: str = "",
    ) -> Tuple[str, str, dict]:
        with DEPOSIT_LOCK:
            sha_hex = hashlib.sha256(raw_img_bytes).hexdigest() if raw_img_bytes else ""
            if sha_hex and sha_hex in USED_IMAGE_HASHES:
                strikes, banned = record_fraud_strike_db(user_id, "Duplicate receipt image")
                log_security_event("DUPLICATE_IMAGE", user_id=user_id, details=sha_hex[:16])
                reason = "ይህ የደረሰኝ ስክሪንሾት ቀድሞ ጥቅም ላይ ውሏል (Duplicate Screenshot)።"
                if callable(self.notify_admin_fn):
                    try:
                        self.notify_admin_fn(
                            user_id=user_id,
                            bank=bank,
                            amount=amount,
                            reason=reason,
                            raw_text=receipt_text or screenshot_name,
                            tx_id="",
                            receipt_url="",
                            tg_photo_fid=tg_photo_fid,
                            strike_count=strikes,
                            banned=banned,
                        )
                    except Exception:
                        pass
                return (
                    "REJECTED",
                    f"{reason}\n\n⚠️ Security Warning ({strikes}/3)\nተጠርጣሪ ወይም የተደገመ የዲፖዚት ሙከራ ተገኝቷል። ከ3 ማስጠንቀቂያ በኋላ አካውንትዎ በራስ-ሰር ይታገዳል! እባክዎ ትክክለኛ ደረሰኝ ብቻ ያስገቡ።",
                    {"sha_hex": sha_hex, "strike_count": strikes, "banned": banned},
                )

            qr_payload = decode_qr_from_image_bytes(raw_img_bytes) if raw_img_bytes else ""
            ocr_payload = extract_ocr_text_from_image_bytes(raw_img_bytes) if raw_img_bytes else ""
            combined_text = " ".join(
                [p for p in [receipt_text, qr_payload, ocr_payload] if p]
            ).strip()

            tx_id = extract_transaction_id(combined_text, bank)
            receipt_url = extract_receipt_url(combined_text)

            if not tx_id and not receipt_url:
                strikes, banned = record_fraud_strike_db(
                    user_id, f"Invalid proof: {(receipt_text or screenshot_name or 'empty')[:80]}"
                )
                log_security_event(
                    "INVALID_PROOF", user_id=user_id, details=(receipt_text or screenshot_name)[:120]
                )
                reason = "ትክክለኛ የFT / Transaction ID፣ ሙሉ SMS ኮፒ፣ የደረሰኝ ሊንክ ወይም QR ኮድ ያለበት ስክሪንሾት አልተገኘም።"
                if callable(self.notify_admin_fn):
                    try:
                        self.notify_admin_fn(
                            user_id=user_id,
                            bank=bank,
                            amount=amount,
                            reason=reason,
                            raw_text=receipt_text or screenshot_name,
                            tx_id="",
                            receipt_url="",
                            tg_photo_fid=tg_photo_fid,
                            strike_count=strikes,
                            banned=banned,
                        )
                    except Exception:
                        pass
                return (
                    "REJECTED",
                    f"{reason}\n\n⚠️ Security Warning ({strikes}/3)\nተጠርጣሪ ወይም የተሳሳተ የዲፖዚት ሙከራ ተገኝቷል። ከ3 ማስጠንቀቂያ በኋላ አካውንትዎ በራስ-ሰር ይታገዳል! እባክዎ ትክክለኛ ደረሰኝ ብቻ ያስገቡ።",
                    {"sha_hex": sha_hex, "qr_data": qr_payload, "strike_count": strikes, "banned": banned},
                )

            proof_key = tx_id or hashlib.sha256(receipt_url.encode("utf-8")).hexdigest()[:16].upper()
            if proof_key in VERIFIED_RECEIPTS or is_receipt_used_db(proof_key):
                strikes, banned = record_fraud_strike_db(user_id, f"Duplicate receipt {proof_key}")
                log_security_event("DUPLICATE_RECEIPT", user_id=user_id, details=proof_key)
                reason = f"ይህ ትራንዛክሽን ({proof_key}) ቀድሞ ጥቅም ላይ ውሏል (Duplicate Receipt)።"
                if callable(self.notify_admin_fn):
                    try:
                        self.notify_admin_fn(
                            user_id=user_id,
                            bank=bank,
                            amount=amount,
                            reason=reason,
                            raw_text=combined_text,
                            tx_id=tx_id,
                            receipt_url=receipt_url,
                            tg_photo_fid=tg_photo_fid,
                            strike_count=strikes,
                            banned=banned,
                        )
                    except Exception:
                        pass
                return (
                    "REJECTED",
                    f"{reason}\n\n⚠️ Security Warning ({strikes}/3)\nተጠርጣሪ ወይም የተደገመ የዲፖዚት ሙከራ ተገኝቷል። ከ3 ማስጠንቀቂያ በኋላ አካውንትዎ በራስ-ሰር ይታገዳል! እባክዎ ትክክለኛ ደረሰኝ ብቻ ያስገቡ።",
                    {"sha_hex": sha_hex, "qr_data": qr_payload, "strike_count": strikes, "banned": banned},
                )

            ok, detail, should_warn = verify_receipt_with_retry(
                tx_id=tx_id or proof_key,
                bank=bank,
                receipt_url=receipt_url,
                combined_text=combined_text,
                expected_amount=amount,
                max_wait_sec=90.0,
            )
            if not ok:
                strikes = 0
                banned = False
                if should_warn:
                    strikes, banned = record_fraud_strike_db(user_id, detail)
                    log_security_event("INVALID_RECEIPT", user_id=user_id, details=f"{proof_key}: {detail}")
                if callable(self.notify_admin_fn):
                    try:
                        self.notify_admin_fn(
                            user_id=user_id,
                            bank=bank,
                            amount=amount,
                            reason=detail,
                            raw_text=combined_text,
                            tx_id=tx_id,
                            receipt_url=receipt_url,
                            tg_photo_fid=tg_photo_fid,
                            strike_count=strikes,
                            banned=banned,
                        )
                    except Exception:
                        pass
                warn_block = (
                    f"\n\n⚠️ Security Warning ({strikes}/3)\nተጠርጣሪ ወይም የተሳሳተ የዲፖዚት ሙከራ ተገኝቷል። ከ3 ማስጠንቀቂያ በኋላ አካውንትዎ በራስ-ሰር ይታገዳል! እባክዎ ትክክለኛ ደረሰኝ ብቻ ያስገቡ።"
                    if should_warn
                    else ""
                )
                return (
                    "REJECTED",
                    f"{detail}{warn_block}",
                    {"sha_hex": sha_hex, "qr_data": qr_payload, "strike_count": strikes, "banned": banned},
                )

            VERIFIED_RECEIPTS[proof_key] = {
                "user_id": user_id,
                "bank": bank,
                "amount": amount,
                "time": time.time(),
            }
            if sha_hex:
                USED_IMAGE_HASHES[sha_hex] = {
                    "user_id": user_id,
                    "proof_key": proof_key,
                    "time": time.time(),
                }

            return (
                "VERIFIED",
                proof_key,
                {
                    "sha_hex": sha_hex,
                    "qr_data": qr_payload,
                    "detail": detail,
                },
            )
