import math
import random
import threading
import time
from typing import Dict, List, Optional, Tuple

from config import (
    BINGO_STAKES,
    COMMISSION_RATE,
    MAX_CARTELAS,
    SELECT_DURATION_SEC,
    STAKE_SELECT_DURATIONS,
    WINNER_DISPLAY_SEC,
)

DEFAULT_BET = 10.0
DRAW_STEP_SEC = 2.5
FAST_DRAW_INTERVAL_SEC = DRAW_STEP_SEC

WALLET_LOCK = threading.RLock()
ROOM_LOCK = threading.RLock()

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
    }
}

WITHDRAW_REQUESTS: List[dict] = []

CURRENT_LANG = {"code": "am"}


def _seed_demo_history():
    u = USERS["user_demo"]
    if not u["history"]:
        u["history"].append(
            {
                "title": "Welcome Bonus",
                "amount_delta": 10.0,
                "note": "Initial demo balance",
                "time": time.strftime("%Y-%m-%d %H:%M"),
            }
        )


_seed_demo_history()


def get_user(user_id: str, name: Optional[str] = None, username: Optional[str] = None) -> dict:
    uid = str(user_id or "user_demo").strip() or "user_demo"
    with WALLET_LOCK:
        if uid not in USERS:
            USERS[uid] = {
                "user_id": uid,
                "name": name or uid,
                "username": (username or "").lstrip("@"),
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
                USERS[uid]["name"] = name
            if username:
                USERS[uid]["username"] = username.lstrip("@")
        return USERS[uid]


def adjust_wallet_safe(user_id: str, delta: float, title: str, note: str = "") -> float:
    u = get_user(user_id)
    with WALLET_LOCK:
        new_bal = round(float(u.get("wallet_balance", 0.0)) + float(delta), 2)
        if new_bal < 0:
            new_bal = 0.0
        u["wallet_balance"] = new_bal
    record_history(user_id, title, float(delta), note)
    return new_bal


def find_user_by_phone_or_username(query: str) -> Optional[dict]:
    q = (query or "").strip()
    if not q:
        return None
    q_low = q.lstrip("@").lower()
    q_digits = "".join(ch for ch in q if ch.isdigit())
    with WALLET_LOCK:
        for u in USERS.values():
            uname = (u.get("username") or "").lstrip("@").lower()
            uid_low = str(u.get("user_id") or "").lower()
            name_low = str(u.get("name") or "").lower()
            phone_digits = "".join(ch for ch in str(u.get("phone") or "") if ch.isdigit())
            if q_low and (uname == q_low or uid_low == q_low or name_low == q_low):
                return u
            if q_digits and len(q_digits) >= 9 and phone_digits.endswith(q_digits[-9:]):
                return u
    return None


def record_history(user_id: str, title: str, amount_delta: float, note: str = ""):
    u = get_user(user_id)
    with WALLET_LOCK:
        u["history"].append(
            {
                "title": title,
                "amount_delta": round(float(amount_delta), 2),
                "note": note,
                "time": time.strftime("%Y-%m-%d %H:%M"),
            }
        )
        u["history"] = u["history"][-60:]


def generate_cartela_board(cartela_id: int) -> List[List[Optional[int]]]:
    rng = random.Random(int(cartela_id) * 7919 + 104729)
    col_ranges = [
        list(range(1, 16)),
        list(range(16, 31)),
        list(range(31, 46)),
        list(range(46, 61)),
        list(range(61, 76)),
    ]
    cols = []
    for idx, pool in enumerate(col_ranges):
        chosen = sorted(rng.sample(pool, 5))
        if idx == 2:
            chosen[2] = None
        cols.append(chosen)
    board: List[List[Optional[int]]] = []
    for r in range(5):
        row = [cols[c][r] for c in range(5)]
        board.append(row)
    return board


CARTELAS: Dict[int, List[List[Optional[int]]]] = {
    cid: generate_cartela_board(cid) for cid in range(1, MAX_CARTELAS + 1)
}


def format_call(n: int) -> str:
    if n <= 15:
        return f"B-{n}"
    if n <= 30:
        return f"I-{n}"
    if n <= 45:
        return f"N-{n}"
    if n <= 60:
        return f"G-{n}"
    return f"O-{n}"


def check_bingo_win(board: List[List[Optional[int]]], called_set: set) -> Tuple[bool, List[List[int]]]:
    def is_marked(r: int, c: int) -> bool:
        val = board[r][c]
        return val is None or val in called_set

    for r in range(5):
        if all(is_marked(r, c) for c in range(5)):
            return True, [[r, c] for c in range(5)]

    for c in range(5):
        if all(is_marked(r, c) for r in range(5)):
            return True, [[r, c] for r in range(5)]

    if all(is_marked(i, i) for i in range(5)):
        return True, [[i, i] for i in range(5)]

    if all(is_marked(i, 4 - i) for i in range(5)):
        return True, [[i, 4 - i] for i in range(5)]

    corners = [[0, 0], [0, 4], [4, 0], [4, 4]]
    if all(is_marked(r, c) for r, c in corners):
        return True, corners

    plus_coords = [[0, 2], [1, 2], [2, 0], [2, 1], [2, 2], [2, 3], [2, 4], [3, 2], [4, 2]]
    if all(is_marked(r, c) for r, c in plus_coords):
        return True, plus_coords

    return False, []


def get_select_duration_for_stake(bet_amount: float) -> int:
    try:
        key = float(bet_amount)
    except Exception:
        key = 10.0
    if key in STAKE_SELECT_DURATIONS:
        return int(STAKE_SELECT_DURATIONS[key])
    return int(SELECT_DURATION_SEC)


def _fresh_shuffled_pool() -> List[int]:
    pool = list(range(1, 76))
    random.shuffle(pool)
    return pool


def make_bingo_room(bet_amount: float = 10.0, round_index: int = 1) -> dict:
    now = time.time()
    pool = _fresh_shuffled_pool()
    sel_dur = get_select_duration_for_stake(bet_amount)
    return {
        "mode": "bingo",
        "bet_amount": float(bet_amount),
        "round_index": int(round_index),
        "phase": "selecting",
        "seconds_left": sel_dur,
        "select_duration": sel_dur,
        "taken_cartelas": {},
        "called_numbers": [],
        "remaining_pool": pool,
        "draw_pool": pool,
        "winners": [],
        "winners_paid": False,
        "total_pot": 0.0,
        "net_prize_pool": 0.0,
        "phase_started_at": now,
        "next_draw_at": now + DRAW_STEP_SEC,
        "finished_at": None,
        "blocked_bingo_users": [],
    }


BINGO_ROOMS: Dict[float, dict] = {
    float(stake): make_bingo_room(float(stake), 1) for stake in BINGO_STAKES
}
BINGO_ACTIVE_BET = {"bet": DEFAULT_BET}


def get_current_bingo_room() -> dict:
    bet = BINGO_ACTIVE_BET["bet"]
    if bet not in BINGO_ROOMS:
        BINGO_ROOMS[bet] = make_bingo_room(bet, 1)
    return BINGO_ROOMS[bet]


def calculate_room_prize(room: dict) -> Tuple[float, float, int]:
    taken = room.get("taken_cartelas") or {}
    count = len(taken)
    bet = float(room.get("bet_amount", 10.0))
    gross = round(sum(float(v.get("paid_bet", bet)) for v in taken.values()), 2)
    if count <= 0:
        return 0.0, 0.0, 0
    if count > 10:
        net = round(gross * (1.0 - COMMISSION_RATE), 2)
    else:
        service_fee = round(min(gross * 0.20, count * max(1.0, bet * 0.10)), 2)
        net = round(max(0.0, gross - service_fee), 2)
    return gross, net, count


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
        active_bet = BINGO_ACTIVE_BET.get("bet", DEFAULT_BET)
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
                disp_sec = float(WINNER_DISPLAY_SEC or 6.0)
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
