from game_engine import persist_pending_transfers_to_db, persist_user_to_db, load_persisted_state_from_db
import hashlib
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
import uuid
from typing import Dict, Optional

from flask import Flask, Response, jsonify, render_template_string, request

import config as _cfg_mod
from config import (
    ADMIN_USERNAME,
    BOT_TOKEN,
    BOT_USERNAME,
    MIN_DEPOSIT_ETB,
    MIN_WITHDRAW_ETB,
    PAYMENT_ACCOUNTS,
    REFERRAL_BONUS_ETB,
    WEBAPP_URL,
    WELCOME_BONUS_ETB,
)
from database import (
    auto_approve_verified_deposit,
    extract_receipt_url as _db_extract_receipt_url,
    is_tx_already_used,
    parse_receipt_proof,
)
import payment_verify

DEPOSIT_LOCK = threading.Lock()
PENDING_DEPOSITS = []
USED_IMAGE_HASHES = set()
VERIFIED_RECEIPTS = {}


def _get_env_first(key: str, default: str = "") -> str:
    env_val = os.environ.get(key)
    if env_val is not None and str(env_val).strip() != "":
        return str(env_val).strip()
    cfg_val = getattr(_cfg_mod, key, None)
    if cfg_val is not None and str(cfg_val).strip() != "":
        return str(cfg_val).strip()
    return default


def _get_receiver_account_info(bank_key: str):
    b_norm = "CBE" if (bank_key or "").strip().lower() == "cbe" else "Telebirr"
    cfg_acct = PAYMENT_ACCOUNTS.get(b_norm) or {}
    if b_norm == "CBE":
        acct_num = (
            _get_env_first("EXPECTED_CBE_ACCOUNT", "")
            or _get_env_first("CBE_ACCOUNT_NUMBER", "")
            or str(cfg_acct.get("account_number") or "")
        ).strip()
        acct_name = (
            _get_env_first("EXPECTED_CBE_NAME", "")
            or _get_env_first("EXPECTED_RECEIVER_NAME", "")
            or str(cfg_acct.get("account_name") or "")
        ).strip()
    else:
        acct_num = (
            _get_env_first("EXPECTED_TELEBIRR_ACCOUNT", "")
            or _get_env_first("TELEBIRR_NUMBER", "")
            or str(cfg_acct.get("account_number") or "")
        ).strip()
        acct_name = (
            _get_env_first("EXPECTED_TELEBIRR_NAME", "")
            or _get_env_first("EXPECTED_RECEIVER_NAME", "")
            or str(cfg_acct.get("account_name") or "")
        ).strip()
    return b_norm, acct_num, acct_name


def extract_receipt_url(text: str) -> str:
    if not text:
        return ""
    no_nl = re.sub(r"[\r\n]+", "", text.strip())
    no_nl = re.sub(r"(?i)([A-Za-z0-9_\-./=]+?)(for\s*feedback\s*:)", r"\1 \2", no_nl)

    m_cbe = re.search(
        r"https?://(?:mbreciept\.cbe\.com\.et|mbreceipt\.cbe\.com\.et|apps\.cbe\.com\.et|mb\.cbe\.com\.et)/[A-Za-z0-9_\-./=?&%]+",
        no_nl,
        re.IGNORECASE,
    )
    if m_cbe:
        url = re.sub(r"\s+", "", m_cbe.group(0))
        url = re.split(r"(?i)forfeedback", url)[0]
        return url.rstrip(".,!?)]\"'':")

    m_tb = re.search(
        r"https?://transactioninfo\.ethiotelecom\.et/[A-Za-z0-9_\-./=?&%]+",
        no_nl,
        re.IGNORECASE,
    )
    if m_tb:
        url = re.sub(r"\s+", "", m_tb.group(0))
        return url.rstrip(".,!?)]\"'':")

    u = _db_extract_receipt_url(no_nl)
    if u and "forms.gle" not in u.lower() and "docs.google.com" not in u.lower():
        return re.sub(r"\s+", "", u).rstrip(".,!?)]\"'':")

    for m_any in re.finditer(r"https?://[^\s\"'<>)\]]+", no_nl, re.IGNORECASE):
        cand = m_any.group(0).rstrip(".,!?)]\"'':")
        if "forms.gle" not in cand.lower() and "docs.google.com" not in cand.lower():
            return cand
    return ""


def extract_transaction_id(text: str, bank: str = "") -> str:
    if not text:
        return ""
    eft_m = re.search(r"\b(EFT[A-Z0-9]{4,24})\b", text, re.IGNORECASE)
    if eft_m:
        return eft_m.group(1).strip().upper()
    ft_m = re.search(r"\b(FT[A-Z0-9]{6,24})\b", text, re.IGNORECASE)
    if ft_m:
        return ft_m.group(1).strip().upper()
    try:
        _, tx_id, _ = payment_verify.extract_payment_details(text, method=bank or None)
        if tx_id:
            return str(tx_id).strip().upper()
    except Exception:
        pass
    _, parsed_tx = parse_receipt_proof(text)
    return str(parsed_tx or "").strip().upper()


def _detect_provider_from_url_and_text(receipt_url: str, raw_text: str) -> str:
    u_low = (receipt_url or "").lower()
    t_low = (raw_text or "").lower()
    if "cbe.com.et" in u_low or re.search(r"\b(FT[A-Z0-9]{6,24}|EFT[A-Z0-9]{4,24})\b", raw_text or "", re.IGNORECASE):
        return "CBE"
    if "ethiotelecom.et" in u_low or "telebirr" in t_low or "ቴሌብር" in t_low:
        return "Telebirr"
    if "cbe" in t_low or "ንግድ ባንክ" in t_low or "commercial bank" in t_low:
        return "CBE"
    return ""


def _parse_amount_number(val):
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        num = round(float(val), 2)
        return num if num > 0 else None
    match = re.search(r"[0-9]+(?:,[0-9]{3})*(?:\.[0-9]{1,2})?", str(val))
    if not match:
        return None
    try:
        num = round(float(match.group(0).replace(",", "")), 2)
        return num if num > 0 else None
    except (TypeError, ValueError):
        return None


def _get_links_et_api_key() -> str:
    return (
        os.environ.get("LINKS_ET_API_KEY")
        or getattr(_cfg_mod, "LINKS_ET_API_KEY", "")
        or ""
    ).strip()


def _get_verify_et_api_key() -> str:
    return (
        os.environ.get("VERIFY_ET_API_KEY")
        or os.environ.get("VERIFYET_API_KEY")
        or getattr(_cfg_mod, "VERIFY_ET_API_KEY", "")
        or ""
    ).strip()


