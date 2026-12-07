import os
import re
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

from flask import Flask, jsonify, request

ALLOWED_RECIPIENT_NAMES = (
    "enyachew amerga",
    "enyachew",
    "እንያቸው አመርጋ",
    "እንያቸው",
)


@dataclass
class VerificationResult:
    ok: bool
    valid: bool
    bank: str
    tx_id: str
    amount: Optional[float]
    receiver: Optional[str]
    status: str
    reason: str
    elapsed_ms: int
    timeout: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "valid": self.valid,
            "bank": self.bank,
            "tx_id": self.tx_id,
            "amount": self.amount,
            "receiver": self.receiver,
            "status": self.status,
            "reason": self.reason,
            "elapsed_ms": self.elapsed_ms,
            "timeout": self.timeout,
        }


class FastVerificationService:
    """Fast verification service for CBE and Telebirr receipts."""

    CBE_PATTERN = re.compile(r"^FT[A-Z0-9]{6,22}$", re.IGNORECASE)
    TELEBIRR_PATTERN = re.compile(r"^[A-Z0-9]{6,20}$", re.IGNORECASE)
    AMOUNT_PATTERN = re.compile(
        r"(?:ETB|BIRR|ብር)\s*([0-9]{1,7}(?:,[0-9]{3})*(?:\.[0-9]{1,2})?)|"
        r"([0-9]{1,7}(?:,[0-9]{3})*(?:\.[0-9]{1,2})?)\s*(?:ETB|BIRR|ብር)",
        re.IGNORECASE,
    )

    def __init__(self, timeout_sec: float = 6.0, user_agent: Optional[str] = None) -> None:
        self.timeout_sec = timeout_sec
        self.user_agent = user_agent or (
            "Mozilla/5.0 (Linux; Android 13; Mobile) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36"
        )

    @staticmethod
    def normalize_tx_id(raw_tx_id: str) -> str:
        return re.sub(r"\s+", "", (raw_tx_id or "").strip().upper())

    @staticmethod
    def detect_bank(tx_id: str, provided_bank: Optional[str] = None) -> str:
        bank = (provided_bank or "").strip().upper()
        if bank in {"CBE", "TELEBIRR"}:
            return bank
        if tx_id.startswith("FT"):
            return "CBE"
        return "TELEBIRR"

    def validate_format(self, tx_id: str, bank: str) -> Tuple[bool, str]:
        if not tx_id:
            return False, "Missing transaction reference ID"
        if bank == "CBE":
            if not self.CBE_PATTERN.match(tx_id):
                return False, "Invalid CBE FT reference format"
            return True, "Valid CBE format"
        if bank == "TELEBIRR":
            if not self.TELEBIRR_PATTERN.match(tx_id):
                return False, "Invalid Telebirr reference format"
            return True, "Valid Telebirr format"
        return False, "Unsupported bank type"

    @staticmethod
    def _extract_amount(text: str) -> Optional[float]:
        m = FastVerificationService.AMOUNT_PATTERN.search(text or "")
        if not m:
            return None
        raw = (m.group(1) or m.group(2) or "").replace(",", "").strip()
        try:
            val = float(raw)
            return val if val > 0 else None
        except ValueError:
            return None

    @staticmethod
    def _has_allowed_recipient(text: str, receiver: Optional[str] = None) -> bool:
        blob = f"{text or ''} {receiver or ''}".lower()
        return any(name in blob for name in ALLOWED_RECIPIENT_NAMES)

    def _fetch_html(self, url: str) -> str:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": self.user_agent,
                "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
                "Connection": "close",
            },
        )
        with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
            return resp.read().decode("utf-8", errors="ignore")

    def _fetch_cbe_portal(self, tx_id: str) -> Tuple[bool, Optional[float], str]:
        url = f"https://apps.cbe.com.et:100/?id={urllib.parse.quote(tx_id)}"
        html = self._fetch_html(url)
        low = html.lower()
        amount = self._extract_amount(html)
        if not self._has_allowed_recipient(html):
            return False, amount, "Recipient does not match Enyachew Amerga"
        if tx_id.lower() in low and any(
            k in low for k in ("etb", "birr", "credited", "debit", "receipt", "transaction", "transferred")
        ):
            return True, amount, "Verified on CBE portal"
        return False, amount, "Unable to confirm CBE receipt"

    def _fetch_telebirr_portal(self, tx_id: str) -> Tuple[bool, Optional[float], str]:
        url = f"https://transactioninfo.ethiotelecom.et/receipt/{urllib.parse.quote(tx_id)}"
        html = self._fetch_html(url)
        low = html.lower()
        amount = self._extract_amount(html)
        if not self._has_allowed_recipient(html):
            return False, amount, "Recipient does not match Enyachew Amerga"
        if tx_id.lower() in low and any(
            k in low for k in ("telebirr", "receipt", "completed", "credited", "transferred", "etb", "birr")
        ):
            return True, amount, "Verified on Telebirr portal"
        return False, amount, "Unable to confirm Telebirr receipt"

    def verify(
        self,
        raw_tx_id: str,
        provided_bank: Optional[str] = None,
        expected_amount: Optional[float] = None,
        receiver: Optional[str] = None,
    ) -> VerificationResult:
        start_time = time.monotonic()
        tx_id = self.normalize_tx_id(raw_tx_id)
        bank = self.detect_bank(tx_id, provided_bank)

        def elapsed() -> int:
            return int((time.monotonic() - start_time) * 1000)

        format_ok, format_reason = self.validate_format(tx_id, bank)
        if not format_ok:
            return VerificationResult(
                ok=True,
                valid=False,
                bank=bank,
                tx_id=tx_id,
                amount=expected_amount,
                receiver=receiver,
                status="INVALID",
                reason=format_reason,
                elapsed_ms=elapsed(),
                timeout=False,
            )

        try:
            if bank == "CBE":
                is_valid, parsed_amount, reason = self._fetch_cbe_portal(tx_id)
            else:
                is_valid, parsed_amount, reason = self._fetch_telebirr_portal(tx_id)

            final_amount = parsed_amount if parsed_amount is not None else expected_amount
            if is_valid and expected_amount is not None and parsed_amount is not None:
                if abs(parsed_amount - expected_amount) > 0.01:
                    return VerificationResult(
                        ok=True,
                        valid=False,
                        bank=bank,
                        tx_id=tx_id,
                        amount=final_amount,
                        receiver=receiver,
                        status="AMOUNT_MISMATCH",
                        reason="Amount does not match expected deposit amount",
                        elapsed_ms=elapsed(),
                        timeout=False,
                    )

            return VerificationResult(
                ok=True,
                valid=is_valid,
                bank=bank,
                tx_id=tx_id,
                amount=final_amount,
                receiver=receiver,
                status="VERIFIED" if is_valid else "UNVERIFIED",
                reason=reason,
                elapsed_ms=elapsed(),
                timeout=False,
            )
        except Exception as exc:
            return VerificationResult(
                ok=False,
                valid=False,
                bank=bank,
                tx_id=tx_id,
                amount=expected_amount,
                receiver=receiver,
                status="PENDING",
                reason=f"Verification error: {exc}",
                elapsed_ms=elapsed(),
                timeout=True,
            )


