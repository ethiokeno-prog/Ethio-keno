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


def adjust_wallet_safe(user_id: str, delta: float, title: str, note: str = "") -> Tuple[bool, float]:
    with WALLET_LOCK:
        u = get_user(user_id)
        new_bal = round(float(u["wallet_balance"]) + float(delta), 2)
        if new_bal < 0:
            return False, float(u["wallet_balance"])
        u["wallet_balance"] = new_bal
        record_history(user_id, title, delta, note)
        return True, new_bal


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