def _verify_via_verify_et(
    receipt_url: str,
    raw_text: str,
    expected_amount: float,
    bank_key: str,
    receiver_account: str,
    receiver_name: str,
) -> dict:
    api_key = _get_verify_et_api_key()
    if not api_key:
        return {"configured": False, "ok": False, "error": "VERIFY_ET_API_KEY በEnvironment ላይ አልተዋቀረም።"}
    try:
        import requests
    except Exception:
        return {"configured": True, "ok": False, "error": "requests ቤተ-መጽሐፍት አልተገኘም።"}

    ref_cand = extract_transaction_id(raw_text, bank_key)
    custom_ep = (os.environ.get("VERIFY_ET_URL") or getattr(_cfg_mod, "VERIFY_ET_URL", "") or "").strip()
    endpoints = [
        custom_ep or "https://verify.et/api/v1/verify",
        "https://verify.et/api/v1/verify",
        "https://api.verify.et/api/v1/verify",
        "https://verify.et/api/verify",
    ]
    seen_ep = set()
    uniq_eps = []
    for ep in endpoints:
        if ep and ep not in seen_ep:
            seen_ep.add(ep)
            uniq_eps.append(ep)

    payload = {
        "method": bank_key or "Telebirr",
        "provider": (bank_key or "telebirr").lower(),
        "url": receipt_url,
        "receipt_url": receipt_url,
        "reference": ref_cand,
        "transaction_id": ref_cand,
        "transactionNumber": receipt_url or ref_cand,
        "amount": round(float(expected_amount), 2),
        "expected_amount": round(float(expected_amount), 2),
    }
    if receiver_account:
        payload["receiver_account"] = receiver_account
        payload["account_number"] = receiver_account
        payload["settlementAccount"] = receiver_account
    if receiver_name:
        payload["receiver_name"] = receiver_name
        payload["account_name"] = receiver_name

    headers = {
        "Authorization": f"Bearer {api_key}",
        "x-api-key": api_key,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    last_err = "Verify.et ደረሰኙን ማረጋገጥ አልቻለም።"
    for ep in uniq_eps:
        try:
            resp = requests.post(ep, json=payload, headers=headers, timeout=(3.0, 7.0))
            if resp.status_code in (404, 405):
                continue
            try:
                data = resp.json()
            except ValueError:
                data = {}
            if not isinstance(data, dict):
                data = {}
            if resp.status_code != 200:
                last_err = str(
                    data.get("message")
                    or data.get("error")
                    or data.get("detail")
                    or f"Verify.et HTTP {resp.status_code} መልስ ሰጥቷል።"
                )
                return {"configured": True, "ok": False, "error": last_err, "raw": data}

            inner = data.get("data") if isinstance(data.get("data"), dict) else {}
            st_val = str(
                data.get("status")
                or inner.get("status")
                or data.get("state")
                or inner.get("state")
                or ""
            ).strip().lower()
            valid = (
                data.get("valid") is True
                or data.get("verified") is True
                or data.get("ok") is True
                or inner.get("valid") is True
                or inner.get("verified") is True
                or st_val in ("valid", "verified", "approved", "success", "completed", "paid")
            )
            if not valid:
                reason = str(
                    data.get("message")
                    or inner.get("message")
                    or data.get("reason")
                    or "ደረሰኙ ህጋዊ ወይም የተሟላ አይደለም።"
                )
                return {"configured": True, "ok": False, "error": reason, "raw": data}

            ver_ref = str(
                data.get("reference")
                or data.get("transaction_id")
                or inner.get("reference")
                or inner.get("transaction_id")
                or ref_cand
                or ""
            ).strip().upper()
            if not ver_ref:
                return {"configured": True, "ok": False, "error": "የግብይት መለያ ቁጥር (Reference) አልተገኘም።", "raw": data}

            ver_amt = None
            for c_val in (
                data.get("amount"),
                data.get("settled_amount"),
                data.get("transferred_amount"),
                inner.get("amount"),
                inner.get("settled_amount"),
                inner.get("transferred_amount"),
            ):
                p_amt = _parse_amount_number(c_val)
                if p_amt is not None:
                    ver_amt = p_amt
                    break
            if ver_amt is None:
                return {
                    "configured": True,
                    "ok": False,
                    "error": "ከደረሰኙ የተረጋገጠ የገንዘብ መጠን ማግኘት አልተቻለም።",
                    "raw": data,
                }
            if abs(ver_amt - float(expected_amount)) > 0.009:
                return {
                    "configured": True,
                    "ok": False,
                    "error": f"የተረጋገጠው መጠን {ver_amt:.2f} ETB ነው፤ ነገር ግን እርስዎ ያስገቡት/የጠየቁት መጠን {float(expected_amount):.2f} ETB ነው።",
                    "raw": data,
                }

            return {
                "configured": True,
                "ok": True,
                "ref": ver_ref,
                "amount": ver_amt,
                "date_str": str(data.get("date") or data.get("paymentDate") or inner.get("date") or time.strftime("%Y-%m-%d")),
                "raw": data,
            }
        except Exception as exc:
            last_err = f"Verify.et የግንኙነት/የስርዓት ችግር: {str(exc)[:140]}"
            continue

    return {"configured": True, "ok": False, "error": last_err}


def _verify_via_links_et(
    receipt_url: str,
    exp_amount: float,
    bank_key: str,
    receiver_account: str,
    receiver_name: str,
) -> dict:
    api_key = _get_links_et_api_key()
    if not api_key:
        return {"configured": False, "ok": False, "error": "LINKS_ET_API_KEY በEnvironment ላይ አልተዋቀረም።"}
    try:
        import requests
    except Exception:
        return {"configured": True, "ok": False, "error": "requests ቤተ-መጽሐፍት አልተገኘም።"}

    payload = {
        "url": receipt_url,
        "expect": {"amount": exp_amount},
        "waitMs": 3500,
    }
    if receiver_account:
        payload["expect"]["receiverAccount"] = receiver_account
    if receiver_name:
        payload["expect"]["receiverName"] = receiver_name

    try:
        headers = {
            "x-api-key": api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Idempotency-Key": str(uuid.uuid4()),
        }
        response = requests.post(
            "https://links.et/api/verify",
            headers=headers,
            json=payload,
            timeout=(3.0, 7.0),
        )
        try:
            data = response.json()
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {}

        if response.status_code == 202 or data.get("processingStatus") == "queued":
            request_id = str(data.get("requestId") or "").strip()
            if not request_id:
                return {"configured": True, "ok": False, "error": "Links.et ደረሰኙን በወረፋ አስቀምጦ requestId አልሰጠም።"}
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                time.sleep(1.0)
                poll_response = requests.get(
                    f"https://links.et/api/verify/{urllib.parse.quote(request_id, safe='')}",
                    headers={"x-api-key": api_key, "Accept": "application/json"},
                    timeout=(2.5, 4.5),
                )
                try:
                    poll_data = poll_response.json()
                except ValueError:
                    poll_data = {}
                if not isinstance(poll_data, dict):
                    poll_data = {}
                poll_status = str(poll_data.get("processingStatus") or "").lower()
                if poll_status in ("completed", "failed") or poll_response.status_code in (200, 400, 502):
                    response, data = poll_response, poll_data
                    break
            else:
                return {"configured": True, "ok": False, "error": "Links.et ማረጋገጫ ጊዜው አልፎበታል (Timed out)። እባክዎ እንደገና ይሞክሩ።"}

        if response.status_code != 200 or data.get("ok") is not True:
            return {
                "configured": True,
                "ok": False,
                "error": str(data.get("error") or f"Links.et ማረጋገጥ አልተሳካም (HTTP {response.status_code})።"),
            }

        receipt = data.get("receipt") if isinstance(data.get("receipt"), dict) else {}
        history = data.get("history") if isinstance(data.get("history"), dict) else {}
        receiver_check = data.get("receiverCheck") if isinstance(data.get("receiverCheck"), dict) else {}
        amount_check = data.get("amountCheck") if isinstance(data.get("amountCheck"), dict) else {}

        if history.get("checkedBefore") is True:
            return {"configured": True, "ok": False, "already_used": True, "error": "ይህ ደረሰኝ ቀድሞ ተረጋግጦ ጥቅም ላይ ውሏል።"}
        if receiver_check.get("match") is not True:
            acct_hint = f" ({receiver_name or receiver_account})" if (receiver_name or receiver_account) else ""
            return {
                "configured": True,
                "ok": False,
                "error": f"ገንዘቡ የተላከው ወደ ትክክለኛው የተቀባይ አካውንት{acct_hint} አይደለም።",
            }
        if amount_check.get("match") is not True:
            paid = amount_check.get("paid")
            return {
                "configured": True,
                "ok": False,
                "error": f"በደረሰኙ ላይ ያለው የገንዘብ መጠን ({paid} ETB) ከተጠየቀው መጠን ({exp_amount:.2f} ETB) ጋር አይመሳሰልም።",
            }

        provider = str(data.get("providerKey") or "").lower()
        source = str(receipt.get("source") or "")
        if provider not in ("telebirr", "cbe"):
            return {"configured": True, "ok": False, "error": f"የማይደገፍ የክፍያ አቅራቢ: {provider or 'ያልታወቀ'}።"}
        if bank_key == "cbe" and provider != "cbe":
            return {"configured": True, "ok": False, "error": "የመረጡት CBE ነው፣ ነገር ግን የላኩት ደረሰኝ የCBE ደረሰኝ አይደለም።"}
        if bank_key == "telebirr" and provider != "telebirr":
            return {"configured": True, "ok": False, "error": "የመረጡት Telebirr ነው፣ ነገር ግን የላኩት ደረሰኝ የTelebirr ደረሰኝ አይደለም።"}

        status = str(
            receipt.get("transactionStatus")
            or receipt.get("status")
            or receipt.get("upstreamStatus")
            or ""
        ).strip().lower()
        if status and status not in ("completed", "complete", "success", "successful", "succeeded"):
            return {"configured": True, "ok": False, "error": f"የግብይቱ ሁኔታ የተጠናቀቀ (Completed) አይደለም (ሁኔታ: {status})።"}
        if source == "mb-json" and status != "completed":
            return {"configured": True, "ok": False, "error": f"የCBE ግብይት አልተጠናቀቀም (ሁኔታ: {status or 'ያልታወቀ'})።"}
        if not status and source not in ("cbe-pdf",):
            return {"configured": True, "ok": False, "error": "ደረሰኙ ግብይቱ መጠናቀቁን አያሳይም።"}

        ref = str(
            receipt.get("receiptNo")
            or receipt.get("reference")
            or receipt.get("transactionReference")
            or receipt.get("transactionId")
            or ""
        ).strip().upper()
        if not ref:
            return {"configured": True, "ok": False, "error": "ከደረሰኙ የግብይት መለያ ቁጥር (Reference) ማግኘት አልተቻለም።"}

        paid = _parse_amount_number(amount_check.get("paid"))
        if paid is None:
            paid = _parse_amount_number(
                receipt.get("settledAmount")
                or receipt.get("transferredAmount")
                or receipt.get("creditAmount")
                or receipt.get("amount")
            )
        if paid is None:
            return {"configured": True, "ok": False, "error": "ከደረሰኙ የተረጋገጠ የገንዘብ መጠን ማግኘት አልተቻለም።"}
        if abs(paid - exp_amount) > 0.009:
            return {
                "configured": True,
                "ok": False,
                "error": f"የተረጋገጠው መጠን {paid:.2f} ETB ነው፤ የተጠየቀው ግን {exp_amount:.2f} ETB ነው።",
            }

        return {
            "configured": True,
            "ok": True,
            "ref": ref,
            "amount": paid,
            "date_str": str(receipt.get("paymentDate") or receipt.get("transactionDate") or time.strftime("%Y-%m-%d")),
            "provider": provider,
            "raw": data,
        }
    except Exception as exc:
        return {"configured": True, "ok": False, "error": f"Links.et የግንኙነት ችግር: {str(exc)[:140]}"}


def _fetch_and_parse_receipt_page(receipt_url: str, expected_amount: Optional[float] = None, bank: str = "", raw_text: str = "") -> dict:
    result = {
        "ok": False,
        "verified": False,
        "error": "",
        "raw_text": "",
        "ref": "",
        "amount": None,
        "date_str": "",
        "recipient_ok": False,
        "already_used": False,
        "page_fetched": False,
    }
    if not receipt_url:
        result["error"] = "የደረሰኝ ሊንክ (URL) አልተገኘም። እባክዎ ኦፊሴላዊ የቴሌብር ወይም የCBE ደረሰኝ ሊንክ ይላኩ።"
        return result

    try:
        parsed = urllib.parse.urlparse(receipt_url)
    except Exception:
        parsed = None

    allowed_hosts = {
        "transactioninfo.ethiotelecom.et",
        "mbreciept.cbe.com.et",
        "mbreceipt.cbe.com.et",
        "apps.cbe.com.et",
        "mb.cbe.com.et",
    }
    if not parsed or parsed.scheme != "https" or (parsed.hostname or "").lower() not in allowed_hosts:
        result["error"] = "የደረሰኝ ሊንኩ ትክክለኛ አይደለም። የኢትዮ ቴሌኮም ወይም የንግድ ባንክ (CBE) HTTPS ሊንክ ይጠቀሙ።"
        return result

    bank_key = (bank or _detect_provider_from_url_and_text(receipt_url, raw_text)).strip().lower()
    _, receiver_account, receiver_name = _get_receiver_account_info(bank_key)
    if not receiver_account and not receiver_name:
        result["error"] = "የተቀባይ አካውንት መረጃ በEnvironment ወይም በconfig.py ላይ አልተዋቀረም።"
        return result

    exp_amount = _parse_amount_number(expected_amount)
    if exp_amount is None:
        result["error"] = "የዲፖዚት መጠን አልተገኘም። እባክዎ የብር መጠኑን አስገብተው እንደገና ይሞክሩ።"
        return result

    has_verify = bool(_get_verify_et_api_key())
    has_links = bool(_get_links_et_api_key())
    if not has_verify and not has_links:
        result["error"] = "VERIFY_ET_API_KEY እና LINKS_ET_API_KEY በEnvironment ላይ አልተዋቀሩም።"
        return result

    v_res = _verify_via_verify_et(receipt_url, raw_text, exp_amount, bank_key, receiver_account, receiver_name) if has_verify else None
    l_res = _verify_via_links_et(receipt_url, exp_amount, bank_key, receiver_account, receiver_name) if has_links else None

    if v_res is not None and not v_res.get("ok"):
        if v_res.get("already_used"):
            result["already_used"] = True
        result["error"] = f"[Verify.et] {v_res.get('error') or 'ማረጋገጥ አልተቻለም።'}"
        return result

    if l_res is not None and not l_res.get("ok"):
        if l_res.get("already_used"):
            result["already_used"] = True
        result["error"] = f"[Links.et] {l_res.get('error') or 'ማረጋገጥ አልተቻለም።'}"
        return result

    chosen = l_res if (l_res and l_res.get("ok")) else v_res
    if not chosen or not chosen.get("ok"):
        result["error"] = "ደረሰኙን በVerify.et / Links.et ማረጋገጥ አልተቻለም።"
        return result

    if v_res and l_res and v_res.get("ok") and l_res.get("ok"):
        if v_res.get("ref") and l_res.get("ref") and str(v_res["ref"]).upper() != str(l_res["ref"]).upper():
            result["error"] = f"የሪፈረንስ ቁጥር አልተመሳሰለም (Verify.et: {v_res['ref']} vs Links.et: {l_res['ref']})።"
            return result

    merged_raw = {
        "verify_et": (v_res or {}).get("raw"),
        "links_et": (l_res or {}).get("raw"),
    }
    result.update(
        {
            "ok": True,
            "verified": True,
            "raw_text": json.dumps(merged_raw, ensure_ascii=False)[:5000],
            "ref": str(chosen.get("ref") or "").strip().upper(),
            "amount": float(chosen.get("amount")),
            "date_str": str(chosen.get("date_str") or time.strftime("%Y-%m-%d")),
            "recipient_ok": True,
            "page_fetched": True,
        }
    )
    return result


class _InlineDepositController:
    """
    Immediate deposit verifier using Environment-configured accounts, Links.et, and Verify.et.
    Credits balance immediately on valid receipt and returns exact Amharic rejection reasons on failure.
    """

    def __init__(self, notify_admin_fn=None):
        self.notify_admin_fn = notify_admin_fn

    def verify_and_commit_deposit(
        self,
        user_id: str,
        amount: float,
        bank: str,
        text: str,
        username: str = "",
        credit_callback=None,
        expected_amount: Optional[float] = None,
    ):
        txt = (text or "").strip()
        if not txt:
            return (
                False,
                "ምንም የክፍያ መረጃ (SMS ወይም ሊንክ) አልተላከም። እባክዎ የደረሰዎትን SMS ወይም የደረሰኝ ሊንክ ይላኩ።",
                False,
            )

        clean_txt = re.sub(r"\s+", " ", txt)
        receipt_url = extract_receipt_url(clean_txt)
        selected_bank = (bank or "").strip()

        detected_provider = _detect_provider_from_url_and_text(receipt_url, clean_txt)
        if selected_bank == "CBE" and detected_provider == "Telebirr":
            return False, "CBE መርጠዋል፣ ነገር ግን የላኩት የቴሌብር (Telebirr) SMS/ሊንክ ነው።", False
        if selected_bank == "Telebirr" and detected_provider == "CBE":
            return False, "Telebirr መርጠዋል፣ ነገር ግን የላኩት የንግድ ባንክ (CBE) SMS/ሊንክ ነው።", False

        pre_ref = extract_transaction_id(clean_txt, selected_bank or detected_provider)
        if not receipt_url and not pre_ref:
            return (
                False,
                "በላኩት መልዕክት ውስጥ የክፍያ መለያ ቁጥር (Transaction ID) ወይም የደረሰኝ ሊንክ አልተገኘም። እባክዎ ሙሉውን SMS ወይም ሊንክ ይላኩ።",
                False,
            )

        if pre_ref and (
            is_tx_already_used([pre_ref, pre_ref.upper(), pre_ref.lower()])
            or is_receipt_used_db(pre_ref)
            or is_receipt_used_db(pre_ref.upper())
        ):
            return False, f"ይህ የክፍያ መለያ ቁጥር ({pre_ref}) ቀድሞ ጥቅም ላይ ውሏል! አዲስ ደረሰኝ ይጠቀሙ።", False

        if not receipt_url:
            return (
                False,
                "የደረሰኝ ሊንክ (https://...) አልተካተተም። ክፍያውን በፍጥነት እና በትክክል ለማረጋገጥ የደረሰኝ ሊንኩን ይላኩ።",
                False,
            )

        expected = expected_amount if expected_amount is not None and float(expected_amount) > 0 else amount
        page = _fetch_and_parse_receipt_page(receipt_url, expected_amount=expected, bank=selected_bank, raw_text=clean_txt)
        if not page.get("ok"):
            if page.get("already_used"):
                return False, f"ይህ ደረሰኝ ({page.get('ref') or pre_ref}) ቀድሞ ጥቅም ላይ ውሏል።", False
            return False, f"{page.get('error') or 'ደረሰኙን ማረጋገጥ አልተቻለም።'}", False

        page_text = page.get("raw_text") or ""
        page_ref = (page.get("ref") or "").strip().upper()
        verified_amt = page.get("amount")
        date_str = page.get("date_str") or time.strftime("%Y-%m-%d")
        ref = page_ref
        if not ref:
            return False, "ከባንኩ የግብይት መለያ ቁጥር (Transaction ID) ማግኘት አልተቻለም።", False

        if is_tx_already_used([ref, ref.upper(), ref.lower()]) or is_receipt_used_db(ref):
            return False, f"ይህ የክፍያ መለያ ቁጥር ({ref}) ቀድሞ ጥቅም ላይ ውሏል! አዲስ ደረሰኝ ይጠቀሙ።", False

        if verified_amt is None or float(verified_amt) <= 0:
            return False, "ከባንኩ የተረጋገጠ የክፍያ መጠን አልተገኘም።", False
        net_amt = round(float(verified_amt), 2)
        if net_amt < float(MIN_DEPOSIT_ETB):
            return False, f"ዝቅተኛው የዲፖዚት መጠን {float(MIN_DEPOSIT_ETB):.0f} ETB ነው፤ የተላከው {net_amt:.2f} ETB ብቻ ነው።", False
        if abs(net_amt - float(expected)) > 0.009:
            return (
                False,
                f"የተረጋገጠው የገንዘብ መጠን {net_amt:.2f} ETB ነው፤ ነገር ግን የተጠየቀው መጠን {float(expected):.2f} ETB ነው።",
            )

        bonus = round(net_amt * 0.10, 2) if net_amt >= 200.0 else 0.0
        total_to_credit = round(net_amt + bonus, 2)
        final_ref = ref
        final_bank = (
            selected_bank
            or detected_provider
            or ("CBE" if "cbe" in clean_txt.lower() else "Telebirr")
        )

        with DEPOSIT_LOCK:
            if is_tx_already_used([final_ref, final_ref.upper(), final_ref.lower()]) or is_receipt_used_db(final_ref):
                return False, f"ይህ የክፍያ መለያ ቁጥር ({final_ref}) ቀድሞ ጥቅም ላይ ውሏል! አዲስ ደረሰኝ ይጠቀሙ።", False

            record_verified_deposit_db(final_ref, str(user_id), final_bank, net_amt, date_str, final_ref)

            uid_int = int(user_id) if str(user_id).isdigit() else 0
            if uid_int:
                try:
                    res = auto_approve_verified_deposit(
                        user_id=uid_int,
                        method=final_bank,
                        tx_id=final_ref,
                        amount=total_to_credit,
                        raw_text=f"{clean_txt} | VERIFIED: {page_text[:1000]}",
                        verification_note=f"verified ({net_amt:.2f} + {bonus:.2f} bonus, ref={final_ref})",
                    )
                    if isinstance(res, dict) and res.get("status") == "duplicate":
                        return False, f"ይህ የክፍያ መለያ ቁጥር ({final_ref}) ቀድሞ ጥቅም ላይ ውሏል!", False
                except Exception as exc:
                    print(f"[receipt-verification] DB log warning: {exc}")

            if callable(credit_callback):
                credit_callback(user_id, total_to_credit, final_ref, final_bank)

        msg = f"ክፍያው በትክክል ተረጋግጧል! +{net_amt:.2f} ETB ወደ ባላንስዎ ወዲያውኑ ተጨምሯል።"
        if bonus > 0:
            msg += f" (+{bonus:.2f} ETB የ10% ቦነስ ጨምሮ ጠቅላላ +{total_to_credit:.2f} ETB ተጨምሯል!)"
        return True, msg, False


from game_engine import (
    BINGO_ACTIVE_BET,
    BINGO_ROOMS,
    CARTELAS,
    CURRENT_LANG,
    ROOM_LOCK,
    USERS,
    WALLET_LOCK,
    WITHDRAW_REQUESTS,
    calculate_room_prize,
    find_user_by_phone_or_username,
    format_call,
    get_current_bingo_room,
    get_user,
    make_bingo_room,
    record_history,
    sync_all_rooms_to_clock,
)
import sqlite3
_SEC_ADMIN_ID = getattr(_cfg_mod, "ADMIN_ID", os.environ.get("ADMIN_ID", ""))
_SEC_ADMIN_USERNAME = getattr(_cfg_mod, "ADMIN_USERNAME", ADMIN_USERNAME)
from database import DB_PATH as _SEC_DB_PATH, get_conn as _SEC_get_conn, is_tx_already_used as _sec_tx_used

_SEC_LOCK = threading.Lock()
_SEC_RATE_MAP = {}
_SEC_FLOWS = {}
_SEC_VERIFIED_TX = set()
_SEC_FRAUD = {}
_SEC_DEP_SEQ = 0

def _sec_tx_used(tx_list) -> bool:
    if not tx_list:
        return False
    for item in tx_list:
        if not item:
            continue
        s = str(item).strip().upper()
        if not s:
            continue
        if s in _SEC_VERIFIED_TX:
            return True
        try:
            if is_tx_already_used([s]):
                return True
        except Exception:
            pass
    return False


def _ensure_sec_tables():
    conn = _SEC_get_conn()
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_flows (
                user_id TEXT PRIMARY KEY,
                flow_json TEXT NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS fraud_strikes (
                user_id TEXT PRIMARY KEY,
                strike_count INTEGER NOT NULL DEFAULT 0,
                banned INTEGER NOT NULL DEFAULT 0,
                last_reason TEXT NOT NULL DEFAULT '',
                updated_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS verified_deposits_log (
                proof_key TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                bank TEXT NOT NULL,
                amount REAL NOT NULL,
                receipt_date TEXT NOT NULL,
                raw_ref TEXT NOT NULL,
                created_at REAL NOT NULL
            )
            """
        )
        conn.commit()
    except Exception:
        pass
    finally:
        conn.close()


try:
    _ensure_sec_tables()
    load_persisted_state_from_db()
except Exception:
    pass


def check_api_rate_limit(client_ip: str, limit: int = 120, window_sec: float = 60.0) -> bool:
    now = time.time()
    with _SEC_LOCK:
        arr = [t for t in _SEC_RATE_MAP.get(client_ip, []) if now - t < window_sec]
        if len(arr) >= limit:
            _SEC_RATE_MAP[client_ip] = arr
            return False
        arr.append(now)
        _SEC_RATE_MAP[client_ip] = arr
        return True


def log_security_event(event: str, source: str = "", details: str = ""):
    pass


def verify_telegram_webhook_secret(secret_token: str) -> bool:
    expected = (os.environ.get("TELEGRAM_WEBHOOK_SECRET") or "").strip()
    if not expected:
        return True
    return (secret_token or "").strip() == expected


def sanitize_user_id(raw_uid) -> str:
    s = "".join(ch for ch in str(raw_uid or "") if ch.isalnum() or ch in ("_", "-"))
    return (s or "user_demo")[:64]


def is_admin_user(tg_uid: str = "", username: str = "", users_map=None) -> bool:
    uid_s = str(tg_uid or "").strip()
    adm_id_s = str(_SEC_ADMIN_ID or "").strip()
    if adm_id_s and uid_s and uid_s == adm_id_s:
        return True
    u_clean = (username or "").lstrip("@").strip().lower()
    a_clean = (_SEC_ADMIN_USERNAME or "").lstrip("@").strip().lower()
    if a_clean and u_clean and u_clean == a_clean:
        return True
    return False


def get_fraud_status_db(user_id: str):
    return 0, False


def is_receipt_used_db(proof_key: str) -> bool:
    k = (proof_key or "").strip().upper()
    if not k:
        return False
    if k in _SEC_VERIFIED_TX or _sec_tx_used([k]):
        return True
    try:
        conn = _SEC_get_conn()
        try:
            row = conn.execute(
                "SELECT 1 FROM verified_deposits_log WHERE UPPER(proof_key) = ? LIMIT 1",
                (k,),
            ).fetchone()
            return bool(row)
        finally:
            conn.close()
    except Exception:
        return False


def record_verified_deposit_db(proof_key: str, user_id: str, bank: str, amount: float, receipt_date: str = "", raw_ref: str = ""):
    k = (proof_key or "").strip().upper()
    if not k:
        return
    with _SEC_LOCK:
        _SEC_VERIFIED_TX.add(k)
    try:
        conn = _SEC_get_conn()
        try:
            conn.execute(
                """
                INSERT OR IGNORE INTO verified_deposits_log
                (proof_key, user_id, bank, amount, receipt_date, raw_ref, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (k, str(user_id), str(bank), float(amount), str(receipt_date), str(raw_ref), time.time()),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def next_deposit_number() -> int:
    global _SEC_DEP_SEQ
    with _SEC_LOCK:
        _SEC_DEP_SEQ += 1
        return _SEC_DEP_SEQ


def load_flow_db(user_id: str) -> dict:
    uid_s = str(user_id or "")
    try:
        conn = _SEC_get_conn()
        try:
            row = conn.execute("SELECT flow_json FROM user_flows WHERE user_id = ?", (uid_s,)).fetchone()
            if row and row[0]:
                obj = json.loads(row[0])
                if isinstance(obj, dict):
                    return {"step": obj.get("step"), "data": obj.get("data") or {}}
        finally:
            conn.close()
    except Exception:
        pass
    cur = _SEC_FLOWS.get(uid_s)
    if isinstance(cur, dict):
        return {"step": cur.get("step"), "data": dict(cur.get("data") or {})}
    return {"step": None, "data": {}}


def save_flow_db(user_id: str, flow_obj: dict):
    uid_s = str(user_id or "")
    payload = {"step": (flow_obj or {}).get("step"), "data": (flow_obj or {}).get("data") or {}}
    with _SEC_LOCK:
        _SEC_FLOWS[uid_s] = {"step": payload["step"], "data": dict(payload["data"])}
    try:
        conn = _SEC_get_conn()
        try:
            conn.execute(
                """
                INSERT INTO user_flows (user_id, flow_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    flow_json = excluded.flow_json,
                    updated_at = excluded.updated_at
                """,
                (uid_s, json.dumps(payload, ensure_ascii=False), time.time()),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass

MAX_CARTELAS = 500

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024

ADMIN_CHAT_IDS: set = set()
TTS_CACHE: Dict[str, bytes] = {}
PROCESSED_UPDATE_IDS: set = set()
LAST_ANNOUNCE_ROUND = {"last_ts": 0.0}
AUTO_NUDGE_INTERVAL_SEC = 1800  # Every 30 minutes
KEEP_ALIVE_INTERVAL_SEC = 240  # Every 4 minutes to keep free hosting awake 24/7


def _is_admin_user(tg_uid: str = "", username: str = "") -> bool:
    return is_admin_user(tg_uid=tg_uid, username=username, users_map=USERS)


def _record_admin_chat_if_match(chat_id, tg_uid: str = "", username: str = ""):
    if chat_id and _is_admin_user(tg_uid, username):
        ADMIN_CHAT_IDS.add(chat_id)


def _get_admin_targets() -> list:
    targets = []
    for cid in list(ADMIN_CHAT_IDS):
        if cid not in targets:
            targets.append(cid)
    raw_admin = (ADMIN_USERNAME or "@ethio_keno_play_26").strip()
    handle_target = raw_admin if raw_admin.startswith("@") else f"@{raw_admin}"
    if handle_target not in targets:
        targets.append(handle_target)
    return targets


def _is_valid_full_receipt_text(raw_text: str) -> bool:
    if not raw_text or not isinstance(raw_text, str):
        return False
    txt = raw_text.strip()
    has_url = bool(re.search(r"https?://[^\s]+", txt, re.IGNORECASE))
    has_tx = bool(
        re.search(r"\b((?:E?FT)[A-Z0-9]{6,22})\b", txt, re.IGNORECASE)
        or re.search(
            r"(?:transaction\s*(?:id|number|no|ref)?\s*[:#-]?\s*|ref\s*[:#-]?\s*|ቁጥር\s*[:#-]?\s*)([A-Z0-9]{8,20})\b",
            txt,
            re.IGNORECASE,
        )
    )
    has_kw = bool(
        re.search(
            r"(telebirr|ቴሌብር|cbe|commercial\s*bank|ንግድ\s*ባንክ|transaction|የክፍያ\s*ቁጥር|etb|ብር|birr)",
            txt,
            re.IGNORECASE,
        )
    )
    return bool((has_url or has_tx) and has_kw)


def _extract_net_amount_and_charge(text_blob: str, fallback_amount: float):
    def _num(pat):
        m = re.search(pat, text_blob or "", re.IGNORECASE)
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
    elif service_charge is None and total_paid is not None:
        service_charge = 0.0
        net_amount = total_paid
    elif service_charge is None and net_amount is not None:
        service_charge = 0.0
        total_paid = net_amount

    if net_amount is None or net_amount <= 0:
        net_amount = float(fallback_amount)
    if service_charge is None:
        service_charge = 0.0
    if total_paid is None:
        total_paid = round(net_amount + service_charge, 2)
    return round(net_amount, 2), round(service_charge, 2), round(total_paid, 2)


def _recipient_matches_configured_account(text_blob: str, bank_key: str = "") -> bool:
    _, acct_num, acct_name = _get_receiver_account_info(bank_key)
    low_blob = (text_blob or "").lower()
    candidates = [x.lower() for x in (acct_name, acct_num) if x and str(x).strip()]
    if not candidates:
        return True
    return any(cand in low_blob for cand in candidates)


def _notify_admin_fraud_attempt(
    user_id: str,
    bank: str,
    amount: float,
    reason: str,
    raw_text: str = "",
    tx_id: str = "",
    receipt_url: str = "",
    tg_photo_fid: str = "",
    strike_count: int = 0,
    banned: bool = False,
):
    u = get_user(user_id)
    uname = f"@{u['username']}" if u.get("username") else "N/A"
    phone = u.get("phone") or "N/A"
    status_line = "🚫 REMOVED / BANNED FROM BOT (>3 strikes)" if banned else f"⚠️ Fraud Strike: {strike_count}/3"
    alert_text = (
        f"🚨 FRAUD / DUPLICATE / REJECTED DEPOSIT ALERT\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 Player: {u.get('name') or user_id} ({uname})\n"
        f"🆔 User ID: {user_id}\n"
        f"📞 Phone: {phone}\n"
        f"🛡️ Status: {status_line}\n"
        f"🏦 Bank: {bank} | 💰 Amount: {amount:.2f} ETB\n"
        f"🧾 TX ID: {tx_id or 'N/A'}\n"
        f"🔗 Link: {receipt_url or 'N/A'}\n"
        f"📝 Details: {(raw_text or 'Text / Invalid Proof')[:220]}\n"
        f"⚠️ Reason: {reason}\n"
        f"🕒 Time: {time.strftime('%Y-%m-%d %H:%M:%S')}"
    )
    _notify_admins_message(alert_text, photo_file_id=tg_photo_fid)


DEPOSIT_CONTROLLER = _InlineDepositController(notify_admin_fn=_notify_admin_fraud_attempt)


def _download_telegram_file_bytes(file_id: str, timeout_sec: float = 4.0) -> bytes:
    if not BOT_TOKEN or not file_id:
        return b""
    for _ in range(2):
        try:
            info_url = f"https://api.telegram.org/bot{BOT_TOKEN}/getFile?file_id={urllib.parse.quote(file_id)}"
            with urllib.request.urlopen(info_url, timeout=timeout_sec) as resp:
                info_data = json.loads(resp.read().decode("utf-8"))
            if not (isinstance(info_data, dict) and info_data.get("ok")):
                continue
            file_path = ((info_data.get("result") or {}).get("file_path") or "").strip()
            if not file_path:
                continue
            dl_url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}"
            with urllib.request.urlopen(dl_url, timeout=timeout_sec) as fresp:
                data = fresp.read() or b""
                if len(data) > 100:
                    return data
        except Exception:
            time.sleep(0.1)
    return b""


@app.before_request
def _security_gateway():
    client_ip = request.headers.get("X-Forwarded-For", request.remote_addr or "unknown").split(",")[0].strip()
    if request.path.startswith("/api/"):
        if request.path != "/api/state" and not check_api_rate_limit(client_ip):
            log_security_event("API_RATE_LIMIT", source=client_ip, details=request.path)
            return jsonify({"ok": False, "message": "Too many requests"}), 429
    if request.path == "/webhook/telegram":
        secret_hdr = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not verify_telegram_webhook_secret(secret_hdr):
            log_security_event("INVALID_WEBHOOK_SECRET", source=client_ip)
            return jsonify({"ok": False, "error": "Unauthorized webhook"}), 403


@app.after_request
def _security_headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "SAMEORIGIN"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="am">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Ethio-bingo Mini App</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
:root {
--bg: #d9e6dc;
--chat-bg: #c8decb;
--white: #ffffff;
--soft: #f4f7f5;
--border: #cbd5e1;
--ink: #0f172a;
--muted: #475569;
--green: #0f766e;
--green-dark: #115e59;
--blue: #2481cc;
--bingo-red: #ff002b;
--bingo-purple: #9333ea;
}
* { box-sizing: border-box; font-family: "Noto Sans Ethiopic", system-ui, -apple-system, sans-serif; }
body { margin: 0; background: var(--bg); color: var(--ink); min-height: 100vh; }
.top-sel { background: var(--soft); color: var(--ink); border: 1px solid var(--border); border-radius: 8px; padding: 4px 7px; font-size: 12px; font-weight: 800; }
.stats-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 6px; margin-bottom: 8px; }
.stat-card { background: var(--white); border: 1px solid var(--border); border-radius: 10px; padding: 7px 4px; text-align: center; }
.stat-lbl { font-size: 10px; color: var(--muted); font-weight: 800; }
.stat-val { font-size: 12px; color: var(--ink); font-weight: 900; margin-top: 2px; }
.stat-sel { width: 100%; margin-top: 2px; background: var(--soft); color: var(--ink); border: 1px solid var(--border); border-radius: 6px; font-size: 11px; font-weight: 900; padding: 2px; }
.card-box { background: var(--white); border: 1px solid var(--border); border-radius: 12px; padding: 10px; margin-bottom: 10px; }
.card-hdr { display: flex; justify-content: space-between; align-items: center; font-size: 13px; font-weight: 900; margin-bottom: 8px; gap: 6px; }
.jump-input { width: 82px; background: var(--soft); color: var(--ink); border: 1px solid var(--border); border-radius: 7px; padding: 3px 6px; font-size: 11px; font-weight: 800; }
.cartela-grid { display: grid; grid-template-columns: repeat(5, 1fr); gap: 6px; max-height: 620px; overflow-y: auto; padding-right: 2px; }
.c-btn { background: var(--soft); color: var(--ink); border: 1px solid var(--border); border-radius: 999px; padding: 8px 2px; font-size: 12px; font-weight: 800; cursor: pointer; }
.c-btn.mine { background: var(--green); color: #ffffff; border-color: var(--green); }
.c-btn.taken { background: #e2e8f0; color: #94a3b8; border-color: #cbd5e1; text-decoration: line-through; cursor: not-allowed; }
.sec-title { font-size: 13px; font-weight: 900; margin: 0 0 6px 0; color: var(--ink); }
.live-split { display: grid; grid-template-columns: 1.12fr 1fr; gap: 6px; align-items: start; margin-bottom: 10px; }
.master-card, .board-card { background: var(--white); border: 1px solid var(--border); border-radius: 10px; padding: 6px; }
.master-5col { display: grid; grid-template-columns: repeat(5, 1fr); gap: 2px; }
.m-hdr { text-align: center; font-weight: 900; font-size: 10px; padding: 2px 0; border-radius: 4px; color: #ffffff; }
.m-hdr.b { background: #2563eb; } .m-hdr.i { background: #dc2626; } .m-hdr.n { background: #475569; } .m-hdr.g { background: #16a34a; } .m-hdr.o { background: #d97706; }
.master-card { opacity: 1; }
.m-cell { text-align: center; font-size: 10px; font-weight: 800; padding: 3px 1px; border-radius: 4px; background: #ffffff; border: 1px solid #cbd5e1; color: #0f172a; opacity: 1; transition: all 0.15s ease; }
.m-cell.called { background: #16a34a; border-color: #15803d; color: #ffffff; font-weight: 900; opacity: 1; }
.m-cell.latest { background: #15803d; border: 2px solid #facc15; color: #ffffff; font-weight: 900; opacity: 1; box-shadow: 0 0 8px rgba(22, 163, 74, 0.7); }
.board-label { font-size: 11px; font-weight: 900; margin-bottom: 4px; color: var(--ink); display: flex; justify-content: space-between; align-items: center; }
.board-5x5 { display: grid; grid-template-columns: repeat(5, 1fr); gap: 2px; width: 100%; }
.b-hdr { text-align: center; font-weight: 900; font-size: 9px; padding: 2px 0; border-radius: 4px; color: #ffffff; }
.b-hdr.b { background: #2563eb; } .b-hdr.i { background: #dc2626; } .b-hdr.n { background: #475569; } .b-hdr.g { background: #16a34a; } .b-hdr.o { background: #d97706; }
.b-cell { background: #ffffff; border: 1px solid #cbd5e1; border-radius: 4px; aspect-ratio: 1 / 1; display: flex; align-items: center; justify-content: center; font-size: 10px; font-weight: 800; color: #0f172a; opacity: 0.92; line-height: 1; padding: 0; overflow: hidden; transition: all 0.2s ease; }
.b-cell.marked { background: #16a34a !important; border-color: #15803d !important; color: #ffffff !important; font-weight: 900 !important; opacity: 1 !important; }
.b-cell.free { background: linear-gradient(135deg, #facc15, #f59e0b) !important; border: 2px solid #b45309 !important; color: #1e1b4b !important; font-weight: 900 !important; opacity: 1 !important; box-shadow: 0 0 10px rgba(250, 204, 21, 0.85) !important; }
.b-cell.bingo-hot { background: #ffffff !important; border: 1px solid #cbd5e1 !important; color: #0f172a !important; font-weight: 800 !important; opacity: 0.95 !important; z-index: 1; }
@keyframes bingoPulseVivid {
0%, 100% { transform: scale(1.08); box-shadow: 0 0 14px rgba(250, 204, 21, 0.95); }
50% { transform: scale(1.16); box-shadow: 0 0 24px rgba(239, 68, 68, 1); }
}
.b-cell.win-line { background: linear-gradient(135deg, #16a34a, #15803d) !important; border: 2px solid #14532d !important; color: #ffffff !important; font-weight: 900 !important; opacity: 1 !important; z-index: 3; }
.b-cell.win-line.win-hit-num { background: linear-gradient(135deg, #fde047, #f59e0b) !important; border: 2.5px solid #dc2626 !important; color: #1e1b4b !important; font-weight: 900 !important; opacity: 1 !important; animation: bingoPulseVivid 0.65s infinite; z-index: 4; }
.winner-item-box .b-cell { border-radius: 999px; border: 1px solid #cbd5e1; background: #f1f5f9; color: #475569; opacity: 0.82 !important; font-weight: 700; filter: none; }
.winner-item-box .b-cell.marked { background: #dcfce7 !important; border: 1px solid #86efac !important; color: #166534 !important; opacity: 0.85 !important; font-weight: 700 !important; box-shadow: none !important; filter: none; }
.winner-item-box { background: #ffffff; border: 3px solid #eab308; border-radius: 14px; padding: 8px; text-align: center; box-shadow: 0 0 22px rgba(234, 179, 8, 0.35); }
.winner-item-box .b-cell.win-line { background: linear-gradient(135deg, #16a34a, #15803d) !important; border: 2px solid #14532d !important; color: #ffffff !important; font-weight: 900 !important; opacity: 1 !important; filter: none !important; box-shadow: 0 0 14px rgba(22, 163, 74, 0.9) !important; }
.winner-item-box .b-cell.win-line.win-hit-num { background: linear-gradient(135deg, #fde047, #f59e0b) !important; border: 2.5px solid #dc2626 !important; color: #1e1b4b !important; font-weight: 900 !important; opacity: 1 !important; filter: none !important; animation: bingoPulseVivid 0.65s infinite; box-shadow: 0 0 26px rgba(250, 204, 21, 1) !important; }
.winner-item-box .b-cell.free { background: linear-gradient(135deg, #facc15, #f59e0b) !important; border: 2px solid #b45309 !important; color: #1e1b4b !important; font-weight: 900 !important; opacity: 1 !important; box-shadow: 0 0 14px rgba(250, 204, 21, 1) !important; filter: none !important; }
.winner-cartela-foot { margin-top: 6px; font-size: 12px; font-weight: 900; color: #ffffff; background: linear-gradient(135deg, #dc2626, #991b1b); padding: 4px 10px; border-radius: 999px; display: inline-block; box-shadow: 0 0 10px rgba(220, 38, 38, 0.55); }
.call-banner { display: flex; align-items: center; justify-content: space-between; background: var(--white); border: 1px solid var(--border); border-radius: 9px; padding: 7px 10px; margin-bottom: 8px; }
.current-call { font-size: 20px; font-weight: 900; color: var(--blue); }
.voice-btn { background: var(--soft); color: var(--ink); border: 1px solid var(--border); border-radius: 8px; padding: 5px 9px; font-size: 11px; font-weight: 800; cursor: pointer; }
.voice-btn.on { background: #ecfdf5; border-color: var(--green); color: var(--green-dark); }
.winner-spotlight-overlay { position: fixed; inset: 0; background: rgba(15, 23, 42, 0.9); display: none; align-items: center; justify-content: center; padding: 12px; z-index: 95; }
.winner-spotlight-overlay.open { display: flex; }
.winner-spotlight-card { background: #ffffff; border: 3px solid #dc2626; border-radius: 18px; padding: 12px; width: 100%; max-width: 420px; max-height: 92vh; overflow-y: auto; text-align: center; box-shadow: 0 0 28px rgba(220, 38, 38, 0.5), 0 0 36px rgba(234, 179, 8, 0.35); }
.bingo-banner { background: linear-gradient(135deg, #dc2626, #b91c1c); color: #ffffff; border-radius: 14px; padding: 10px 8px; margin-bottom: 10px; box-shadow: 0 0 16px rgba(220, 38, 38, 0.55); }
.bingo-banner-title { font-size: 25px; font-weight: 900; letter-spacing: 1.5px; margin-bottom: 3px; text-shadow: 0 2px 6px rgba(0, 0, 0, 0.35); }
.bingo-banner-names { font-size: 13px; font-weight: 800; line-height: 1.3; }
.win-ball-wrap { display: flex; flex-direction: column; align-items: center; margin: 6px 0 10px 0; }
.win-ball-circle { width: 72px; height: 72px; border-radius: 50%; background: radial-gradient(circle at 30% 30%, #fef08a, #facc15 58%, #d97706); border: 3px solid #b45309; box-shadow: 0 0 24px rgba(250, 204, 21, 0.95), 0 0 36px rgba(245, 158, 11, 0.75); display: flex; align-items: center; justify-content: center; font-size: 18px; font-weight: 900; color: #1e1b4b; animation: bingoPulseVivid 0.9s infinite; }
.win-ball-pill { margin-top: 8px; background: #fef3c7; border: 1.5px solid #d97706; color: #92400e; font-size: 11px; font-weight: 900; padding: 3px 12px; border-radius: 999px; }
.winners-cards-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 8px; margin-top: 6px; }
.winner-item-hdr { display: flex; justify-content: space-between; align-items: flex-start; font-size: 10.5px; font-weight: 900; color: var(--ink); margin-bottom: 6px; text-align: left; gap: 4px; }
.winner-item-won { color: #ff002b; text-align: right; font-weight: 900; }
.back-lobby-bar { display: flex; justify-content: space-between; align-items: center; background: var(--white); border: 1px solid var(--border); border-radius: 10px; padding: 7px 10px; margin-bottom: 8px; }
.modal-bg { position: fixed; inset: 0; background: rgba(15, 23, 42, 0.55); display: none; align-items: center; justify-content: center; padding: 16px; z-index: 70; }
.modal-bg.open { display: flex; }
.modal-box { background: var(--white); color: var(--ink); border: 1px solid var(--border); border-radius: 12px; padding: 16px; width: 100%; max-width: 400px; max-height: 88vh; overflow-y: auto; }
.b-btn { background: var(--soft); color: var(--ink); border: 1px solid var(--border); border-radius: 8px; padding: 7px 12px; font-size: 12px; font-weight: 800; cursor: pointer; }
.b-btn.primary { background: var(--green); color: #ffffff; border: none; }
.hidden { display: none !important; }
</style>
</head>
<body>
<div id="gameSection" class="modal-bg open" style="position:relative; inset:auto; background:transparent; padding:8px; display:flex;">
<div class="modal-box" style="max-width:440px; width:100%; max-height:none; background:var(--chat-bg);">
<div class="back-lobby-bar">
<span id="liveBingoTitle" style="font-size:12px; font-weight:900;">🎮 Ethio-Bingo</span>
<span id="walletBadge" style="font-size:11px; font-weight:900; color:var(--green-dark);">0.00 ETB</span>
<select id="gameLangSelect" class="top-sel" onchange="onGameLangChange()">
<option value="am">አማርኛ</option>
<option value="sid">Sidaama (ሲዳምኛ)</option>
<option value="ti">ትግርኛ</option>
<option value="en">English</option>
<option value="om">Oromoo</option>
</select>
</div>
<div class="stats-grid">
<div class="stat-card"><div class="stat-lbl" id="lblPlayers">Players</div><div class="stat-val" id="playersVal">0</div></div>
<div class="stat-card"><div class="stat-lbl" id="lblPrize">Prize</div><div class="stat-val" id="prizeVal">0.00 ETB</div></div>
<div class="stat-card">
<div class="stat-lbl" id="lblBet">Stake</div>
<select id="betSelect" class="stat-sel" onchange="onBetChange()">
<option value="10">10 ETB</option><option value="20">20 ETB</option><option value="50">50 ETB</option><option value="100">100 ETB</option>
</select>
</div>
<div class="stat-card"><div class="stat-lbl" id="lblTimer">Timer</div><div class="stat-val" id="timerVal">45s</div></div>
</div>
<div id="selectPanel" class="card-box" style="margin-top:12px;">
<div class="card-hdr">
<span id="lblCartela">Cartela (1–500)</span>
<input type="text" id="jumpCartelaInput" class="jump-input" placeholder="🔍 Search #" oninput="renderCartelaGrid()" />
</div>
<div id="cartelaGrid" class="cartela-grid"></div>
</div>
<div id="activeBoardPanel" class="hidden">
<div class="call-banner">
<div>
<div style="font-size:10px; font-weight:800; color:var(--muted);" id="lblCurrentCall">CURRENT CALL</div>
<div class="current-call" id="currentCallText">-</div>
</div>
<div style="text-align:center;">
<div style="font-size:10px; font-weight:800; color:var(--muted);" id="lblCalledCount">የወጡ ቁጥሮች</div>
<div style="font-size:16px; font-weight:900; color:var(--ink);" id="calledCountVal">0</div>
</div>
<button type="button" id="voiceToggleBtn" class="voice-btn on" onclick="toggleVoice()">🔊 ድምፅ ON</button>
</div>

<div class="live-split">
<div class="master-card">
<div class="sec-title" style="margin-top:0;" id="lblMasterGrid">1–75</div>
<div id="master75Grid" class="master-5col"></div>
</div>
<div>
<div class="sec-title" style="margin-top:0;" id="lblBoardTitle">Cartela Board</div>
<div id="myBoardsList"></div>
</div>
</div>
</div>
</div>
</div>
<div id="winnerSpotlight" class="winner-spotlight-overlay">
<div class="winner-spotlight-card" id="winnerSpotlightCard"></div>
</div>
<div id="alertModal" class="modal-bg">
<div class="modal-box" style="text-align:center;">
<div id="alertMsg" style="font-size:13px; font-weight:800; line-height:1.5; margin-bottom:12px;"></div>
<button class="b-btn primary" style="padding:7px 20px;" onclick="closeModal('alertModal')">OK</button>
</div>
</div>
<script>
const tgWebApp = (window.Telegram && window.Telegram.WebApp) ? window.Telegram.WebApp : null;
if (tgWebApp) { try { tgWebApp.ready(); tgWebApp.expand(); } catch (e) {} }
const tgInitUser = (tgWebApp && tgWebApp.initDataUnsafe && tgWebApp.initDataUnsafe.user) ? tgWebApp.initDataUnsafe.user : null;
const urlUid = new URLSearchParams(window.location.search).get("uid");
const currentUserId = tgInitUser ? String(tgInitUser.id) : (urlUid || "user_demo");
let currentLang = "am";
let latestState = null;
let voiceEnabled = true;
let lastSpokenCall = "";
let shownWinnerRoundKey = "";
let pendingBingoRevealKey = "";
let pendingBingoRevealTimer = null;
let bingoRevealReadyKey = "";
let winnerHideTimer = null;
let isChangingBet = false;
let lastGridSig = "";
let lastMasterSig = "";
let lastBoardsSig = "";
let pendingCartelaIds = new Set();

const I18N = {
am: { players: "ተጫዋቾች", prize: "ሽልማት", bet: "መደብ", timer: "ሰዓት", cartela: "ካርቴላ (1–500)", boardTitle: "የካርቴላ ቦርድ", currentCall: "የአሁኑ ጥሪ", liveBingo: "🎮 Ethio-Bingo", wonGame: "ጨዋታውን አሸንፈዋል!", winNumLbl: "🏆 የማሸነፊያ ቁጥር (WINNING NUMBER!)" },
ti: { players: "ተጻወትቲ", prize: "ሽልማት", bet: "መደብ", timer: "ሰዓት", cartela: "ካርቴላ (1–500)", boardTitle: "ቦርድ ካርቴላ", currentCall: "ሕጂ ዝተጸውዐ", liveBingo: "🎮 Ethio-Bingo", wonGame: "ጸወታ ተዓዊቶም!", winNumLbl: "🏆 ናይ ምዕዋት ቁጽሪ (WINNING NUMBER!)" },
en: { players: "Players", prize: "Prize", bet: "Stake", timer: "Timer", cartela: "Cartela (1–500)", boardTitle: "Cartela Board", currentCall: "CURRENT CALL", liveBingo: "🎮 Ethio-Bingo", wonGame: "has won the game!", winNumLbl: "🏆 WINNING NUMBER!" },
om: { players: "Taphattoota", prize: "Badhaasa", bet: "Qooda", timer: "Yeroo", cartela: "Kaartelaa (1–500)", boardTitle: "Gabatee Kaartelaa", currentCall: "WAAMICHA AMMAA", liveBingo: "🎮 Ethio-Bingo", wonGame: "tapha mo'ataniiru!", winNumLbl: "🏆 LAKKOOFSAA MO'ICHAA (WINNING NUMBER!)" },
sid: { players: "Taphattoota", prize: "Badhaasa", bet: "Qooda", timer: "Yanna", cartela: "Kaartela Board", boardTitle: "Kaartela Board", currentCall: "XA'MINO", liveBingo: "🎮 Ethio-Bingo", wonGame: "qooxeessite!", winNumLbl: "🏆 KIROO KIIRO!" }
};

function numberToAmharicSpoken(n) {
const ones = ["", "አንድ", "ሁለት", "ሶስት", "አራት", "አምስት", "ስድስት", "ሰባት", "ስምንት", "ዘጠኝ"];
const tens = { 10: "አስር", 20: "ሃያ", 30: "ሰላሳ", 40: "አርባ", 50: "ሃምሳ", 60: "ስልሳ", 70: "ሰባ" };
if (n < 10) return ones[n] || String(n);
if (n === 10) return "አስር";
if (n > 10 && n < 20) return `አስራ ${ones[n - 10]}`;
const t = Math.floor(n / 10) * 10;
const r = n % 10;
const tWord = tens[t] || "";
return r === 0 ? tWord : `${tWord} ${ones[r]}`;
}

function formatAmharicCall(callCode) {
if (!callCode || !callCode.includes("-")) return callCode;
const parts = callCode.split("-");
const letterMap = { B: "ቢ", I: "አይ", N: "ኤን", G: "ጂ", O: "ኦ" };
const prefix = letterMap[parts[0]] || parts[0];
const numVal = parseInt(parts[1], 10);
const numSpoken = isNaN(numVal) ? parts[1] : numberToAmharicSpoken(numVal);
return `${prefix} ${numSpoken}`;
}

let activeVoiceAudio = null;
let voiceStuckWatchdog = null;
let currentVoiceToken = 0;

function formatEnglishCall(callCode) {
if (!callCode || !callCode.includes("-")) return callCode || "";
const parts = callCode.split("-");
const letterMap = { B: "B", I: "I", N: "N", G: "G", O: "O" };
return `${letterMap[parts[0]] || parts[0]} ${parts[1]}`;
}

function _isDeepMaleVoice(voice) {
if (!voice) return false;
const n = (voice.name || "").toLowerCase();
const forbidden = ["female", "woman", "girl", "zira", "samantha", "victoria", "karen", "moira", "tessa", "fiona", "siri"];
if (forbidden.some(bad => n.includes(bad))) return false;
const maleHints = ["male", "man", "david", "mark", "daniel", "arthur", "george", "ryan", "alex", "fred"];
return maleHints.some(good => n.includes(good));
}

function _stopCurrentVoiceImmediately() {
currentVoiceToken += 1;
if (voiceStuckWatchdog) { clearTimeout(voiceStuckWatchdog); voiceStuckWatchdog = null; }
if (activeVoiceAudio) {
try { activeVoiceAudio.pause(); activeVoiceAudio.src = ""; } catch (e) {}
activeVoiceAudio = null;
}
try { if ("speechSynthesis" in window) window.speechSynthesis.cancel(); } catch (e) {}
}

function _playAudioInstant(phrase, langCode, token) {
try {
const tl = (langCode === "en") ? "en" : "am";
const audio = new Audio(`/api/tts?tl=${tl}&text=${encodeURIComponent(phrase)}`);
audio.preload = "auto";
audio.volume = 1.0;
activeVoiceAudio = audio;
const done = () => {
if (token === currentVoiceToken && voiceStuckWatchdog) {
clearTimeout(voiceStuckWatchdog); voiceStuckWatchdog = null;
}
};
audio.onended = done;
audio.onerror = done;
const p = audio.play();
if (p && typeof p.catch === "function") p.catch(() => done());
} catch (e2) {}
}

function enqueueMaleVoice(phrase, langTag = "am-ET") {
if (!voiceEnabled || !phrase) return;
_stopCurrentVoiceImmediately();
const token = currentVoiceToken;
voiceStuckWatchdog = setTimeout(() => {}, 2200);
const langPrefix = (langTag || "am-ET").slice(0, 2).toLowerCase();
if (langPrefix === "am") {
_playAudioInstant(phrase, "am", token);
return;
}
try {
if ("speechSynthesis" in window) {
window.speechSynthesis.resume();
const voices = window.speechSynthesis.getVoices() || [];
const maleV = voices.find(_isDeepMaleVoice);
const langVoice = voices.find(v => (v.lang || "").toLowerCase().startsWith(langPrefix));
const chosenV = maleV || langVoice || null;
const utter = new SpeechSynthesisUtterance(phrase);
utter.lang = langTag || "en-US";
utter.pitch = 0.78;
utter.rate = 1.08;
utter.volume = 1.0;
if (chosenV) utter.voice = chosenV;
utter.onerror = () => { if (token === currentVoiceToken) _playAudioInstant(phrase, langPrefix, token); };
window.speechSynthesis.speak(utter);
return;
}
} catch (e) {}
_playAudioInstant(phrase, langPrefix, token);
}

function speakCall(callCode) {
if (!voiceEnabled || !callCode || callCode === "-" || callCode === lastSpokenCall) return;
lastSpokenCall = callCode;
if (currentLang === "en") {
enqueueMaleVoice(formatEnglishCall(callCode), "en-US");
} else {
enqueueMaleVoice(formatAmharicCall(callCode), "am-ET");
}
}

function toggleVoice() {
voiceEnabled = !voiceEnabled;
const btn = document.getElementById("voiceToggleBtn");
btn.textContent = voiceEnabled ? "🔊 ድምፅ ON" : "🔇 ድምፅ OFF";
btn.classList.toggle("on", voiceEnabled);
if (!voiceEnabled) {
_stopCurrentVoiceImmediately();
} else if (latestState && latestState.bingo) {
const calls = latestState.bingo.called_formatted || [];
if (calls.length) {
lastSpokenCall = "";
speakCall(calls[calls.length - 1]);
}
}
}

function applyLang(lang) {
currentLang = lang || "am";
const t = I18N[currentLang] || I18N.am;
const setText = (id, val) => { const el = document.getElementById(id); if (el && val !== undefined) el.textContent = val; };
const gSel = document.getElementById("gameLangSelect");
if (gSel) gSel.value = currentLang;
setText("lblPlayers", t.players); setText("lblPrize", t.prize); setText("lblBet", t.bet); setText("lblTimer", t.timer);
setText("lblCartela", t.cartela); setText("lblBoardTitle", t.boardTitle); setText("lblCurrentCall", t.currentCall); setText("liveBingoTitle", t.liveBingo);
lastGridSig = ""; lastMasterSig = ""; lastBoardsSig = "";
if (latestState) render(latestState);
}

function onGameLangChange() {
const lang = document.getElementById("gameLangSelect").value;
applyLang(lang);
fetch("/api/set_language", { method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({ lang }) }).catch(() => {});
}

function showAlert(msg) { document.getElementById("alertMsg").textContent = msg; document.getElementById("alertModal").classList.add("open"); }
function closeModal(id) { document.getElementById(id).classList.remove("open"); }

function onBetChange() {
const bet = parseFloat(document.getElementById("betSelect").value);
isChangingBet = true;
lastGridSig = ""; lastMasterSig = ""; lastBoardsSig = "";
fetch("/api/bingo/set_bet", { method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({ user_id: currentUserId, bet }) })
.then(() => pollState(true))
.finally(() => { isChangingBet = false; });
}

function pickCartela(cid) {
if (pendingCartelaIds.has(cid)) return;
pendingCartelaIds.add(cid);
const btnEl = document.querySelector(`#cartelaGrid .c-btn[data-cid="${cid}"]`);
if (btnEl) btnEl.classList.toggle("mine");
fetch("/api/bingo/pick_cartela", { method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({ user_id: currentUserId, cartela_id: cid }) })
.then(r => r.json())
.then(res => {
if (!res.ok) showAlert(res.message);
lastGridSig = "";
pollState(true);
})
.catch(() => {})
.finally(() => { pendingCartelaIds.delete(cid); });
}

function getBingoHotCoords(board, calledSet) {
const hot = new Set();
const isM = (r, c) => board[r][c] === null || calledSet.has(board[r][c]);
const lines = [];
for (let r = 0; r < 5; r++) lines.push([[r,0],[r,1],[r,2],[r,3],[r,4]]);
for (let c = 0; c < 5; c++) lines.push([[0,c],[1,c],[2,c],[3,c],[4,c]]);
lines.push([[0,0],[1,1],[2,2],[3,3],[4,4]]);
lines.push([[0,4],[1,3],[2,2],[3,1],[4,0]]);
lines.forEach(line => {
const unmarked = line.filter(([r, c]) => !isM(r, c));
if (unmarked.length === 1) {
const [ur, uc] = unmarked[0];
if (board[ur][uc] !== null) hot.add(`${ur},${uc}`);
}
});
return hot;
}

function build5x5BoardElement(board, calledSet, winCoordsSet, winningCallStr) {
const g = document.createElement("div");
g.className = "board-5x5";
const hotSet = (!winCoordsSet && calledSet) ? getBingoHotCoords(board, calledSet) : new Set();
let winNumOnly = null;
if (winningCallStr && String(winningCallStr).includes("-")) {
const parsedW = parseInt(String(winningCallStr).split("-")[1], 10);
if (!isNaN(parsedW)) winNumOnly = parsedW;
}
[{ l: "B", c: "b" }, { l: "I", c: "i" }, { l: "N", c: "n" }, { l: "G", c: "g" }, { l: "O", c: "o" }].forEach(item => {
const h = document.createElement("div"); h.className = `b-hdr ${item.c}`; h.textContent = item.l; g.appendChild(h);
});
for (let r = 0; r < 5; r++) {
for (let c = 0; c < 5; c++) {
const val = board[r][c];
const cell = document.createElement("div"); cell.className = "b-cell";
if (val === null) {
cell.textContent = "★";
cell.classList.add("free");
} else {
cell.textContent = val;
if (calledSet && calledSet.has(val)) cell.classList.add("marked");
}
if (hotSet.has(`${r},${c}`)) cell.classList.add("bingo-hot");
if (winCoordsSet && winCoordsSet.has(`${r},${c}`)) {
cell.classList.add("win-line");
if (winNumOnly !== null && val === winNumOnly) cell.classList.add("win-hit-num");
}
g.appendChild(cell);
}
}
return g;
}

function renderCartelaGrid(force = false) {
if (!latestState || !latestState.bingo) return;
const b = latestState.bingo;
const maxC = b.max_cartelas || 500;
const queryStr = (document.getElementById("jumpCartelaInput")?.value || "").trim();
const takenMap = b.taken_cartelas || {};
const sig = `${maxC}|${b.round_index}|${queryStr}|${Object.entries(takenMap).map(([k, v]) => `${k}:${v && v.user_id === currentUserId ? "m" : "t"}`).join(",")}`;
if (!force && sig === lastGridSig) return;
lastGridSig = sig;
const grid = document.getElementById("cartelaGrid");
const frag = document.createDocumentFragment();
for (let cid = 1; cid <= maxC; cid++) {
if (queryStr && !String(cid).includes(queryStr)) continue;
const holder = takenMap[String(cid)];
const btn = document.createElement("button");
btn.type = "button";
btn.className = "c-btn";
btn.dataset.cid = String(cid);
btn.textContent = cid;
if (holder) { btn.classList.add(holder.user_id === currentUserId ? "mine" : "taken"); }
btn.onclick = () => pickCartela(cid);
frag.appendChild(btn);
}
grid.replaceChildren(frag);
}

function showMultiWinnerSpotlight(winners, calledSet, betAmount, latestCall) {
const overlay = document.getElementById("winnerSpotlight");
const card = document.getElementById("winnerSpotlightCard");
if (!overlay || !card || !winners || !winners.length) return;
const t = I18N[currentLang] || I18N.am;
card.innerHTML = "";
const banner = document.createElement("div"); banner.className = "bingo-banner";
banner.innerHTML = `<div class="bingo-banner-title">BINGO!</div><div class="bingo-banner-names">🎉 ${winners.map(w => w.user_name).join(" & ")} ${t.wonGame} 🎉</div><div id="winnerCountdownBadge" style="margin-top:6px;font-size:14px;font-weight:900;background:rgba(0,0,0,0.28);display:inline-block;padding:2px 12px;border-radius:999px;">⏳ 6</div>`;
card.appendChild(banner);
const winNum = (winners[0] && winners[0].winning_call) || latestCall || "-";
const ballWrap = document.createElement("div"); ballWrap.className = "win-ball-wrap";
ballWrap.innerHTML = `<div class="win-ball-circle">${winNum}</div><div class="win-ball-pill">${t.winNumLbl}</div>`;
card.appendChild(ballWrap);
const cardsGrid = document.createElement("div"); cardsGrid.className = "winners-cards-grid";
winners.forEach((w, idx) => {
const item = document.createElement("div"); item.className = "winner-item-box";
const winCallStr = w.winning_call || winNum || "-";
item.innerHTML = `<div class="winner-item-hdr"><div>#${idx + 1} 👤 <b>${w.user_name}</b><br>🎯 በቁጥር: <b>${winCallStr}</b> · ካርቴላ #${w.cartela_id}${w.win_lines_count && w.win_lines_count > 1 ? ` · 🔥 ${w.win_lines_count} ቦታ BINGO!` : ''}</div><div class="winner-item-won">መደብ ${Number(w.bet_amount || betAmount || 10).toFixed(0)} ETB<br>🏆 አሸነፈ: <b>${Number(w.prize_won || 0).toFixed(2)} ETB</b></div></div>`;
const winSet = new Set((w.line_coords || []).map(pt => `${pt[0]},${pt[1]}`));
if (w.board) item.appendChild(build5x5BoardElement(w.board, calledSet, winSet, winCallStr));
const foot = document.createElement("div"); foot.className = "winner-cartela-foot"; foot.textContent = `Cartela #: ${w.cartela_id}`;
item.appendChild(foot);
cardsGrid.appendChild(item);
});
card.appendChild(cardsGrid);
overlay.classList.add("open");
if (winnerHideTimer) clearInterval(winnerHideTimer);
let leftSec = 6;
const badgeEl = document.getElementById("winnerCountdownBadge");
if (badgeEl) badgeEl.textContent = `⏳ ${leftSec}`;
winnerHideTimer = setInterval(() => {
leftSec -= 1;
const bEl = document.getElementById("winnerCountdownBadge");
if (leftSec > 0) {
if (bEl) bEl.textContent = `⏳ ${leftSec}`;
} else {
clearInterval(winnerHideTimer);
winnerHideTimer = null;
overlay.classList.remove("open");
shownWinnerRoundKey = "";
const selP = document.getElementById("selectPanel");
const actP = document.getElementById("activeBoardPanel");
if (selP) selP.classList.remove("hidden");
if (actP) actP.classList.add("hidden");
pollState(true);
}
}, 1000);
}

function render(state) {
if (!state || !state.bingo) return;
latestState = state;
const u = state.users ? state.users[currentUserId] : null;
const wb = document.getElementById("walletBadge");
if (wb && u) wb.textContent = `${Number(u.wallet_balance || 0).toFixed(2)} ETB`;
const b = state.bingo;
const maxC = b.max_cartelas || 500;
document.getElementById("playersVal").textContent = String(b.cartela_count || 0);
document.getElementById("prizeVal").textContent = `${Number(b.net_prize_pool || 0).toFixed(2)} ETB`;
const betSel = document.getElementById("betSelect");
if (betSel && !isChangingBet) betSel.value = String(Math.round(b.bet_amount || 10));
const calledArr = b.called_numbers || [];
const calledSet = new Set(calledArr);
const calls = b.called_formatted || [];
const latestCall = calls.length ? calls[calls.length - 1] : "-";
const effectiveWinners = Array.isArray(b.winners) ? b.winners : [];
const hasWinners = Boolean(effectiveWinners.length > 0 && b.phase !== "selecting");
document.getElementById("timerVal").textContent = b.phase === "selecting" ? `${b.seconds_left}s` : (hasWinners ? "BINGO!" : `${b.seconds_left}s`);
const selPanel = document.getElementById("selectPanel");
const activeBoardPanel = document.getElementById("activeBoardPanel");
document.getElementById("calledCountVal").textContent = String(calledArr.length);
if (b.phase === "selecting" && !hasWinners) {
shownWinnerRoundKey = "";
bingoRevealReadyKey = "";
pendingBingoRevealKey = "";
if (pendingBingoRevealTimer) { clearTimeout(pendingBingoRevealTimer); pendingBingoRevealTimer = null; }
if (winnerHideTimer) { clearInterval(winnerHideTimer); winnerHideTimer = null; }
document.getElementById("winnerSpotlight")?.classList.remove("open");
selPanel.classList.remove("hidden");
activeBoardPanel.classList.add("hidden");
lastSpokenCall = "";
} else if (hasWinners) {
const roundKey = `${b.bet_amount}_${b.round_index}_${effectiveWinners.map(w => w.cartela_id).join(",")}_${calledArr.length}`;
if (bingoRevealReadyKey !== roundKey) {
selPanel.classList.add("hidden");
activeBoardPanel.classList.remove("hidden");
if (pendingBingoRevealKey !== roundKey) {
pendingBingoRevealKey = roundKey;
if (pendingBingoRevealTimer) clearTimeout(pendingBingoRevealTimer);
pendingBingoRevealTimer = setTimeout(() => {
bingoRevealReadyKey = roundKey;
pendingBingoRevealKey = "";
pollState(true);
}, 900);
}
} else {
_stopCurrentVoiceImmediately();
lastSpokenCall = "";
const callEl = document.getElementById("currentCallText");
if (callEl) callEl.textContent = latestCall;
if (roundKey !== shownWinnerRoundKey) {
shownWinnerRoundKey = roundKey;
showMultiWinnerSpotlight(effectiveWinners, calledSet, b.bet_amount, latestCall);
}
selPanel.classList.add("hidden");
activeBoardPanel.classList.add("hidden");
return;
}
} else if (b.phase === "finished" || b.phase === "bingo_celebration") {
selPanel.classList.add("hidden");
activeBoardPanel.classList.add("hidden");
} else {
selPanel.classList.add("hidden");
activeBoardPanel.classList.remove("hidden");
}
renderCartelaGrid(false);
const latestNum = calledArr.length ? calledArr[calledArr.length - 1] : null;
document.getElementById("currentCallText").textContent = latestCall;
if (b.phase === "drawing" && !hasWinners && latestCall !== "-") speakCall(latestCall);
const masterSig = `${b.round_index}|${latestNum}|${calledArr.join(",")}`;
if (masterSig !== lastMasterSig) {
lastMasterSig = masterSig;
const masterGrid = document.getElementById("master75Grid");
const mFrag = document.createDocumentFragment();
[{ letter: "B", cls: "b", start: 1 }, { letter: "I", cls: "i", start: 16 }, { letter: "N", cls: "n", start: 31 }, { letter: "G", cls: "g", start: 46 }, { letter: "O", cls: "o", start: 61 }].forEach(cm => {
const h = document.createElement("div"); h.className = `m-hdr ${cm.cls}`; h.textContent = cm.letter; mFrag.appendChild(h);
});
for (let row = 0; row < 15; row++) {
[1, 16, 31, 46, 61].forEach(st => {
const num = st + row;
const cell = document.createElement("div"); cell.className = "m-cell"; cell.textContent = num;
if (calledSet.has(num)) { cell.classList.add("called"); if (num === latestNum) cell.classList.add("latest"); }
mFrag.appendChild(cell);
});
}
masterGrid.replaceChildren(mFrag);
}
const myCids = [];
for (let cid = 1; cid <= maxC; cid++) {
const holder = (b.taken_cartelas || {})[String(cid)];
const boardData = (b.cartela_boards || {})[String(cid)];
if (holder && holder.user_id === currentUserId && boardData) myCids.push(cid);
}
const boardsSig = `${b.round_index}|${myCids.join(",")}|${calledArr.join(",")}`;
if (boardsSig !== lastBoardsSig) {
lastBoardsSig = boardsSig;
const boardsList = document.getElementById("myBoardsList");
const bFrag = document.createDocumentFragment();
myCids.forEach(cid => {
const boardData = (b.cartela_boards || {})[String(cid)];
const card = document.createElement("div"); card.className = "board-card"; card.style.marginBottom = "8px";
const modeBadge = `<span style="font-size:10px;color:#0f766e;font-weight:900;">🤖 Auto-Bingo</span>`;
card.innerHTML = `<div class="board-label"><span>Cartela #${cid}</span>${modeBadge}</div>`;
card.appendChild(build5x5BoardElement(boardData, calledSet, null, null));
bFrag.appendChild(card);
});
boardsList.replaceChildren(bFrag);
}
}

let isPolling = false;
function pollState(force = false) {
if (isPolling && !force) return;
isPolling = true;
fetch(`/api/state?user_id=${encodeURIComponent(currentUserId)}`)
.then(r => r.json())
.then(data => {
if (data.lang && data.lang !== currentLang) applyLang(data.lang); else render(data);
})
.catch(() => {})
.finally(() => { isPolling = false; });
}

pollState(true);
setInterval(() => pollState(false), 1200);
</script>
</body>
</html>
"""


def _clean_tg_handle(raw: str) -> str:
    s = (raw or "").strip()
    if "t.me/" in s:
        s = s.split("t.me/", 1)[1]
    if "?" in s:
        s = s.split("?", 1)[0]
    return s.strip("/").lstrip("@").strip()


_CACHED_BOT_HANDLE = {"handle": ""}


def _get_bot_handle() -> str:
    env_handle = _clean_tg_handle(os.environ.get("BOT_USERNAME", ""))
    if env_handle and env_handle.upper() != "BOT_USERNAME":
        return env_handle
    code_handle = _clean_tg_handle(BOT_USERNAME)
    if code_handle and code_handle.upper() != "BOT_USERNAME":
        return code_handle
    if _CACHED_BOT_HANDLE["handle"]:
        return _CACHED_BOT_HANDLE["handle"]
    try:
        me = tg_api_call("getMe", {}, timeout_sec=2.5)
        if isinstance(me, dict) and me.get("ok"):
            uname = _clean_tg_handle(((me.get("result") or {}).get("username")) or "")
            if uname:
                _CACHED_BOT_HANDLE["handle"] = uname
                return uname
    except Exception:
        pass
    return "ethio_keno_play_26_bot"


USER_BOT_FLOW: Dict[str, dict] = {}


def _get_flow(tg_uid: str) -> dict:
    uid = str(tg_uid)
    if uid not in USER_BOT_FLOW or not USER_BOT_FLOW[uid].get("step"):
        USER_BOT_FLOW[uid] = load_flow_db(uid)
    return USER_BOT_FLOW[uid]


def _get_main_app_base_url() -> str:
    env_url = (os.environ.get("WEBAPP_URL") or os.environ.get("RENDER_EXTERNAL_URL") or WEBAPP_URL or "").strip()
    if env_url:
        return env_url.rstrip("/")
    return ""


def _user_webapp_url(tg_uid: str) -> str:
    base = _get_main_app_base_url()
    if not base:
        return ""
    sep = "&" if "?" in base else "?"
    return f"{base}{sep}uid={urllib.parse.quote(str(tg_uid))}"


def _menu_labels(lang: str) -> dict:
    return {
        "play": "🎮 Play Bingo (Start)",
        "bal": "💰 Balance",
        "dep": "💳 Deposit",
        "wd": "💸 Withdraw",
        "tr": "⇄ Transfer",
        "hist": "📜 History",
        "inv": "👥 Invite",
        "lang": "🌐 Language",
        "rules": "🛡️ Supporter Team & Rule",
    }


def build_tg_reply_keyboard(lang: str = "am", web_app_url: str = "") -> dict:
    L = _menu_labels(lang)
    play_btn = {"text": L["play"], "web_app": {"url": web_app_url}} if web_app_url else {"text": L["play"]}
    return {
        "keyboard": [
            [play_btn, {"text": L["bal"]}],
            [{"text": L["dep"]}, {"text": L["wd"]}],
            [{"text": L["tr"]}, {"text": L["hist"]}],
            [{"text": L["inv"]}, {"text": L["lang"]}],
            [{"text": L["rules"]}],
        ],
        "resize_keyboard": True,
        "is_persistent": True,
    }


def build_tg_contact_keyboard() -> dict:
    return {
        "keyboard": [[{"text": "📱 Share Contact", "request_contact": True}]],
        "resize_keyboard": True,
        "one_time_keyboard": True,
    }


def build_deposit_method_inline() -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "📱 Telebirr", "callback_data": "dep_bank:Telebirr"},
                {"text": "🏦 CBE (Bank)", "callback_data": "dep_bank:CBE"},
            ],
            [{"text": "❌ Cancel", "callback_data": "cancel_action"}],
        ]
    }


def build_amount_presets_inline(prefix: str) -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "50 ETB", "callback_data": f"{prefix}:50"},
                {"text": "100 ETB", "callback_data": f"{prefix}:100"},
                {"text": "200 ETB", "callback_data": f"{prefix}:200"},
            ],
            [
                {"text": "500 ETB", "callback_data": f"{prefix}:500"},
                {"text": "1,000 ETB", "callback_data": f"{prefix}:1000"},
                {"text": "✍️ Other Amount", "callback_data": f"{prefix}:other"},
            ],
            [{"text": "❌ Cancel", "callback_data": "cancel_action"}],
        ]
    }


def build_withdraw_method_inline() -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "📱 Telebirr", "callback_data": "wd_bank:Telebirr"},
                {"text": "🏦 CBE", "callback_data": "wd_bank:CBE"},
            ],
            [{"text": "❌ Cancel", "callback_data": "cancel_action"}],
        ]
    }


def build_cancel_inline() -> dict:
    return {"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "cancel_action"}]]}


def build_main_menu_inline() -> dict:
    return {"inline_keyboard": [[{"text": "🏠 Main Menu", "callback_data": "main_menu"}]]}


def build_language_inline(current_code: str = "am") -> dict:
    def mark(code: str, label: str) -> str:
        return f"✅ {label}" if current_code == code else label

    return {
        "inline_keyboard": [
            [
                {"text": mark("am", "🇪🇹 አማርኛ"), "callback_data": "set_lang:am"},
                {"text": mark("en", "🇬🇧 English"), "callback_data": "set_lang:en"},
            ],
            [
                {"text": mark("om", "🇪🇹 Afaan Oromoo"), "callback_data": "set_lang:om"},
                {"text": mark("ti", "🇪🇹 ትግርኛ"), "callback_data": "set_lang:ti"},
            ],
            [{"text": mark("sid", "🇪🇹 Sidaama (ሲዳምኛ)"), "callback_data": "set_lang:sid"}],
            [{"text": "🏠 Main Menu", "callback_data": "main_menu"}],
        ]
    }


LAST_BOT_MSG_BY_CHAT: Dict[str, int] = {}


def _delete_message_after_delay(chat_id, message_id, delay_sec: float = 60.0):
    if not chat_id or not message_id:
        return
    def _worker():
        time.sleep(delay_sec)
        try:
            tg_api_call(
                "deleteMessage",
                {"chat_id": chat_id, "message_id": int(message_id)},
                timeout_sec=3.0,
            )
        except Exception:
            pass
    threading.Thread(target=_worker, daemon=True).start()


def tg_api_call(method: str, payload: dict, timeout_sec: float = 1.8):
    if not BOT_TOKEN:
        return {"ok": False, "error": "BOT_TOKEN not set"}
    clean_payload = dict(payload)
    if not clean_payload.get("parse_mode"):
        clean_payload.pop("parse_mode", None)
    target_chat = clean_payload.get("chat_id")
    if method == "sendMessage" and target_chat is not None:
        ckey = str(target_chat)
        prev_mid = LAST_BOT_MSG_BY_CHAT.get(ckey)
        if prev_mid:
            def _bg_del(cid=target_chat, mid=prev_mid):
                try:
                    del_url = f"https://api.telegram.org/bot{BOT_TOKEN}/deleteMessage"
                    del_body = json.dumps({"chat_id": cid, "message_id": mid}).encode("utf-8")
                    del_req = urllib.request.Request(del_url, data=del_body, headers={"Content-Type": "application/json; charset=utf-8"}, method="POST")
                    with urllib.request.urlopen(del_req, timeout=1.5) as _:
                        pass
                except Exception:
                    pass
            threading.Thread(target=_bg_del, daemon=True).start()
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    body_bytes = json.dumps(clean_payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json; charset=utf-8"}
    for attempt in range(2):
        try:
            req = urllib.request.Request(url, data=body_bytes, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=min(float(timeout_sec), 4.0)) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                parsed = json.loads(raw)
                if method == "sendMessage" and isinstance(parsed, dict) and parsed.get("ok") and target_chat is not None:
                    sent_mid = ((parsed.get("result") or {}).get("message_id"))
                    if sent_mid:
                        LAST_BOT_MSG_BY_CHAT[str(target_chat)] = int(sent_mid)
                return parsed
        except Exception as exc:
            if attempt == 1:
                return {"ok": False, "error": str(exc)}
    return {"ok": False, "error": "unknown"}


def _notify_admins_message(text: str, reply_markup: Optional[dict] = None, photo_file_id: str = "", parse_mode: Optional[str] = None):
    delivered = False
    for adm_target in _get_admin_targets():
        if photo_file_id:
            res = tg_api_call(
                "sendPhoto",
                {
                    "chat_id": adm_target,
                    "photo": photo_file_id,
                    "caption": text,
                    "reply_markup": reply_markup,
                },
            )
        else:
            res = tg_api_call(
                "sendMessage",
                {
                    "chat_id": adm_target,
                    "text": text,
                    "reply_markup": reply_markup,
                    **({"parse_mode": parse_mode} if parse_mode else {}),
                },
            )
        if isinstance(res, dict) and res.get("ok"):
            delivered = True
    if not delivered and reply_markup and isinstance(reply_markup, dict) and "inline_keyboard" in reply_markup:
        stripped_kb = [
            [btn for btn in row if "copy_text" not in btn]
            for row in reply_markup["inline_keyboard"]
        ]
        stripped_kb = [r for r in stripped_kb if r]
        for adm_target in _get_admin_targets():
            res2 = tg_api_call(
                "sendMessage",
                {
                    "chat_id": adm_target,
                    "text": text,
                    "reply_markup": {"inline_keyboard": stripped_kb},
                    **({"parse_mode": parse_mode} if parse_mode else {}),
                },
            )
            if isinstance(res2, dict) and res2.get("ok"):
                delivered = True
    if not delivered and ADMIN_USERNAME:
        info_chat = tg_api_call("getChat", {"chat_id": ADMIN_USERNAME})
        if isinstance(info_chat, dict) and info_chat.get("ok"):
            resolved_id = (info_chat.get("result") or {}).get("id")
            if resolved_id:
                ADMIN_CHAT_IDS.add(resolved_id)
                tg_api_call(
                    "sendMessage",
                    {
                        "chat_id": resolved_id,
                        "text": text,
                        "reply_markup": reply_markup,
                    },
                )


def _send_deposit_bank_details(chat_id, flow: dict, bank: str):
    b_norm, acct_num, acct_name = _get_receiver_account_info(bank)
    flow["data"] = {"bank": b_norm}
    flow["step"] = "deposit_enter_amount"
    save_flow_db(str(chat_id), flow)
    src_name = "CBE" if b_norm == "CBE" else "Telebirr"
    dep_markup = build_amount_presets_inline("dep_amt")
    dep_markup["inline_keyboard"].insert(
        0,
        [{"text": f"⧉ Copy {src_name} Account: {acct_num}", "copy_text": {"text": str(acct_num)}}],
    )
    res_dep_m = tg_api_call(
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": (
                f"🟢 200 ብር ወይም ከዚያ በላይ Deposit ያድርጉ እና 10% ቦነስ (ጉርሻ) ያግኙ! 🟢\n\n"
                f"👤 ስም:\n`{acct_name}`\n"
                f"⧉ አካውንት ({src_name}):\n`{acct_num}` ⧉\n\n"
                f"መመሪያ\n"
                f"1. ከላይ ባለው የ {src_name} አካውንት ገንዘቡን ያስገቡ\n"
                f"2. ብሩን ስትልኩ የክፍያ መረጃ የያዘ አጭር የጽሁፍ መልዕክት (SMS) ወይም የደረሰኝ ሊንክ ከ {src_name} ይደርሳችኋል\n"
                f"3. የደረሳችሁን SMS ወይም የደረሰኝ ሊንክ (https://...) ሙሉውን ኮፒ በማድረግ እዚህ ይላኩት\n\n"
                f"መጀመሪያ ያስገቡትን ትክክለኛ የብር መጠን ይምረጡ ወይም ይጻፉ (ዝቅተኛ {int(MIN_DEPOSIT_ETB)} ብር):"
            ),
            "parse_mode": "Markdown",
            "reply_markup": dep_markup,
        },
    )
    if not (isinstance(res_dep_m, dict) and res_dep_m.get("ok")):
        fallback_dep_markup = build_amount_presets_inline("dep_amt")
        fallback_dep_markup["inline_keyboard"].insert(
            0,
            [{"text": f"⧉ Copy {src_name} Account", "callback_data": f"copy_acct:{b_norm}"}],
        )
        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": (
                    f"🟢 200 ብር ወይም ከዚያ በላይ Deposit ያድርጉ እና 10% ቦነስ (ጉርሻ) ያግኙ! 🟢\n\n"
                    f"👤 ስም:\n`{acct_name}`\n"
                    f"⧉ አካውንት ({src_name}):\n`{acct_num}` ⧉\n\n"
                    f"መመሪያ\n"
                    f"1. ከላይ ባለው የ {src_name} አካውንት ገንዘቡን ያስገቡ\n"
                    f"2. ብሩን ስትልኩ የክፍያ መረጃ የያዘ SMS ወይም የደረሰኝ ሊንክ ይደርሳችኋል\n"
                    f"3. SMS ወይም የደረሰኝ ሊንኩን ሙሉውን ኮፒ አድርገው እዚህ ይላኩት\n\n"
                    f"መጀመሪያ ያስገቡትን ትክክለኛ የብር መጠን ይምረጡ ወይም ይጻፉ (ዝቅተኛ {int(MIN_DEPOSIT_ETB)} ብር):"
                ),
                "parse_mode": "Markdown",
                "reply_markup": fallback_dep_markup,
            },
        )


def send_deposit_amount_confirmed(chat_id, flow: dict, amt: float):
    bank = flow["data"].get("bank", "Telebirr")
    b_norm, acct_num, acct_name = _get_receiver_account_info(bank)
    src_name = "CBE" if b_norm == "CBE" else "Telebirr"
    bonus_note = (
        f"🎁 200 ብር እና ከዚያ በላይ ስለመረጡ +10% ({round(amt * 0.10, 2):.2f} ETB) ቦነስ ያገኛሉ!"
        if amt >= 200.0
        else "💡 200 ብር እና ከዚያ በላይ ሲያስገቡ 10% ቦነስ ያገኛሉ!"
    )
    flow["data"]["amount"] = amt
    flow["step"] = "deposit_await_proof"
    save_flow_db(str(chat_id), flow)
    tg_api_call(
        "sendMessage",
        {
            "chat_id": chat_id,
            "parse_mode": "Markdown",
            "text": (
                f"✅ {amt:.2f} ETB — {src_name}\n"
                f"👤 ስም: `{acct_name}`\n"
                f"📋 አካውንት (ኮፒ ለማድረግ ይንኩ): `{acct_num}`\n"
                f"{bonus_note}\n\n"
                f"👉 የደረሰውን የ{src_name} SMS ወይም የደረሰኝ ሊንክ (https://...) ሙሉውን ኮፒ አድርገው እዚህ ይላኩ፦"
            ),
            "reply_markup": build_cancel_inline(),
        },
    )


def _dispatch_withdraw_to_admin_and_user(chat_id, tg_uid: str, user: dict, flow: dict, amt: float, lang: str, user_app_url: str):
    method = flow["data"].get("method", "Telebirr")
    raw_acct = (flow["data"].get("account") or "").strip()
    flow["step"] = None
    flow["data"] = {}
    save_flow_db(tg_uid, flow)
    if amt < MIN_WITHDRAW_ETB:
        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": f"❌ ዝቅተኛው የማውጣት መጠን {int(MIN_WITHDRAW_ETB)} ETB ነው።",
                "reply_markup": build_cancel_inline(),
            },
        )
        return
    if user["wallet_balance"] < amt:
        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": "❌ በቂ ባላንስ የለህም",
                "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
            },
        )
        return
    with WALLET_LOCK:
        if user["wallet_balance"] < amt:
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": "❌ በቂ ባላንስ የለህም",
                    "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
                },
            )
            return
        user["wallet_balance"] = round(user["wallet_balance"] - amt, 2)
        persist_user_to_db(tg_uid, user)
    with WALLET_LOCK:
        wd_num = sum(
            1 for h in (user.get("history") or [])
            if str(h.get("title") or "").upper().startswith("WITHDRAW")
        ) + 1
    req_id = f"wd_{wd_num}_{int(time.time())}"
    record_history(tg_uid, f"WITHDRAW #{wd_num} — {method}", -amt, f"Pending ({req_id})")
    WITHDRAW_REQUESTS.append(
        {
            "id": req_id,
            "user_id": tg_uid,
            "user_name": user["name"] or tg_uid,
            "method": method,
            "amount": amt,
            "account_number": raw_acct,
            "full_name": user["name"] or tg_uid,
            "status": "pending",
        }
    )
    tg_api_call(
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": (
                f"⏳ Pending\n"
                f"• Method: {method}\n"
                f"• Amount: {amt:.2f} ETB\n"
                f"• Account: {raw_acct}\n"
                f"• User ID: {tg_uid}"
            ),
            "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
        },
    )
    admin_payload_text = (
        f"💸 Withdraw ({method})\n"
        f"• Amount: {amt:.2f} ETB\n"
        f"• 📋 Account & Name (ኮፒ ለማድረግ ይንኩ): `{raw_acct}` ⧉\n"
        f"• User: {user['name'] or tg_uid} (ID: `{tg_uid}`)"
    )
    acct_only_copy = re.split(r"[-–—]", raw_acct, maxsplit=1)[0].strip() or raw_acct
    admin_markup = {
        "inline_keyboard": [
            [{"text": f"⧉ Copy Account: {acct_only_copy}", "copy_text": {"text": acct_only_copy}}],
            [
                {"text": "✅ Approve", "callback_data": f"adm_wd_ok:{req_id}"},
                {"text": "❌ Reject", "callback_data": f"adm_wd_no:{req_id}"},
            ],
        ]
    }
    _notify_admins_message(admin_payload_text, admin_markup, parse_mode="Markdown")


def _send_withdraw_bank_selected(chat_id, user: dict, flow: dict, method: str):
    flow["data"] = {"method": method}
    flow["step"] = "withdraw_enter_account"
    save_flow_db(str(chat_id), flow)
    acct_prompt = (
        "📱 የቴሌብር ስልክ ቁጥር (09...) እና ሙሉ ስም ያስገቡ (ለምሳሌ: 0944123180 - ሙሉ ስም):"
        if method == "Telebirr"
        else "🏦 የንግድ ባንክ (CBE) አካውንት ቁጥር (1000...) እና ሙሉ ስም ያስገቡ (ለምሳሌ: 1000... - ሙሉ ስም):"
    )
    tg_api_call(
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": f"✅ የተመረጠው አማራጭ: {method}\n\n{acct_prompt}",
            "reply_markup": build_cancel_inline(),
        },
    )


def _send_withdraw_amount_selected(chat_id, tg_uid: str, user: dict, flow: dict, amt: float, lang: str, user_app_url: str):
    _dispatch_withdraw_to_admin_and_user(chat_id, tg_uid, user, flow, amt, lang, user_app_url)


def _send_invite_card(chat_id, tg_uid: str, user: dict):
    bot_handle = _get_bot_handle()
    safe_uid = "".join(ch for ch in str(tg_uid) if ch.isalnum() or ch == "_")
    clean_bot = _clean_tg_handle(bot_handle)
    if not clean_bot or clean_bot.upper() == "BOT_USERNAME":
        clean_bot = "ethio_keno_play_26_bot"
    link = f"https://t.me/{clean_bot}?start=inv_{safe_uid}"
    share_url = f"https://t.me/share/url?url={urllib.parse.quote(link)}&text={urllib.parse.quote('🎮 Ethio-Bingo ይጫወቱ እና ቦነስ ያግኙ!')}"
    invited_list = user.get("invited_users") or []
    total_invited = len(invited_list)
    earned_etb = total_invited * REFERRAL_BONUS_ETB
    guide_msg = (
        f"👥 Invite Friend (ጓደኛ ይጋብዙ)\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🎁 ጓደኛዎ በሊንክዎ ገብቶ ሲመዘገብ +{int(REFERRAL_BONUS_ETB)} ETB ቦነስ ያገኛሉ!\n"
        f"👥 የተጋበዙ: {total_invited} | 💰 የተገኘ ቦነስ: {earned_etb:.2f} ETB\n\n"
        f"🔗 የእርስዎ ኢንቫይት ሊንክ (Copy & Share):\n{link}"
    )
    tg_api_call(
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": guide_msg,
            "disable_web_page_preview": True,
            "reply_markup": {
                "inline_keyboard": [
                    [{"text": "📤 Share Invite Link", "url": share_url}],
                    [{"text": "🔗 Open Invite Link", "url": link}],
                    [{"text": "🏠 Main Menu", "callback_data": "main_menu"}],
                ]
            },
        },
    )


def _send_supporter_team_and_rule(chat_id):
    raw_admin = (ADMIN_USERNAME or "@ethio_keno_play_26").strip()
    supporter_handle = raw_admin if raw_admin.startswith("@") else f"@{raw_admin}"
    clean_handle = supporter_handle.lstrip("@")
    supporter_msg = (
        f"🛡️ Supporter Team & Rule\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 Supporter Team Account: {supporter_handle}\n"
        f"📩 የድጋፍ ቡድን (Supporter Team) ለማነጋገር {supporter_handle} ይጠቀሙ።\n\n"
        f"📜 የጨዋታ ህጎች (Rules):\n"
        f"1️⃣ መመዝገብ: በ /start ገብተው ስልክ ቁጥር ያረጋግጡ (አንድ ጊዜ +{int(WELCOME_BONUS_ETB)} ETB ቦነስ)።\n"
        f"2️⃣ ዲፖዚት: ዝቅተኛ {int(MIN_DEPOSIT_ETB)} ETB በቴሌብር ወይም በንግድ ባንክ (CBE) የደረሰኝ ሊንክ/SMS ይላኩ። ከ200 ETB በላይ ሲያስገቡ +10% ቦነስ ያገኛሉ።\n"
        f"3️⃣ ካርቴላ እና አውቶ-ቢንጎ: በየ 45 ሰከንዱ አዲስ ዙር ይጀምራል። ቢንጎ ሙሉ በሙሉ አውቶማቲክ ነው—አሸናፊ ሲገኝ ወዲያውኑ ቆሞ አሸናፊውን እና ሽልማቱን ያሳያል።\n"
        f"4️⃣ ማሸነፊያ ቅርጾች (6 አይነት): አግድም መስመር፣ ቋሚ መስመር፣ ሰያፍ (ሁለቱም)፣ አራቱ ማዕዘኖች፣ መሃል መስቀል (+)።\n"
        f"5️⃣ ሽልማት: ከ10 በላይ ካርቴላ 80% ለአሸናፊ / 20% አገልግሎት ክፍያ፤ ከ10 እና በታች ከሆነ አነስተኛ የካርቴላ ክፍያ ተቀንሶ ቀሪው ለአሸናፊ ይሰጣል።\n"
        f"6️⃣ ዊዝድሮ: ከ{int(MIN_WITHDRAW_ETB)} ETB ጀምሮ።"
    )
    tg_api_call(
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": supporter_msg,
            "reply_markup": {
                "inline_keyboard": [
                    [{"text": f"💬 Contact {supporter_handle}", "url": f"https://t.me/{clean_handle}"}],
                    [{"text": "🏠 Main Menu", "callback_data": "main_menu"}],
                ]
            },
        },
    )


def handle_telegram_update(update: dict):
    _actor_uid = ""
    if update.get("callback_query"):
        _actor_uid = str(((update["callback_query"].get("from") or {}).get("id")) or "")
    elif update.get("message") or update.get("edited_message"):
        _m = update.get("message") or update.get("edited_message") or {}
        _actor_uid = str(((_m.get("from") or {}).get("id")) or "")
    if _actor_uid:
        _st_cnt, _is_ban = get_fraud_status_db(_actor_uid)
        if _is_ban or _st_cnt >= 4:
            return

    cb = update.get("callback_query")
    if cb:
        cb_id = cb.get("id")
        cb_data = str(cb.get("data") or "")
        cb_msg = cb.get("message") or {}
        chat_id = (cb_msg.get("chat") or {}).get("id")
        from_user = cb.get("from") or {}
        tg_uid = str(from_user.get("id") or chat_id or "tg_user")
        tg_username = (from_user.get("username") or "").strip()
        full_name = (
            " ".join([p for p in [from_user.get("first_name"), from_user.get("last_name")] if p])
            or tg_username
            or "Telegram User"
        )
        _record_admin_chat_if_match(chat_id, tg_uid, tg_username)
        user = get_user(tg_uid, full_name, tg_username)
        lang = CURRENT_LANG.get("code", "am")
        user_app_url = _user_webapp_url(tg_uid)
        flow = _get_flow(tg_uid)
        if cb_id:
            threading.Thread(
                target=tg_api_call,
                args=("answerCallbackQuery", {"callback_query_id": cb_id}, 1.2),
                daemon=True,
            ).start()
        if cb_data == "cancel_action":
            flow["step"] = None
            flow["data"] = {}
            save_flow_db(tg_uid, flow)
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": "🛑 Action cancelled. Returned to main menu.",
                    "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
                },
            )
            return
        if cb_data == "main_menu":
            flow["step"] = None
            flow["data"] = {}
            save_flow_db(tg_uid, flow)
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": f"🏠 Main Menu — Balance: {user['wallet_balance']:.2f} ETB",
                    "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
                },
            )
            return
        if cb_data.startswith("copy_acct:"):
            bank = cb_data.split(":", 1)[1]
            _, acct_num, _ = _get_receiver_account_info(bank)
            if acct_num:
                tg_api_call(
                    "sendMessage",
                    {
                        "chat_id": chat_id,
                        "parse_mode": "Markdown",
                        "text": f"`{acct_num}`",
                    },
                )
            return
        if cb_data.startswith("dep_bank:"):
            bank = cb_data.split(":", 1)[1]
            if bank in PAYMENT_ACCOUNTS:
                _send_deposit_bank_details(chat_id, flow, bank)
            return
        if cb_data.startswith("dep_amt:"):
            val = cb_data.split(":", 1)[1]
            if val == "other":
                flow["step"] = "deposit_enter_amount"
                save_flow_db(tg_uid, flow)
                tg_api_call(
                    "sendMessage",
                    {
                        "chat_id": chat_id,
                        "text": f"✍️ Enter the exact deposit amount in ETB (min {int(MIN_DEPOSIT_ETB)} ETB):",
                        "reply_markup": build_cancel_inline(),
                    },
                )
            else:
                send_deposit_amount_confirmed(chat_id, flow, float(val))
            return
        if cb_data.startswith("wd_bank:"):
            method = cb_data.split(":", 1)[1]
            if method in ("Telebirr", "CBE"):
                _send_withdraw_bank_selected(chat_id, user, flow, method)
            return
        if cb_data.startswith("wd_amt:"):
            val = cb_data.split(":", 1)[1]
            if val == "other":
                flow["step"] = "withdraw_enter_amount"
                save_flow_db(tg_uid, flow)
                tg_api_call(
                    "sendMessage",
                    {
                        "chat_id": chat_id,
                        "text": f"✍️ Enter withdrawal amount in ETB (min {int(MIN_WITHDRAW_ETB)} ETB):",
                        "reply_markup": build_cancel_inline(),
                    },
                )
            else:
                _send_withdraw_amount_selected(chat_id, tg_uid, user, flow, float(val), lang, user_app_url)
            return
        if cb_data.startswith("set_lang:"):
            chosen = cb_data.split(":", 1)[1]
            if chosen in ("am", "sid", "en", "om", "ti"):
                CURRENT_LANG["code"] = chosen
                flow["step"] = None
                save_flow_db(tg_uid, flow)
                lang_names = {
                    "am": "አማርኛ",
                    "sid": "Sidaama (ሲዳምኛ)",
                    "en": "English",
                    "om": "Afaan Oromoo",
                    "ti": "ትግርኛ",
                }
                tg_api_call(
                    "sendMessage",
                    {
                        "chat_id": chat_id,
                        "text": f"🌐 Language updated: {lang_names[chosen]}",
                        "reply_markup": build_tg_reply_keyboard(chosen, _user_webapp_url(tg_uid)),
                    },
                )
            return
        if cb_data.startswith("adm_wd_ok:"):
            if not _is_admin_user(tg_uid, tg_username):
                tg_api_call("sendMessage", {"chat_id": chat_id, "text": f"⛔ ይህንን ማጽደቅ የሚችለው {ADMIN_USERNAME} ብቻ ነው።"})
                return
            req_id = cb_data.split(":", 1)[1]
            target_req = next((r for r in WITHDRAW_REQUESTS if r["id"] == req_id), None)
            if not target_req or target_req["status"] != "pending":
                return
            target_req["status"] = "approved"
            record_history(
                target_req["user_id"],
                f"WITHDRAW — {target_req['method']} (Complete)",
                0.0,
                f"{target_req['amount']:.2f} ETB Complete",
            )
            adm_approved_mid = cb_msg.get("message_id")
            tg_api_call(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": adm_approved_mid,
                    "parse_mode": "Markdown",
                    "text": (
                        f"✅ COMPLETED & APPROVED\n"
                        f"• Amount: {target_req['amount']:.2f} ETB\n"
                        f"• Method: {target_req['method']}\n"
                        f"• 📋 Account (ኮፒ ለማድረግ ይንኩ): `{target_req['account_number']}` ⧉\n"
                        f"• Player: {target_req['user_name']}\n"
                        f"⏳ ይህ መልዕክት ከ1 ደቂቃ በኋላ ይጠፋል።"
                    ),
                },
            )
            _delete_message_after_delay(chat_id, adm_approved_mid, delay_sec=60.0)
            cust_uid = str(target_req["user_id"])
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": int(cust_uid) if cust_uid.isdigit() else cust_uid,
                    "text": (
                        f"✅ Complete\n"
                        f"• Method: {target_req['method']}\n"
                        f"• Amount: {target_req['amount']:.2f} ETB\n"
                        f"• Account (Tap to Copy):\n`{target_req['account_number']}`\n"
                        f"• User ID: {cust_uid}"
                    ),
                },
            )
            return
        if cb_data.startswith("adm_wd_no:"):
            if not _is_admin_user(tg_uid, tg_username):
                tg_api_call("sendMessage", {"chat_id": chat_id, "text": f"⛔ ይህንን ማስተዳደር የሚችለው {ADMIN_USERNAME} ብቻ ነው።"})
                return
            req_id = cb_data.split(":", 1)[1]
            target_req = next((r for r in WITHDRAW_REQUESTS if r["id"] == req_id), None)
            if not target_req or target_req["status"] != "pending":
                return
            target_req["status"] = "rejected"
            u = get_user(target_req["user_id"])
            with WALLET_LOCK:
                u["wallet_balance"] = round(u["wallet_balance"] + target_req["amount"], 2)
                persist_user_to_db(target_req["user_id"], u)
            record_history(
                target_req["user_id"],
                f"WITHDRAW — {target_req['method']} (Rejected)",
                target_req["amount"],
                "Rejected (Refunded)",
            )
            tg_api_call(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": cb_msg.get("message_id"),
                    "text": f"❌ REJECTED & REFUNDED ({req_id}) — {target_req['amount']:.2f} ETB returned to {target_req['user_name']}.",
                },
            )
            cust_uid = str(target_req["user_id"])
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": int(cust_uid) if cust_uid.isdigit() else cust_uid,
                    "text": (
                        f"❌ Withdrawal Rejected\n"
                        f"• Amount: {target_req['amount']:.2f} ETB ({target_req['method']})\n"
                        f"ገንዘብዎ ({target_req['amount']:.2f} ETB) ወደ ባላንስዎ ተመልሷል።"
                    ),
                },
            )
            return
        if cb_data.startswith("adm_dep_ok:"):
            if not _is_admin_user(tg_uid, tg_username):
                tg_api_call("sendMessage", {"chat_id": chat_id, "text": f"⛔ ይህንን ማጽደቅ የሚችለው {ADMIN_USERNAME} ብቻ ነው።"})
                return
            parts_d = cb_data.split(":", 4)
            target_uid = parts_d[1] if len(parts_d) > 1 else ""
            try:
                dep_amt = float(parts_d[2]) if len(parts_d) > 2 else 0.0
            except Exception:
                dep_amt = 0.0
            dep_ref = parts_d[3] if len(parts_d) > 3 else "MANUAL_OK"
            dep_bank = parts_d[4] if len(parts_d) > 4 else "Telebirr"
            if target_uid and dep_amt > 0:
                u_target = get_user(target_uid)
                bonus_d = round(dep_amt * 0.10, 2) if dep_amt >= 200.0 else 0.0
                total_d = round(dep_amt + bonus_d, 2)
                with WALLET_LOCK:
                    u_target["wallet_balance"] = round(float(u_target.get("wallet_balance") or 0.0) + total_d, 2)
                    persist_user_to_db(target_uid, u_target)
                record_history(target_uid, f"DEPOSIT — {dep_bank} (Admin)", total_d, dep_ref)
                tg_api_call(
                    "editMessageText",
                    {
                        "chat_id": chat_id,
                        "message_id": cb_msg.get("message_id"),
                        "text": f"✅ APPROVED — +{total_d:.2f} ETB added to user {target_uid} (Ref: {dep_ref}).",
                    },
                )
                if str(target_uid).isdigit():
                    tg_api_call(
                        "sendMessage",
                        {
                            "chat_id": int(target_uid),
                            "text": (
                                f"✅ Deposit Confirmed! +{dep_amt:.2f} ETB"
                                + (f" (+{bonus_d:.2f} ETB 10% bonus = {total_d:.2f} ETB)" if bonus_d > 0 else "")
                                + f"\n🧾 Ref: {dep_ref}\n💰 New Balance: {u_target['wallet_balance']:.2f} ETB"
                            ),
                        },
                    )
            return
        if cb_data.startswith("adm_dep_no:"):
            if not _is_admin_user(tg_uid, tg_username):
                tg_api_call("sendMessage", {"chat_id": chat_id, "text": f"⛔ ይህንን ማስተዳደር የሚችለው {ADMIN_USERNAME} ብቻ ነው።"})
                return
            parts_d = cb_data.split(":", 2)
            target_uid = parts_d[1] if len(parts_d) > 1 else ""
            dep_ref = parts_d[2] if len(parts_d) > 2 else ""
            tg_api_call(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": cb_msg.get("message_id"),
                    "text": f"❌ REJECTED — User {target_uid} (Ref: {dep_ref}).",
                },
            )
            if target_uid and str(target_uid).isdigit():
                tg_api_call(
                    "sendMessage",
                    {
                        "chat_id": int(target_uid),
                        "text": f"❌ Deposit Rejected\nReceipt reference '{dep_ref}' could not be verified or does not match our payment records.",
                    },
                )
            return
        if cb_data.startswith("adm_dep_ban:"):
            if not _is_admin_user(tg_uid, tg_username):
                tg_api_call("sendMessage", {"chat_id": chat_id, "text": f"⛔ ይህንን ማድረግ የሚችለው {ADMIN_USERNAME} ብቻ ነው።"})
                return
            target_uid = cb_data.split(":", 1)[1].strip()
            if target_uid:
                with _SEC_LOCK:
                    conn = _SEC_get_conn()
                    try:
                        conn.execute(
                            """
                            INSERT INTO fraud_strikes (user_id, strike_count, banned, last_reason, updated_at)
                            VALUES (?, 4, 1, 'Banned by admin', ?)
                            ON CONFLICT(user_id) DO UPDATE SET banned = 1, updated_at = excluded.updated_at
                            """,
                            (str(target_uid), time.time()),
                        )
                        conn.commit()
                    finally:
                        conn.close()
                tg_api_call(
                    "editMessageText",
                    {
                        "chat_id": chat_id,
                        "message_id": cb_msg.get("message_id"),
                        "text": f"🚫 USER BANNED BY ADMIN — User ID: {target_uid}.",
                    },
                )
            return

    msg = update.get("message") or update.get("edited_message")
    if not msg:
        return
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    from_user = msg.get("from") or {}
    tg_uid = str(from_user.get("id") or chat_id or "tg_user")
    tg_username = (from_user.get("username") or "").strip()
    full_name = (
        " ".join([p for p in [from_user.get("first_name"), from_user.get("last_name")] if p])
        or tg_username
        or "Telegram User"
    )
    _record_admin_chat_if_match(chat_id, tg_uid, tg_username)
    user = get_user(tg_uid, full_name, tg_username)
    if (not user.get("registered")) and (
        float(user.get("wallet_balance") or 0.0) > 0
        or bool(user.get("phone"))
        or bool(user.get("history"))
        or bool(user.get("welcome_bonus_claimed"))
    ):
        user["registered"] = True
        try:
            persist_user_to_db(tg_uid, user)
        except Exception:
            pass
    lang = CURRENT_LANG.get("code", "am")
    user_app_url = _user_webapp_url(tg_uid)
    flow = _get_flow(tg_uid)

    if msg.get("contact"):
        contact = msg.get("contact") or {}
        phone = str(contact.get("phone_number") or "").strip()
        c_name = " ".join([p for p in [contact.get("first_name"), contact.get("last_name")] if p]) or full_name
        user["started"] = True
        if user.get("registered"):
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": f"ቀደም ብለው ተመዝግበዋል {user['name'] or c_name}። ባላንስ: {user['wallet_balance']:.2f} ETB",
                    "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
                },
            )
            return
        user["registered"] = True
        user["name"] = c_name
        if phone:
            user["phone"] = phone
        persist_user_to_db(tg_uid, user)
        bonus_msg = ""
        already_had_welcome_hist = any(
            (h.get("title") or "").lower().startswith("welcome bonus")
            for h in (user.get("history") or [])
        )
        if not user.get("welcome_bonus_claimed") and not already_had_welcome_hist:
            user["welcome_bonus_claimed"] = True
            with WALLET_LOCK:
                user["wallet_balance"] = round(user["wallet_balance"] + WELCOME_BONUS_ETB, 2)
                persist_user_to_db(tg_uid, user)
            record_history(tg_uid, "Welcome Bonus (+10 ETB)", WELCOME_BONUS_ETB, "One-time welcome bonus on registration")
            bonus_msg = f"\n🎁 +{WELCOME_BONUS_ETB:.0f} ETB Welcome Bonus!"
        else:
            user["welcome_bonus_claimed"] = True
        inviter_id = user.get("invited_by")
        if inviter_id and inviter_id != tg_uid and not user.get("referral_bonus_given"):
            inviter = get_user(inviter_id)
            already_invited = any(
                str(item.get("user_id")) == str(tg_uid)
                for item in (inviter.get("invited_users") or [])
            )
            user["referral_bonus_given"] = True
            if not already_invited:
                with WALLET_LOCK:
                    inviter["wallet_balance"] = round(inviter["wallet_balance"] + REFERRAL_BONUS_ETB, 2)
                    persist_user_to_db(inviter_id, inviter)
                inviter.setdefault("invited_users", []).append(
                    {"user_id": tg_uid, "name": c_name, "time": time.strftime("%Y-%m-%d %H:%M")}
                )
                record_history(inviter_id, f"Invite Bonus ({c_name})", REFERRAL_BONUS_ETB, f"Verified friend {tg_uid}")
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": int(inviter_id) if inviter_id.isdigit() else inviter_id,
                    "text": f"🎉 ጓደኛዎ {c_name} በኢንቫይት ሊንክዎ ተመዝግቧል! +{REFERRAL_BONUS_ETB:.0f} ETB ቦነስ ተጨምሮልዎታል።",
                },
            )
        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": f"እንኳን ደህና መጡ {c_name}! ተመዝግበዋል!{bonus_msg}\nከታች ባሉት አዝራሮች ይጠቀሙ፦",
                "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
            },
        )
        return

    text = (msg.get("text") or "").strip()
    low = text.lower()

    if text.startswith("/start") or low == "start":
        user["started"] = True
        try:
            flow["step"] = None
            flow["data"] = {}
            save_flow_db(tg_uid, flow)
        except Exception:
            pass
        parts = text.split(maxsplit=1)
        if len(parts) > 1 and (parts[1].startswith("inv_") or parts[1].startswith("ref_")) and not user.get("registered"):
            inviter_id = parts[1][4:].strip()
            if inviter_id and inviter_id != tg_uid and not user.get("invited_by"):
                try:
                    get_user(inviter_id)
                    user["invited_by"] = inviter_id
                except Exception:
                    pass
        if (not user.get("registered")) and (
            float(user.get("wallet_balance") or 0.0) > 0
            or bool(user.get("phone"))
            or bool(user.get("history"))
        ):
            user["registered"] = True
            try:
                persist_user_to_db(tg_uid, user)
            except Exception:
                pass
        if not user.get("registered"):
            res_s = tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": (
                        "🟢 ቦቱ አየር ላይ ነው (LIVE & ONLINE)!\n"
                        "🎉 እንኳን ደህና መጡ ወደ Ethio-Bingo! (Welcome!)\n"
                        "━━━━━━━━━━━━━━━━━━━━\n"
                        f"🎁 ሲመዘገቡ አንድ ጊዜ +{int(WELCOME_BONUS_ETB)} ETB ቦነስ ያገኛሉ።\n\n"
                        "ለመመዝገብ ከታች ያለውን 📱 Share Contact አዝራር ይንኩ፦"
                    ),
                    "reply_markup": build_tg_contact_keyboard(),
                },
            )
            if not (isinstance(res_s, dict) and res_s.get("ok")):
                tg_api_call(
                    "sendMessage",
                    {
                        "chat_id": chat_id,
                        "text": "🟢 ቦቱ አየር ላይ ነው! ለመመዝገብ 📱 Share Contact በመንካት ይቀጥሉ።",
                    },
                )
        else:
            res_s = tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": (
                        f"🟢 ቦቱ አየር ላይ ነው (LIVE & ONLINE)!\n"
                        f"🎉 እንኳን ደህና መጡ {user.get('name') or full_name}! (Welcome!)\n"
                        f"💰 ባላንስ: {float(user.get('wallet_balance') or 0.0):.2f} ETB\n\n"
                        "ከታች ባሉት አዝራሮች ይቀጥሉ፦"
                    ),
                    "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
                },
            )
            if not (isinstance(res_s, dict) and res_s.get("ok")):
                tg_api_call(
                    "sendMessage",
                    {
                        "chat_id": chat_id,
                        "text": f"🟢 ቦቱ አየር ላይ ነው! ባላንስ: {float(user.get('wallet_balance') or 0.0):.2f} ETB",
                    },
                )
        return

    if not user.get("registered"):
        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": "መጀመሪያ 📱 Share Contact በመንካት ይመዝገቡ።",
                "reply_markup": build_tg_contact_keyboard(),
            },
        )
        return

    if text == "❌ Cancel":
        flow["step"] = None
        flow["data"] = {}
        save_flow_db(tg_uid, flow)
        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": "🛑 Action cancelled. Returned to main menu.",
                "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
            },
        )
        return

    has_receipt_url_in_msg = bool(re.search(r"https?://[^\s]+", text or "", flags=re.IGNORECASE))
    has_tx_id_in_msg = bool(extract_transaction_id(text or "", "Telebirr") or extract_transaction_id(text or "", "CBE"))
    is_receipt_sms_msg = bool(
        (has_receipt_url_in_msg or has_tx_id_in_msg)
        and (
            any(k in low for k in ("telebirr", "ቴሌብር", "cbe", "transferred", "transaction", "etb", "ብር", "ethiotelecom"))
            or has_receipt_url_in_msg
        )
        and len((text or "").strip()) >= 15
    )

    if not is_receipt_sms_msg and ("balance" in low or "ባላንስ" in low):
        flow["step"] = None
        flow["data"] = {}
        save_flow_db(tg_uid, flow)
        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": f"💰 Available Balance: {user['wallet_balance']:.2f} ETB",
                "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
            },
        )
        return
    elif "deposit" in low or "ዲፖዚት" in low:
        flow["step"] = "deposit_choose_bank"
        flow["data"] = {}
        save_flow_db(tg_uid, flow)
        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": "💳 Deposit Funds\nSelect a payment method:",
                "reply_markup": build_deposit_method_inline(),
            },
        )
        return
    elif "withdraw" in low or "ዊዝድሮ" in low:
        flow["step"] = "withdraw_choose_bank"
        flow["data"] = {}
        save_flow_db(tg_uid, flow)
        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": "💸 Withdraw Funds\nChoose your payout method:",
                "reply_markup": build_withdraw_method_inline(),
            },
        )
        return
    elif not is_receipt_sms_msg and ("transfer" in low or "ትራንስፈር" in low):
        flow["step"] = "transfer_enter_recipient"
        flow["data"] = {}
        save_flow_db(tg_uid, flow)
        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": "🔁 P2P Transfer\nEnter recipient phone number or @username:",
                "reply_markup": build_cancel_inline(),
            },
        )
        return
    elif not is_receipt_sms_msg and ("history" in low or "ታሪክ" in low):
        flow["step"] = None
        flow["data"] = {}
        save_flow_db(tg_uid, flow)
        hist = user.get("history") or []
        if not hist:
            htxt = "📜 Recent 10 Transactions\nNo transactions yet."
        else:
            lines = []
            for h in reversed(hist[-10:]):
                sign = "+" if h["amount_delta"] >= 0 else ""
                status_icon = "❌" if "reject" in (h.get("note") or "").lower() else "✅"
                dt_short = (h.get("time") or "")[:10]
                lines.append(f"• {h['title'].upper()} — {sign}{h['amount_delta']:.2f} ETB {status_icon} ({dt_short})")
            htxt = "📜 Recent 10 Transactions\n" + "\n".join(lines)
        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": htxt,
                "reply_markup": build_main_menu_inline(),
            },
        )
        return
    elif not is_receipt_sms_msg and any(k in low for k in ("invite", "ጋብዝ", "👥", "/invite")):
        flow["step"] = None
        flow["data"] = {}
        save_flow_db(tg_uid, flow)
        _send_invite_card(chat_id, tg_uid, user)
        return
    elif not is_receipt_sms_msg and any(k in low for k in ("language", "ቋንቋ", "🌐", "/language")):
        flow["step"] = "choose_language"
        flow["data"] = {}
        save_flow_db(tg_uid, flow)
        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": "🌐 Choose Language / ቋንቋ ይምረጡ\nPlease select your preferred language below:",
                "reply_markup": build_language_inline(lang),
            },
        )
        return
    elif not is_receipt_sms_msg and any(k in low for k in ("help", "rules", "rule", "supporter", "ህግ", "🆘", "🛡️", "/help", "/rules")):
        flow["step"] = None
        flow["data"] = {}
        save_flow_db(tg_uid, flow)
        _send_supporter_team_and_rule(chat_id)
        return

    step = flow.get("step")
    if step == "deposit_choose_bank" and not is_receipt_sms_msg:
        low_b = text.lower()
        if "telebirr" in low_b or "ቴሌብር" in low_b:
            _send_deposit_bank_details(chat_id, flow, "Telebirr")
        elif "cbe" in low_b or "ንግድ" in low_b or "ባንክ" in low_b:
            _send_deposit_bank_details(chat_id, flow, "CBE")
        else:
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": "Please select Telebirr or CBE (Bank):",
                    "reply_markup": build_deposit_method_inline(),
                },
            )
        return

    if step == "deposit_enter_amount" and not is_receipt_sms_msg:
        cleaned_num_txt = text.replace(",", "").replace("etb", "").replace("ETB", "").replace("ብር", "").strip()
        try:
            amt = float(cleaned_num_txt)
        except Exception:
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": f"Please select or enter a valid deposit amount (min {int(MIN_DEPOSIT_ETB)} ETB):",
                    "reply_markup": build_amount_presets_inline("dep_amt"),
                },
            )
            return
        if amt < MIN_DEPOSIT_ETB:
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": f"❌ Minimum deposit is {int(MIN_DEPOSIT_ETB)} ETB. Please enter {int(MIN_DEPOSIT_ETB)} ETB or more:",
                    "reply_markup": build_cancel_inline(),
                },
            )
            return
        send_deposit_amount_confirmed(chat_id, flow, amt)
        return

    if text.startswith("/post") or text.startswith("/broadcast") or (flow.get("step") == "admin_await_broadcast"):
        if not _is_admin_user(tg_uid, tg_username):
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": f"⛔ ይህንን ፖስት/ማስታወቂያ መላክ የሚችለው አድሚኑ ({ADMIN_USERNAME}) ብቻ ነው።",
                    "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
                },
            )
            return

        if flow.get("step") != "admin_await_broadcast":
            parts_cmd = text.split(maxsplit=1)
            inline_body = parts_cmd[1].strip() if len(parts_cmd) > 1 else ""
            if not inline_body and not msg.get("photo") and not msg.get("document"):
                flow["step"] = "admin_await_broadcast"
                flow["data"] = {}
                save_flow_db(tg_uid, flow)
                tg_api_call(
                    "sendMessage",
                    {
                        "chat_id": chat_id,
                        "text": "📢 የምትልኩትን መልዕክት ወይም ፎቶ/ፋይል አሁን ይላኩ (ለሁሉም ተጠቃሚዎች ይሰራጫል)፦",
                        "reply_markup": build_cancel_inline(),
                    },
                )
                return

        flow["step"] = None
        flow["data"] = {}
        save_flow_db(tg_uid, flow)

        parts_cmd = text.split(maxsplit=1)
        b_caption = (msg.get("caption") or "").strip()
        if not b_caption and (text.startswith("/post") or text.startswith("/broadcast")):
            b_caption = parts_cmd[1].strip() if len(parts_cmd) > 1 else ""
        elif not b_caption:
            b_caption = text.strip()

        b_photo_fid = ""
        b_doc_fid = ""
        if msg.get("photo"):
            b_photo_fid = str((msg.get("photo") or [])[-1].get("file_id") or "")
        elif msg.get("document"):
            b_doc_fid = str((msg.get("document") or {}).get("file_id") or "")

        with WALLET_LOCK:
            target_uids = [
                uid for uid, u in USERS.items()
                if str(uid).isdigit() and (u.get("started") or u.get("registered"))
            ]

        sent_ok = 0
        for r_uid in target_uids:
            try:
                r_chat = int(r_uid)
                if b_photo_fid:
                    res_b = tg_api_call(
                        "sendPhoto",
                        {"chat_id": r_chat, "photo": b_photo_fid, "caption": b_caption or None},
                        timeout_sec=3.0,
                    )
                elif b_doc_fid:
                    res_b = tg_api_call(
                        "sendDocument",
                        {"chat_id": r_chat, "document": b_doc_fid, "caption": b_caption or None},
                        timeout_sec=3.0,
                    )
                else:
                    res_b = tg_api_call(
                        "sendMessage",
                        {"chat_id": r_chat, "text": b_caption},
                        timeout_sec=3.0,
                    )
                if isinstance(res_b, dict) and res_b.get("ok"):
                    sent_ok += 1
            except Exception:
                pass

        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": f"✅ ፖስቱ/ማስታወቂያው ለ {sent_ok} ተጠቃሚዎች ተልኳል።",
                "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
            },
        )
        return

    is_media_proof = bool(msg.get("photo") or msg.get("document"))
    if (
        step == "deposit_await_proof"
        or (is_media_proof and step in ("deposit_enter_amount", "deposit_choose_bank"))
        or is_receipt_sms_msg
    ):
        if not flow.get("data"):
            flow["data"] = {}
        detected_sms_bank = _detect_provider_from_url_and_text(
            extract_receipt_url(text or msg.get("caption") or ""),
            text or msg.get("caption") or "",
        )
        if detected_sms_bank:
            bank = detected_sms_bank
        elif "bank" in flow["data"] and flow["data"]["bank"]:
            bank = flow["data"]["bank"]
        else:
            bank = "CBE" if ("cbe" in low or "cbe.com.et" in low) else "Telebirr"
        if flow["data"].get("amount"):
            amt = float(flow["data"]["amount"])
        else:
            m_amt = re.search(
                r"(?:ETB|BIRR|ብር)\s*([0-9]+(?:,[0-9]{3})*(?:\.[0-9]{1,2})?)|([0-9]+(?:,[0-9]{3})*(?:\.[0-9]{1,2})?)\s*(?:ETB|BIRR|ብር)",
                text or "",
                flags=re.IGNORECASE,
            )
            if m_amt:
                raw_a = (m_amt.group(1) or m_amt.group(2) or "").replace(",", "").strip()
                try:
                    amt = max(float(MIN_DEPOSIT_ETB), float(raw_a))
                except Exception:
                    amt = float(MIN_DEPOSIT_ETB)
            else:
                amt = float(MIN_DEPOSIT_ETB)
        photos = msg.get("photo") or []
        doc = msg.get("document") or {}
        tg_photo_fid = ""
        if photos:
            best_photo = photos[-1]
            tg_photo_fid = str(best_photo.get("file_id") or "")
        elif doc:
            tg_photo_fid = str(doc.get("file_id") or "")

        raw_rt = (text or msg.get("caption") or "").strip()
        receipt_text = re.sub(r"(https?://)\s*\n?\s*", r"\1", raw_rt)
        receipt_text = re.sub(r"([A-Za-z0-9_\-./=])\s*\n\s*([A-Za-z0-9_\-./=?&%])", r"\1\2", receipt_text)
        receipt_text = re.sub(r"(?i)([A-Za-z0-9_\-./=]+?)(for\s*feedback\s*:)", r"\1 \2", receipt_text)
        with WALLET_LOCK:
            prev_deps = sum(
                1 for h in (user.get("history") or [])
                if str(h.get("title") or "").upper().startswith("DEPOSIT")
            )
        dep_num = prev_deps + 1

        expected_flow_amt = flow["data"].get("amount")
        flow["step"] = None
        flow["data"] = {}
        save_flow_db(tg_uid, flow)

        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": "⏳ ደረሰኙ በማረጋገጥ ላይ ነው...",
            },
            timeout_sec=3.5,
        )

        credited_total = 0.0
        credited_tx_id = extract_transaction_id(receipt_text, bank) or f"DEP{dep_num}"

        def _credit_on_verified(uid_arg, total_amt_arg, tx_arg="", bank_arg=""):
            nonlocal credited_total, credited_tx_id
            credited_total = round(float(total_amt_arg), 2)
            if tx_arg:
                credited_tx_id = str(tx_arg)
            with WALLET_LOCK:
                user["wallet_balance"] = round(float(user.get("wallet_balance") or 0.0) + credited_total, 2)
                persist_user_to_db(tg_uid, user)
                record_verified_deposit_db(
                    proof_key=credited_tx_id,
                    user_id=tg_uid,
                    bank=bank_arg or bank,
                    amount=credited_total,
                    receipt_date=time.strftime("%Y-%m-%d"),
                    raw_ref=receipt_text,
                )
                record_history(tg_uid, f"DEPOSIT #{dep_num} — {bank_arg or bank}", credited_total, f"#{dep_num} · {credited_tx_id}")

        try:
            ok_dep, info_msg, _ = DEPOSIT_CONTROLLER.verify_and_commit_deposit(
                user_id=tg_uid,
                amount=amt,
                bank=bank,
                text=receipt_text,
                username=tg_username,
                credit_callback=_credit_on_verified,
                expected_amount=float(expected_flow_amt) if expected_flow_amt else None,
            )
        except Exception as dep_exc:
            ok_dep = False
            tx_chk_err = extract_transaction_id(receipt_text, bank)
            if tx_chk_err and (is_tx_already_used([tx_chk_err]) or is_receipt_used_db(tx_chk_err)):
                info_msg = f"የግብይት መለያ ቁጥር '{tx_chk_err}' ቀድሞ ጥቅም ላይ ውሏል።"
            else:
                info_msg = f"የደረሰኝ ማረጋገጫ ስህተት: {str(dep_exc) or 'እባክዎ የደረሰኝ ሊንኩን አረጋግጠው እንደገና ይሞክሩ።'}"

        if ok_dep:
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": (
                        f"✅ {info_msg}\n"
                        f"🔢 ዲፖዚት #{dep_num} ({bank})\n"
                        f"🧾 መለያ ቁጥር (Ref): {credited_tx_id}\n"
                        f"💰 አዲሱ ባላንስ: {user['wallet_balance']:.2f} ETB"
                    ),
                    "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
                },
            )
            return

        tx_cand = extract_transaction_id(receipt_text, bank) or f"DEP{dep_num}"
        url_cand = extract_receipt_url(receipt_text)
        adm_dep_markup = {
            "inline_keyboard": [
                [
                    {"text": "✅ Approve", "callback_data": f"adm_dep_ok:{tg_uid}:{amt}:{tx_cand}:{bank}"},
                    {"text": "❌ Reject", "callback_data": f"adm_dep_no:{tg_uid}:{tx_cand}"},
                ],
                [{"text": "🚫 Ban User (አግድ)", "callback_data": f"adm_dep_ban:{tg_uid}"}],
            ]
        }
        _notify_admins_message(
            (
                f"📩 DEPOSIT REVIEW REQUEST\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"👤 Player: {user.get('name') or tg_uid} (@{tg_username or 'N/A'})\n"
                f"🆔 User ID: {tg_uid}\n"
                f"📞 Phone: {user.get('phone') or 'N/A'}\n"
                f"🏦 Bank: {bank} | 💰 Amount: {amt:.2f} ETB\n"
                f"🧾 Ref: {tx_cand}\n"
                f"🔗 Link: {url_cand or 'N/A'}\n"
                f"⚠️ Reason: {info_msg}\n"
                f"📝 Text: {receipt_text[:300]}"
            ),
            reply_markup=adm_dep_markup,
            photo_file_id=tg_photo_fid,
        )

        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": (
                    f"❌ ዲፖዚት አልተቀበለም (Deposit Rejected)\n"
                    f"📌 ምክንያት: {info_msg}"
                ),
                "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
            },
        )
        return

    if step == "withdraw_choose_bank":
        low_b = text.lower()
        if "telebirr" in low_b or "ቴሌብር" in low_b:
            _send_withdraw_bank_selected(chat_id, user, flow, "Telebirr")
        elif "cbe" in low_b or "ንግድ" in low_b or "ባንክ" in low_b:
            _send_withdraw_bank_selected(chat_id, user, flow, "CBE")
        else:
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": "Please choose Telebirr or CBE:",
                    "reply_markup": build_withdraw_method_inline(),
                },
            )
        return

    if step == "withdraw_enter_account":
        raw_acct = text.strip()
        if not raw_acct:
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": "እባክዎ የአካውንት ቁጥር እና ሙሉ ስም ያስገቡ:",
                    "reply_markup": build_cancel_inline(),
                },
            )
            return
        flow["data"]["account"] = raw_acct
        flow["step"] = "withdraw_enter_amount"
        save_flow_db(tg_uid, flow)
        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": (
                    f"✅ አካውንት ተመዝግቧል: {raw_acct}\n"
                    f"💰 ያለዎት ባላንስ: {user['wallet_balance']:.2f} ETB\n\n"
                    f"ማውጣት የሚፈልጉትን ባላንስ (መጠን) ይምረጡ ወይም ይጻፉ (ዝቅተኛ {int(MIN_WITHDRAW_ETB)} ETB):"
                ),
                "reply_markup": build_amount_presets_inline("wd_amt"),
            },
        )
        return

    if step == "withdraw_enter_amount":
        cleaned_num_txt = text.replace(",", "").replace("etb", "").replace("ETB", "").replace("ብር", "").strip()
        try:
            amt = float(cleaned_num_txt)
        except Exception:
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": "እባክዎ ትክክለኛ የገንዘብ መጠን ያስገቡ:",
                    "reply_markup": build_cancel_inline(),
                },
            )
            return
        _send_withdraw_amount_selected(chat_id, tg_uid, user, flow, amt, lang, user_app_url)
        return

    if step == "transfer_enter_recipient":
        target_raw = text.strip()
        clean_num = target_raw.replace(" ", "").replace("-", "").lstrip("+")
        is_valid_phone = clean_num.isdigit() and len(clean_num) >= 9
        is_valid_username = (
            target_raw.startswith("@")
            and len(target_raw) >= 2
            and all(ch.isalnum() or ch == "_" for ch in target_raw[1:])
        )
        if not (is_valid_phone or is_valid_username):
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": "❌ Transfer is only allowed via phone number (e.g. 09...) or @username. Please enter a valid recipient:",
                    "reply_markup": build_cancel_inline(),
                },
            )
            return
        flow["data"] = {"recipient": target_raw}
        flow["step"] = "transfer_enter_amount"
        save_flow_db(tg_uid, flow)
        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": f"Recipient: {target_raw}\n💰 Available: {user['wallet_balance']:.2f} ETB\nEnter amount to transfer:",
                "reply_markup": build_cancel_inline(),
            },
        )
        return

    if step == "transfer_enter_amount":
        try:
            amt = float(text.replace(",", "").strip())
        except Exception:
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": "Please enter a valid amount in ETB:",
                    "reply_markup": build_cancel_inline(),
                },
            )
            return
        target_raw = flow["data"].get("recipient", "")
        flow["step"] = None
        flow["data"] = {}
        save_flow_db(tg_uid, flow)
        if amt <= 0 or user["wallet_balance"] < amt:
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": f"❌ Insufficient balance! Available: {user['wallet_balance']:.2f} ETB (በቂ ባላንስ የለህም)",
                    "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
                },
            )
            return
        from game_engine import PENDING_USERNAME_TRANSFERS
        receiver = find_user_by_phone_or_username(target_raw)
        clean_u = target_raw.lstrip("@").lower() if target_raw.startswith("@") else ""
        clean_p = target_raw.replace(" ", "").replace("-", "")
        with WALLET_LOCK:
            if user["wallet_balance"] < amt:
                tg_api_call(
                    "sendMessage",
                    {
                        "chat_id": chat_id,
                        "text": f"❌ Insufficient balance! Available: {user['wallet_balance']:.2f} ETB (በቂ ባላንስ የለህም)",
                        "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
                    },
                )
                return
            user["wallet_balance"] = round(user["wallet_balance"] - amt, 2)
            persist_user_to_db(tg_uid, user)
            if receiver:
                receiver["wallet_balance"] = round(float(receiver.get("wallet_balance", 0.0)) + amt, 2)
                persist_user_to_db(receiver.get("user_id") or "", receiver)
                rec_uid = receiver["user_id"]
                record_history(tg_uid, f"TRANSFER → {target_raw} ({receiver.get('name') or rec_uid})", -amt)
                record_history(rec_uid, f"TRANSFER ← {user['name'] or tg_uid}", amt)
                if str(rec_uid).isdigit():
                    try:
                        tg_api_call(
                            "sendMessage",
                            {
                                "chat_id": int(rec_uid),
                                "text": f"💸 +{amt:.2f} ETB Transfer received from {user.get('name') or user.get('username') or tg_uid}!\n💰 New Balance: {receiver['wallet_balance']:.2f} ETB",
                            },
                            timeout_sec=2.5,
                        )
                    except Exception:
                        pass
            elif clean_u:
                PENDING_USERNAME_TRANSFERS[clean_u] = round(float(PENDING_USERNAME_TRANSFERS.get(clean_u, 0.0)) + amt, 2)
                persist_pending_transfers_to_db()
                record_history(tg_uid, f"TRANSFER → @{clean_u}", -amt, "Queued for username")
            else:
                rec_id = f"u_{clean_p.lstrip('+')[-9:]}"
                receiver = get_user(rec_id, clean_p)
                receiver["phone"] = clean_p
                receiver["wallet_balance"] = round(float(receiver.get("wallet_balance", 0.0)) + amt, 2)
                persist_user_to_db(rec_id, receiver)
                record_history(tg_uid, f"TRANSFER → {target_raw}", -amt)
                record_history(rec_id, f"TRANSFER ← {user['name'] or tg_uid}", amt)
        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": f"✅ Transferred {amt:.2f} ETB to {target_raw}.\n💰 New Balance: {user['wallet_balance']:.2f} ETB",
                "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
            },
        )
        return

    tg_api_call(
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": "Select an option from the menu below:",
            "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
        },
    )


@app.route("/api/tts")
def api_tts():
    text = (request.args.get("text") or "").strip()
    tl = (request.args.get("tl") or "am").strip().lower()
    if tl not in ("am", "en"):
        tl = "am"
    if not text:
        return ("", 400)
    text = text[:160]
    cache_key = f"{tl}:{text}"
    if cache_key in TTS_CACHE:
        return Response(TTS_CACHE[cache_key], mimetype="audio/mpeg", headers={"Cache-Control": "public, max-age=86400"})
    q = urllib.parse.quote(text)
    tts_urls = [
        f"https://translate.google.com/translate_tts?ie=UTF-8&client=tw-ob&tl={tl}&q={q}",
        f"https://translate.googleapis.com/translate_tts?client=gtx&ie=UTF-8&tl={tl}&q={q}",
    ]
    for u in tts_urls:
        req = urllib.request.Request(
            u,
            headers={
                "User-Agent": "Mozilla/5.0 (Linux; Android 13; Mobile) AppleWebKit/537.36",
                "Referer": "https://translate.google.com/",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=4) as resp:
                audio_bytes = resp.read()
                if audio_bytes and len(audio_bytes) > 200:
                    TTS_CACHE[cache_key] = audio_bytes
                    return Response(audio_bytes, mimetype="audio/mpeg", headers={"Cache-Control": "public, max-age=86400"})
        except Exception:
            continue
    return ("TTS unavailable", 503)


def _safe_handle_update(payload: dict):
    try:
        handle_telegram_update(payload)
    except Exception as exc:
        import traceback
        print("Webhook error:", exc)
        traceback.print_exc()


@app.route("/webhook/telegram", methods=["POST"])
def webhook_telegram():
    payload = request.get_json(silent=True) or {}
    upd_id = payload.get("update_id")
    if upd_id is not None:
        if upd_id in PROCESSED_UPDATE_IDS:
            return jsonify({"ok": True})
        PROCESSED_UPDATE_IDS.add(upd_id)
        if len(PROCESSED_UPDATE_IDS) > 5000:
            PROCESSED_UPDATE_IDS.clear()
    threading.Thread(target=_safe_handle_update, args=(payload,), daemon=True).start()
    return jsonify({"ok": True})


@app.route("/set_webhook", methods=["GET", "POST"])
def set_webhook():
    if not BOT_TOKEN:
        return jsonify({"ok": False, "error": "BOT_TOKEN environment variable is not set."}), 400
    base_url = (_get_main_app_base_url() or request.url_root.rstrip("/")).replace("http://", "https://")
    webhook_url = f"{base_url}/webhook/telegram"
    payload = {"url": webhook_url, "drop_pending_updates": False}
    secret_tok = (os.environ.get("TELEGRAM_WEBHOOK_SECRET") or "").strip()
    if secret_tok:
        payload["secret_token"] = secret_tok
    res = tg_api_call("setWebhook", payload, timeout_sec=5.0)
    return jsonify({"ok": bool(res and res.get("ok")), "webhook_url": webhook_url, "telegram_response": res})


@app.route("/healthz", methods=["GET"])
def healthz():
    return jsonify({"ok": True, "status": "live"})


@app.route("/bot_status", methods=["GET"])
def bot_status():
    info = tg_api_call("getWebhookInfo", {}) if BOT_TOKEN else None
    me = tg_api_call("getMe", {}) if BOT_TOKEN else None
    return jsonify({"ok": True, "bot_token_set": bool(BOT_TOKEN), "webapp_url": WEBAPP_URL, "bot_info": me, "webhook_info": info})


@app.route("/")
def index():
    return render_template_string(HTML_TEMPLATE)


@app.route("/api/set_language", methods=["POST"])
def api_set_language():
    data = request.get_json(force=True) or {}
    lang = data.get("lang", "am")
    if lang in ("am", "sid", "ti", "en", "om"):
        CURRENT_LANG["code"] = lang
    return jsonify({"ok": True, "lang": CURRENT_LANG["code"]})


APP_STAKE_DURATIONS = {
    10.0: 45,
    20.0: 45,
    50.0: 45,
    100.0: 45,
}


def get_stake_select_seconds(bet_amount) -> int:
    try:
        key = float(bet_amount)
    except Exception:
        key = 10.0
    return int(APP_STAKE_DURATIONS.get(key, 45))


USER_PLAY_MODES = {}


def _get_user_play_mode(user_id: str) -> str:
    m = (USER_PLAY_MODES.get(str(user_id)) or "auto").strip().lower()
    return "manual" if m == "manual" else "auto"


def _enforce_instant_auto_bingo_in_app(room: dict):
    if not room or room.get("phase") not in ("drawing", "bingo_celebration", "finished"):
        return
    called = room.get("called_numbers") or []
    taken = room.get("taken_cartelas") or {}
    if not called or not taken:
        return
    called_set = set(int(x) for x in called)
    from game_engine import adjust_wallet_safe, check_bingo_win
    winning_entries = []
    for cid, holder in taken.items():
        try:
            cid_int = int(cid)
        except Exception:
            continue
        board = CARTELAS.get(cid_int)
        if not board:
            continue
        won, line_coords = check_bingo_win(board, called_set)
        if won:
            winning_entries.append(
                {
                    "cartela_id": cid_int,
                    "user_id": holder["user_id"],
                    "user_name": holder.get("user_name") or holder["user_id"],
                    "line_coords": line_coords,
                    "board": board,
                }
            )
    if winning_entries:
        winning_entries = winning_entries[:1]
        gross_pool, net_pool, _ = calculate_room_prize(room)
        room["total_pot"] = gross_pool
        room["net_prize_pool"] = net_pool
        if not room.get("winners_paid"):
            import math as _math
            n_winners = len(winning_entries)
            equal_share = round(_math.floor((net_pool / n_winners) * 100.0) / 100.0, 2)
            win_call = format_call(called[-1])
            for entry in winning_entries:
                entry["prize_won"] = equal_share
                entry["bet_amount"] = room["bet_amount"]
                entry["winning_call"] = win_call
                adjust_wallet_safe(
                    entry["user_id"],
                    equal_share,
                    f"ቢንጎ Win (#{entry['cartela_id']})",
                    f"{room['bet_amount']} ETB",
                )
            room["winners"] = winning_entries
            room["winners_paid"] = True
        elif not room.get("winners"):
            room["winners"] = winning_entries
        now_stop = time.time()
        if not room.get("finished_at"):
            room["finished_at"] = now_stop
            room["phase_started_at"] = now_stop
        room["phase"] = "bingo_celebration"
        room["next_draw_at"] = now_stop + 999999.0
        room["remaining_pool"] = []
        room["seconds_left"] = 0


def _apply_stake_durations_to_rooms(now_ts: float):
    from game_engine import _start_drawing_immediately
    for stake_val, dur in APP_STAKE_DURATIONS.items():
        rm = BINGO_ROOMS.get(stake_val)
        if not rm:
            continue
        rm["select_duration"] = int(dur)
        if rm.get("phase") == "selecting":
            started = float(rm.get("phase_started_at") or now_ts)
            elapsed = max(0.0, now_ts - started)
            rem = max(0, int(int(dur) - elapsed))
            rm["seconds_left"] = rem
            if elapsed >= float(dur):
                _start_drawing_immediately(rm, now_ts)
        if rm.get("phase") == "drawing":
            _enforce_instant_auto_bingo_in_app(rm)


@app.route("/api/state")
def api_state():
    with ROOM_LOCK:
        room = get_current_bingo_room()
        _enforce_instant_auto_bingo_in_app(room)
        sync_all_rooms_to_clock()
        _apply_stake_durations_to_rooms(time.time())
        room = get_current_bingo_room()
        _enforce_instant_auto_bingo_in_app(room)
    seconds_left = int(room.get("seconds_left") or 0)
    gross_pool, net_pool, cartela_count = calculate_room_prize(room)
    room["total_pot"] = gross_pool
    room["net_prize_pool"] = net_pool
    taken_boards = {
        str(cid): CARTELAS[int(cid)]
        for cid in room["taken_cartelas"].keys()
        if int(cid) in CARTELAS
    }
    return jsonify(
        {
            "lang": CURRENT_LANG["code"],
            "admin_username": ADMIN_USERNAME,
            "bot_username": BOT_USERNAME,
            "payment_accounts": PAYMENT_ACCOUNTS,
            "users": USERS,
            "bingo": {
                "mode": room["mode"],
                "bet_amount": room["bet_amount"],
                "round_index": room["round_index"],
                "phase": room["phase"],
                "seconds_left": seconds_left,
                "max_cartelas": MAX_CARTELAS,
                "cartela_count": cartela_count,
                "total_pot": room["total_pot"],
                "net_prize_pool": room["net_prize_pool"],
                "taken_cartelas": {str(k): v for k, v in room["taken_cartelas"].items()},
                "cartela_boards": taken_boards,
                "called_numbers": room["called_numbers"],
                "called_formatted": [format_call(n) for n in room["called_numbers"]],
                "winners": room["winners"],
            },
        }
    )


@app.route("/api/bingo/instant_sync", methods=["POST"])
def api_bingo_instant_sync():
    data = request.get_json(silent=True) or {}
    with ROOM_LOCK:
        try:
            bet = float(data.get("bet", BINGO_ACTIVE_BET.get("bet", 10.0)))
        except Exception:
            bet = float(BINGO_ACTIVE_BET.get("bet", 10.0))
        rm = BINGO_ROOMS.get(bet) or get_current_bingo_room()
        _enforce_instant_auto_bingo_in_app(rm)
        sync_all_rooms_to_clock()
        rm = BINGO_ROOMS.get(bet) or get_current_bingo_room()
        _enforce_instant_auto_bingo_in_app(rm)
        return jsonify({
            "ok": True,
            "phase": rm.get("phase"),
            "winners": rm.get("winners") or [],
        })


@app.route("/api/bingo/set_bet", methods=["POST"])
def api_bingo_set_bet():
    data = request.get_json(force=True) or {}
    try:
        bet = float(data.get("bet", 10.0))
    except Exception:
        bet = 10.0
    if bet not in (10.0, 20.0, 50.0, 100.0):
        bet = 10.0
    with ROOM_LOCK:
        if bet not in BINGO_ROOMS:
            BINGO_ROOMS[bet] = make_bingo_room(bet, 0)
        BINGO_ACTIVE_BET["bet"] = bet
        sync_all_rooms_to_clock()
        _apply_stake_durations_to_rooms(time.time())
    uid_val = sanitize_user_id(data.get("user_id") or request.args.get("user_id") or "user_demo")
    return jsonify({
        "user_play_mode": _get_user_play_mode(uid_val),
        "ok": True,
        "bet": bet,
    })


@app.route("/api/bingo/pick_cartela", methods=["POST"])
def api_bingo_pick_cartela():
    with ROOM_LOCK:
        return _handle_pick_cartela_locked()


def _handle_pick_cartela_locked():
    sync_all_rooms_to_clock()
    _apply_stake_durations_to_rooms(time.time())
    room = get_current_bingo_room()
    data = request.get_json(force=True) or {}
    user_id = sanitize_user_id(data.get("user_id", "user_demo"))
    try:
        cid = int(data.get("cartela_id", 0))
    except Exception:
        cid = 0
    user = get_user(user_id)
    if room["phase"] != "selecting":
        return jsonify({"ok": False, "message": "የመምረጫ ሰዓት አልቋል / ጨዋታው ተጀምሯል"})
    if cid < 1 or cid > MAX_CARTELAS:
        return jsonify({"ok": False, "message": f"1–{MAX_CARTELAS}"})
    bet = float(room["bet_amount"])
    existing_holder = room["taken_cartelas"].get(cid)
    if existing_holder:
        if existing_holder["user_id"] == user_id:
            refund_amt = float(existing_holder.get("paid_bet", bet))
            del room["taken_cartelas"][cid]
            with WALLET_LOCK:
                user["wallet_balance"] = round(user["wallet_balance"] + refund_amt, 2)
                persist_user_to_db(user_id, user)
            record_history(user_id, f"Refund #{cid}", refund_amt, "100% refund")
            return jsonify({"ok": True, "message": f"+{refund_amt:.2f} ETB"})
        return jsonify({"ok": False, "message": "Taken"})
    user_cartelas = [k for k, v in room["taken_cartelas"].items() if v["user_id"] == user_id]
    if len(user_cartelas) >= 2:
        return jsonify({"ok": False, "message": "Max 2"})
    with WALLET_LOCK:
        if user["wallet_balance"] < bet:
            return jsonify({"ok": False, "message": "በቂ ባላንስ የለህም"})
        user["wallet_balance"] = round(user["wallet_balance"] - bet, 2)
        persist_user_to_db(user_id, user)
    room["taken_cartelas"][cid] = {
        "user_id": user["user_id"],
        "user_name": user["name"] or user_id,
        "paid_bet": bet,
    }
    record_history(user_id, f"#{cid}", -bet, f"{bet} ETB")
    return jsonify({"ok": True})


@app.route("/api/bingo/set_mode", methods=["POST"])
def api_bingo_set_mode():
    data = request.get_json(force=True) or {}
    user_id = sanitize_user_id(data.get("user_id") or "user_demo")
    mode = str(data.get("mode") or "auto").strip().lower()
    if mode not in ("auto", "manual"):
        mode = "auto"
    USER_PLAY_MODES[user_id] = mode
    return jsonify({"ok": True, "mode": mode})


@app.route("/api/bingo/claim_bingo", methods=["POST"])
def api_bingo_claim_bingo():
    with ROOM_LOCK:
        sync_all_rooms_to_clock()
        room = get_current_bingo_room()
        _enforce_instant_auto_bingo_in_app(room)
        data = request.get_json(force=True) or {}
        user_id = sanitize_user_id(data.get("user_id") or "user_demo")
        manual_marks = data.get("manual_marks") or {}
        blocked_users = room.setdefault("blocked_bingo_users", [])
        if user_id in blocked_users:
            return jsonify({"ok": False, "disqualified": True, "message": "❌ በዚህ ዙር የሐሰት BINGO ስለጠየቁ ከጨዋታ ተሰርዘዋል።"})
        if room.get("phase") != "drawing":
            return jsonify({"ok": False, "message": "ጨዋታው በመካሄድ ላይ ሲሆን ብቻ ይሰራል።"})
        called_set = set(int(x) for x in (room.get("called_numbers") or []))
        from game_engine import check_bingo_win, adjust_wallet_safe
        user_cids = [cid for cid, h in (room.get("taken_cartelas") or {}).items() if str(h.get("user_id")) == user_id]
        if not user_cids:
            blocked_users.append(user_id)
            return jsonify({"ok": False, "disqualified": True, "message": "❌ ካርቴላ አልመረጡም / የሐሰት BINGO ጥያቄ በመሆኑ ከዚህ ዙር ተሰርዘዋል።"})
        winning_entries = []
        for cid in user_cids:
            board = CARTELAS.get(int(cid))
            if not board:
                continue
            marks_for_cid = manual_marks.get(str(cid))
            effective_marked = set(called_set)
            if isinstance(marks_for_cid, list) and marks_for_cid:
                marked_coords = set()
                for item in marks_for_cid:
                    if isinstance(item, (list, tuple)) and len(item) == 2:
                        r_i, c_i = int(item[0]), int(item[1])
                        if 0 <= r_i < 5 and 0 <= c_i < 5:
                            val = board[r_i][c_i]
                            if val is None:
                                marked_coords.add((r_i, c_i))
                            else:
                                if int(val) not in called_set:
                                    blocked_users.append(user_id)
                                    return jsonify({
                                        "ok": False,
                                        "disqualified": True,
                                        "message": f"❌ ቁጥር {val} ገና አልወጣም! የሐሰት BINGO ስለጠየቁ ከዚህ ዙር ጨዋታ ተሰርዘዋል።"
                                    })
                                marked_coords.add((r_i, c_i))
                for r in range(5):
                    if all((r, c) in marked_coords for c in range(5)):
                        if all(board[r][c] is None or int(board[r][c]) in called_set for c in range(5)):
                            winning_entries.append({
                                "cartela_id": int(cid),
                                "user_id": user_id,
                                "user_name": (room["taken_cartelas"].get(int(cid)) or {}).get("user_name") or get_user(user_id).get("name") or user_id,
                                "line_coords": [(r, c) for c in range(5)],
                                "board": board,
                            })
                            break
                if not any(e["cartela_id"] == int(cid) for e in winning_entries):
                    for c in range(5):
                        if all((r, c) in marked_coords for r in range(5)):
                            if all(board[r][c] is None or int(board[r][c]) in called_set for r in range(5)):
                                winning_entries.append({
                                    "cartela_id": int(cid),
                                    "user_id": user_id,
                                    "user_name": (room["taken_cartelas"].get(int(cid)) or {}).get("user_name") or get_user(user_id).get("name") or user_id,
                                    "line_coords": [(r, c) for r in range(5)],
                                    "board": board,
                                })
                                break
                if not any(e["cartela_id"] == int(cid) for e in winning_entries):
                    d1 = [(i, i) for i in range(5)]
                    if all(pt in marked_coords and (board[pt[0]][pt[1]] is None or int(board[pt[0]][pt[1]]) in called_set) for pt in d1):
                        winning_entries.append({
                            "cartela_id": int(cid),
                            "user_id": user_id,
                            "user_name": (room["taken_cartelas"].get(int(cid)) or {}).get("user_name") or get_user(user_id).get("name") or user_id,
                            "line_coords": d1,
                            "board": board,
                        })
                if not any(e["cartela_id"] == int(cid) for e in winning_entries):
                    d2 = [(i, 4 - i) for i in range(5)]
                    if all(pt in marked_coords and (board[pt[0]][pt[1]] is None or int(board[pt[0]][pt[1]]) in called_set) for pt in d2):
                        winning_entries.append({
                            "cartela_id": int(cid),
                            "user_id": user_id,
                            "user_name": (room["taken_cartelas"].get(int(cid)) or {}).get("user_name") or get_user(user_id).get("name") or user_id,
                            "line_coords": d2,
                            "board": board,
                        })
                if not any(e["cartela_id"] == int(cid) for e in winning_entries):
                    corners = [(0, 0), (0, 4), (4, 0), (4, 4)]
                    if all(pt in marked_coords and (board[pt[0]][pt[1]] is None or int(board[pt[0]][pt[1]]) in called_set) for pt in corners):
                        winning_entries.append({
                            "cartela_id": int(cid),
                            "user_id": user_id,
                            "user_name": (room["taken_cartelas"].get(int(cid)) or {}).get("user_name") or get_user(user_id).get("name") or user_id,
                            "line_coords": corners,
                            "board": board,
                        })
            else:
                won, line_coords = check_bingo_win(board, effective_marked)
                if won:
                    holder = room["taken_cartelas"].get(int(cid)) or {}
                    winning_entries.append(
                        {
                            "cartela_id": int(cid),
                            "user_id": user_id,
                            "user_name": holder.get("user_name") or get_user(user_id).get("name") or user_id,
                            "line_coords": line_coords,
                            "board": board,
                        }
                    )
        if winning_entries:
            winning_entries = winning_entries[:1]
            gross_pool, net_pool, _ = calculate_room_prize(room)
            room["total_pot"] = gross_pool
            room["net_prize_pool"] = net_pool
            if not room.get("winners_paid"):
                share = round(net_pool / len(winning_entries), 2)
                win_call = format_call((room.get("called_numbers") or [0])[-1]) if room.get("called_numbers") else "-"
                for entry in winning_entries:
                    entry["prize_won"] = share
                    entry["bet_amount"] = room["bet_amount"]
                    entry["winning_call"] = win_call
                    adjust_wallet_safe(
                        entry["user_id"],
                        share,
                        f"ቢንጎ Win (#{entry['cartela_id']})",
                        f"{room['bet_amount']} ETB",
                    )
                room["winners"] = winning_entries
                room["winners_paid"] = True
            now_stop = time.time()
            room["phase"] = "bingo_celebration"
            room["finished_at"] = now_stop
            room["phase_started_at"] = now_stop
            room["remaining_pool"] = []
            room["next_draw_at"] = now_stop + 999999.0
            room["seconds_left"] = 0
            return jsonify({"ok": True, "won": True, "winners": winning_entries})
        blocked_users.append(user_id)
        return jsonify({
            "ok": False,
            "disqualified": True,
            "message": "❌ ቢንጎ ገና አልተሟላም! የሐሰት BINGO ጥያቄ በመሆኑ ከዚህ ዙር ጨዋታ ተሰርዘዋል።"
        })


@app.route("/api/deposit", methods=["POST"])
def api_deposit():
    data = request.get_json(silent=True) or {}
    user_id = sanitize_user_id(data.get("user_id", "user_demo"))
    _, is_banned = get_fraud_status_db(user_id)
    if is_banned:
        return jsonify({"ok": False, "message": "🚫 Account banned due to repeated invalid deposit attempts."}), 403
    user = get_user(user_id)
    bank = str(data.get("bank", "Telebirr")).strip()
    try:
        amount = float(data.get("amount", 0))
    except Exception:
        return jsonify({"ok": False, "message": "Invalid amount"}), 400
    receipt_ref = str(data.get("receipt_ref", "")).strip()

    if receipt_ref and not _is_valid_full_receipt_text(receipt_ref):
        return jsonify({
            "ok": False,
            "message": "እባክዎ ሙሉውን የቴሌብር ወይም የንግድ ባንክ SMS ወይም የደረሰኝ ሊንክ ያስገቡ።",
        }), 400

    api_credited = 0.0
    api_tx = extract_transaction_id(receipt_ref, bank) or f"API{int(time.time())}"

    def _api_credit_cb(uid_arg, total_amt_arg, tx_arg="", bank_arg=""):
        nonlocal api_credited, api_tx
        api_credited = round(float(total_amt_arg), 2)
        if tx_arg:
            api_tx = str(tx_arg)
        with WALLET_LOCK:
            user["wallet_balance"] = round(float(user.get("wallet_balance") or 0.0) + api_credited, 2)
            persist_user_to_db(user_id, user)
            record_verified_deposit_db(
                proof_key=api_tx,
                user_id=user_id,
                bank=bank_arg or bank,
                amount=api_credited,
                receipt_date=time.strftime("%Y-%m-%d"),
                raw_ref=receipt_ref,
            )
            record_history(user_id, f"+ {bank_arg or bank}", api_credited, api_tx)

    ok_api, info_api, should_warn_api = DEPOSIT_CONTROLLER.verify_and_commit_deposit(
        user_id=user_id,
        amount=amount,
        bank=bank,
        text=receipt_ref,
        credit_callback=_api_credit_cb,
    )
    if not ok_api:
        if should_warn_api:
            st_cnt, st_ban = get_fraud_status_db(user_id)
            _notify_admin_fraud_attempt(
                user_id=user_id,
                bank=bank,
                amount=amount,
                reason=info_api,
                raw_text=receipt_ref,
                tx_id=extract_transaction_id(receipt_ref, bank),
                receipt_url=extract_receipt_url(receipt_ref),
                strike_count=st_cnt,
                banned=st_ban,
            )
        return jsonify({"ok": False, "message": info_api})

    return jsonify(
        {
            "ok": True,
            "wallet_balance": user["wallet_balance"],
            "message": f"✅ {info_api}",
        }
    )


def _get_all_known_telegram_user_ids() -> list:
    uids = set()
    with WALLET_LOCK:
        for uid, u in USERS.items():
            if str(uid).isdigit() and (u.get("started") or u.get("registered")):
                uids.add(str(uid))
    try:
        with _SEC_LOCK:
            conn = _SEC_get_conn()
            try:
                rows = conn.execute("SELECT user_id FROM user_flows").fetchall()
                for r in rows:
                    val = str(r[0] or "").strip()
                    if val.isdigit():
                        uids.add(val)
            finally:
                conn.close()
    except Exception:
        pass
    return sorted(uids)


def _broadcast_game_started_nudge():
    if not BOT_TOKEN:
        return
    now_ts = time.time()
    current_slot = int(now_ts // AUTO_NUDGE_INTERVAL_SEC)
    if LAST_ANNOUNCE_ROUND["last_ts"] <= 0.0:
        try:
            st = load_flow_db("__nudge_state__")
            saved_slot = int((st.get("data") or {}).get("last_slot") or -1)
        except Exception:
            saved_slot = -1
        if saved_slot >= 0:
            LAST_ANNOUNCE_ROUND["last_ts"] = float(saved_slot)
        else:
            LAST_ANNOUNCE_ROUND["last_ts"] = float(current_slot)
            try:
                save_flow_db("__nudge_state__", {"step": None, "data": {"last_slot": current_slot, "last_ts": now_ts}})
            except Exception:
                pass
            return

    if current_slot <= int(LAST_ANNOUNCE_ROUND["last_ts"]):
        return

    LAST_ANNOUNCE_ROUND["last_ts"] = float(current_slot)
    try:
        save_flow_db("__nudge_state__", {"step": None, "data": {"last_slot": current_slot, "last_ts": now_ts}})
    except Exception:
        pass

    nudge_text = (
        "🎮 Let's Play Together! አብረን እንጫወት! 🎱✨\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "🔥 አዲስ የቢንጎ ዙር ተጀምሯል! አሁኑኑ ይግቡና ካርቴላዎን ይምረጡ!"
    )
    user_ids = _get_all_known_telegram_user_ids()
    for uid in user_ids:
        try:
            u_url = _user_webapp_url(str(uid))
            play_btn = (
                {"text": "🎮 Play Now / አሁን ተጫወት", "web_app": {"url": u_url}}
                if u_url
                else {"text": "🎮 Play Now / አሁን ተጫወት", "callback_data": "main_menu"}
            )
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": int(uid),
                    "text": nudge_text,
                    "reply_markup": {"inline_keyboard": [[play_btn]]},
                },
                timeout_sec=2.5,
            )
        except Exception:
            pass


def _ensure_webhook_once():
    if not BOT_TOKEN:
        return
    base_url = _get_main_app_base_url().replace("http://", "https://")
    if not base_url:
        return
    wh_url = f"{base_url}/webhook/telegram"
    info = tg_api_call("getWebhookInfo", {}, timeout_sec=4.0)
    cur_url = ""
    if isinstance(info, dict) and info.get("ok"):
        cur_url = str(((info.get("result") or {}).get("url")) or "").strip()
    if cur_url != wh_url:
        payload = {"url": wh_url, "drop_pending_updates": False}
        secret_tok = (os.environ.get("TELEGRAM_WEBHOOK_SECRET") or "").strip()
        if secret_tok:
            payload["secret_token"] = secret_tok
        tg_api_call("setWebhook", payload, timeout_sec=5.0)


threading.Thread(target=_ensure_webhook_once, daemon=True).start()


def _ping_self_awake():
    base_url = (_get_main_app_base_url() or "").replace("http://", "https://")
    if not base_url:
        return
    for ep in ("/healthz", "/api/state"):
        try:
            req = urllib.request.Request(
                f"{base_url}{ep}",
                headers={"User-Agent": "KeepAlive24-7Bot/1.0"},
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                resp.read(64)
        except Exception:
            pass


def _keep_alive_and_webhook_loop():
    last_ping_slot = -1
    while True:
        time.sleep(1)
        try:
            now_ts = time.time()
            sync_all_rooms_to_clock()
            _broadcast_game_started_nudge()
            slot_4m = int(now_ts // KEEP_ALIVE_INTERVAL_SEC)
            if slot_4m != last_ping_slot:
                last_ping_slot = slot_4m
                threading.Thread(target=_ping_self_awake, daemon=True).start()
        except Exception:
            pass


threading.Thread(target=_keep_alive_and_webhook_loop, daemon=True).start()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
