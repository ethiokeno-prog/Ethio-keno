import math
import random
import threading
import time
from typing import Dict, List, Optional, Tuple

from config import (
    COMMISSION_RATE,
    DEFAULT_BET,
    MAX_CARTELAS,
    STAKE_SELECT_SECONDS,
    WELCOME_BONUS_ETB,
)
from security import (
    DB_LOCK,
    get_db_connection,
    load_all_users_db,
    load_history_db,
    record_history_db,
    save_user_db,
    sanitize_user_id,
)

WALLET_LOCK = threading.RLock()
ROOM_LOCK = threading.RLock()

CURRENT_LANG = {"code": "am"}


def _build_5x5_board(seed_num: int) -> List[List[Optional[int]]]:
    rng = random.Random(seed_num * 7919 + 104729)
    ranges = [
        list(range(1, 16)),
        list(range(16, 31)),
        list(range(31, 46)),
        list(range(46, 61)),
        list(range(61, 76)),
    ]
    cols = []
    for col_vals in ranges:
        picked = sorted(rng.sample(col_vals, 5))
        cols.append(picked)
    board: List[List[Optional[int]]] = []
    for r in range(5):
        row_cells: List[Optional[int]] = []
        for c in range(5):
            if r == 2 and c == 2:
                row_cells.append(None)
            else:
                row_cells.append(cols[c][r])
        board.append(row_cells)
    return board


CARTELAS: Dict[int, List[List[Optional[int]]]] = {
    cid: _build_5x5_board(cid) for cid in range(1, MAX_CARTELAS + 1)
}


def format_call(num: int) -> str:
    if 1 <= num <= 15:
        return f"B-{num}"
    if 16 <= num <= 30:
        return f"I-{num}"
    if 31 <= num <= 45:
        return f"N-{num}"
    if 46 <= num <= 60:
        return f"G-{num}"
    return f"O-{num}"


def check_bingo_win(
    board: List[List[Optional[int]]], called_set: set
) -> Tuple[bool, List[Tuple[int, int]]]:
    def is_marked(r: int, c: int) -> bool:
        val = board[r][c]
        return val is None or val in called_set

    winning_coords: List[Tuple[int, int]] = []
    for r in range(5):
        if all(is_marked(r, c) for c in range(5)):
            winning_coords.extend([(r, c) for c in range(5)])
    for c in range(5):
        if all(is_marked(r, c) for r in range(5)):
            winning_coords.extend([(r, c) for r in range(5)])
    if all(is_marked(i, i) for i in range(5)):
        winning_coords.extend([(i, i) for i in range(5)])
    if all(is_marked(i, 4 - i) for i in range(5)):
        winning_coords.extend([(i, 4 - i) for i in range(5)])
    corners = [(0, 0), (0, 4), (4, 0), (4, 4)]
    if all(is_marked(r, c) for r, c in corners):
        winning_coords.extend(corners)
    center_plus = [(2, 0), (2, 1), (2, 2), (2, 3), (2, 4), (0, 2), (1, 2), (3, 2), (4, 2)]
    if all(is_marked(r, c) for r, c in center_plus):
        winning_coords.extend(center_plus)

    if winning_coords:
        deduped = list(dict.fromkeys(winning_coords))
        return True, deduped
    return False, []


def _create_default_user_record(user_id: str, name: str = "", username: str = "") -> dict:
    clean_uid = sanitize_user_id(user_id)
    u = {
        "user_id": clean_uid,
        "name": name or clean_uid,
        "username": (username or "").lstrip("@"),
        "phone": "",
        "wallet_balance": 0.0,
        "registered": False,
        "started": False,
        "welcome_bonus_claimed": False,
        "invited_by": None,
        "referral_bonus_given": False,
        "invited_users": [],
        "history": load_history_db(clean_uid),
    }
    save_user_db(u)
    return u


def _load_users_from_db() -> Dict[str, dict]:
    raw_users = load_all_users_db()
    out: Dict[str, dict] = {}
    for uid, rec in raw_users.items():
        clean_uid = sanitize_user_id(uid)
        rec["user_id"] = clean_uid
        rec["history"] = load_history_db(clean_uid)
        out[clean_uid] = rec
    return out


USERS: Dict[str, dict] = _load_users_from_db()


def get_user(user_id: str, name: str = "", username: str = "") -> dict:
    clean_uid = sanitize_user_id(user_id)
    with WALLET_LOCK:
        if clean_uid not in USERS:
            USERS[clean_uid] = _create_default_user_record(clean_uid, name=name, username=username)
        u = USERS[clean_uid]
        changed = False
        if name and not u.get("name"):
            u["name"] = name
            changed = True
        if username:
            clean_un = username.lstrip("@")
            if u.get("username") != clean_un:
                u["username"] = clean_un
                changed = True
        if not u.get("history"):
            u["history"] = load_history_db(clean_uid)
        if changed:
            save_user_db(u)
        return u


def record_history(user_id: str, title: str, amount_delta: float, note: str = ""):
    clean_uid = sanitize_user_id(user_id)
    u = get_user(clean_uid)
    entry = record_history_db(clean_uid, title, amount_delta, note=note)
    with WALLET_LOCK:
        u.setdefault("history", []).append(entry)
        u["history"] = u["history"][-60:]
    return entry


