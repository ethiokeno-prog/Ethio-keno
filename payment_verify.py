import os
import re
from dataclasses import dataclass, field
from typing import Any, Optional, Tuple

import requests

import config as _cfg_mod
from config import PAYMENT_ACCOUNTS
from database import extract_receipt_url, is_tx_already_used, parse_receipt_proof


@dataclass
class VerificationResult:
    decision: str
    reason: str
    method: str = ""
    reference: str = ""
    receipt_url: str = ""
    amount: Optional[float] = None
    verified_amount: Optional[float] = None
    raw: dict = field(default_factory=dict)


def _get_verify_et_api_key() -> str:
    return (
        os.environ.get("VERIFY_ET_API_KEY")
        or os.environ.get("VERIFYET_API_KEY")
        or getattr(_cfg_mod, "VERIFY_ET_API_KEY", "")
        or ""
    ).strip()


def _parse_amount(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        num = round(float(val), 2)
        return num if num > 0 else None
    m = re.search(r"[0-9]+(?:,[0-9]{3})*(?:\.[0-9]{1,2})?", str(val))
    if not m:
        return None
    try:
        num = round(float(m.group(0).replace(",", "")), 2)
        return num if num > 0 else None
    except (TypeError, ValueError):
        return None


def _extract_amount_from_text(text: str) -> Optional[float]:
    if not text:
        return None
    patterns = [
        r"(?:transferred|credited|received|paid|amount|debited|sent)\s*(?:of\s*)?(?:ETB|BIRR|ብር)?\s*([0-9]+(?:,[0-9]{3})*(?:\.[0-9]{1,2})?)",
        r"(?:ETB|BIRR|ብር)\s*([0-9]+(?:,[0-9]{3})*(?:\.[0-9]{1,2})?)",
        r"([0-9]+(?:,[0-9]{3})*(?:\.[0-9]{1,2})?)\s*(?:ETB|BIRR|ብር)",
    ]
    for pat in patterns:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            amt = _parse_amount(m.group(1))
            if amt is not None:
                return amt
    return None


def detect_payment_method(text: str, explicit_method: Optional[str] = None) -> str:
    if explicit_method:
        m_low = explicit_method.strip().lower()
        if "cbe" in m_low or "commercial" in m_low or "ንግድ" in m_low:
            return "CBE"
        if "tele" in m_low or "birr" in m_low or "ቴሌ" in m_low:
            return "Telebirr"

    raw = text or ""
    low = raw.lower()
    url = extract_receipt_url(raw).lower()
    if "cbe.com.et" in url or re.search(r"\b(?:FT|EFT)[A-Z0-9]{4,24}\b", raw, re.IGNORECASE):
        return "CBE"
    if "ethiotelecom.et" in url or "telebirr" in low or "ቴሌብር" in low:
        return "Telebirr"
    if "cbe" in low or "commercial bank" in low or "ንግድ ባንክ" in low:
        return "CBE"
    return "Telebirr"


def extract_payment_details(text: str, method: Optional[str] = None) -> Tuple[str, str, Optional[float]]:
    detected_method = detect_payment_method(text, method)
    url, tx_id = parse_receipt_proof(text or "")
    amt = _extract_amount_from_text(text or "")
    return detected_method, (tx_id or "").strip().upper(), amt


def _call_verify_et_api(
    api_key: str,
    method: str,
    reference: str,
    receipt_url: str,
    expected_amount: Optional[float],
) -> Tuple[bool, str, dict]:
    acct_cfg = PAYMENT_ACCOUNTS.get(method) or PAYMENT_ACCOUNTS.get("Telebirr") or {}
    receiver_account = str(acct_cfg.get("account_number") or "").strip()
    receiver_name = str(acct_cfg.get("account_name") or "").strip()

    endpoints = [
        "https://verify.et/api/v1/verify",
        "https://api.verify.et/api/v1/verify",
        "https://verify.et/api/verify",
    ]
    payload: dict = {
        "method": method,
        "provider": method.lower(),
        "reference": reference,
        "transaction_id": reference,
    }
    if receipt_url:
        payload["url"] = receipt_url
        payload["receipt_url"] = receipt_url
    if expected_amount is not None and float(expected_amount) > 0:
        payload["amount"] = round(float(expected_amount), 2)
        payload["expected_amount"] = round(float(expected_amount), 2)
    if receiver_account:
        payload["receiver_account"] = receiver_account
        payload["account_number"] = receiver_account
    if receiver_name:
        payload["receiver_name"] = receiver_name
        payload["account_name"] = receiver_name

    headers = {
        "Authorization": f"Bearer {api_key}",
        "x-api-key": api_key,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    last_err = "Could not reach verify.et API."
    for ep in endpoints:
        try:
            resp = requests.post(ep, json=payload, headers=headers, timeout=(3.5, 9.0))
            if resp.status_code in (404, 405):
                continue
            try:
                data = resp.json()
            except ValueError:
                data = {"raw_text": resp.text[:1000]}
            if not isinstance(data, dict):
                data = {"data": data}

            if resp.status_code == 200:
                return True, "", data
            msg = str(
                data.get("message")
                or data.get("error")
                or data.get("detail")
                or f"verify.et HTTP {resp.status_code}"
            )
            return False, msg, data
        except Exception as exc:
            last_err = f"verify.et request error: {str(exc)[:140]}"
            continue

    return False, last_err, {}


def evaluate_deposit_message(
    text: str,
    expected_amount: Optional[float] = None,
    method: Optional[str] = None,
) -> VerificationResult:
    raw_txt = (text or "").strip()
    if not raw_txt:
        return VerificationResult(decision="rejected", reason="Empty deposit message.")

    detected_method, ref_id, text_amt = extract_payment_details(raw_txt, method)
    receipt_url = extract_receipt_url(raw_txt)

    if not ref_id and not receipt_url:
        return VerificationResult(
            decision="rejected",
            reason="No transaction reference or receipt URL found in message.",
            method=detected_method,
            amount=text_amt,
        )

    candidates = [c for c in [ref_id, ref_id.upper() if ref_id else "", receipt_url] if c]
    if candidates and is_tx_already_used(candidates):
        return VerificationResult(
            decision="rejected",
            reason="Transaction reference has already been used.",
            method=detected_method,
            reference=ref_id,
            receipt_url=receipt_url,
            amount=text_amt,
        )

    api_key = _get_verify_et_api_key()
    if not api_key:
        return VerificationResult(
            decision="rejected",
            reason="Verify.et API key is not configured.",
            method=detected_method,
            reference=ref_id,
            receipt_url=receipt_url,
            amount=text_amt,
        )

    ok_call, err_msg, api_data = _call_verify_et_api(
        api_key=api_key,
        method=detected_method,
        reference=ref_id,
        receipt_url=receipt_url,
        expected_amount=expected_amount if expected_amount is not None else text_amt,
    )
    if not ok_call:
        return VerificationResult(
            decision="rejected",
            reason=err_msg or "Verification failed on verify.et.",
            method=detected_method,
            reference=ref_id,
            receipt_url=receipt_url,
            amount=text_amt,
            raw=api_data,
        )

    inner = api_data.get("data") if isinstance(api_data.get("data"), dict) else {}
    status_val = str(
        api_data.get("status")
        or inner.get("status")
        or api_data.get("state")
        or inner.get("state")
        or ""
    ).strip().lower()
    is_valid_flag = (
        api_data.get("valid") is True
        or api_data.get("verified") is True
        or api_data.get("ok") is True
        or inner.get("valid") is True
        or inner.get("verified") is True
        or status_val in ("valid", "verified", "approved", "success", "completed", "paid")
    )
    if not is_valid_flag:
        reason_out = str(
            api_data.get("message")
            or inner.get("message")
            or api_data.get("reason")
            or "Receipt could not be verified by verify.et."
        )
        return VerificationResult(
            decision="rejected",
            reason=reason_out,
            method=detected_method,
            reference=ref_id,
            receipt_url=receipt_url,
            amount=text_amt,
            raw=api_data,
        )

    verified_ref = str(
        api_data.get("reference")
        or api_data.get("transaction_id")
        or inner.get("reference")
        or inner.get("transaction_id")
        or ref_id
        or ""
    ).strip().upper()

    if not verified_ref:
        return VerificationResult(
            decision="rejected",
            reason="Missing verified transaction reference.",
            method=detected_method,
            receipt_url=receipt_url,
            amount=text_amt,
            raw=api_data,
        )

    if is_tx_already_used([verified_ref, verified_ref.upper()]):
        return VerificationResult(
            decision="rejected",
            reason="Transaction reference has already been used.",
            method=detected_method,
            reference=verified_ref,
            receipt_url=receipt_url,
            amount=text_amt,
            raw=api_data,
        )

    verified_amt = None
    for cand_val in (
        api_data.get("amount"),
        api_data.get("settled_amount"),
        api_data.get("transferred_amount"),
        inner.get("amount"),
        inner.get("settled_amount"),
        inner.get("transferred_amount"),
        text_amt,
    ):
        parsed_v = _parse_amount(cand_val)
        if parsed_v is not None:
            verified_amt = parsed_v
            break

    if verified_amt is None or verified_amt <= 0:
        return VerificationResult(
            decision="rejected",
            reason="Could not determine verified amount.",
            method=detected_method,
            reference=verified_ref,
            receipt_url=receipt_url,
            amount=text_amt,
            raw=api_data,
        )

    target_amt = expected_amount if expected_amount is not None and float(expected_amount) > 0 else verified_amt
    if abs(float(verified_amt) - float(target_amt)) > 0.009:
        return VerificationResult(
            decision="rejected",
            reason=f"Verified amount {verified_amt:.2f} ETB does not match expected {float(target_amt):.2f} ETB.",
            method=detected_method,
            reference=verified_ref,
            receipt_url=receipt_url,
            amount=text_amt,
            verified_amount=verified_amt,
            raw=api_data,
        )

    return VerificationResult(
        decision="approved",
        reason="Verified via verify.et",
        method=detected_method,
        reference=verified_ref,
        receipt_url=receipt_url,
        amount=text_amt if text_amt is not None else verified_amt,
        verified_amount=verified_amt,
        raw=api_data,
    )
