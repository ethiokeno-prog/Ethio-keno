import hashlib
import threading
import time
import urllib.parse
import urllib.request
import re
from typing import Callable, Optional

from config import PAYMENT_ACCOUNTS
from database import (
    auto_approve_verified_deposit,
    extract_receipt_url as _db_extract_url,
    is_tx_already_used,
    parse_receipt_proof,
    submit_user_deposit,
)
import payment_verify

DEPOSIT_LOCK = threading.Lock()
PENDING_DEPOSITS = []
USED_IMAGE_HASHES = set()
VERIFIED_RECEIPTS = {}


def extract_receipt_url(text: str) -> str:
    if not text:
        return ""
    u = _db_extract_url(text)
    if u:
        return u
    m = re.search(r"https?://[^\s]+", text, re.IGNORECASE)
    return m.group(0).rstrip(".,!?)\"]") if m else ""


def extract_transaction_id(text: str, bank: str = "") -> str:
    if not text:
        return ""
    try:
        _, tx_id, _ = payment_verify.extract_payment_details(text, method=bank or None)
        if tx_id:
            return str(tx_id).strip().upper()
    except Exception:
        pass
    _, parsed_tx = parse_receipt_proof(text)
    return str(parsed_tx or "").strip().upper()


class DepositController:
    def __init__(self, notify_admin_fn: Optional[Callable] = None):
        self.notify_admin_fn = notify_admin_fn

    def verify_and_commit_deposit(
        self,
        user_id: str,
        amount: float,
        bank: str,
        text: str,
        username: str = "",
        credit_callback: Optional[Callable] = None,
    ):
        txt = (text or "").strip()
        if not txt:
            return False, "የክፍያ መረጃ (SMS ወይም የደረሰኝ ሊንክ) አልተላከም።", False

        _, parsed_tx, _ = payment_verify.extract_payment_details(
            txt, expected_amount=float(amount or 0), method=bank or None
        )
        used_refs = set()
        if parsed_tx and is_tx_already_used([parsed_tx]):
            used_refs.add(str(parsed_tx).strip().upper())

        outcome = payment_verify.evaluate_deposit_message(
            message_text=txt,
            used_references=used_refs,
            expected_amount=float(amount or 0),
            method=bank or None,
        )

        decision = (getattr(outcome, "decision", "") or "").strip().lower()
        ref = (getattr(outcome, "reference", "") or parsed_tx or "").strip().upper()
        reason = getattr(outcome, "reason", "") or "ማረጋገጥ አልተቻለም።"
        raw_amt = getattr(outcome, "verified_amount", None)
        if raw_amt is None:
            raw_amt = getattr(outcome, "amount", None)

        if decision != "approved":
            is_fraud = decision in ("rejected", "fraud", "invalid")
            return False, reason, is_fraud

        if ref and is_tx_already_used([ref]):
            return False, f"ይህ የደረሰኝ ቁጥር ({ref}) ቀደም ብሎ ጥቅም ላይ ውሏል።", True

        credited = float(raw_amt) if (raw_amt is not None and float(raw_amt) > 0) else float(amount or 0)
        if credited <= 0:
            return False, "የተረጋገጠ የብር መጠን አልተገኘም።", False

        bonus = round(credited * 0.10, 2) if credited >= 200.0 else 0.0
        total_to_credit = round(credited + bonus, 2)

        uid_int = int(user_id) if str(user_id).isdigit() else 0
        if uid_int:
            res = auto_approve_verified_deposit(
                user_id=uid_int,
                method=bank or getattr(outcome, "provider", "CBE") or "CBE",
                tx_id=ref or f"TX_{int(time.time())}",
                amount=total_to_credit,
                raw_text=txt,
                verification_note=f"Verified ({credited:.2f} + {bonus:.2f} bonus)",
            )
            if isinstance(res, dict) and res.get("status") == "duplicate":
                return False, f"ይህ የደረሰኝ ቁጥር ({ref}) ቀደም ብሎ ተመዝግቧል።", True

        if callable(credit_callback):
            credit_callback(user_id, total_to_credit, ref, bank)

        msg = f"ክፍያው ተረጋግጧል! +{credited:.2f} ETB"
        if bonus > 0:
            msg += f" (+{bonus:.2f} ETB 10% ቦነስ = {total_to_credit:.2f} ETB)"
        return True, msg, False
