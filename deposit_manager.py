import re
import sqlite3
import time
from typing import Any, Tuple


def _norm_phone(phone: str) -> str:
    d = re.sub(r"\D", "", phone or "")
    if len(d) == 12 and d.startswith("2519"):
        return "0" + d[3:]
    if len(d) == 9 and d.startswith("9"):
        return "0" + d
    return d


def transfer_balance_sqlite(
    db_path: str,
    sender_user_id: Any,
    recipient_query: str,
    amount: float,
    users_table: str = "users",
    id_col: str = "user_id",
    username_col: str = "username",
    phone_col: str = "phone",
    balance_col: str = "balance",
) -> Tuple[bool, str, dict]:
    """
    Atomically deducts `amount` from sender and adds `amount` to recipient (matched by @username or phone).
    """
    try:
        amt = round(float(amount), 2)
    except (TypeError, ValueError):
        return False, "የገንዘብ መጠን ትክክል አይደለም።", {}

    if amt <= 0:
        return False, "የሚተላለፈው የገንዘብ መጠን ከዜሮ መብለጥ አለበት።", {}

    q = (recipient_query or "").strip()
    if not q:
        return False, "እባክዎ የተቀባዩን ዩዘር ኔም (@username) ወይም ስልክ ቁጥር ያስገቡ።", {}

    clean_uname = q.lstrip("@").strip().lower()
    clean_phone = _norm_phone(q)

    conn = sqlite3.connect(db_path, timeout=15.0, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")

        sender_row = conn.execute(
            f"SELECT {id_col}, {balance_col} FROM {users_table} WHERE CAST({id_col} AS TEXT) = ? LIMIT 1",
            (str(sender_user_id),),
        ).fetchone()
        if not sender_row:
            conn.execute("ROLLBACK")
            return False, "የላኪው አካውንት አልተገኘም።", {}

        sender_bal = round(float(sender_row[1] or 0.0), 2)
        if sender_bal < amt:
            conn.execute("ROLLBACK")
            return False, f"በቂ ባላንስ የለዎትም! አሁን ያለዎት ባላንስ {sender_bal:g} ብር ነው።", {}

        rec_row = None
        if clean_uname:
            rec_row = conn.execute(
                f"SELECT {id_col}, {balance_col} FROM {users_table} WHERE LOWER(TRIM(COALESCE({username_col}, ''))) = ? LIMIT 1",
                (clean_uname,),
            ).fetchone()

        if not rec_row and clean_phone and len(clean_phone) >= 9:
            rows = conn.execute(
                f"SELECT {id_col}, {phone_col}, {balance_col} FROM {users_table} WHERE {phone_col} IS NOT NULL"
            ).fetchall()
            for r in rows:
                if _norm_phone(str(r[1] or "")) == clean_phone:
                    rec_row = (r[0], r[2])
                    break

        if not rec_row:
            conn.execute("ROLLBACK")
            return False, f"'{q}' በሚል የተመዘገበ ተቀባይ አልተገኘም።", {}

        rec_id = rec_row[0]
        if str(rec_id) == str(sender_user_id):
            conn.execute("ROLLBACK")
            return False, "ለራስዎ አካውንት ማስተላለፍ አይችሉም።", {}

        rec_bal = round(float(rec_row[1] or 0.0), 2)
        new_sender_bal = round(sender_bal - amt, 2)
        new_rec_bal = round(rec_bal + amt, 2)

        conn.execute(
            f"UPDATE {users_table} SET {balance_col} = ? WHERE CAST({id_col} AS TEXT) = ?",
            (new_sender_bal, str(sender_user_id)),
        )
        conn.execute(
            f"UPDATE {users_table} SET {balance_col} = ? WHERE CAST({id_col} AS TEXT) = ?",
            (new_rec_bal, str(rec_id)),
        )
        conn.execute("COMMIT")

        return (
            True,
            f"{amt:g} ብር በተሳካ ሁኔታ ተላልፏል! አዲሱ ባላንስዎ {new_sender_bal:g} ብር ነው።",
            {
                "sender_id": str(sender_user_id),
                "recipient_id": str(rec_id),
                "amount": amt,
                "sender_new_balance": new_sender_bal,
                "recipient_new_balance": new_rec_bal,
                "ts": time.time(),
            },
        )
    except Exception as exc:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        return False, f"ማስተላለፍ አልተሳካም፡ {exc}", {}
    finally:
        conn.close()