def create_app(service: Optional[FastVerificationService] = None) -> Flask:
    flask_app = Flask(__name__)
    verifier = service or FastVerificationService(
        timeout_sec=float(os.environ.get("VERIFY_TIMEOUT_SEC", "6.0"))
    )

    @flask_app.get("/")
    @flask_app.get("/health")
    def health() -> Any:
        return jsonify({"ok": True, "service": "fast-verification-endpoint", "status": "active"}), 200

    @flask_app.get("/api/verify_tx")
    @flask_app.get("/verify_tx")
    @flask_app.post("/api/verify_tx")
    def verify_tx_endpoint() -> Any:
        payload = request.get_json(silent=True) or {}
        raw_tx_id = (
            request.args.get("tx_id")
            or request.args.get("id")
            or payload.get("tx_id")
            or payload.get("id")
            or ""
        )
        bank = request.args.get("bank") or payload.get("bank")
        receiver = request.args.get("receiver") or payload.get("receiver")

        raw_amount = request.args.get("amount") or payload.get("amount")
        expected_amount: Optional[float] = None
        if raw_amount not in (None, ""):
            try:
                expected_amount = float(str(raw_amount).replace(",", "").strip())
            except ValueError:
                expected_amount = None

        result = verifier.verify(
            raw_tx_id=raw_tx_id,
            provided_bank=bank,
            expected_amount=expected_amount,
            receiver=receiver,
        )
        http_status = 504 if result.timeout else 200
        return jsonify(result.to_dict()), http_status

    return flask_app


app = create_app()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port)