def adjust_wallet_safe(user_id: str, delta: float, title: str, note: str = "") -> float:
    clean_uid = sanitize_user_id(user_id)
    u = get_user(clean_uid)
    with WALLET_LOCK:
        u["wallet_balance"] = round(float(u.get("wallet_balance", 0.0)) + float(delta), 2)
        new_bal = u["wallet_balance"]
        save_user_db(u)
    record_history(clean_uid, title, float(delta), note=note)
    return new_bal


def find_user_by_phone_or_username(query_str: str) -> Optional[dict]:
    q = (query_str or "").strip()
    if not q:
        return None
    q_low = q.lower().lstrip("@")
    q_digits = "".join(ch for ch in q if ch.isdigit())
    with WALLET_LOCK:
        for u in USERS.values():
            uname = (u.get("username") or "").lower().lstrip("@")
            if uname and uname == q_low:
                return u
            uphone_digits = "".join(ch for ch in (u.get("phone") or "") if ch.isdigit())
            if q_digits and uphone_digits and (uphone_digits == q_digits or uphone_digits.endswith(q_digits) or q_digits.endswith(uphone_digits)):
                return u
    return None


def _fresh_shuffled_pool() -> List[int]:
    pool = list(range(1, 76))
    random.shuffle(pool)
    return pool


def get_select_duration_for_stake(bet_amount: float) -> int:
    try:
        key = float(bet_amount)
    except Exception:
        key = float(DEFAULT_BET)
    return int(STAKE_SELECT_SECONDS.get(key, 45))


DRAW_STEP_SEC = 3.0


def make_bingo_room(bet_amount: float, round_index: int = 1) -> dict:
    now = time.time()
    pool = _fresh_shuffled_pool()
    sel_dur = get_select_duration_for_stake(bet_amount)
    return {
        "mode": "75_ball",
        "bet_amount": float(bet_amount),
        "round_index": int(round_index),
        "phase": "selecting",
        "seconds_left": int(sel_dur),
        "select_duration": int(sel_dur),
        "taken_cartelas": {},
        "called_numbers": [],
        "remaining_pool": pool,
        "winners": [],
        "winners_paid": False,
        "total_pot": 0.0,
        "net_prize_pool": 0.0,
        "phase_started_at": now,
        "finished_at": None,
        "next_draw_at": now + DRAW_STEP_SEC,
        "draw_pool": pool,
        "blocked_bingo_users": [],
    }


STAKE_TIERS = [10.0, 20.0, 30.0, 50.0, 100.0]
BINGO_ROOMS: Dict[float, dict] = {amt: make_bingo_room(amt, 1) for amt in STAKE_TIERS}
BINGO_ACTIVE_BET = {"bet": float(DEFAULT_BET)}
WITHDRAW_REQUESTS: List[dict] = []


def get_current_bingo_room() -> dict:
    bet = float(BINGO_ACTIVE_BET.get("bet", DEFAULT_BET))
    if bet not in BINGO_ROOMS:
        BINGO_ROOMS[bet] = make_bingo_room(bet, 1)
    return BINGO_ROOMS[bet]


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
                    _start_drawing_immediately(room, now)
                else:
                    room["seconds_left"] = max(1, int(math.ceil(float(sel_dur) - elapsed)))

            elif phase == "drawing":
                room["seconds_left"] = 0
                existing_wins = room.get("winners") or _find_winning_entries(room, room.get("called_numbers") or [])
                if existing_wins:
                    room["remaining_pool"] = []
                    room["next_draw_at"] = now + 9999999.0
                    _finalize_winners(room, existing_wins, now_ts=now)
                else:
                    pool = room.get("draw_pool")
                    if not pool or len(pool) != 75:
                        pool = _fresh_shuffled_pool()
                        room["draw_pool"] = pool

                    called = list(room.get("called_numbers") or [])
                    if not called:
                        called = [pool[0]]
                        room["called_numbers"] = called
                        room["remaining_pool"] = pool[1:]
                        room["next_draw_at"] = now + DRAW_STEP_SEC
                        wins_first = _find_winning_entries(room, called)
                        if wins_first:
                            _finalize_winners(room, wins_first, now_ts=now)

                    next_at = float(room.get("next_draw_at") or (now + DRAW_STEP_SEC))
                    if room.get("phase") == "drawing" and now >= next_at and len(called) < 75:
                        next_num = pool[len(called)]
                        called.append(next_num)
                        room["called_numbers"] = called
                        room["remaining_pool"] = pool[len(called):]
                        room["next_draw_at"] = now + DRAW_STEP_SEC
                        wins_now = _find_winning_entries(room, called)
                        if wins_now:
                            room["remaining_pool"] = []
                            room["next_draw_at"] = now + 999999.0
                            _finalize_winners(room, wins_now, now_ts=now)
                        elif len(called) >= 75:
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


def calculate_room_prize(room: dict) -> Tuple[float, float, int]:
    taken = room.get("taken_cartelas") or {}
    count = len(taken)
    bet = float(room.get("bet_amount", DEFAULT_BET))
    gross = round(
        sum(float(v.get("paid_bet", bet)) for v in taken.values()),
        2,
    )
    if count <= 0:
        return 0.0, 0.0, 0
    if count > 10:
        net = round(gross * (1.0 - COMMISSION_RATE), 2)
    else:
        deduction = round(bet * 0.20, 2)
        net = round(max(0.0, gross - deduction), 2)
    return gross, net, count
