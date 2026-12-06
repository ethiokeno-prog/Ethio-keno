import os
import re
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

from flask import Flask, jsonify, request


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
    """Standalone fast verification endpoint handler for CBE and Telebirr receipts."""

    CBE_PATTERN = re.compile(r"^FT[A-Z0-9]{8,14}$", re.IGNORECASE)
    TELEBIRR_PATTERN = re.compile(r"^[A-Z0-9]{8,16}$", re.IGNORECASE)
    AMOUNT_PATTERN = re.compile(
        r"(?:ETB|BIRR)\s*([0-9]{1,7}(?:,[0-9]{3})*(?:\.[0-9]{1,2})?)",
        re.IGNORECASE,
    )

    def __init__(self, timeout_sec: float = 4.5, user_agent: Optional[str] = None) -> None:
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

    def _fetch_cbe_portal(self, tx_id: str) -> Tuple[bool, Optional[float], str]:
        url = f"https://apps.cbe.com.et:100/?id={urllib.parse.quote(tx_id)}"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": self.user_agent,
                "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
                "Connection": "close",
            },
        )
        with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
            html = resp.read().decode("utf-8", errors="ignore")

        low = html.lower()
        tx_found = tx_id.lower() in low
        receipt_markers = any(
            marker in low
            for marker in ("etb", "birr", "credited", "debit", "receipt", "transaction", "transferred")
        )

        amount: Optional[float] = None
        amt_match = self.AMOUNT_PATTERN.search(html)
        if amt_match:
            try:
                amount = float(amt_match.group(1).replace(",", ""))
            except ValueError:
                amount = None

        if tx_found and receipt_markers:
            return True, amount, "Verified on CBE portal"
        if "not found" in low or "invalid" in low:
            return False, amount, "Transaction not found on CBE portal"
        return False, amount, "Unable to confirm transaction details on CBE portal"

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

        if bank == "CBE":
            try:
                is_valid, parsed_amount, reason = self._fetch_cbe_portal(tx_id)
                final_amount = parsed_amount if parsed_amount is not None else expected_amount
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
                    reason=f"CBE verification timed out or unreachable: {exc}",
                    elapsed_ms=elapsed(),
                    timeout=True,
                )

        # Telebirr fast check fallback (format-validated, ready for portal/API hook)
        return VerificationResult(
            ok=True,
            valid=False,
            bank=bank,
            tx_id=tx_id,
            amount=expected_amount,
            receiver=receiver,
            status="PENDING",
            reason="Telebirr format valid; awaiting direct portal/API confirmation",
            elapsed_ms=elapsed(),
            timeout=False,
        )


def create_app(service: Optional[FastVerificationService] = None) -> Flask:
    flask_app = Flask(__name__)
    verifier = service or FastVerificationService(
        timeout_sec=float(os.environ.get("VERIFY_TIMEOUT_SEC", "4.5"))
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
