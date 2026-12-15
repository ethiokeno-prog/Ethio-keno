import math
import random
import threading
import time
from typing import Dict, List, Optional, Tuple

from config import (
    BINGO_STAKES,
    COMMISSION_RATE,
    MAX_CARTELAS as _CFG_MAX_CARTELAS,
    SELECT_DURATION_SEC,
    STAKE_SELECT_DURATIONS,
    WINNER_DISPLAY_SEC,
)

MAX_CARTELAS = 500

DRAW_STEP_SEC = 2.5
FAST_DRAW_INTERVAL_SEC = DRAW_STEP_SEC

WALLET_LOCK = threading.RLock()
ROOM_LOCK = threading.RLock()

import json
import os
import sqlite3

_ENGINE_DB_LOCK = threading.RLock()
_ENGINE_DB_INIT_DONE = False


def _get_engine_db_path() -> str:
    env_p = (os.environ.get("GAME_ENGINE_DB_PATH") or os.environ.get("BOT_DATA_DB_PATH") or "").strip()
    if env_p:
        return env_p
    base_dir = os.path.dirname(os.path.abspath(__file__))
    for cand_dir in ("/data", "/var/data"):
        if os.path.isdir(cand_dir) and os.access(cand_dir, os.W_OK):
            return os.path.join(cand_dir, "ethio_bingo_users.sqlite3")
    return os.path.join(base_dir, "ethio_bingo_users.sqlite3")


def _get_engine_conn() -> sqlite3.Connection:
    global _ENGINE_DB_INIT_DONE
    db_path = _get_engine_db_path()
    parent = os.path.dirname(os.path.abspath(db_path))
    if parent and not os.path.exists(parent):
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=15.0, check_same_thread=False)
    with _ENGINE_DB_LOCK:
        if not _ENGINE_DB_INIT_DONE:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS persisted_users (
                    user_id TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pending_username_transfers (
                    uname_key TEXT PRIMARY KEY,
                    amount REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            conn.commit()
            _ENGINE_DB_INIT_DONE = True
    return conn


def persist_user_to_db(user_id: str, user_obj: Optional[dict] = None) -> None:
    uid = str(user_id or "").strip()
    if not uid:
        return
    with WALLET_LOCK:
        obj = user_obj if user_obj is not None else USERS.get(uid)
        if not isinstance(obj, dict):
            return
        payload = json.dumps(obj, ensure_ascii=False)
    try:
        with _ENGINE_DB_LOCK:
            conn = _get_engine_conn()
            try:
                conn.execute(
                    """
                    INSERT INTO persisted_users (user_id, payload_json, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        payload_json = excluded.payload_json,
                        updated_at = excluded.updated_at
                    """,
                    (uid, payload, time.time()),
                )
                conn.commit()
            finally:
                conn.close()
    except Exception:
        pass


def persist_pending_transfers_to_db() -> None:
    with WALLET_LOCK:
        snap = dict(PENDING_USERNAME_TRANSFERS)
    try:
        with _ENGINE_DB_LOCK:
            conn = _get_engine_conn()
            try:
                conn.execute("DELETE FROM pending_username_transfers")
                now_ts = time.time()
                for k, v in snap.items():
                    if k and float(v or 0.0) > 0:
                        conn.execute(
                            "INSERT INTO pending_username_transfers (uname_key, amount, updated_at) VALUES (?, ?, ?)",
                            (str(k).lower(), round(float(v), 2), now_ts),
                        )
                conn.commit()
            finally:
                conn.close()
    except Exception:
        pass


def load_persisted_state_from_db() -> None:
    try:
        with _ENGINE_DB_LOCK:
            conn = _get_engine_conn()
            try:
                rows = conn.execute("SELECT user_id, payload_json FROM persisted_users").fetchall()
                p_rows = conn.execute("SELECT uname_key, amount FROM pending_username_transfers").fetchall()
            finally:
                conn.close()
        with WALLET_LOCK:
            for k, v in p_rows:
                uk = str(k or "").strip().lower()
                amt = round(float(v or 0.0), 2)
                if uk and amt > 0:
                    PENDING_USERNAME_TRANSFERS[uk] = amt
            for uid_raw, raw_json in rows:
                uid = str(uid_raw or "").strip()
                if not uid:
                    continue
                try:
                    loaded = json.loads(raw_json)
                except Exception:
                    continue
                if not isinstance(loaded, dict):
                    continue
                existing = USERS.get(uid)
                if not existing:
                    loaded.setdefault("user_id", uid)
                    loaded.setdefault("name", "")
                    loaded.setdefault("username", "")
                    loaded.setdefault("phone", "")
                    loaded.setdefault("wallet_balance", 0.0)
                    loaded.setdefault("started", False)
                    loaded.setdefault("registered", False)
                    loaded.setdefault("welcome_bonus_claimed", False)
                    loaded.setdefault("invited_by", None)
                    loaded.setdefault("referral_bonus_given", False)
                    loaded.setdefault("invited_users", [])
                    loaded.setdefault("history", [])
                    USERS[uid] = loaded
                else:
                    existing["wallet_balance"] = round(float(loaded.get("wallet_balance", existing.get("wallet_balance", 0.0))), 2)
                    if loaded.get("name"):
                        existing["name"] = loaded["name"]
                    if loaded.get("username"):
                        existing["username"] = loaded["username"]
                    if loaded.get("phone"):
                        existing["phone"] = loaded["phone"]
                    existing["started"] = bool(existing.get("started") or loaded.get("started"))
                    existing["registered"] = bool(existing.get("registered") or loaded.get("registered"))
                    existing["welcome_bonus_claimed"] = bool(existing.get("welcome_bonus_claimed") or loaded.get("welcome_bonus_claimed"))
                    if loaded.get("invited_by") and not existing.get("invited_by"):
                        existing["invited_by"] = loaded["invited_by"]
                    existing["referral_bonus_given"] = bool(existing.get("referral_bonus_given") or loaded.get("referral_bonus_given"))
                    if loaded.get("invited_users"):
                        existing["invited_users"] = loaded["invited_users"]
                    if loaded.get("history"):
                        existing["history"] = loaded["history"]
    except Exception:
        pass

USERS: Dict[str, dict] = {
    "user_demo": {
        "user_id": "user_demo",
        "name": "Enyachew Amerga",
        "phone": "0944123180",
        "wallet_balance": 100.0,
        "started": True,
        "registered": True,
        "welcome_bonus_claimed": True,
        "invited_by": None,
        "referral_bonus_given": False,
        "invited_users": [],
        "history": [],
    },
}

WITHDRAW_REQUESTS: List[dict] = []


def get_select_duration_for_stake(bet_amount: float) -> int:
    return STAKE_SELECT_DURATIONS.get(float(bet_amount), SELECT_DURATION_SEC)


def generate_cartela_board(cartela_id: int) -> List[List[Optional[int]]]:
    rng = random.Random(cartela_id * 1009 + 77)
    cols = [
        rng.sample(range(1, 16), 5),
        rng.sample(range(16, 31), 5),
        rng.sample(range(31, 46), 5),
        rng.sample(range(46, 61), 5),
        rng.sample(range(61, 76), 5),
    ]
    cols[2][2] = None
    return [[cols[c][r] for c in range(5)] for r in range(5)]


CARTELAS: Dict[int, List[List[Optional[int]]]] = {
    cid: generate_cartela_board(cid) for cid in range(1, MAX_CARTELAS + 1)
}


def check_bingo_win(board: List[List[Optional[int]]], marked_set: set) -> Tuple[bool, List[Tuple[int, int]]]:
    """Checks all 7 official Bingo winning lines:
    1) Middle row with FREE (r=2)
    2) Any other horizontal row (r in 0,1,3,4)
    3) Middle N column with FREE (c=2)
    4) Any other vertical column B,I,G,O (c in 0,1,3,4)
    5) Main diagonal top-left to bottom-right
    6) Anti-diagonal top-right to bottom-left
    7) Four corners
    """
    def is_marked(r: int, c: int) -> bool:
        val = board[r][c]
        return val is None or val in marked_set

    # 1 & 2: Any horizontal row (5 cells each, with FREE counted as marked)
    for r in range(5):
        if all(is_marked(r, c) for c in range(5)):
            return True, [(r, c) for c in range(5)]

    # 3 & 4: Any vertical column (5 cells each, with FREE counted as marked)
    for c in range(5):
        if all(is_marked(r, c) for r in range(5)):
            return True, [(r, c) for r in range(5)]

    # 5: Diagonal top-left -> bottom-right
    if all(is_marked(i, i) for i in range(5)):
        return True, [(i, i) for i in range(5)]

    # 6: Diagonal top-right -> bottom-left
    if all(is_marked(i, 4 - i) for i in range(5)):
        return True, [(i, 4 - i) for i in range(5)]

    # 7: Four corners
    corners = [(0, 0), (0, 4), (4, 0), (4, 4)]
    if all(is_marked(r, c) for r, c in corners):
        return True, corners

    # 8: Center cross / plus pattern. The Mini App already displays this
    # pattern as a winning shape, so the server must validate it too.
    center_cross = [(1, 2), (2, 1), (2, 2), (2, 3), (3, 2)]
    if all(is_marked(r, c) for r, c in center_cross):
        return True, center_cross

    return False, []


def format_call(num: int) -> str:
    if 1 <= num <= 15:
        return f"B-{num}"
    elif 16 <= num <= 30:
        return f"I-{num}"
    elif 31 <= num <= 45:
        return f"N-{num}"
    elif 46 <= num <= 60:
        return f"G-{num}"
    else:
        return f"O-{num}"


def record_history(user_id: str, title: str, amount_delta: float, note: str = ""):
    with WALLET_LOCK:
        u = USERS.get(user_id)
        if not u:
            return
        u.setdefault("history", []).append(
            {
                "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                "title": title,
                "amount_delta": amount_delta,
                "note": note,
            }
        )
        persist_user_to_db(user_id, u)


def adjust_wallet_safe(user_id: str, delta: float, title: str, note: str = "") -> Tuple[bool, float]:
    with WALLET_LOCK:
        u = get_user(user_id)
        new_bal = round(float(u["wallet_balance"]) + float(delta), 2)
        if new_bal < 0:
            return False, float(u["wallet_balance"])
        u["wallet_balance"] = new_bal
        record_history(user_id, title, delta, note)
        persist_user_to_db(user_id, u)
        return True, new_bal

def transfer_user_balance(
    sender_user_id: str,
    recipient_target: str,
    amount: float,
    note: str = "",
) -> Tuple[bool, str, dict]:
    """
    Deducts `amount` from `sender_user_id` and credits the recipient matched by @username
    or phone number (or queues in PENDING_USERNAME_TRANSFERS if the @username hasn't
    logged in yet), persisting both sides to SQLite.
    """
    try:
        amt = round(float(amount), 2)
    except (TypeError, ValueError):
        return False, "የገንዘብ መጠን ትክክል አይደለም።", {}

    if amt <= 0:
        return False, "የሚተላለፈው የገንዘብ መጠን ከዜሮ መብለጥ አለበት።", {}

    target = (recipient_target or "").strip()
    if not target:
        return False, "እባክዎ የተቀባዩን ዩዘር ኔም (@username) ወይም ስልክ ቁጥር ያስገቡ።", {}

    s_id = str(sender_user_id or "").strip()
    if not s_id:
        return False, "የላኪው መለያ አልተገኘም።", {}

    with WALLET_LOCK:
        sender = get_user(s_id)
        sender_bal = round(float(sender.get("wallet_balance", 0.0)), 2)
        if sender_bal < amt:
            return False, f"በቂ ባላንስ የለዎትም! ያለዎት ባላንስ {sender_bal:g} ብር ነው።", {}

        rec = find_user_by_phone_or_username(target)
        if rec is not None:
            r_id = str(rec.get("user_id"))
            if r_id == s_id:
                return False, "ለራስዎ አካውንት ማስተላለፍ አይችሉም።", {}

            new_sender_bal = round(sender_bal - amt, 2)
            new_rec_bal = round(float(rec.get("wallet_balance", 0.0)) + amt, 2)

            sender["wallet_balance"] = new_sender_bal
            rec["wallet_balance"] = new_rec_bal

            ts_str = time.strftime("%Y-%m-%d %H:%M:%S")
            rec_label = f"@{rec['username']}" if rec.get("username") else (rec.get("phone") or r_id)
            send_label = f"@{sender['username']}" if sender.get("username") else (sender.get("phone") or s_id)

            sender.setdefault("history", []).append(
                {
                    "time": ts_str,
                    "title": f"TRANSFER → {rec_label}",
                    "amount_delta": -amt,
                    "note": note or f"Sent {amt:g} ETB to {rec_label}",
                }
            )
            rec.setdefault("history", []).append(
                {
                    "time": ts_str,
                    "title": f"TRANSFER ← {send_label}",
                    "amount_delta": amt,
                    "note": note or f"Received {amt:g} ETB from {send_label}",
                }
            )

            persist_user_to_db(s_id, sender)
            persist_user_to_db(r_id, rec)

            return (
                True,
                f"{amt:g} ብር ወደ {rec_label} ተላልፏል! አዲሱ ባላንስዎ {new_sender_bal:g} ብር ነው።",
                {
                    "sender_id": s_id,
                    "recipient_id": r_id,
                    "amount": amt,
                    "sender_new_balance": new_sender_bal,
                    "recipient_new_balance": new_rec_bal,
                },
            )

        clean_uname = target.lstrip("@").strip().lower()
        if clean_uname and not clean_uname.isdigit() and re.fullmatch(r"[a-z0-9_]{3,32}", clean_uname):
            new_sender_bal = round(sender_bal - amt, 2)
            sender["wallet_balance"] = new_sender_bal
            PENDING_USERNAME_TRANSFERS[clean_uname] = round(
                float(PENDING_USERNAME_TRANSFERS.get(clean_uname, 0.0)) + amt, 2
            )
            ts_str = time.strftime("%Y-%m-%d %H:%M:%S")
            sender.setdefault("history", []).append(
                {
                    "time": ts_str,
                    "title": f"TRANSFER → @{clean_uname}",
                    "amount_delta": -amt,
                    "note": note or f"Pending transfer to @{clean_uname}",
                }
            )
            persist_user_to_db(s_id, sender)
            persist_pending_transfers_to_db()
            return (
                True,
                f"{amt:g} ብር ለ @{clean_uname} ተላልፏል (ተቀባዩ ቦት ሲገባ ወዲያው ባላንሱ ላይ ይገባለታል)! አዲሱ ባላንስዎ {new_sender_bal:g} ብር ነው።",
                {
                    "sender_id": s_id,
                    "recipient_username": clean_uname,
                    "amount": amt,
                    "sender_new_balance": new_sender_bal,
                    "pending": True,
                },
            )

        return False, f"'{target}' በሚል የተመዘገበ ተጠቃሚ ወይም ስልክ ቁጥር አልተገኘም።", {}



def get_user(user_id: str, name: Optional[str] = None, username: Optional[str] = None) -> dict:
    with WALLET_LOCK:
        if user_id not in USERS:
            USERS[user_id] = {
                "user_id": user_id,
                "name": name or "",
                "username": (username or "").lstrip("@").lower(),
                "phone": "",
                "wallet_balance": 0.0,
                "started": False,
                "registered": False,
                "welcome_bonus_claimed": False,
                "invited_by": None,
                "referral_bonus_given": False,
                "invited_users": [],
                "history": [],
            }
        else:
            if name:
                USERS[user_id]["name"] = name
            if username:
                USERS[user_id]["username"] = username.lstrip("@").lower()
        u_obj = USERS[user_id]
        uname_key = (u_obj.get("username") or "").lstrip("@").lower()
        if uname_key and uname_key in PENDING_USERNAME_TRANSFERS and PENDING_USERNAME_TRANSFERS[uname_key] > 0:
            pend_amt = round(float(PENDING_USERNAME_TRANSFERS.pop(uname_key)), 2)
            u_obj["wallet_balance"] = round(float(u_obj.get("wallet_balance", 0.0)) + pend_amt, 2)
            u_obj.setdefault("history", []).append(
                {
                    "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "title": f"TRANSFER ← @{uname_key}",
                    "amount_delta": pend_amt,
                    "note": "Credited pending username transfer",
                }
            )
            persist_user_to_db(user_id, u_obj)
            persist_pending_transfers_to_db()
        return u_obj


def find_user_by_phone_or_username(target: str) -> Optional[dict]:
    clean = (target or "").strip()
    if not clean:
        return None
    norm = clean.replace(" ", "").replace("-", "").lstrip("+")
    local_09 = ("0" + norm[3:]) if (norm.startswith("251") and len(norm) >= 12) else norm
    uname_target = clean.lstrip("@").lower()
    with WALLET_LOCK:
        if uname_target and not uname_target.isdigit():
            for u in USERS.values():
                u_uname = (u.get("username") or "").lstrip("@").lower()
                if u_uname and u_uname == uname_target:
                    return u
        for u in USERS.values():
            uphone = (u.get("phone") or "").replace(" ", "").replace("-", "").lstrip("+")
            u_local = ("0" + uphone[3:]) if (uphone.startswith("251") and len(uphone) >= 12) else uphone
            if uphone and (uphone == norm or uphone == local_09 or u_local == norm or u_local == local_09):
                return u
    return None


def _fresh_shuffled_pool() -> List[int]:
    pool = list(range(1, 76))
    random.SystemRandom().shuffle(pool)
    return pool


def make_bingo_room(bet_amount: float, round_index: int = 0) -> dict:
    now = time.time()
    pool = _fresh_shuffled_pool()
    return {
        "bet_amount": bet_amount,
        "round_index": round_index,
        "mode": "auto",
        "phase": "selecting",
        "taken_cartelas": {},
        "called_numbers": [],
        "remaining_pool": pool,
        "winners": [],
        "winners_paid": False,
        "total_pot": 0.0,
        "net_prize_pool": 0.0,
        "phase_started_at": now,
        "next_draw_at": now + DRAW_STEP_SEC,
        "draw_pool": pool,
        "blocked_bingo_users": [],
    }


ALLOWED_STAKES = [10.0, 20.0, 50.0, 100.0]
BINGO_ROOMS: Dict[float, dict] = {stake: make_bingo_room(stake, 0) for stake in ALLOWED_STAKES}
BINGO_ACTIVE_BET = {"bet": 10.0}
CURRENT_LANG = {"code": "am"}


PENDING_USERNAME_TRANSFERS: Dict[str, float] = {}
load_persisted_state_from_db()


def get_current_bingo_room() -> dict:
    bet = float(BINGO_ACTIVE_BET["bet"])
    if bet not in (10.0, 20.0, 50.0, 100.0):
        bet = 10.0
        BINGO_ACTIVE_BET["bet"] = 10.0
    if bet not in BINGO_ROOMS:
        BINGO_ROOMS[bet] = make_bingo_room(bet, 0)
    return BINGO_ROOMS[bet]


def calculate_room_prize(room: dict) -> Tuple[float, float, int]:
    taken = room.get("taken_cartelas") or {}
    count = len(taken)
    bet = float(room.get("bet_amount", 10.0))
    gross_pool = round(sum(float(v.get("paid_bet", bet)) for v in taken.values()), 2)
    if count <= 0:
        return 0.0, 0.0, 0
    comm = float(COMMISSION_RATE if COMMISSION_RATE is not None else 0.20)
    if abs(comm - 0.20) > 1e-9:
        comm = 0.20
    net_pool = round(gross_pool * (1.0 - comm), 2)
    return gross_pool, net_pool, count


def reset_room_for_round(room: dict, round_index: int):
    now = time.time()
    pool = _fresh_shuffled_pool()
    room["round_index"] = round_index
    room["phase"] = "selecting"
    room["taken_cartelas"] = {}
    room["called_numbers"] = []
    room["remaining_pool"] = pool
    room["winners"] = []
    room["winners_paid"] = False
    room["total_pot"] = 0.0
    room["net_prize_pool"] = 0.0
    room["phase_started_at"] = now
    room["finished_at"] = None
    room["next_draw_at"] = now + DRAW_STEP_SEC
    room["draw_pool"] = pool
    room["blocked_bingo_users"] = []


def _find_winning_entries(room: dict, called_numbers: List[int]) -> List[dict]:
    called_set = set(int(x) for x in (called_numbers or []))
    winning_entries = []
    for cid, holder in (room.get("taken_cartelas") or {}).items():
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
    return winning_entries


def _finalize_winners(room: dict, winning_entries: List[dict], now_ts: Optional[float] = None):
    # One round has exactly one winning cartela / winner. Keep the first
    # valid entry in the room order and never split the prize among others.
    winning_entries = list(winning_entries or [])[:1]
    now = float(now_ts if now_ts is not None else time.time())
    gross_pool, net_pool, _ = calculate_room_prize(room)
    room["total_pot"] = gross_pool
    room["net_prize_pool"] = net_pool
    if winning_entries:
        if not room.get("winners_paid"):
            n_winners = len(winning_entries)
            equal_share = round(math.floor((net_pool / n_winners) * 100.0) / 100.0, 2)
            win_call = format_call(room["called_numbers"][-1]) if room.get("called_numbers") else "-"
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
        if not room.get("finished_at"):
            room["finished_at"] = now
            room["phase_started_at"] = now
        room["phase"] = "bingo_celebration"
        room["remaining_pool"] = []
        room["next_draw_at"] = now + 999999.0
        room["seconds_left"] = 0
        return

    if not winning_entries and not room.get("winners_paid") and room.get("taken_cartelas"):
        for cid, holder in room["taken_cartelas"].items():
            paid_bet = float(holder.get("paid_bet", room["bet_amount"]))
            adjust_wallet_safe(holder["user_id"], paid_bet, f"Refund (#{cid})", "No winner in 75 balls")
        room["winners_paid"] = True

    next_idx = int(room.get("round_index", 0)) + 1
    reset_room_for_round(room, next_idx)
    room["seconds_left"] = int(get_select_duration_for_stake(room["bet_amount"]))


def evaluate_auto_bingo(room: dict, now_ts: Optional[float] = None):
    winning_entries = _find_winning_entries(room, room.get("called_numbers") or [])
    if winning_entries or not room.get("remaining_pool"):
        _finalize_winners(room, winning_entries, now_ts=now_ts)


def _start_drawing_immediately(room: dict, now: float):
    pool = _fresh_shuffled_pool()
    first_num = pool[0]
    room["phase"] = "drawing"
    room["phase_started_at"] = now
    room["finished_at"] = None
    room["next_draw_at"] = now + DRAW_STEP_SEC
    room["seconds_left"] = 0
    room["winners"] = []
    room["winners_paid"] = False
    room["draw_pool"] = pool
    room["called_numbers"] = [first_num]
    room["remaining_pool"] = pool[1:]
    evaluate_auto_bingo(room, now_ts=now)


def sync_all_rooms_to_clock() -> int:
    with ROOM_LOCK:
        now = time.time()
        active_bet = BINGO_ACTIVE_BET.get("bet", 10.0)
        active_seconds_left = 0
        for stake_amt, room in BINGO_ROOMS.items():
            if room.get("phase") == "drawing" and not room.get("winners"):
                pre_wins = _find_winning_entries(room, room.get("called_numbers") or [])
                if pre_wins:
                    room["remaining_pool"] = []
                    room["next_draw_at"] = now + 9999999.0
                    room["seconds_left"] = 0
                    _finalize_winners(room, pre_wins, now_ts=now)
            sel_dur = int(get_select_duration_for_stake(stake_amt))
            room["select_duration"] = sel_dur
            if not room.get("phase_started_at"):
                room["phase_started_at"] = now
                room["next_draw_at"] = now + DRAW_STEP_SEC
                room["phase"] = "selecting"
                room["seconds_left"] = sel_dur

            phase = room.get("phase", "selecting")
            elapsed = max(0.0, now - float(room["phase_started_at"]))

            if phase == "selecting":
                if elapsed >= float(sel_dur):
                    if len(room.get("taken_cartelas") or {}) == 0:
                        # No players yet: loop the 45s countdown repeatedly until at least one player joins
                        room["round_index"] = int(room.get("round_index", 0)) + 1
                        room["phase_started_at"] = now
                        room["finished_at"] = None
                        room["called_numbers"] = []
                        room["remaining_pool"] = _fresh_shuffled_pool()
                        room["winners"] = []
                        room["winners_paid"] = False
                        room["seconds_left"] = int(sel_dur)
                    else:
                        _start_drawing_immediately(room, now)
                else:
                    room["seconds_left"] = max(1, int(math.ceil(float(sel_dur) - elapsed)))

            elif phase == "drawing":
                room["seconds_left"] = 0
                existing_wins = room.get("winners") or _find_winning_entries(room, room.get("called_numbers") or [])
                if existing_wins or room.get("winners_paid"):
                    room["phase"] = "bingo_celebration"
                    room["remaining_pool"] = []
                    room["next_draw_at"] = now + 9999999.0
                    if not room.get("finished_at"):
                        room["finished_at"] = now
                    _finalize_winners(room, existing_wins, now_ts=now)
                    continue
                else:
                    pool = room.get("draw_pool")
                    if not pool or len(pool) != 75:
                        pool = _fresh_shuffled_pool()
                        room["draw_pool"] = pool

                    called = list(room.get("called_numbers") or [])
                    if not called:
                        called = [pool[0]]
                        room["called_numbers"] = called
                        wins_first = _find_winning_entries(room, called)
                        if wins_first:
                            room["remaining_pool"] = []
                            room["next_draw_at"] = now + 9999999.0
                            _finalize_winners(room, wins_first, now_ts=now)
                        else:
                            room["remaining_pool"] = pool[1:]
                            room["next_draw_at"] = now + DRAW_STEP_SEC

                    next_at = float(room.get("next_draw_at") or (now + DRAW_STEP_SEC))
                    if room.get("phase") == "drawing" and not room.get("winners") and now >= next_at and len(called) < 75:
                        next_num = pool[len(called)]
                        called.append(next_num)
                        room["called_numbers"] = called
                        wins_now = _find_winning_entries(room, called)
                        if wins_now:
                            room["remaining_pool"] = []
                            room["next_draw_at"] = now + 9999999.0
                            room["seconds_left"] = 0
                            _finalize_winners(room, wins_now, now_ts=now)
                        else:
                            room["remaining_pool"] = pool[len(called):]
                            room["next_draw_at"] = now + DRAW_STEP_SEC
                            if len(called) >= 75:
                                _finalize_winners(room, [], now_ts=now)

            else:
                room["seconds_left"] = 0
                room["remaining_pool"] = []
                room["next_draw_at"] = now + 999999.0
                if not room.get("winners_paid"):
                    wins_check = room.get("winners") or _find_winning_entries(room, room.get("called_numbers") or [])
                    _finalize_winners(room, wins_check, now_ts=now)
                if room.get("phase") != "bingo_celebration":
                    room["phase"] = "bingo_celebration"
                    if not room.get("finished_at"):
                        room["finished_at"] = now
                        room["phase_started_at"] = now
                cel_start = float(room.get("finished_at") or room.get("phase_started_at") or now)
                cel_elapsed = max(0.0, now - cel_start)
                disp_sec = 6.0
                if cel_elapsed >= disp_sec:
                    next_idx = int(room.get("round_index", 0)) + 1
                    reset_room_for_round(room, next_idx)
                    room["phase"] = "selecting"
                    room["seconds_left"] = int(sel_dur)
                    room["phase_started_at"] = now
                    room["finished_at"] = None

            gross_pool, net_pool, _ = calculate_room_prize(room)
            room["total_pot"] = gross_pool
            room["net_prize_pool"] = net_pool
            if float(stake_amt) == float(active_bet):
                active_seconds_left = int(room.get("seconds_left") or 0)
        return active_seconds_left
