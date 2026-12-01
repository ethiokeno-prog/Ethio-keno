import hashlib
import math
import os
import random
import threading
import time
import urllib.parse
from typing import Dict, List, Optional, Tuple
from flask import Flask, jsonify, render_template_string, request

app = Flask(__name__)

# ==========================================
# FIXED GLOBAL CLOCK & ROUND SCHEDULE
# ==========================================
SELECT_DURATION_SEC = 45
DRAW_INTERVAL_SEC = 2.0
FINISHED_HOLD_SEC = 7.0
WINNER_DISPLAY_SEC = 7.0
MAX_CARTELAS = 200
BINGO_STAKES = [10.0, 20.0, 30.0, 50.0, 100.0]
COMMISSION_RATE = 0.20
WELCOME_BONUS_ETB = 10.0
REFERRAL_BONUS_ETB = 10.0
MIN_DEPOSIT_ETB = 10.0
MIN_WITHDRAW_ETB = 100.0
ADMIN_USERNAME = "@ethio_keno_play_26"
BOT_USERNAME = "ethio_keno_play_26_bot"


def _is_admin_user(tg_uid: str = "", username: str = "") -> bool:
    clean_admin = (ADMIN_USERNAME or "@ethio_keno_play_26").strip().lstrip("@").lower()
    clean_u = (username or "").strip().lstrip("@").lower()
    if clean_u and clean_u == clean_admin:
        return True
    if tg_uid:
        u_obj = USERS.get(str(tg_uid))
        if u_obj and (u_obj.get("username") or "").strip().lstrip("@").lower() == clean_admin:
            return True
    return False

ADMIN_CHAT_IDS: set = set()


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


GLOBAL_ANCHOR_TIME = time.time()


STAKE_SELECT_DURATIONS: Dict[float, int] = {
    10.0: 45,
    20.0: 50,
    30.0: 55,
    50.0: 60,
    100.0: 70,
}

def get_select_duration_for_stake(bet_amount: float) -> int:
    return STAKE_SELECT_DURATIONS.get(float(bet_amount), SELECT_DURATION_SEC)

def get_cycle_length(bet_amount: float = 10.0) -> float:
    return float(get_select_duration_for_stake(bet_amount)) + (75.0 * DRAW_INTERVAL_SEC) + FINISHED_HOLD_SEC


# ==========================================
# 75-BALL CARTELA GENERATOR (1-200)
# B: 1-15 | I: 16-30 | N: 31-45 | G: 46-60 | O: 61-75
# ==========================================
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
    def is_marked(r: int, c: int) -> bool:
        val = board[r][c]
        return val is None or val in marked_set

    # 1. Horizontal Row
    for r in range(5):
        if all(is_marked(r, c) for c in range(5)):
            return True, [(r, c) for c in range(5)]

    # 2. Vertical Column
    for c in range(5):
        if all(is_marked(r, c) for r in range(5)):
            return True, [(r, c) for r in range(5)]

    # 3. Diagonal from Top-Left
    if all(is_marked(i, i) for i in range(5)):
        return True, [(i, i) for i in range(5)]

    # 4. Diagonal from Top-Right
    if all(is_marked(i, 4 - i) for i in range(5)):
        return True, [(i, 4 - i) for i in range(5)]

    # 5. Four Corners
    corners = [(0, 0), (0, 4), (4, 0), (4, 4)]
    if all(is_marked(r, c) for r, c in corners):
        return True, corners

    # 6. Center Cross (+)
    cross = [(2, 0), (2, 1), (2, 2), (2, 3), (2, 4), (0, 2), (1, 2), (3, 2), (4, 2)]
    if all(is_marked(r, c) for r, c in cross):
        return True, cross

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


# ==========================================
# ACCOUNTS, REGISTRATION, REFERRALS, RECEIPT & QR CHECK
# ==========================================
PAYMENT_ACCOUNTS = {
    "CBE": {
        "bank": "CBE",
        "account_number": "1000682528641",
        "account_name": "Enyachew Amerga",
    },
    "Telebirr": {
        "bank": "Telebirr",
        "account_number": "0944123180",
        "account_name": "Enyachew",
    },
}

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

SUPPORT_MESSAGES: List[dict] = []
VERIFIED_RECEIPTS: Dict[str, dict] = {}
USED_IMAGE_HASHES: Dict[str, dict] = {}
WITHDRAW_REQUESTS: List[dict] = []


def record_history(user_id: str, title: str, amount_delta: float, note: str = ""):
    u = USERS.get(user_id)
    if not u:
        return
    u.setdefault("history", []).append({
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "title": title,
        "amount_delta": amount_delta,
        "note": note,
    })


def make_bingo_room(bet_amount: float, round_index: int = 0) -> dict:
    rng = random.Random(int(bet_amount * 100) + round_index * 9973 + 13)
    pool = list(range(1, 76))
    rng.shuffle(pool)
    return {
        "bet_amount": bet_amount,
        "round_index": round_index,
        "mode": "automatic",
        "phase": "selecting",
        "taken_cartelas": {},
        "called_numbers": [],
        "remaining_pool": pool,
        "winners": [],
        "winners_paid": False,
        "total_pot": 0.0,
        "net_prize_pool": 0.0,
    }


BINGO_ROOMS: Dict[float, dict] = {
    stake: make_bingo_room(stake, 0) for stake in BINGO_STAKES
}
BINGO_ACTIVE_BET = {"bet": 10.0}
CURRENT_LANG = {"code": "am"}


def get_current_bingo_room() -> dict:
    bet = BINGO_ACTIVE_BET["bet"]
    if bet not in BINGO_ROOMS:
        BINGO_ROOMS[bet] = make_bingo_room(bet, 0)
    return BINGO_ROOMS[bet]


def get_user(user_id: str, name: Optional[str] = None, username: Optional[str] = None) -> dict:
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
    return USERS[user_id]


def find_user_by_phone_or_username(target: str) -> Optional[dict]:
    clean = (target or "").strip()
    if not clean:
        return None
    norm = clean.replace(" ", "").replace("-", "").lstrip("+")
    if norm.startswith("251") and len(norm) >= 12:
        local_09 = "0" + norm[3:]
    else:
        local_09 = norm

    # Check username match
    uname_target = clean.lstrip("@").lower()
    if uname_target and not uname_target.isdigit():
        for u in USERS.values():
            u_uname = (u.get("username") or "").lstrip("@").lower()
            if u_uname and u_uname == uname_target:
                return u

    # Check phone number match
    for u in USERS.values():
        uphone = (u.get("phone") or "").replace(" ", "").replace("-", "").lstrip("+")
        u_local = ("0" + uphone[3:]) if (uphone.startswith("251") and len(uphone) >= 12) else uphone
        if uphone and (uphone == norm or uphone == local_09 or u_local == norm or u_local == local_09):
            return u
    return None


def flat_fee_per_cartela(bet: float) -> float:
    b = int(round(bet))
    if b <= 10:
        return 2.0
    elif b <= 20:
        return 2.0
    elif b <= 30:
        return 3.0
    elif b <= 50:
        return 4.0
    else:
        return 6.0


def calculate_room_prize(room: dict) -> Tuple[float, float, int]:
    cartela_count = len(room["taken_cartelas"])
    bet = room["bet_amount"]
    gross_pool = round(cartela_count * bet, 2)
    if cartela_count == 0:
        return 0.0, 0.0, 0
    net_pool = round(gross_pool * (1.0 - COMMISSION_RATE), 2)
    return gross_pool, net_pool, cartela_count


def reset_room_for_round(room: dict, round_index: int):
    rng = random.Random(int(room["bet_amount"] * 100) + round_index * 9973 + 13)
    pool = list(range(1, 76))
    rng.shuffle(pool)
    room["round_index"] = round_index
    room["phase"] = "selecting"
    room["taken_cartelas"] = {}
    room["called_numbers"] = []
    room["remaining_pool"] = pool
    room["winners"] = []
    room["winners_paid"] = False
    room["total_pot"] = 0.0
    room["net_prize_pool"] = 0.0


def _finalize_winners(room: dict, winning_entries: List[dict]):
    gross_pool, net_pool, _ = calculate_room_prize(room)
    room["total_pot"] = gross_pool
    room["net_prize_pool"] = net_pool

    if winning_entries and not room["winners_paid"]:
        share = round(net_pool / len(winning_entries), 2)
        win_call = format_call(room["called_numbers"][-1]) if room["called_numbers"] else "-"
        for entry in winning_entries:
            entry["prize_won"] = share
            entry["bet_amount"] = room["bet_amount"]
            entry["winning_call"] = win_call
            u = get_user(entry["user_id"], entry["user_name"])
            u["wallet_balance"] = round(u["wallet_balance"] + share, 2)
            record_history(
                entry["user_id"],
                f"ቢንጎ Win (#{entry['cartela_id']})",
                share,
                f"{room['bet_amount']} ETB",
            )
        room["winners"] = winning_entries
        room["winners_paid"] = True
    elif not winning_entries and not room["winners_paid"] and room["taken_cartelas"]:
        for cid, holder in room["taken_cartelas"].items():
            paid_bet = float(holder.get("paid_bet", room["bet_amount"]))
            u = get_user(holder["user_id"], holder["user_name"])
            u["wallet_balance"] = round(u["wallet_balance"] + paid_bet, 2)
            record_history(holder["user_id"], f"Refund (#{cid})", paid_bet, "No winner in 75 balls")
        room["winners_paid"] = True
    room["phase"] = "finished"


def evaluate_auto_bingo(room: dict):
    called_set = set(room["called_numbers"])
    winning_entries = []
    for cid, holder in room["taken_cartelas"].items():
        won, line_coords = check_bingo_win(CARTELAS[cid], called_set)
        if won:
            winning_entries.append({
                "cartela_id": cid,
                "user_id": holder["user_id"],
                "user_name": holder["user_name"],
                "line_coords": line_coords,
                "board": CARTELAS[cid],
            })
    if winning_entries or not room["remaining_pool"]:
        _finalize_winners(room, winning_entries)


def sync_all_rooms_to_clock() -> int:
    now = time.time()
    active_bet = BINGO_ACTIVE_BET.get("bet", 10.0)
    active_seconds_left = 0

    for stake_amt, room in BINGO_ROOMS.items():
        sel_dur = get_select_duration_for_stake(stake_amt)
        cycle_len = get_cycle_length(stake_amt)
        stake_offset = int(stake_amt * 13)
        elapsed_total = max(0.0, (now - GLOBAL_ANCHOR_TIME) + stake_offset)
        round_index = int(elapsed_total // cycle_len)
        in_cycle = elapsed_total % cycle_len

        if room.get("round_index") != round_index:
            reset_room_for_round(room, round_index)

        cartela_sig = tuple(sorted(int(k) for k in room.get("taken_cartelas", {}).keys()))
        if room.get("draw_sig") != cartela_sig and not room.get("called_numbers"):
            seed_val = int(round(stake_amt * 1000)) + round_index * 100003 + sum(c * 131 for c in cartela_sig) + len(cartela_sig) * 7919
            rng = random.Random(seed_val)
            pool = list(range(1, 76))
            rng.shuffle(pool)
            room["remaining_pool"] = pool
            room["draw_sig"] = cartela_sig

        gross_pool, net_pool, _ = calculate_room_prize(room)
        room["total_pot"] = gross_pool
        room["net_prize_pool"] = net_pool

        room_sec_left = 0
        if in_cycle < sel_dur:
            room["phase"] = "selecting"
            room_sec_left = max(1, int(math.ceil(sel_dur - in_cycle)))
        elif in_cycle < (sel_dur + 75.0 * DRAW_INTERVAL_SEC):
            if room["phase"] != "finished":
                room["phase"] = "drawing"
                draw_elapsed = in_cycle - sel_dur
                target_draws = min(75, int(draw_elapsed // DRAW_INTERVAL_SEC) + 1)
                while len(room["called_numbers"]) < target_draws and room["remaining_pool"] and room["phase"] == "drawing":
                    next_num = room["remaining_pool"].pop()
                    room["called_numbers"].append(next_num)
                    evaluate_auto_bingo(room)
        else:
            if room["phase"] != "finished":
                while room["remaining_pool"] and room["phase"] == "drawing":
                    next_num = room["remaining_pool"].pop()
                    room["called_numbers"].append(next_num)
                    evaluate_auto_bingo(room)
                if room["phase"] != "finished":
                    _finalize_winners(room, [])

        room["seconds_left"] = room_sec_left
        if float(stake_amt) == float(active_bet):
            active_seconds_left = room_sec_left

    return active_seconds_left


def verify_deposit_proof(
    bank: str,
    receipt_text: str,
    screenshot_name: str,
    screenshot_digest: str,
    receipt_date: str,
    receipt_time: str,
    recipient_name: str,
    qr_payload: str,
    amount: float,
) -> Tuple[bool, str]:
    acct_info = PAYMENT_ACCOUNTS.get(bank, PAYMENT_ACCOUNTS["CBE"])
    expected_acct = acct_info["account_number"]
    expected_owner = acct_info["account_name"].lower()

    raw_text = (receipt_text or "").strip()
    raw_lower = raw_text.lower()
    clean_alnum = "".join(ch for ch in raw_text.upper() if ch.isalnum())
    has_screenshot = bool(screenshot_name and screenshot_name.strip())
    today_str = time.strftime("%Y-%m-%d")

    if amount < MIN_DEPOSIT_ETB:
        return False, f"ዝቅተኛው የተቀማጭ ገንዘብ {int(MIN_DEPOSIT_ETB)} ETB ነው (Min {int(MIN_DEPOSIT_ETB)} ETB)።"

    if bank == "CBE":
        if "telebirr" in raw_lower or "0944123180" in raw_lower or "telebirr" in (qr_payload or "").lower():
            return False, "አይቀበልም፡ የንግድ ባንክ (CBE) መርጠው የቴሌብር ደረሰኝ/QR መላክ አይቻልም።"
    elif bank == "Telebirr":
        if "cbe" in raw_lower or "commercial bank" in raw_lower or "1000682528641" in raw_lower or "cbe" in (qr_payload or "").lower():
            return False, "አይቀበልም፡ ቴሌብር መርጠው የንግድ ባንክ (CBE) ደረሰኝ/QR መላክ አይቻልም።"

    clean_date = (receipt_date or "").strip()
    if clean_date and clean_date != today_str:
        return False, f"አይቀበልም፡ የደረሰኙ ቀን ({clean_date}) የዛሬ ({today_str}) አይደለም። የትላንት/ያለፈ ደረሰኝ አይሰራም።"
    if any(w in raw_lower for w in ["yesterday", "ትላንት", "ትናንት"]):
        return False, "አይቀበልም፡ የትላንት ስክሪንሾት/ደረሰኝ ዛሬ አይቀበልም።"

    clean_time = (receipt_time or "").strip()
    clean_recip = (recipient_name or "").strip().lower()
    if clean_recip:
        expected_tokens = [tok for tok in expected_owner.split() if len(tok) >= 3]
        if expected_tokens and not any(tok in clean_recip for tok in expected_tokens):
            return False, f"አይቀበልም፡ የተቀባዩ ስም ({recipient_name}) ከ{acct_info['account_name']} ጋር አይመሳሰልም።"

    if not clean_alnum and not has_screenshot:
        return False, "ትክክል አይደለም፡ የክፍያ ስክሪንሾት ያያይዙ ወይም የደረሰኝ ቁጥር/ጽሁፍ ይላኩ።"

    if raw_text and not has_screenshot:
        if any(bad in raw_lower for bad in ["fake", "test", "invalid", "fail", "0000", "photoshop", "edited"]):
            return False, f"ትክክል አይደለም፡ የ{bank} ({expected_acct}) ደረሰኝ መረጃ ተቀባይነት አላገኘም።"
        if len(clean_alnum) < 6:
            return False, "ትክክል አይደለም፡ የደረሰኝ ኮድ/ጽሁፍ በጣም አጭር ነው።"

    if has_screenshot:
        ext = os.path.splitext(screenshot_name.strip().lower())[1]
        if ext and ext not in {".png", ".jpg", ".jpeg", ".webp", ".heic"}:
            return False, "ትክክል አይደለም፡ የሚፈቀደው የስክሪንሾት ፎቶ ፋይል ብቻ ነው።"
        if any(bad in screenshot_name.lower() for bad in ["fake", "photoshop", "edited", "tampered"]):
            return False, "አይቀበልም፡ በፎቶሾፕ/አርትዖት የተሰራ ወይም የተጭበረበረ ስክሪንሾት ተጠርጥሯል።"

    clean_qr = (qr_payload or "").strip()
    if clean_qr:
        qr_lower = clean_qr.lower()
        if any(bad in qr_lower for bad in ["fake", "tampered", "photoshop", "invalid", "mismatch"]):
            return False, "አይቀበልም፡ የQR ኮድ ስካን ውጤት ትክክለኛ አይደለም ወይም ተጭበርብሯል።"
        if expected_acct not in clean_qr and not any(tok in qr_lower for tok in expected_owner.split() if len(tok) >= 3):
            return False, f"አይቀበልም፡ የQR ኮድ መረጃ ከ{bank} ({expected_acct} - {acct_info['account_name']}) ጋር አይመሳሰልም።"

    if screenshot_digest:
        if screenshot_digest in USED_IMAGE_HASHES:
            return False, "አይቀበልም፡ ይህ ስክሪንሾት ቀደም ሲል ጥቅም ላይ ውሏል (Duplicate — ድጋሚ መላክ አይቻልም)።"

    proof_key = clean_alnum if len(clean_alnum) >= 6 else (f"IMG_{screenshot_digest[:16].upper()}" if screenshot_digest else f"IMG_{screenshot_name.strip().upper()}")
    if proof_key in VERIFIED_RECEIPTS:
        return False, "አይቀበልም፡ ይህ ደረሰኝ/ስክሪንሾት ቀደም ሲል ጥቅም ላይ ውሏል (Duplicate — ድጋሚ መላክ አይቻልም)።"
    # Also check if any existing verified receipt shares the same normalized reference/code
    if clean_alnum and len(clean_alnum) >= 6:
        for existing_key in VERIFIED_RECEIPTS.keys():
            if clean_alnum == existing_key or clean_alnum in existing_key or existing_key in clean_alnum:
                return False, "አይቀበልም፡ ይህ የክፍያ ማስረጃ/ደረሰኝ ቀደም ሲል ተመዝግቧል (Duplicate)።"

    if screenshot_digest:
        USED_IMAGE_HASHES[screenshot_digest] = {
            "proof_key": proof_key,
            "date": clean_date or today_str,
            "time": clean_time,
            "verified_at": time.time(),
        }

    return True, proof_key


# ==========================================
# BINGO MINI-APP UI
# - Equal compact 5x5 cartela board
# - Amharic spoken number caller ("ቢ አንድ", "አይ አስራ ስድስት", "ኦ ሰባ ሁለት")
# - Multi-winner split-win spotlight modal (for 1, 2, 3+ winners, auto-hides after 4.5s)
# ==========================================


# ==========================================
# MINI-APP HTML / CSS / JS TEMPLATE
# ==========================================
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
      --gold: #d97706;
      --blue: #2481cc;
      --red: #dc2626;
    }
    * { box-sizing: border-box; font-family: "Noto Sans Ethiopic", system-ui, -apple-system, sans-serif; }
    body {
      margin: 0;
      background: var(--bg);
      color: var(--ink);
      min-height: 100vh;
    }
    .top-sel {
      background: var(--soft);
      color: var(--ink);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 4px 7px;
      font-size: 12px;
      font-weight: 800;
    }
    .stats-grid {
      display: grid;
      grid-template-columns: repeat(4, 1fr);
      gap: 6px;
      margin-bottom: 8px;
    }
    .stat-card {
      background: var(--white);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 7px 4px;
      text-align: center;
    }
    .stat-lbl { font-size: 10px; color: var(--muted); font-weight: 800; }
    .stat-val { font-size: 12px; color: var(--ink); font-weight: 900; margin-top: 2px; }
    .stat-sel {
      width: 100%;
      margin-top: 2px;
      background: var(--soft);
      color: var(--ink);
      border: 1px solid var(--border);
      border-radius: 6px;
      font-size: 11px;
      font-weight: 900;
      padding: 2px;
    }
    .card-box {
      background: var(--white);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 10px;
      margin-bottom: 10px;
    }
    .card-hdr {
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-size: 13px;
      font-weight: 900;
      margin-bottom: 8px;
      gap: 6px;
    }
    .jump-input {
      width: 82px;
      background: var(--soft);
      color: var(--ink);
      border: 1px solid var(--border);
      border-radius: 7px;
      padding: 3px 6px;
      font-size: 11px;
      font-weight: 800;
    }
    .cartela-grid {
      display: grid;
      grid-template-columns: repeat(5, 1fr);
      gap: 6px;
      max-height: 620px;
      overflow-y: auto;
      padding-right: 2px;
    }
    .c-btn {
      background: var(--soft);
      color: var(--ink);
      border: 1px solid var(--border);
      border-radius: 999px;
      padding: 8px 2px;
      font-size: 12px;
      font-weight: 800;
      cursor: pointer;
    }
    .c-btn.mine {
      background: var(--green);
      color: #ffffff;
      border-color: var(--green);
    }
    .c-btn.taken {
      background: #e2e8f0;
      color: #94a3b8;
      border-color: #cbd5e1;
      text-decoration: line-through;
      cursor: not-allowed;
    }
    .sec-title {
      font-size: 13px;
      font-weight: 900;
      margin: 0 0 6px 0;
      color: var(--ink);
    }
    .live-split {
      display: grid;
      grid-template-columns: 1.12fr 1fr;
      gap: 6px;
      align-items: start;
      margin-bottom: 10px;
    }
    .master-card, .board-card {
      background: var(--white);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 6px;
    }
    .master-5col {
      display: grid;
      grid-template-columns: repeat(5, 1fr);
      gap: 2px;
    }
    .m-hdr {
      text-align: center;
      font-weight: 900;
      font-size: 10px;
      padding: 2px 0;
      border-radius: 4px;
      color: #ffffff;
    }
    .m-hdr.b { background: #2563eb; }
    .m-hdr.i { background: #dc2626; }
    .m-hdr.n { background: #475569; }
    .m-hdr.g { background: #16a34a; }
    .m-hdr.o { background: #d97706; }
    .m-cell {
      text-align: center;
      font-size: 9.5px;
      font-weight: 800;
      padding: 3px 1px;
      border-radius: 4px;
      background: var(--soft);
      border: 1px solid #e2e8f0;
      color: var(--ink);
    }
    .m-cell.called {
      background: #dcfce7;
      border-color: #16a34a;
      color: #14532d;
      font-weight: 900;
    }
    .m-cell.latest {
      background: #16a34a;
      border-color: #14532d;
      color: #ffffff;
    }
    .board-label {
      font-size: 11px;
      font-weight: 900;
      margin-bottom: 4px;
      color: var(--ink);
      display: flex;
      justify-content: space-between;
      align-items: center;
    }
    .board-5x5 {
      display: grid;
      grid-template-columns: repeat(5, 1fr);
      gap: 2px;
      width: 100%;
    }
    .b-hdr {
      text-align: center;
      font-weight: 900;
      font-size: 9px;
      padding: 2px 0;
      border-radius: 4px;
      color: #ffffff;
    }
    .b-hdr.b { background: #2563eb; }
    .b-hdr.i { background: #dc2626; }
    .b-hdr.n { background: #475569; }
    .b-hdr.g { background: #16a34a; }
    .b-hdr.o { background: #d97706; }
    .b-cell {
      background: var(--soft);
      border: 1px solid var(--border);
      border-radius: 4px;
      aspect-ratio: 1 / 1;
      display: flex;
      align-items: center;
      justify-content: center;
      font-size: 9.5px;
      font-weight: 800;
      color: var(--ink);
      line-height: 1;
      padding: 0;
      overflow: hidden;
    }
    .winner-item-box .b-cell {
      border-radius: 50%;
      border: 1.5px solid #cbd5e1;
      background: #ffffff;
    }
    .winner-item-box .b-cell.marked,
    .winner-item-box .b-cell.free {
      background: #16a34a;
      border-color: #14532d;
      color: #ffffff;
    }
    .winner-item-box {
      background: #ecfdf5;
      border: 2.5px solid #15803d;
      border-radius: 12px;
      padding: 7px;
      text-align: center;
    }
    .winner-item-box .b-cell.win-line {
      background: #15803d;
      border: 2px solid #052e16;
      color: #ffffff;
      font-weight: 900;
      box-shadow: 0 0 10px rgba(21, 128, 61, 0.9);
    }
    .winner-cartela-foot {
      margin-top: 6px;
      font-size: 12px;
      font-weight: 900;
      color: #ffffff;
      background: #15803d;
      padding: 4px 8px;
      border-radius: 999px;
      display: inline-block;
    }
    .b-cell.free, .b-cell.marked {
      background: #16a34a;
      border-color: #14532d;
      color: #ffffff;
    }
    .b-cell.win-line {
      background: #15803d;
      border-color: #052e16;
      color: #ffffff;
      font-weight: 900;
      box-shadow: 0 0 8px rgba(21, 128, 61, 0.85);
    }
    .formations-box {
      background: var(--white);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 10px;
      margin-top: 10px;
    }
    .formations-grid {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 8px;
      margin-top: 6px;
    }
    .pattern-card {
      background: var(--soft);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 6px;
      text-align: center;
    }
    .pattern-title {
      font-size: 10px;
      font-weight: 900;
      color: var(--ink);
      margin-bottom: 4px;
    }
    .mini-5x5 {
      display: grid;
      grid-template-columns: repeat(5, 1fr);
      gap: 2px;
    }
    .mini-dot {
      aspect-ratio: 1 / 1;
      border-radius: 2px;
      background: #e2e8f0;
    }
    .mini-dot.on {
      background: var(--green);
    }
    .call-banner {
      display: flex;
      align-items: center;
      justify-content: space-between;
      background: var(--white);
      border: 1px solid var(--border);
      border-radius: 9px;
      padding: 7px 10px;
      margin-bottom: 8px;
    }
    .current-call {
      font-size: 20px;
      font-weight: 900;
      color: var(--blue);
    }
    .voice-btn {
      background: var(--soft);
      color: var(--ink);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 5px 9px;
      font-size: 11px;
      font-weight: 800;
      cursor: pointer;
    }
    .voice-btn.on {
      background: #ecfdf5;
      border-color: var(--green);
      color: var(--green-dark);
    }
    /* Multi-Winner Split-Win Spotlight Overlay (4.5s) */
    .winner-spotlight-overlay {
      position: fixed;
      inset: 0;
      background: rgba(15, 23, 42, 0.88);
      display: none;
      align-items: center;
      justify-content: center;
      padding: 12px;
      z-index: 95;
    }
    .winner-spotlight-overlay.open {
      display: flex;
    }
    .winner-spotlight-card {
      background: #ffffff;
      border: 3px solid #eab308;
      border-radius: 18px;
      padding: 12px;
      width: 100%;
      max-width: 420px;
      max-height: 92vh;
      overflow-y: auto;
      text-align: center;
      box-shadow: 0 14px 36px rgba(0, 0, 0, 0.45);
    }
    .bingo-banner {
      background: linear-gradient(135deg, #ec4899, #d946ef);
      color: #ffffff;
      border-radius: 14px;
      padding: 10px 8px;
      margin-bottom: 10px;
    }
    .bingo-banner-title {
      font-size: 24px;
      font-weight: 900;
      letter-spacing: 1px;
      margin-bottom: 3px;
    }
    .bingo-banner-names {
      font-size: 13px;
      font-weight: 800;
      line-height: 1.3;
    }
    .win-ball-wrap {
      display: flex;
      flex-direction: column;
      align-items: center;
      margin: 6px 0 10px 0;
    }
    .win-ball-circle {
      width: 64px;
      height: 64px;
      border-radius: 50%;
      background: radial-gradient(circle at 30% 30%, #fef08a, #facc15 65%, #ca8a04);
      border: 3px solid #eab308;
      box-shadow: 0 0 18px rgba(250, 204, 21, 0.85);
      display: flex;
      align-items: center;
      justify-content: center;
      font-size: 18px;
      font-weight: 900;
      color: #1e293b;
    }
    .win-ball-pill {
      margin-top: 6px;
      background: #fef9c3;
      border: 1px solid #eab308;
      color: #854d0e;
      font-size: 11px;
      font-weight: 900;
      padding: 3px 12px;
      border-radius: 999px;
    }
    .winners-cards-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
      gap: 8px;
      margin-top: 6px;
    }
    .winner-item-box {
      background: #f8fafc;
      border: 1.5px solid #cbd5e1;
      border-radius: 12px;
      padding: 7px;
      text-align: center;
    }
    .winner-item-hdr {
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      font-size: 10.5px;
      font-weight: 900;
      color: var(--ink);
      margin-bottom: 6px;
      text-align: left;
      gap: 4px;
    }
    .winner-item-won {
      color: #15803d;
      text-align: right;
    }
    .winner-cartela-foot {
      margin-top: 5px;
      font-size: 11px;
      font-weight: 900;
      color: #0284c7;
    }
    .split-win-note {
      margin-top: 8px;
      font-size: 11px;
      font-weight: 800;
      color: #64748b;
    }
    .back-lobby-bar {
      display: flex;
      justify-content: space-between;
      align-items: center;
      background: var(--white);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 7px 10px;
      margin-bottom: 8px;
    }
    .modal-bg {
      position: fixed;
      inset: 0;
      background: rgba(15, 23, 42, 0.55);
      display: none;
      align-items: center;
      justify-content: center;
      padding: 16px;
      z-index: 70;
    }
    .modal-bg.open { display: flex; }
    .modal-box {
      background: var(--white);
      color: var(--ink);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 16px;
      width: 100%;
      max-width: 400px;
      max-height: 88vh;
      overflow-y: auto;
    }
    .b-btn {
      background: var(--soft);
      color: var(--ink);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 7px 12px;
      font-size: 12px;
      font-weight: 800;
      cursor: pointer;
    }
    .b-btn.primary {
      background: var(--green);
      color: #ffffff;
      border: none;
    }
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
        <div class="stat-card">
          <div class="stat-lbl" id="lblPlayers">Players</div>
          <div class="stat-val" id="playersVal">0</div>
        </div>
        <div class="stat-card">
          <div class="stat-lbl" id="lblPrize">Prize</div>
          <div class="stat-val" id="prizeVal">0.00 ETB</div>
        </div>
        <div class="stat-card">
          <div class="stat-lbl" id="lblBet">Stake</div>
          <select id="betSelect" class="stat-sel" onchange="onBetChange()">
            <option value="10">10 ETB</option>
            <option value="20">20 ETB</option>
            <option value="30">30 ETB</option>
            <option value="50">50 ETB</option>
            <option value="100">100 ETB</option>
          </select>
        </div>
        <div class="stat-card">
          <div class="stat-lbl" id="lblTimer">Timer</div>
          <div class="stat-val" id="timerVal">45s</div>
        </div>
      </div>

      <div id="selectPanel" class="card-box" style="margin-top:12px;">
        <div class="card-hdr">
          <span id="lblCartela">Cartela (1–200)</span>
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

  <!-- 4.5s Multi-Winner Split-Win Spotlight Overlay -->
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
    if (tgWebApp) {
      try { tgWebApp.ready(); tgWebApp.expand(); } catch (e) {}
    }
    const tgInitUser = (tgWebApp && tgWebApp.initDataUnsafe && tgWebApp.initDataUnsafe.user) ? tgWebApp.initDataUnsafe.user : null;
    const urlUid = new URLSearchParams(window.location.search).get("uid");
    const currentUserId = tgInitUser ? String(tgInitUser.id) : (urlUid || "user_demo");

    let currentLang = "am";
    let latestState = null;
    let voiceEnabled = true;
    let lastSpokenCall = "";
    let shownWinnerRoundKey = "";
    let winnerHideTimer = null;

    const WINNING_FORMATIONS = [
      { name: "Horizontal Row", cells: new Set(["2,0", "2,1", "2,2", "2,3", "2,4"]) },
      { name: "Vertical Column", cells: new Set(["0,2", "1,2", "2,2", "3,2", "4,2"]) },
      { name: "Top-Right Diag", cells: new Set(["0,4", "1,3", "2,2", "3,1", "4,0"]) },
      { name: "Four Corners", cells: new Set(["0,0", "0,4", "4,0", "4,4"]) },
      { name: "Center Cross (+)", cells: new Set(["2,0", "2,1", "2,2", "2,3", "2,4", "0,2", "1,2", "3,2", "4,2"]) },
      { name: "Top-Left Diag", cells: new Set(["0,0", "1,1", "2,2", "3,3", "4,4"]) }
    ];

    const I18N = {
      am: {
        players: "ተጫዋቾች", prize: "ሽልማት", bet: "መደብ", timer: "ሰዓት",
        cartela: "ካርቴላ (1–200)", boardTitle: "የካርቴላ ቦርድ",
        currentCall: "የአሁኑ ጥሪ", liveBingo: "🎮 Ethio-Bingo",
        formationsTitle: "የማሸነፊያ አወቃቀሮች (Winning Formations)",
        wonGame: "ጨዋታውን አሸንፈዋል!",
        winNumLbl: "🏆 የማሸነፊያ ቁጥር (WINNING NUMBER!)",
        sharedWinners: "የጋራ አሸናፊዎች (Shared Winners / Split Win)"
      },
      ti: {
        players: "ተጻወትቲ", prize: "ሽልማት", bet: "መደብ", timer: "ሰዓት",
        cartela: "ካርቴላ (1–200)", boardTitle: "ቦርድ ካርቴላ",
        currentCall: "ሕጂ ዝተጸውዐ", liveBingo: "🎮 Ethio-Bingo",
        formationsTitle: "ናይ ምዕዋት ቅርጽታት (Winning Formations)",
        wonGame: "ጸወታ ተዓዊቶም!",
        winNumLbl: "🏆 ናይ ምዕዋት ቁጽሪ (WINNING NUMBER!)",
        sharedWinners: "ናይ ሓባር ተዓወትቲ (Split Win)"
      },
      en: {
        players: "Players", prize: "Prize", bet: "Stake", timer: "Timer",
        cartela: "Cartela (1–200)", boardTitle: "Cartela Board",
        currentCall: "CURRENT CALL", liveBingo: "🎮 Ethio-Bingo",
        formationsTitle: "Winning Formations",
        wonGame: "has won the game!",
        winNumLbl: "🏆 WINNING NUMBER!",
        sharedWinners: "Shared Winners (Split Win)"
      },
      om: {
        players: "Taphattoota", prize: "Badhaasa", bet: "Qooda", timer: "Yeroo",
        cartela: "Kaartelaa (1–200)", boardTitle: "Gabatee Kaartelaa",
        currentCall: "WAAMICHA AMMAA", liveBingo: "🎮 Ethio-Bingo",
        formationsTitle: "Kallattii Injifannoo (Winning Formations)",
        wonGame: "tapha mo'ataniiru!",
        winNumLbl: "🏆 LAKKOOFSAA MO'ICHAA (WINNING NUMBER!)",
        sharedWinners: "Injifattoota Waliinii (Split Win)"
      },
      sid: {
        players: "Taphattoota", prize: "Badhaasa", bet: "Qooda", timer: "Yanna",
        cartela: "Kaartela (1–200)", boardTitle: "Kaartela Board",
        currentCall: "XA'MINO", liveBingo: "🎮 Ethio-Bingo",
        formationsTitle: "Kallattii Injifannoo",
        wonGame: "qooxeessite!",
        winNumLbl: "🏆 KIROO KIIRO!",
        sharedWinners: "Waliin Injifattoota (Split Win)"
      }
    };

    // Convert 1-75 into full Amharic spoken words (e.g., B-1 -> "ቢ አንድ", I-16 -> "አይ አስራ ስድስት", O-72 -> "ኦ ሰባ ሁለት")
    function numberToAmharicWords(n) {
      const ones = ["", "አንድ", "ሁለት", "ሶስት", "አራት", "አምስት", "ስድስት", "ሰባት", "ስምንት", "ዘጠኝ"];
      const tens = {
        10: "አስር",
        20: "ሃያ",
        30: "ሰላሳ",
        40: "አርባ",
        50: "ሃምሳ",
        60: "ስልሳ",
        70: "ሰባ"
      };
      if (n < 10) return ones[n] || String(n);
      if (n === 10) return "አስር";
      if (n > 10 && n < 20) return `አስራ ${ones[n - 10]}`;
      const t = Math.floor(n / 10) * 10;
      const r = n % 10;
      const tWord = tens[t] || "";
      return r === 0 ? tWord : `${tWord} ${ones[r]}`;
    }

    function _unusedFormatAmharicCallPhrase(callCode) {
      if (!callCode || !callCode.includes("-")) return callCode;
      const parts = callCode.split("-");
      const letterMap = { B: "ቢ", I: "አይ", N: "ኤን", G: "ጂ", O: "ኦ" };
      const prefix = letterMap[parts[0]] || parts[0];
      const numVal = parseInt(parts[1], 10);
      const numWords = isNaN(numVal) ? parts[1] : numberToAmharicWords(numVal);
      return `${prefix} ${numWords}`;
    }

    let audioCtx = null;
    function ensureAudioUnlocked() {
      try {
        const Ctx = window.AudioContext || window.webkitAudioContext;
        if (Ctx) {
          if (!audioCtx) audioCtx = new Ctx();
          if (audioCtx.state === "suspended") audioCtx.resume();
        }
        if ("speechSynthesis" in window && window.speechSynthesis.paused) {
          window.speechSynthesis.resume();
        }
      } catch (e) {}
    }
    document.addEventListener("pointerdown", ensureAudioUnlocked, { passive: true });
    document.addEventListener("touchstart", ensureAudioUnlocked, { passive: true });

    let cachedVoices = [];
    function refreshVoices() {
      if (!("speechSynthesis" in window)) return [];
      try {
        cachedVoices = window.speechSynthesis.getVoices() || [];
      } catch (e) {}
      return cachedVoices;
    }
    if ("speechSynthesis" in window) {
      refreshVoices();
      try {
        window.speechSynthesis.onvoiceschanged = () => { refreshVoices(); };
      } catch (e) {}
    }

    function numberToAmharicSpoken(n) {
      const ones = ["", "አንድ", "ሁለት", "ሶስት", "አራት", "አምስት", "ስድስት", "ሰባት", "ስምንት", "ዘጠኝ"];
      const tens = {
        10: "አስር",
        20: "ሃያ",
        30: "ሰላሳ",
        40: "አርባ",
        50: "ሃምሳ",
        60: "ስልሳ",
        70: "ሰባ"
      };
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
    function playServerTts(phrase) {
      try {
        if (activeVoiceAudio) {
          try { activeVoiceAudio.pause(); } catch (e) {}
          activeVoiceAudio = null;
        }
        const audio = new Audio(`/api/tts?text=${encodeURIComponent(phrase)}`);
        audio.volume = 1.0;
        activeVoiceAudio = audio;
        const p = audio.play();
        if (p && typeof p.catch === "function") {
          p.catch(() => {});
        }
      } catch (e) {}
    }

    function speakAnnouncement(enText, amText) {
      if (!voiceEnabled) return;
      ensureAudioUnlocked();
      const useAmharic = (currentLang !== "en");
      const phrase = useAmharic ? (amText || enText) : (enText || amText);
      if (!phrase) return;

      if (useAmharic) {
        // Always play Amharic TTS audio cleanly so numbers like 15 ("አይ አስራ አምስት") are spoken in Amharic
        playServerTts(phrase);
        try {
          if ("speechSynthesis" in window) {
            const voices = refreshVoices();
            const amVoice = voices.find(v => (v.lang || "").toLowerCase().startsWith("am"));
            if (amVoice) {
              if (window.speechSynthesis.paused) window.speechSynthesis.resume();
              window.speechSynthesis.cancel();
              const utter = new SpeechSynthesisUtterance(phrase);
              utter.voice = amVoice;
              utter.lang = amVoice.lang;
              utter.rate = 0.96;
              window.speechSynthesis.speak(utter);
            }
          }
        } catch (e) {}
        return;
      }

      try {
        if ("speechSynthesis" in window) {
          const voices = refreshVoices();
          const enVoice = voices.find(v => (v.lang || "").toLowerCase().startsWith("en")) || null;
          if (window.speechSynthesis.paused) window.speechSynthesis.resume();
          window.speechSynthesis.cancel();
          const utter = new SpeechSynthesisUtterance(phrase);
          if (enVoice) utter.voice = enVoice;
          utter.lang = enVoice ? enVoice.lang : "en-US";
          utter.rate = 0.96;
          window.speechSynthesis.speak(utter);
          if (enVoice) return;
        }
      } catch (e) {}

      playServerTts(phrase);
    }

    function speakCall(callCode) {
      if (!voiceEnabled || !callCode || callCode === "-" || callCode === lastSpokenCall) return;
      lastSpokenCall = callCode;
      const parts = callCode.split("-");
      const enPhrase = parts.length === 2 ? `${parts[0]} ${parts[1]}` : callCode;
      const amPhrase = formatAmharicCall(callCode);
      speakAnnouncement(enPhrase, amPhrase);
    }

    function toggleVoice() {
      voiceEnabled = !voiceEnabled;
      const btn = document.getElementById("voiceToggleBtn");
      btn.textContent = voiceEnabled ? "🔊 ድምፅ ON" : "🔇 ድምፅ OFF";
      btn.classList.toggle("on", voiceEnabled);
      if (voiceEnabled && lastSpokenCall) {
        const prev = lastSpokenCall;
        lastSpokenCall = "";
        speakCall(prev);
      }
    }

    function renderFormationsGrid() {
      const wrap = document.getElementById("formationsGrid");
      if (!wrap) return;
      wrap.innerHTML = "";
      WINNING_FORMATIONS.forEach(pat => {
        const card = document.createElement("div");
        card.className = "pattern-card";
        const title = document.createElement("div");
        title.className = "pattern-title";
        title.textContent = pat.name;
        card.appendChild(title);

        const mini = document.createElement("div");
        mini.className = "mini-5x5";
        for (let r = 0; r < 5; r++) {
          for (let c = 0; c < 5; c++) {
            const dot = document.createElement("div");
            dot.className = "mini-dot";
            if (pat.cells.has(`${r},${c}`)) dot.classList.add("on");
            mini.appendChild(dot);
          }
        }
        card.appendChild(mini);
        wrap.appendChild(card);
      });
    }

    function applyLang(lang) {
      currentLang = lang || "am";
      const t = I18N[currentLang] || I18N.am;
      const setText = (id, val) => {
        const el = document.getElementById(id);
        if (el && val !== undefined) el.textContent = val;
      };
      const gSel = document.getElementById("gameLangSelect");
      if (gSel) gSel.value = currentLang;
      setText("lblPlayers", t.players);
      setText("lblPrize", t.prize);
      setText("lblBet", t.bet);
      setText("lblTimer", t.timer);
      setText("lblCartela", t.cartela);
      setText("lblBoardTitle", t.boardTitle);
      setText("lblCurrentCall", t.currentCall);
      setText("liveBingoTitle", t.liveBingo);
      setText("formationsHeading", t.formationsTitle);
      if (latestState) render(latestState);
    }

    function onGameLangChange() {
      const lang = document.getElementById("gameLangSelect").value;
      ensureAudioUnlocked();
      fetch("/api/set_language", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({ lang })
      }).then(() => {
        applyLang(lang);
        if (voiceEnabled) {
          if (lang === "am" || lang === "ti") {
            speakAnnouncement("Amharic voice enabled", "የአማርኛ ድምፅ ተመርጧል");
          } else {
            speakAnnouncement("English voice enabled", "የእንግሊዝኛ ድምፅ ተመርጧል");
          }
        }
      });
    }

    function showAlert(msg) {
      document.getElementById("alertMsg").textContent = msg;
      document.getElementById("alertModal").classList.add("open");
    }
    function closeModal(id) { document.getElementById(id).classList.remove("open"); }

    function onBetChange() {
      const bet = parseFloat(document.getElementById("betSelect").value);
      fetch("/api/bingo/set_bet", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({ user_id: currentUserId, bet })
      }).then(r => r.json()).then(res => {
        if (res && !res.ok && res.message) showAlert(res.message);
        pollState();
      });
    }

    function pickCartela(cid) {
      fetch("/api/bingo/pick_cartela", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({ user_id: currentUserId, cartela_id: cid })
      }).then(r => r.json()).then(res => {
        if (!res.ok) showAlert(res.message);
        pollState();
      });
    }

    function build5x5BoardElement(board, calledSet, winCoordsSet) {
      const g = document.createElement("div");
      g.className = "board-5x5";
      const hdrSpecs = [
        { l: "B", c: "b" },
        { l: "I", c: "i" },
        { l: "N", c: "n" },
        { l: "G", c: "g" },
        { l: "O", c: "o" }
      ];
      hdrSpecs.forEach(item => {
        const h = document.createElement("div");
        h.className = `b-hdr ${item.c}`;
        h.textContent = item.l;
        g.appendChild(h);
      });
      for (let r = 0; r < 5; r++) {
        for (let c = 0; c < 5; c++) {
          const val = board[r][c];
          const cell = document.createElement("div");
          cell.className = "b-cell";
          const coordKey = `${r},${c}`;
          if (val === null) {
            cell.textContent = "★";
            cell.classList.add("free");
          } else {
            cell.textContent = val;
            if (calledSet.has(val)) cell.classList.add("marked");
          }
          if (winCoordsSet && winCoordsSet.has(coordKey)) {
            cell.classList.add("win-line");
          }
          g.appendChild(cell);
        }
      }
      return g;
    }

    function renderCartelaGrid() {
      if (!latestState || !latestState.bingo) return;
      const b = latestState.bingo;
      const maxC = b.max_cartelas || 200;
      const grid = document.getElementById("cartelaGrid");
      grid.innerHTML = "";
      const queryStr = (document.getElementById("jumpCartelaInput")?.value || "").trim();
      const orderedIds = [];
      if (queryStr) {
        for (let cid = 1; cid <= maxC; cid++) {
          if (String(cid).includes(queryStr)) orderedIds.push(cid);
        }
      } else {
        for (let cid = 1; cid <= maxC; cid++) {
          orderedIds.push(cid);
        }
      }

      orderedIds.forEach(cid => {
        const holder = b.taken_cartelas[String(cid)];
        const btn = document.createElement("button");
        btn.className = "c-btn";
        btn.textContent = cid;
        if (holder) {
          if (holder.user_id === currentUserId) {
            btn.classList.add("mine");
          } else {
            btn.classList.add("taken");
          }
        }
        btn.onclick = () => pickCartela(cid);
        grid.appendChild(btn);
      });
    }

    function showMultiWinnerSpotlight(winners, calledSet, betAmount, latestCall) {
      const overlay = document.getElementById("winnerSpotlight");
      const card = document.getElementById("winnerSpotlightCard");
      if (!overlay || !card || !winners || !winners.length) return;

      const t = I18N[currentLang] || I18N.am;
      card.innerHTML = "";

      // Top BINGO! banner listing all winners (1, 2, 3+ winners)
      const banner = document.createElement("div");
      banner.className = "bingo-banner";
      const bTitle = document.createElement("div");
      bTitle.className = "bingo-banner-title";
      bTitle.textContent = "BINGO!";
      banner.appendChild(bTitle);

      const namesList = winners.map(w => w.user_name);
      const joinedNames = namesList.length > 1
        ? `${namesList.slice(0, -1).join(", ")} & ${namesList[namesList.length - 1]}`
        : namesList[0];
      const bNames = document.createElement("div");
      bNames.className = "bingo-banner-names";
      bNames.textContent = `🎉 ${joinedNames} ${t.wonGame} 🎉`;
      banner.appendChild(bNames);
      card.appendChild(banner);

      // Winning Number Ball
      const winNum = (winners[0] && winners[0].winning_call) || latestCall || "-";
      const ballWrap = document.createElement("div");
      ballWrap.className = "win-ball-wrap";
      const ballCircle = document.createElement("div");
      ballCircle.className = "win-ball-circle";
      ballCircle.textContent = winNum;
      ballWrap.appendChild(ballCircle);
      const ballPill = document.createElement("div");
      ballPill.className = "win-ball-pill";
      ballPill.textContent = t.winNumLbl;
      ballWrap.appendChild(ballPill);
      card.appendChild(ballWrap);

      // Side-by-side winner cards (#1, #2, #3...)
      const cardsGrid = document.createElement("div");
      cardsGrid.className = "winners-cards-grid";

      winners.forEach((w, idx) => {
        const item = document.createElement("div");
        item.className = "winner-item-box";

        const hdr = document.createElement("div");
        hdr.className = "winner-item-hdr";
        const leftInfo = document.createElement("div");
        leftInfo.innerHTML = `#${idx + 1} 👤<br>Name: ${w.user_name}`;
        const rightInfo = document.createElement("div");
        rightInfo.className = "winner-item-won";
        const bVal = Number(w.bet_amount || betAmount || 10).toFixed(0);
        const wVal = Number(w.prize_won || 0).toFixed(0);
        rightInfo.innerHTML = `Bet ${bVal} ·<br>Won ${wVal} ETB`;
        hdr.appendChild(leftInfo);
        hdr.appendChild(rightInfo);
        item.appendChild(hdr);

        const winSet = new Set((w.line_coords || []).map(pt => `${pt[0]},${pt[1]}`));
        if (w.board) {
          item.appendChild(build5x5BoardElement(w.board, calledSet, winSet));
        }

        const foot = document.createElement("div");
        foot.className = "winner-cartela-foot";
        foot.textContent = `Cartela #: ${w.cartela_id}`;
        item.appendChild(foot);

        cardsGrid.appendChild(item);
      });

      card.appendChild(cardsGrid);

      if (winners.length > 1) {
        const note = document.createElement("div");
        note.className = "split-win-note";
        note.textContent = t.sharedWinners;
        card.appendChild(note);
      }

      overlay.classList.add("open");
      if (winnerHideTimer) clearTimeout(winnerHideTimer);
      winnerHideTimer = setTimeout(() => {
        overlay.classList.remove("open");
        document.getElementById("activeBoardPanel")?.classList.add("hidden");
        document.getElementById("selectPanel")?.classList.remove("hidden");
        if (latestState && latestState.bingo && latestState.bingo.phase === "finished") {
          const betNow = parseFloat(document.getElementById("betSelect")?.value || latestState.bingo.bet_amount || 10);
          fetch("/api/bingo/set_bet", {
            method: "POST",
            headers: {"Content-Type": "application/json"},
            body: JSON.stringify({ user_id: currentUserId, bet: betNow })
          }).then(() => pollState()).catch(() => {});
        }
      }, 7000);
    }

    function render(state) {
      latestState = state;
      const u = state.users ? state.users[currentUserId] : null;
      const wb = document.getElementById("walletBadge");
      if (wb && u) wb.textContent = `${Number(u.wallet_balance || 0).toFixed(2)} ETB`;

      const b = state.bingo;
      const maxC = b.max_cartelas || 200;
      document.getElementById("playersVal").textContent = String(b.cartela_count);
      document.getElementById("prizeVal").textContent = `${b.net_prize_pool.toFixed(2)} ETB`;
      document.getElementById("betSelect").value = String(Math.round(b.bet_amount));
      document.getElementById("timerVal").textContent = b.phase === "selecting" ? `${b.seconds_left}s` : b.phase.toUpperCase();

      const selPanel = document.getElementById("selectPanel");
      const activeBoardPanel = document.getElementById("activeBoardPanel");
      const calledArr = b.called_numbers || [];
      const calledSet = new Set(calledArr);
      const calls = b.called_formatted || [];
      const latestCall = calls.length ? calls[calls.length - 1] : "-";

      const countEl = document.getElementById("calledCountVal");
      if (countEl) countEl.textContent = String(calledArr.length);

      const hasWinners = (b.phase === "finished" && b.winners && b.winners.length > 0);
      if (hasWinners) {
        const roundKey = `${b.bet_amount}_${b.round_index}_${b.winners.map(w => w.cartela_id).join(",")}`;
        if (roundKey !== shownWinnerRoundKey) {
          shownWinnerRoundKey = roundKey;
          showMultiWinnerSpotlight(b.winners, calledSet, b.bet_amount, latestCall);
          if (voiceEnabled) {
            const winNamesEn = b.winners.map(w => w.user_name).join(" and ");
            const winCartsEn = b.winners.map(w => `Cartela ${w.cartela_id}`).join(" and ");
            const speakWinEn = `Bingo! ${winNamesEn} won with ${winCartsEn}!`;

            const winNamesAm = b.winners.map(w => w.user_name).join(" እና ");
            const winCartsAm = b.winners.map(w => `ካርቴላ ቁጥር ${numberToAmharicSpoken(Number(w.cartela_id))}`).join(" እና ");
            const speakWinAm = `ቢንጎ! ${winNamesAm} በ${winCartsAm} አሸንፈዋል!`;

            speakAnnouncement(speakWinEn, speakWinAm);
          }
        }
      } else if (b.phase === "selecting") {
        shownWinnerRoundKey = "";
        const overlay = document.getElementById("winnerSpotlight");
        if (overlay) overlay.classList.remove("open");
      }

      if (b.phase === "selecting") {
        selPanel.classList.remove("hidden");
        activeBoardPanel.classList.add("hidden");
        lastSpokenCall = "";
      } else if (hasWinners) {
        selPanel.classList.add("hidden");
        activeBoardPanel.classList.add("hidden");
      } else {
        selPanel.classList.add("hidden");
        activeBoardPanel.classList.remove("hidden");
      }

      renderCartelaGrid();

      const myCartelas = [];
      for (let cid = 1; cid <= maxC; cid++) {
        const holder = b.taken_cartelas[String(cid)];
        if (holder && holder.user_id === currentUserId) {
          myCartelas.push(cid);
        }
      }

      const latestNum = calledArr.length ? calledArr[calledArr.length - 1] : null;
      document.getElementById("currentCallText").textContent = latestCall;
      if (b.phase === "drawing" && latestCall !== "-") {
        speakCall(latestCall);
      }

      const masterGrid = document.getElementById("master75Grid");
      masterGrid.innerHTML = "";
      const colsMeta = [
        { letter: "B", cls: "b", start: 1 },
        { letter: "I", cls: "i", start: 16 },
        { letter: "N", cls: "n", start: 31 },
        { letter: "G", cls: "g", start: 46 },
        { letter: "O", cls: "o", start: 61 },
      ];
      colsMeta.forEach(cm => {
        const h = document.createElement("div");
        h.className = `m-hdr ${cm.cls}`;
        h.textContent = cm.letter;
        masterGrid.appendChild(h);
      });
      for (let row = 0; row < 15; row++) {
        colsMeta.forEach(cm => {
          const num = cm.start + row;
          const cell = document.createElement("div");
          cell.className = "m-cell";
          cell.textContent = num;
          if (calledSet.has(num)) {
            cell.classList.add("called");
            if (num === latestNum) cell.classList.add("latest");
          }
          masterGrid.appendChild(cell);
        });
      }

      const boardsList = document.getElementById("myBoardsList");
      boardsList.innerHTML = "";
      myCartelas.forEach(cid => {
        const board = b.cartela_boards[String(cid)];
        const card = document.createElement("div");
        card.className = "board-card";
        card.style.marginBottom = "8px";
        const lbl = document.createElement("div");
        lbl.className = "board-label";
        lbl.textContent = `Cartela #${cid}`;
        card.appendChild(lbl);
        card.appendChild(build5x5BoardElement(board, calledSet, null));
        boardsList.appendChild(card);
      });
    }

    function pollState() {
      fetch(`/api/state?user_id=${encodeURIComponent(currentUserId)}`)
        .then(r => r.json())
        .then(data => {
          if (data.lang && data.lang !== currentLang) applyLang(data.lang);
          else render(data);
        })
        .catch(() => {});
    }

    pollState();
    setInterval(pollState, 600);
  </script>
</body>
</html>
"""


# ==========================================
# CONVERSATIONAL BOT FLOW (EXACT VIP BINGO INLINE + REPLY KEYBOARD UX)
# ==========================================
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
WEBAPP_URL = (
    os.environ.get("WEBAPP_URL", "").strip()
    or os.environ.get("RENDER_EXTERNAL_URL", "").strip()
    or "https://ethio-keno-exlm.onrender.com"
).rstrip("/")

RESOLVED_BOT_USERNAME = {"handle": ""}


def _clean_tg_handle(raw: str) -> str:
    s = (raw or "").strip()
    if "t.me/" in s:
        s = s.split("t.me/", 1)[1]
    if "?" in s:
        s = s.split("?", 1)[0]
    s = s.strip("/").lstrip("@").strip()
    return s


def _get_bot_handle() -> str:
    env_handle = _clean_tg_handle(os.environ.get("BOT_USERNAME", ""))
    if env_handle and env_handle.upper() != "BOT_USERNAME":
        return env_handle
    code_handle = _clean_tg_handle(BOT_USERNAME)
    if code_handle and code_handle.upper() != "BOT_USERNAME":
        return code_handle
    return "ethio_keno_play_26_bot"

USER_BOT_FLOW: Dict[str, dict] = {}


def _get_flow(tg_uid: str) -> dict:
    if tg_uid not in USER_BOT_FLOW:
        USER_BOT_FLOW[tg_uid] = {"step": None, "data": {}}
    return USER_BOT_FLOW[tg_uid]


def _user_webapp_url(tg_uid: str) -> str:
    base = WEBAPP_URL or "https://ethio-keno-exlm.onrender.com"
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
        "keyboard": [
            [{"text": "📱 Share Contact", "request_contact": True}],
        ],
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
    return {
        "inline_keyboard": [
            [{"text": "❌ Cancel", "callback_data": "cancel_action"}],
        ]
    }


def build_main_menu_inline() -> dict:
    return {
        "inline_keyboard": [
            [{"text": "🏠 Main Menu", "callback_data": "main_menu"}],
        ]
    }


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
            [
                {"text": mark("sid", "🇪🇹 Sidaama (ሲዳምኛ)"), "callback_data": "set_lang:sid"},
            ],
            [{"text": "🏠 Main Menu", "callback_data": "main_menu"}],
        ]
    }


def build_rules_support_inline() -> dict:
    admin_handle = ADMIN_USERNAME.lstrip("@")
    return {
        "inline_keyboard": [
            [{"text": f"💬 Support Team ({ADMIN_USERNAME})", "url": f"https://t.me/{admin_handle}"}],
            [{"text": "🏠 Main Menu", "callback_data": "main_menu"}],
        ]
    }


def tg_api_call(method: str, payload: dict, timeout_sec: float = 3.0):
    if not BOT_TOKEN:
        return {"ok": False, "error": "BOT_TOKEN not set"}
    import urllib.request, json
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _format_rules_message() -> str:
    return (
        "🆘 *Ethio-bingo — Full Gameplay & Payout Guide*\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "1️⃣ *Getting Started (/start)*\n"
        "• Open the bot and tap /start.\n"
        "• Pick your language (አማርኛ, English, Afaan Oromoo, ትግርኛ).\n"
        f"• Verify your phone number once via Share Contact for account security (one-time +{int(WELCOME_BONUS_ETB)} ETB welcome bonus).\n\n"
        f"2️⃣ *Fast Deposit (Min {int(MIN_DEPOSIT_ETB)} ETB)*\n"
        "• Tap 💳 Deposit and choose *Telebirr* or *CBE*.\n"
        "• Transfer funds, enter the exact amount, and paste the official receipt link (or full SMS containing the link — plain text only is not accepted).\n"
        "• Both Transaction ID and official link are verified live (if the bank server is slow, it routes safely to Pending Admin review).\n\n"
        "3️⃣ *Joining a Round & Cartelas (1–200)*\n"
        "• Tap 🎮 Play Bingo to launch the live game.\n"
        "• Select your stake (10, 20, 30, 50, or 100 ETB).\n"
        "• Pick 1 or up to 2 Cartelas (1–200) — typing a number jumps it to the top.\n"
        "• Tap a selected cartela again before the timer ends for an instant 100% refund!\n\n"
        "4️⃣ *Live B-I-N-G-O & 6 Winning Patterns*\n"
        "• Balls 1–75 are drawn every 2 sec; center ⭐ FREE is pre-marked (play Auto or Manual).\n"
        "• First card to complete any of these 6 patterns wins:\n"
        "  1. Horizontal Row\n"
        "  2. Vertical Column\n"
        "  3. Diagonal from Top-Right\n"
        "  4. Four Corners\n"
        "  5. Center Cross (+)\n"
        "  6. Diagonal from Top-Left\n\n"
        "5️⃣ *Fair Payouts & Commission*\n"
        "• Above 10 Cartelas (>10): 80% Winner Prize (Derash) / 20% Service Fee.\n"
        "• 10 or Fewer Cartelas (≤10): Instead of 20%, a small flat fee per cartela is deducted (the rest goes to the Winner):\n"
        "  - 10 ETB game → 2 ETB / cartela\n"
        "  - 20 ETB game → 2 ETB / cartela\n"
        "  - 30 ETB game → 3 ETB / cartela\n"
        "  - 50 ETB game → 4 ETB / cartela\n"
        "  - 100 ETB game → 6 ETB / cartela\n"
        "• Fair Stake-Cap Protection: For example, if you bet 50 ETB and the winner bet 20 ETB, only 20 ETB goes to the pot and 30 ETB is instantly refunded to your wallet!\n"
        "• Split Win: Multiple simultaneous winners share the prize; if all 75 balls finish with no winner, 100% is refunded.\n\n"
        f"6️⃣ *Withdraw, Transfer & Referral*\n"
        f"• 💸 Withdraw: From {int(MIN_WITHDRAW_ETB)} ETB to Telebirr (09...) or CBE (1000...).\n"
        "• 🔁 Transfer: Send balance to players via Telegram ID, phone, or @username.\n"
        f"• 👥 Invite Friends: Earn a +{int(REFERRAL_BONUS_ETB)} ETB bonus when your friend joins via your link!\n\n"
        f"👤 *24/7 Support:* {ADMIN_USERNAME}"
    )


def _send_deposit_bank_details(chat_id, flow: dict, bank: str):
    acct = PAYMENT_ACCOUNTS[bank]
    flow["data"] = {"bank": bank}
    flow["step"] = "deposit_enter_amount"
    icon = "🏦" if bank == "CBE" else "📱"
    tg_api_call("sendMessage", {
        "chat_id": chat_id,
        "text": (
            f"{icon} *{acct['bank']}*\n"
            f"Transfer to:\n"
            f"👆 `{acct['account_number']}` (tap to copy)\n"
            f"👤 Account Name: *{acct['account_name']}*\n\n"
            f"After sending, select or enter the *exact* amount you transferred (min {int(MIN_DEPOSIT_ETB)} ETB):"
        ),
        "parse_mode": "Markdown",
        "reply_markup": build_amount_presets_inline("dep_amt"),
    })


def _send_deposit_amount_confirmed(chat_id, flow: dict, amt: float):
    bank = flow["data"].get("bank", "Telebirr")
    flow["data"]["amount"] = amt
    flow["step"] = "deposit_await_proof"
    tg_api_call("sendMessage", {
        "chat_id": chat_id,
        "text": (
            f"✅ *{amt:.2f} ETB — {bank}*\n\n"
            f"👉 Send the *official receipt link* (full SMS) or a clear *receipt Screenshot / QR Code* below:\n"
            f"_(Note: Plain text without a receipt link or screenshot is not accepted.)_"
        ),
        "parse_mode": "Markdown",
        "reply_markup": build_cancel_inline(),
    })


def _dispatch_withdraw_to_admin_and_user(chat_id, tg_uid: str, user: dict, flow: dict, amt: float, lang: str, user_app_url: str):
    method = flow["data"].get("method", "Telebirr")
    raw_acct = (flow["data"].get("account") or "").strip()
    flow["step"] = None
    flow["data"] = {}

    if amt < MIN_WITHDRAW_ETB:
        tg_api_call("sendMessage", {
            "chat_id": chat_id,
            "text": f"❌ ዝቅተኛው የማውጣት መጠን {int(MIN_WITHDRAW_ETB)} ETB ነው።",
            "reply_markup": build_cancel_inline(),
        })
        return

    if user["wallet_balance"] < amt:
        tg_api_call("sendMessage", {
            "chat_id": chat_id,
            "text": "❌ በቂ ባላንስ የለህም",
            "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
        })
        return

    user["wallet_balance"] = round(user["wallet_balance"] - amt, 2)
    req_id = f"wd_{len(WITHDRAW_REQUESTS) + 1}_{int(time.time())}"
    record_history(tg_uid, f"WITHDRAW — {method}", -amt, f"Pending ({req_id})")
    WITHDRAW_REQUESTS.append({
        "id": req_id,
        "user_id": tg_uid,
        "user_name": user["name"] or tg_uid,
        "method": method,
        "amount": amt,
        "account_number": raw_acct,
        "full_name": user["name"] or tg_uid,
        "status": "pending",
    })

    # Detailed Pending message to customer with Method, Amount, Account, and User ID
    tg_api_call("sendMessage", {
        "chat_id": chat_id,
        "text": (
            f"⏳ *Pending*\n"
            f"• Method: *{method}*\n"
            f"• Amount: *{amt:.2f} ETB*\n"
            f"• Account: `{raw_acct}`\n"
            f"• User ID: `{tg_uid}`"
        ),
        "parse_mode": "Markdown",
        "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
    })

    # Immediately send to Admin (@ethio_keno_play_26) with Account, Name, Amount, Method, and Approve/Reject buttons
    admin_payload_text = (
        f"💸 Withdraw ({method})\n"
        f"• Amount: {amt:.2f} ETB\n"
        f"• Account & Name: {raw_acct}\n"
        f"• User: {user['name'] or tg_uid} (ID: {tg_uid})"
    )
    admin_markup = {
        "inline_keyboard": [
            [
                {"text": "✅ Approve", "callback_data": f"adm_wd_ok:{req_id}"},
                {"text": "❌ Reject", "callback_data": f"adm_wd_no:{req_id}"},
            ]
        ]
    }

    def _send_admin_now():
        delivered = False
        for adm_target in _get_admin_targets():
            res_adm = tg_api_call("sendMessage", {
                "chat_id": adm_target,
                "text": admin_payload_text,
                "reply_markup": admin_markup,
            })
            if isinstance(res_adm, dict) and res_adm.get("ok"):
                delivered = True
        if not delivered and ADMIN_USERNAME:
            info_chat = tg_api_call("getChat", {"chat_id": ADMIN_USERNAME})
            if isinstance(info_chat, dict) and info_chat.get("ok"):
                resolved_id = (info_chat.get("result") or {}).get("id")
                if resolved_id:
                    ADMIN_CHAT_IDS.add(resolved_id)
                    tg_api_call("sendMessage", {
                        "chat_id": resolved_id,
                        "text": admin_payload_text,
                        "reply_markup": admin_markup,
                    })

    _send_admin_now()


def _send_withdraw_bank_selected(chat_id, user: dict, flow: dict, method: str):
    flow["data"] = {"method": method}
    flow["step"] = "withdraw_enter_account"
    acct_prompt = (
        f"📱 የ*ቴሌብር* ስልክ ቁጥር (09...) እና ሙሉ ስም ያስገቡ (ለምሳሌ: `0944123180 - ሙሉ ስም`):"
        if method == "Telebirr"
        else f"🏦 የ*ንግድ ባንክ (CBE)* አካውንት ቁጥር (1000...) እና ሙሉ ስም ያስገቡ (ለምሳሌ: `1000... - ሙሉ ስም`):"
    )
    tg_api_call("sendMessage", {
        "chat_id": chat_id,
        "text": f"✅ የተመረጠው አማራጭ: *{method}*\n\n{acct_prompt}",
        "parse_mode": "Markdown",
        "reply_markup": build_cancel_inline(),
    })


def _send_withdraw_amount_selected(chat_id, tg_uid: str, user: dict, flow: dict, amt: float, lang: str, user_app_url: str):
    _dispatch_withdraw_to_admin_and_user(chat_id, tg_uid, user, flow, amt, lang, user_app_url)


def _send_invite_card(chat_id, tg_uid: str, user: dict):
    bot_handle = _get_bot_handle()
    safe_uid = "".join(ch for ch in str(tg_uid) if ch.isalnum() or ch == "_")
    clean_bot = _clean_tg_handle(bot_handle)
    if not clean_bot or clean_bot.upper() == "BOT_USERNAME":
        clean_bot = "ethio_keno_play_26_bot"
    link = f"https://t.me/{clean_bot}?start=inv_{safe_uid}"
    invited_list = user.get("invited_users") or []
    total_invited = len(invited_list)
    earned_etb = total_invited * REFERRAL_BONUS_ETB

    share_text = urllib.parse.quote(
        f"🎮 ወደ Ethio-Bingo ይግቡ! በዚህ ሊንክ ተመዝግበው ይጫወቱ እና ቦነስ ያግኙ 👇\n{link}"
    )
    share_url = f"https://t.me/share/url?url={urllib.parse.quote(link)}&text={share_text}"

    guide_msg = (
        f"👥 Invite Friend (ጓደኛ ይጋብዙ)\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🎁 ጓደኛዎ በሊንክዎ ገብቶ ሲመዘገብ +{int(REFERRAL_BONUS_ETB)} ETB ቦነስ ያገኛሉ!\n"
        f"👥 የተጋበዙ: {total_invited} | 💰 የተገኘ ቦነስ: {earned_etb:.2f} ETB\n\n"
        f"🔗 የእርስዎ ኢንቫይት ሊንክ:\n{link}"
    )
    res = tg_api_call("sendMessage", {
        "chat_id": chat_id,
        "text": guide_msg,
        "disable_web_page_preview": True,
        "reply_markup": {
            "inline_keyboard": [
                [{"text": "📤 Share to Friend / Group", "url": share_url}],
                [{"text": "🔗 Open Bot Invite Link", "url": link}],
                [{"text": "🏠 Main Menu", "callback_data": "main_menu"}],
            ]
        },
    })
    if not (isinstance(res, dict) and res.get("ok")):
        tg_api_call("sendMessage", {
            "chat_id": chat_id,
            "text": guide_msg,
        })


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
        f"2️⃣ ዲፖዚት: ዝቅተኛ {int(MIN_DEPOSIT_ETB)} ETB በቴሌብር ወይም በንግድ ባንክ (CBE) ያስገቡ።\n"
        f"3️⃣ ካርቴላ: በመረጡት መደብ (10, 20, 30, 50, ወይም 100 ETB) ከ1–200 እስከ 2 ካርቴላ መምረጥ ይችላሉ።\n"
        f"4️⃣ ማሸነፊያ ቅርጾች (6 አይነት): አግድም መስመር፣ ቋሚ መስመር፣ ሰያፍ (ሁለቱም)፣ አራቱ ማዕዘኖች፣ መሃል መስቀል (+)።\n"
        f"5️⃣ ሽልማት: ከ10 በላይ ካርቴላ 80% ለአሸናፊ / 20% አገልግሎት ክፍያ፤ ከ10 እና በታች ከሆነ አነስተኛ የካርቴላ ክፍያ ተቀንሶ ቀሪው ለአሸናፊ ይሰጣል።\n"
        f"6️⃣ ዊዝድሮ: ከ{int(MIN_WITHDRAW_ETB)} ETB ጀምሮ።"
    )
    res = tg_api_call("sendMessage", {
        "chat_id": chat_id,
        "text": supporter_msg,
        "reply_markup": {
            "inline_keyboard": [
                [{"text": f"💬 Contact {supporter_handle}", "url": f"https://t.me/{clean_handle}"}],
                [{"text": "🏠 Main Menu", "callback_data": "main_menu"}],
            ]
        },
    })
    if not (isinstance(res, dict) and res.get("ok")):
        tg_api_call("sendMessage", {
            "chat_id": chat_id,
            "text": supporter_msg,
        })


def handle_telegram_update(update: dict):
    # 1. Handle Inline Button Callbacks
    cb = update.get("callback_query")
    if cb:
        cb_id = cb.get("id")
        cb_data = str(cb.get("data") or "")
        cb_msg = cb.get("message") or {}
        chat_id = (cb_msg.get("chat") or {}).get("id")
        from_user = cb.get("from") or {}
        tg_uid = str(from_user.get("id") or chat_id or "tg_user")
        tg_username = (from_user.get("username") or "").strip()
        full_name = " ".join([p for p in [from_user.get("first_name"), from_user.get("last_name")] if p]) or tg_username or "Telegram User"

        _record_admin_chat_if_match(chat_id, tg_uid, tg_username)
        user = get_user(tg_uid, full_name, tg_username)
        lang = CURRENT_LANG.get("code", "am")
        user_app_url = _user_webapp_url(tg_uid)
        flow = _get_flow(tg_uid)

        if cb_id:
            tg_api_call("answerCallbackQuery", {"callback_query_id": cb_id})

        if cb_data == "cancel_action":
            flow["step"] = None
            flow["data"] = {}
            tg_api_call("sendMessage", {
                "chat_id": chat_id,
                "text": "🛑 Action cancelled. Returned to main menu.",
                "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
            })
            return

        if cb_data == "main_menu":
            flow["step"] = None
            flow["data"] = {}
            tg_api_call("sendMessage", {
                "chat_id": chat_id,
                "text": f"🏠 Main Menu — Balance: *{user['wallet_balance']:.2f} ETB*",
                "parse_mode": "Markdown",
                "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
            })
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
                tg_api_call("sendMessage", {
                    "chat_id": chat_id,
                    "text": f"✍️ Enter the exact deposit amount in ETB (min {int(MIN_DEPOSIT_ETB)} ETB):",
                    "reply_markup": build_cancel_inline(),
                })
            else:
                _send_deposit_amount_confirmed(chat_id, flow, float(val))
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
                tg_api_call("sendMessage", {
                    "chat_id": chat_id,
                    "text": f"✍️ Enter withdrawal amount in ETB (min {int(MIN_WITHDRAW_ETB)} ETB):",
                    "reply_markup": build_cancel_inline(),
                })
            else:
                _send_withdraw_amount_selected(chat_id, tg_uid, user, flow, float(val), lang, user_app_url)
            return

        if cb_data.startswith("set_lang:"):
            chosen = cb_data.split(":", 1)[1]
            if chosen in ("am", "sid", "en", "om", "ti"):
                CURRENT_LANG["code"] = chosen
                flow["step"] = None
                lang_names = {"am": "አማርኛ", "sid": "Sidaama (ሲዳምኛ)", "en": "English", "om": "Afaan Oromoo", "ti": "ትግርኛ"}
                tg_api_call("sendMessage", {
                    "chat_id": chat_id,
                    "text": f"🌐 Language updated: *{lang_names[chosen]}*",
                    "parse_mode": "Markdown",
                    "reply_markup": build_tg_reply_keyboard(chosen, _user_webapp_url(tg_uid)),
                })
            return

        if cb_data.startswith("adm_wd_ok:"):
            if not _is_admin_user(tg_uid, tg_username):
                tg_api_call("sendMessage", {
                    "chat_id": chat_id,
                    "text": f"⛔ ይህንን ማጽደቅ የሚችለው {ADMIN_USERNAME} ብቻ ነው።",
                })
                return
            req_id = cb_data.split(":", 1)[1]
            target_req = next((r for r in WITHDRAW_REQUESTS if r["id"] == req_id), None)
            if not target_req:
                tg_api_call("editMessageText", {
                    "chat_id": chat_id,
                    "message_id": cb_msg.get("message_id"),
                    "text": "⚠️ Withdrawal request not found or server restarted.",
                })
                return
            if target_req["status"] != "pending":
                tg_api_call("editMessageText", {
                    "chat_id": chat_id,
                    "message_id": cb_msg.get("message_id"),
                    "text": f"ℹ️ Request `{req_id}` already {target_req['status'].upper()}.",
                    "parse_mode": "Markdown",
                })
                return
            target_req["status"] = "approved"
            record_history(
                target_req["user_id"],
                f"WITHDRAW — {target_req['method']} (Complete)",
                0.0,
                f"{target_req['amount']:.2f} ETB Complete",
            )
            # Update Admin's message
            tg_api_call("editMessageText", {
                "chat_id": chat_id,
                "message_id": cb_msg.get("message_id"),
                "text": (
                    f"✅ *COMPLETED & APPROVED*\n"
                    f"• Amount: `{target_req['amount']:.2f} ETB`\n"
                    f"• Method: `{target_req['method']}`\n"
                    f"• Account: `{target_req['account_number']}`\n"
                    f"• Player: {target_req['user_name']}"
                ),
                "parse_mode": "Markdown",
            })
            # Notify Customer automatically: Complete with details
            cust_uid = str(target_req["user_id"])
            tg_api_call("sendMessage", {
                "chat_id": int(cust_uid) if cust_uid.isdigit() else cust_uid,
                "text": (
                    f"✅ *Complete*\n"
                    f"• Method: *{target_req['method']}*\n"
                    f"• Amount: *{target_req['amount']:.2f} ETB*\n"
                    f"• Account: `{target_req['account_number']}`\n"
                    f"• User ID: `{cust_uid}`"
                ),
                "parse_mode": "Markdown",
            })
            return

        if cb_data.startswith("adm_wd_no:"):
            if not _is_admin_user(tg_uid, tg_username):
                tg_api_call("sendMessage", {
                    "chat_id": chat_id,
                    "text": f"⛔ ይህንን ማስተዳደር የሚችለው {ADMIN_USERNAME} ብቻ ነው።",
                })
                return
            req_id = cb_data.split(":", 1)[1]
            target_req = next((r for r in WITHDRAW_REQUESTS if r["id"] == req_id), None)
            if not target_req or target_req["status"] != "pending":
                return
            target_req["status"] = "rejected"
            u = get_user(target_req["user_id"])
            u["wallet_balance"] = round(u["wallet_balance"] + target_req["amount"], 2)
            record_history(
                target_req["user_id"],
                f"WITHDRAW — {target_req['method']} (Rejected)",
                target_req["amount"],
                "Rejected (Refunded)",
            )
            tg_api_call("editMessageText", {
                "chat_id": chat_id,
                "message_id": cb_msg.get("message_id"),
                "text": f"❌ *REJECTED & REFUNDED* (`{req_id}`) — {target_req['amount']:.2f} ETB returned to {target_req['user_name']}.",
                "parse_mode": "Markdown",
            })
            cust_uid = str(target_req["user_id"])
            tg_api_call("sendMessage", {
                "chat_id": int(cust_uid) if cust_uid.isdigit() else cust_uid,
                "text": (
                    f"❌ *Withdrawal Rejected*\n"
                    f"• Amount: *{target_req['amount']:.2f} ETB* ({target_req['method']})\n"
                    f"ገንዘብዎ ({target_req['amount']:.2f} ETB) ወደ ባላንስዎ ተመልሷል።"
                ),
                "parse_mode": "Markdown",
            })
            return

    # 2. Handle Regular Messages, Photos, Contacts
    msg = update.get("message") or update.get("edited_message")
    if not msg:
        return
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    from_user = msg.get("from") or {}
    tg_uid = str(from_user.get("id") or chat_id or "tg_user")
    tg_username = (from_user.get("username") or "").strip()
    full_name = " ".join([p for p in [from_user.get("first_name"), from_user.get("last_name")] if p]) or tg_username or "Telegram User"

    _record_admin_chat_if_match(chat_id, tg_uid, tg_username)
    user = get_user(tg_uid, full_name, tg_username)
    lang = CURRENT_LANG.get("code", "am")
    user_app_url = _user_webapp_url(tg_uid)
    flow = _get_flow(tg_uid)

    if msg.get("contact"):
        contact = msg.get("contact") or {}
        phone = str(contact.get("phone_number") or "").strip()
        c_name = " ".join([p for p in [contact.get("first_name"), contact.get("last_name")] if p]) or full_name
        user["started"] = True
        if user.get("registered"):
            tg_api_call("sendMessage", {
                "chat_id": chat_id,
                "text": f"ቀደም ብለው ተመዝግበዋል {user['name'] or c_name}። ባላንስ: {user['wallet_balance']:.2f} ETB",
                "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
            })
            return
        user["registered"] = True
        user["name"] = c_name
        if phone:
            user["phone"] = phone
        bonus_msg = ""
        if not user.get("welcome_bonus_claimed"):
            user["welcome_bonus_claimed"] = True
            user["wallet_balance"] = round(user["wallet_balance"] + WELCOME_BONUS_ETB, 2)
            record_history(tg_uid, "Welcome Bonus (+10 ETB)", WELCOME_BONUS_ETB, "One-time welcome bonus on registration")
            bonus_msg = f"\n🎁 +{WELCOME_BONUS_ETB:.0f} ETB Welcome Bonus!"

        inviter_id = user.get("invited_by")
        if inviter_id and inviter_id != tg_uid and not user.get("referral_bonus_given"):
            inviter = get_user(inviter_id)
            user["referral_bonus_given"] = True
            inviter["wallet_balance"] = round(inviter["wallet_balance"] + REFERRAL_BONUS_ETB, 2)
            inviter.setdefault("invited_users", []).append({"user_id": tg_uid, "name": c_name, "time": time.strftime("%Y-%m-%d %H:%M")})
            record_history(inviter_id, f"Invite Bonus ({c_name})", REFERRAL_BONUS_ETB, f"Verified friend {tg_uid}")
            tg_api_call("sendMessage", {
                "chat_id": int(inviter_id) if inviter_id.isdigit() else inviter_id,
                "text": f"🎉 ጓደኛዎ {c_name} በኢንቫይት ሊንክዎ ተመዝግቧል! +{REFERRAL_BONUS_ETB:.0f} ETB ቦነስ ተጨምሮልዎታል።",
            })

        tg_api_call("sendMessage", {
            "chat_id": chat_id,
            "text": f"እንኳን ደህና መጡ {c_name}! ተመዝግበዋል!{bonus_msg}\nከታች ባሉት አዝራሮች ይጠቀሙ፦",
            "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
        })
        return

    text = (msg.get("text") or "").strip()
    if text.startswith("/start"):
        user["started"] = True
        flow["step"] = None
        flow["data"] = {}
        parts = text.split(maxsplit=1)
        if len(parts) > 1 and (parts[1].startswith("inv_") or parts[1].startswith("ref_")) and not user.get("registered"):
            inviter_id = parts[1][4:].strip()
            if inviter_id and inviter_id != tg_uid and not user.get("invited_by"):
                get_user(inviter_id)
                user["invited_by"] = inviter_id
                user.setdefault("invite_tracked_notified", False)
        if not user.get("registered"):
            tg_api_call("sendMessage", {
                "chat_id": chat_id,
                "text": (
                    "🎉 እንኳን ደህና መጡ ወደ Ethio-Bingo! (Welcome!)\n"
                    "━━━━━━━━━━━━━━━━━━━━\n"
                    f"✨ በፍጥነት ይጫወቱ፣ ያሸንፉ እና ሽልማት ያግኙ!\n"
                    f"🎁 ሲመዘገቡ አንድ ጊዜ +{int(WELCOME_BONUS_ETB)} ETB ቦነስ ያገኛሉ።\n\n"
                    "ለመመዝገብ ከታች ያለውን 📱 Share Contact አዝራር ይንኩ፦"
                ),
                "reply_markup": build_tg_contact_keyboard(),
            })
        else:
            tg_api_call("sendMessage", {
                "chat_id": chat_id,
                "text": (
                    f"🎉 እንኳን ደህና መጡ {user['name']}! (Welcome!)\n"
                    f"💰 ባላንስ: {user['wallet_balance']:.2f} ETB\n\n"
                    "ከታች ባሉት አዝራሮች ይቀጥሉ፦"
                ),
                "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
            })
        return

    if not user.get("registered"):
        tg_api_call("sendMessage", {
            "chat_id": chat_id,
            "text": "መጀመሪያ 📱 Share Contact በመንካት ይመዝገቡ።",
            "reply_markup": build_tg_contact_keyboard(),
        })
        return

    if text == "❌ Cancel":
        flow["step"] = None
        flow["data"] = {}
        tg_api_call("sendMessage", {
            "chat_id": chat_id,
            "text": "🛑 Action cancelled. Returned to main menu.",
            "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
        })
        return

    # Main menu button commands (always override any pending step so switching menus is seamless)
    low = text.lower()
    if "balance" in low or "ባላንስ" in low:
        flow["step"] = None
        flow["data"] = {}
        tg_api_call("sendMessage", {
            "chat_id": chat_id,
            "text": f"💰 Available Balance: *{user['wallet_balance']:.2f} ETB*",
            "parse_mode": "Markdown",
            "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
        })
        return
    elif "deposit" in low or "ዲፖዚት" in low:
        flow["step"] = "deposit_choose_bank"
        flow["data"] = {}
        tg_api_call("sendMessage", {
            "chat_id": chat_id,
            "text": "💳 *Deposit Funds*\nSelect a payment method:",
            "parse_mode": "Markdown",
            "reply_markup": build_deposit_method_inline(),
        })
        return
    elif "withdraw" in low or "ዊዝድሮ" in low:
        flow["step"] = "withdraw_choose_bank"
        flow["data"] = {}
        tg_api_call("sendMessage", {
            "chat_id": chat_id,
            "text": "💸 *Withdraw Funds*\nChoose your payout method:",
            "parse_mode": "Markdown",
            "reply_markup": build_withdraw_method_inline(),
        })
        return
    elif "transfer" in low or "ትራንስፈር" in low:
        flow["step"] = "transfer_enter_recipient"
        flow["data"] = {}
        tg_api_call("sendMessage", {
            "chat_id": chat_id,
            "text": "🔁 *P2P Transfer*\nEnter recipient phone number or @username:",
            "parse_mode": "Markdown",
            "reply_markup": build_cancel_inline(),
        })
        return
    elif "history" in low or "ታሪክ" in low:
        flow["step"] = None
        flow["data"] = {}
        hist = user.get("history") or []
        if not hist:
            htxt = "📜 *Recent 10 Transactions*\nNo transactions yet."
        else:
            lines = []
            for h in reversed(hist[-10:]):
                sign = "+" if h["amount_delta"] >= 0 else ""
                status_icon = "❌" if "reject" in (h.get("note") or "").lower() else "✅"
                dt_short = (h.get("time") or "")[:10]
                lines.append(f"• {h['title'].upper()} — {sign}{h['amount_delta']:.2f} ETB {status_icon} ({dt_short})")
            htxt = "📜 *Recent 10 Transactions*\n" + "\n".join(lines)
        tg_api_call("sendMessage", {
            "chat_id": chat_id,
            "text": htxt,
            "parse_mode": "Markdown",
            "reply_markup": build_main_menu_inline(),
        })
        return
    elif any(k in low for k in ("invite", "ጋብዝ", "👥", "/invite")):
        flow["step"] = None
        flow["data"] = {}
        _send_invite_card(chat_id, tg_uid, user)
        return
    elif any(k in low for k in ("language", "ቋንቋ", "🌐", "/language")):
        flow["step"] = "choose_language"
        flow["data"] = {}
        tg_api_call("sendMessage", {
            "chat_id": chat_id,
            "text": "🌐 *Choose Language / ቋንቋ ይምረጡ*\nPlease select your preferred language below:",
            "parse_mode": "Markdown",
            "reply_markup": build_language_inline(lang),
        })
        return
    elif text.startswith("/post ") or low.startswith("post:") or text.startswith("ፖስት:"):
        if not _is_admin_user(tg_uid, tg_username):
            tg_api_call("sendMessage", {
                "chat_id": chat_id,
                "text": f"⛔ ፖስት ማድረግ የሚችለው የአድሚኑ አካውንት ({ADMIN_USERNAME}) ብቻ ነው።",
                "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
            })
            return
        post_body = text.split(":", 1)[1].strip() if ":" in text else text.split(maxsplit=1)[1].strip()
        if not post_body:
            tg_api_call("sendMessage", {
                "chat_id": chat_id,
                "text": f"⚠️ እባክዎ የሚላከውን ፖስት ጽሁፍ ያስገቡ (ለምሳሌ: `/post ...`)።",
                "parse_mode": "Markdown",
                "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
            })
            return
        sent_count = 0
        for uid, u in list(USERS.items()):
            if not str(uid).isdigit():
                continue
            if not u.get("started"):
                continue
            res_p = tg_api_call("sendMessage", {
                "chat_id": int(uid),
                "text": post_body,
                "reply_markup": build_tg_reply_keyboard(lang, _user_webapp_url(str(uid))),
            })
            if isinstance(res_p, dict) and res_p.get("ok"):
                sent_count += 1
        tg_api_call("sendMessage", {
            "chat_id": chat_id,
            "text": f"✅ ፖስቱ በ {ADMIN_USERNAME} ተልኳል ({sent_count} ተጠቃሚዎች ደርሷቸዋል)።",
            "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
        })
        return
    elif any(k in low for k in ("help", "rules", "rule", "supporter", "ህግ", "🆘", "🛡️", "/help", "/rules")):
        flow["step"] = None
        flow["data"] = {}
        _send_supporter_team_and_rule(chat_id)
        return

    # Handle multi-step conversational inputs
    step = flow.get("step")
    if step == "deposit_choose_bank":
        low_b = text.lower()
        if "telebirr" in low_b or "ቴሌብር" in low_b:
            _send_deposit_bank_details(chat_id, flow, "Telebirr")
        elif "cbe" in low_b or "ንግድ" in low_b or "ባንክ" in low_b:
            _send_deposit_bank_details(chat_id, flow, "CBE")
        else:
            tg_api_call("sendMessage", {
                "chat_id": chat_id,
                "text": "Please select *Telebirr* or *CBE (Bank)*:",
                "parse_mode": "Markdown",
                "reply_markup": build_deposit_method_inline(),
            })
        return

    if step == "deposit_enter_amount":
        cleaned_num_txt = text.replace(",", "").replace("etb", "").replace("ETB", "").replace("ብር", "").strip()
        try:
            amt = float(cleaned_num_txt)
        except Exception:
            tg_api_call("sendMessage", {
                "chat_id": chat_id,
                "text": f"Please select or enter a valid deposit amount (min {int(MIN_DEPOSIT_ETB)} ETB):",
                "reply_markup": build_amount_presets_inline("dep_amt"),
            })
            return
        if amt < MIN_DEPOSIT_ETB:
            tg_api_call("sendMessage", {
                "chat_id": chat_id,
                "text": f"❌ Minimum deposit is {int(MIN_DEPOSIT_ETB)} ETB. Please enter {int(MIN_DEPOSIT_ETB)} ETB or more:",
                "reply_markup": build_cancel_inline(),
            })
            return
        _send_deposit_amount_confirmed(chat_id, flow, amt)
        return

    if step == "deposit_await_proof":
        bank = flow["data"].get("bank", "Telebirr")
        amt = float(flow["data"].get("amount") or MIN_DEPOSIT_ETB)
        photos = msg.get("photo") or []
        doc = msg.get("document") or {}
        screenshot_name = ""
        screenshot_digest = ""
        if photos:
            best_photo = photos[-1]
            fid = str(best_photo.get("file_id") or best_photo.get("file_unique_id") or "")
            uid_part = str(best_photo.get("file_unique_id") or fid)
            screenshot_name = f"photo_{uid_part}.jpg"
            screenshot_digest = hashlib.sha256(uid_part.encode("utf-8")).hexdigest()
        elif doc:
            fname = str(doc.get("file_name") or "receipt.jpg")
            fid = str(doc.get("file_unique_id") or doc.get("file_id") or fname)
            screenshot_name = f"doc_{fid}_{fname}"
            screenshot_digest = hashlib.sha256(fid.encode("utf-8")).hexdigest()

        receipt_text = (text or msg.get("caption") or "").strip()
        ok, info = verify_deposit_proof(
            bank=bank,
            receipt_text=receipt_text,
            screenshot_name=screenshot_name,
            screenshot_digest=screenshot_digest,
            receipt_date=time.strftime("%Y-%m-%d"),
            receipt_time=time.strftime("%H:%M"),
            recipient_name="",
            qr_payload=receipt_text,
            amount=amt,
        )
        flow["step"] = None
        flow["data"] = {}
        if not ok:
            tg_api_call("sendMessage", {
                "chat_id": chat_id,
                "text": f"❌ Deposit failed: {info}",
                "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
            })
            return

        VERIFIED_RECEIPTS[info] = {
            "user_id": tg_uid,
            "bank": bank,
            "amount": amt,
            "date": time.strftime("%Y-%m-%d"),
            "verified_at": time.time(),
        }
        user["wallet_balance"] = round(user["wallet_balance"] + amt, 2)
        record_history(tg_uid, f"DEPOSIT — {bank}", amt, info)
        tg_api_call("sendMessage", {
            "chat_id": chat_id,
            "text": f"✅ Receipt Verified! *+{amt:.2f} ETB* added to your balance.\n💰 New Balance: *{user['wallet_balance']:.2f} ETB*",
            "parse_mode": "Markdown",
            "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
        })
        return

    if step == "withdraw_choose_bank":
        low_b = text.lower()
        if "telebirr" in low_b or "ቴሌብር" in low_b:
            _send_withdraw_bank_selected(chat_id, user, flow, "Telebirr")
        elif "cbe" in low_b or "ንግድ" in low_b or "ባንክ" in low_b:
            _send_withdraw_bank_selected(chat_id, user, flow, "CBE")
        else:
            tg_api_call("sendMessage", {
                "chat_id": chat_id,
                "text": "Please choose *Telebirr* or *CBE*:",
                "parse_mode": "Markdown",
                "reply_markup": build_withdraw_method_inline(),
            })
        return

    if step == "withdraw_enter_account":
        raw_acct = text.strip()
        if not raw_acct:
            tg_api_call("sendMessage", {
                "chat_id": chat_id,
                "text": "እባክዎ የአካውንት ቁጥር እና ሙሉ ስም ያስገቡ:",
                "reply_markup": build_cancel_inline(),
            })
            return
        flow["data"]["account"] = raw_acct
        flow["step"] = "withdraw_enter_amount"
        tg_api_call("sendMessage", {
            "chat_id": chat_id,
            "text": (
                f"✅ አካውንት ተመዝግቧል: `{raw_acct}`\n"
                f"💰 ያለዎት ባላንስ: *{user['wallet_balance']:.2f} ETB*\n\n"
                f"ማውጣት የሚፈልጉትን ባላንስ (መጠን) ይምረጡ ወይም ይጻፉ (ዝቅተኛ {int(MIN_WITHDRAW_ETB)} ETB):"
            ),
            "parse_mode": "Markdown",
            "reply_markup": build_amount_presets_inline("wd_amt"),
        })
        return

    if step == "withdraw_enter_amount":
        cleaned_num_txt = text.replace(",", "").replace("etb", "").replace("ETB", "").replace("ብር", "").strip()
        try:
            amt = float(cleaned_num_txt)
        except Exception:
            tg_api_call("sendMessage", {
                "chat_id": chat_id,
                "text": "እባክዎ ትክክለኛ የገንዘብ መጠን ያስገቡ:",
                "reply_markup": build_cancel_inline(),
            })
            return
        _send_withdraw_amount_selected(chat_id, tg_uid, user, flow, amt, lang, user_app_url)
        return

    if step == "transfer_enter_recipient":
        target_raw = text.strip()
        clean_num = target_raw.replace(" ", "").replace("-", "").lstrip("+")
        is_valid_phone = clean_num.isdigit() and len(clean_num) >= 9
        is_valid_username = target_raw.startswith("@") and len(target_raw) >= 2 and all(ch.isalnum() or ch == "_" for ch in target_raw[1:])
        if not (is_valid_phone or is_valid_username):
            tg_api_call("sendMessage", {
                "chat_id": chat_id,
                "text": "❌ Transfer is only allowed via phone number (e.g. `09...`) or `@username`. Please enter a valid recipient:",
                "parse_mode": "Markdown",
                "reply_markup": build_cancel_inline(),
            })
            return
        flow["data"] = {"recipient": target_raw}
        flow["step"] = "transfer_enter_amount"
        tg_api_call("sendMessage", {
            "chat_id": chat_id,
            "text": f"Recipient: `{target_raw}`\n💰 Available: *{user['wallet_balance']:.2f} ETB*\nEnter amount to transfer:",
            "parse_mode": "Markdown",
            "reply_markup": build_cancel_inline(),
        })
        return

    if step == "transfer_enter_amount":
        try:
            amt = float(text.replace(",", "").strip())
        except Exception:
            tg_api_call("sendMessage", {
                "chat_id": chat_id,
                "text": "Please enter a valid amount in ETB:",
                "reply_markup": build_cancel_inline(),
            })
            return
        target_raw = flow["data"].get("recipient", "")
        flow["step"] = None
        flow["data"] = {}
        if amt <= 0 or user["wallet_balance"] < amt:
            tg_api_call("sendMessage", {
                "chat_id": chat_id,
                "text": f"❌ Insufficient balance! Available: *{user['wallet_balance']:.2f} ETB* (በቂ ባላንስ የለህም)",
                "parse_mode": "Markdown",
                "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
            })
            return
        receiver = find_user_by_phone_or_username(target_raw)
        if not receiver:
            clean_p = target_raw.replace(" ", "").replace("-", "")
            if clean_p.lstrip("+").isdigit():
                rec_id = f"u_{clean_p[-6:]}"
                receiver = get_user(rec_id, clean_p)
                receiver["phone"] = clean_p
            else:
                clean_u = target_raw.lstrip("@").lower()
                rec_id = f"u_{clean_u}"
                receiver = get_user(rec_id, f"@{clean_u}", clean_u)

        user["wallet_balance"] = round(user["wallet_balance"] - amt, 2)
        receiver["wallet_balance"] = round(receiver["wallet_balance"] + amt, 2)
        record_history(tg_uid, f"TRANSFER → {target_raw}", -amt)
        record_history(receiver["user_id"], f"TRANSFER ← {user['name'] or tg_uid}", amt)
        tg_api_call("sendMessage", {
            "chat_id": chat_id,
            "text": f"✅ Transferred *{amt:.2f} ETB* to `{target_raw}`.\n💰 New Balance: *{user['wallet_balance']:.2f} ETB*",
            "parse_mode": "Markdown",
            "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
        })
        return

    tg_api_call("sendMessage", {
        "chat_id": chat_id,
        "text": "Select an option from the menu below:",
        "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
    })


@app.route("/api/tts")
def api_tts():
    text = (request.args.get("text") or "").strip()
    if not text:
        return ("", 400)
    text = text[:160]
    q = urllib.parse.quote(text)
    tts_urls = [
        f"https://translate.google.com/translate_tts?ie=UTF-8&client=tw-ob&tl=am&q={q}",
        f"https://translate.googleapis.com/translate_tts?client=gtx&ie=UTF-8&tl=am&q={q}",
    ]
    import urllib.request
    from flask import Response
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
                    return Response(audio_bytes, mimetype="audio/mpeg", headers={"Cache-Control": "public, max-age=86400"})
        except Exception:
            continue
    return ("TTS unavailable", 503)


@app.route("/webhook/telegram", methods=["POST"])
def webhook_telegram():
    payload = request.get_json(force=True) or {}
    handle_telegram_update(payload)
    return jsonify({"ok": True})


@app.route("/set_webhook", methods=["GET", "POST"])
def set_webhook():
    if not BOT_TOKEN:
        return jsonify({
            "ok": False,
            "error": "BOT_TOKEN environment variable is not set on Render.",
        }), 400
    base_url = (WEBAPP_URL or request.url_root.rstrip("/")).replace("http://", "https://")
    webhook_url = f"{base_url}/webhook/telegram"
    res = tg_api_call("setWebhook", {
        "url": webhook_url,
        "drop_pending_updates": False,
    })
    return jsonify({
        "ok": bool(res and res.get("ok")),
        "webhook_url": webhook_url,
        "telegram_response": res,
    })


@app.route("/bot_status", methods=["GET"])
def bot_status():
    info = tg_api_call("getWebhookInfo", {}) if BOT_TOKEN else None
    me = tg_api_call("getMe", {}) if BOT_TOKEN else None
    return jsonify({
        "ok": True,
        "bot_token_set": bool(BOT_TOKEN),
        "webapp_url": WEBAPP_URL,
        "bot_info": me,
        "webhook_info": info,
    })


@app.route("/")
def index():
    return render_template_string(HTML_TEMPLATE)


@app.route("/api/bot_start", methods=["POST"])
def api_bot_start():
    data = request.get_json(force=True)
    user_id = str(data.get("user_id", "user_demo")).strip() or "user_demo"
    user = get_user(user_id)
    user["started"] = True
    return jsonify({"ok": True, "started": True, "registered": bool(user.get("registered"))})


@app.route("/api/register_contact", methods=["POST"])
def api_register_contact():
    data = request.get_json(force=True)
    user_id = str(data.get("user_id", "user_demo")).strip() or "user_demo"
    name = str(data.get("name", "Telegram User")).strip() or "Telegram User"
    phone = str(data.get("phone", "")).strip()

    user = get_user(user_id)
    if not user.get("started"):
        user["started"] = True

    if user.get("registered"):
        return jsonify({
            "ok": True,
            "already_registered": True,
            "wallet_balance": user["wallet_balance"],
            "message": f"ቀደም ብለው ተመዝግበዋል። ቦነስ አንድ ጊዜ ብቻ ነው የሚሰጠው። (ባላንስ: {user['wallet_balance']:.2f} ETB)",
        })

    user["name"] = name
    if phone:
        user["phone"] = phone
    user["registered"] = True

    bonus_text = ""
    if not user.get("welcome_bonus_claimed"):
        user["welcome_bonus_claimed"] = True
        user["wallet_balance"] = round(user["wallet_balance"] + WELCOME_BONUS_ETB, 2)
        record_history(user_id, "Welcome Bonus (+10 ETB)", WELCOME_BONUS_ETB, "One-time welcome bonus on first registration")
        bonus_text = f" የመጀመሪያ ጊዜ ምዝገባ ስለሆነ አንድ ጊዜ ብቻ +{WELCOME_BONUS_ETB:.0f} ETB ተሰጥቶዎታል።"

    return jsonify({
        "ok": True,
        "wallet_balance": user["wallet_balance"],
        "message": f"ተመዝግበዋል!{bonus_text}",
    })


@app.route("/api/set_language", methods=["POST"])
def api_set_language():
    data = request.get_json(force=True)
    lang = data.get("lang", "am")
    if lang in ("am", "sid", "ti", "en", "om"):
        CURRENT_LANG["code"] = lang
    return jsonify({"ok": True, "lang": CURRENT_LANG["code"]})


@app.route("/api/state")
def api_state():
    seconds_left = sync_all_rooms_to_clock()
    room = get_current_bingo_room()
    gross_pool, net_pool, cartela_count = calculate_room_prize(room)
    room["total_pot"] = gross_pool
    room["net_prize_pool"] = net_pool

    taken_boards = {
        str(cid): CARTELAS[int(cid)]
        for cid in room["taken_cartelas"].keys()
    }

    return jsonify({
        "lang": CURRENT_LANG["code"],
        "admin_username": ADMIN_USERNAME,
        "bot_username": BOT_USERNAME,
        "payment_accounts": PAYMENT_ACCOUNTS,
        "support_messages": SUPPORT_MESSAGES,
        "users": USERS,
        "withdraw_requests": WITHDRAW_REQUESTS,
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
    })


@app.route("/api/support/send", methods=["POST"])
def api_support_send():
    data = request.get_json(force=True)
    user_id = data.get("user_id", "user_demo")
    u = get_user(user_id)
    msg = str(data.get("message", "")).strip()
    if not msg:
        return jsonify({"ok": False, "message": "!"})
    SUPPORT_MESSAGES.append({
        "user_id": user_id,
        "user_name": u["name"] or user_id,
        "admin": ADMIN_USERNAME,
        "message": msg,
        "time": time.strftime("%H:%M:%S"),
    })
    return jsonify({"ok": True, "message": f"{ADMIN_USERNAME}"})


@app.route("/api/bingo/set_bet", methods=["POST"])
def api_bingo_set_bet():
    data = request.get_json(force=True)
    bet = float(data.get("bet", 10.0))
    if bet not in BINGO_ROOMS:
        BINGO_ROOMS[bet] = make_bingo_room(bet, 0)
    BINGO_ACTIVE_BET["bet"] = bet
    room = BINGO_ROOMS[bet]
    if room.get("phase") == "finished":
        reset_room_for_round(room, int(room.get("round_index", 0)) + 1)
    sync_all_rooms_to_clock()
    return jsonify({"ok": True})


@app.route("/api/bingo/pick_cartela", methods=["POST"])
def api_bingo_pick_cartela():
    sync_all_rooms_to_clock()
    room = get_current_bingo_room()
    data = request.get_json(force=True)
    user_id = data.get("user_id", "user_demo")
    cid = int(data.get("cartela_id", 0))
    user = get_user(user_id)

    if room["phase"] != "selecting":
        return jsonify({"ok": False, "message": "45s"})
    if cid < 1 or cid > MAX_CARTELAS:
        return jsonify({"ok": False, "message": f"1–{MAX_CARTELAS}"})

    bet = room["bet_amount"]
    existing_holder = room["taken_cartelas"].get(cid)
    if existing_holder:
        if existing_holder["user_id"] == user_id:
            refund_amt = float(existing_holder.get("paid_bet", bet))
            del room["taken_cartelas"][cid]
            user["wallet_balance"] = round(user["wallet_balance"] + refund_amt, 2)
            record_history(user_id, f"Refund #{cid}", refund_amt, "100% refund")
            return jsonify({"ok": True, "message": f"+{refund_amt:.2f} ETB"})
        return jsonify({"ok": False, "message": "Taken"})

    user_cartelas = [k for k, v in room["taken_cartelas"].items() if v["user_id"] == user_id]
    if len(user_cartelas) >= 2:
        return jsonify({"ok": False, "message": "Max 2"})

    if user["wallet_balance"] < bet:
        return jsonify({"ok": False, "message": "በቂ ባላንስ የለህም"})

    user["wallet_balance"] = round(user["wallet_balance"] - bet, 2)
    room["taken_cartelas"][cid] = {
        "user_id": user["user_id"],
        "user_name": user["name"] or user_id,
        "paid_bet": bet,
    }
    record_history(user_id, f"#{cid}", -bet, f"{bet} ETB")
    return jsonify({"ok": True})


@app.route("/api/deposit", methods=["POST"])
def api_deposit():
    data = request.get_json(force=True)
    user_id = data.get("user_id", "user_demo")
    user = get_user(user_id)

    bank = data.get("bank", "Telebirr")
    amount = float(data.get("amount", 0))
    receipt_date = str(data.get("receipt_date", "")).strip()
    receipt_time = str(data.get("receipt_time", "")).strip()
    recipient_name = str(data.get("recipient_name", "")).strip()
    qr_payload = str(data.get("qr_payload", "")).strip()
    receipt_ref = str(data.get("receipt_ref", "")).strip()
    screenshot_name = str(data.get("screenshot_name", "")).strip()
    screenshot_digest = str(data.get("screenshot_digest", "")).strip()

    if not screenshot_digest and screenshot_name:
        screenshot_digest = hashlib.sha256(screenshot_name.encode("utf-8")).hexdigest()

    ok, result_info = verify_deposit_proof(
        bank=bank,
        receipt_text=receipt_ref,
        screenshot_name=screenshot_name,
        screenshot_digest=screenshot_digest,
        receipt_date=receipt_date,
        receipt_time=receipt_time,
        recipient_name=recipient_name,
        qr_payload=qr_payload,
        amount=amount,
    )
    if not ok:
        return jsonify({"ok": False, "message": result_info})

    proof_key = result_info
    VERIFIED_RECEIPTS[proof_key] = {
        "user_id": user_id,
        "bank": bank,
        "amount": amount,
        "date": receipt_date or time.strftime("%Y-%m-%d"),
        "time": receipt_time,
        "verified_at": time.time(),
    }
    user["wallet_balance"] = round(user["wallet_balance"] + amount, 2)
    record_history(user_id, f"+ {bank}", amount, proof_key)
    return jsonify({
        "ok": True,
        "wallet_balance": user["wallet_balance"],
        "message": f"ደረሰኙ ትክክለኛ ነው! +{amount:.2f} ETB ወደ ባላንስዎ ተጨምሯል። (አሁን ያለው ባላንስ: {user['wallet_balance']:.2f} ETB)",
    })


@app.route("/api/withdraw", methods=["POST"])
def api_withdraw():
    data = request.get_json(force=True)
    user_id = data.get("user_id", "user_demo")
    user = get_user(user_id)

    method = data.get("method", "Telebirr")
    amount = float(data.get("amount", 0))
    account_number = str(data.get("account_number", "")).strip()
    full_name = str(data.get("full_name", "")).strip()

    if amount < MIN_WITHDRAW_ETB:
        return jsonify({"ok": False, "message": f"ዝቅተኛው የማውጣት መጠን {int(MIN_WITHDRAW_ETB)} ETB ነው (Min {int(MIN_WITHDRAW_ETB)} ETB)።"})
    if user["wallet_balance"] < amount:
        return jsonify({"ok": False, "message": "በቂ ባላንስ የለህም"})
    if not account_number or not full_name:
        return jsonify({"ok": False, "message": "አካውንት / ስም"})

    user["wallet_balance"] = round(user["wallet_balance"] - amount, 2)
    record_history(user_id, f"- {method}", -amount, "Done (Pending)")
    WITHDRAW_REQUESTS.append({
        "id": f"wd_{len(WITHDRAW_REQUESTS) + 1}_{int(time.time())}",
        "user_id": user_id,
        "user_name": user["name"] or user_id,
        "method": method,
        "amount": amount,
        "account_number": account_number,
        "full_name": full_name,
        "status": "pending",
    })
    return jsonify({
        "ok": True,
        "wallet_balance": user["wallet_balance"],
        "message": f"ጥያቄዎ ፕሮሰስ (Pending) ላይ ነው፤ ሲጠናቀቅ Complete ብሎ ያሳይዎታል ({amount:.2f} ETB - {method})።",
    })


@app.route("/api/withdraw/approve", methods=["POST"])
def api_withdraw_approve():
    data = request.get_json(force=True)
    req_id = data.get("request_id")
    for req in WITHDRAW_REQUESTS:
        if req["id"] == req_id:
            if req["status"] == "pending":
                req["status"] = "approved"
                record_history(req["user_id"], f"✓ {req['method']}", 0.0, f"{req['amount']:.2f} ETB")
                record_history(req["user_id"], "ብሩ ገብቶልሃል", req["amount"], "Approved")
                if BOT_TOKEN:
                    tg_api_call("sendMessage", {
                        "chat_id": int(req["user_id"]) if str(req["user_id"]).isdigit() else req["user_id"],
                        "text": f"✅ ዊዝድሮ ተጠናቋል (Complete)! {req['amount']:.2f} ETB ብሩ ወደ {req['method']} ({req['account_number']}) ገብቶልሃል።",
                    })
            return jsonify({
                "ok": True,
                "message": f"ሰክሰስ! {req['amount']:.2f} ETB ብሩ ገብቶልሃል ({req['method']})።",
            })
    return jsonify({"ok": False, "message": "!"})


@app.route("/api/withdraw/reject", methods=["POST"])
def api_withdraw_reject():
    data = request.get_json(force=True)
    req_id = data.get("request_id")
    for req in WITHDRAW_REQUESTS:
        if req["id"] == req_id:
            if req["status"] == "pending":
                req["status"] = "rejected"
                u = get_user(req["user_id"])
                u["wallet_balance"] = round(u["wallet_balance"] + req["amount"], 2)
                record_history(req["user_id"], "የተሳሳተ ጥያቄ ነው", req["amount"], "Rejected (Refunded)")
            return jsonify({
                "ok": True,
                "message": "የተሳሳተ ጥያቄ ነው",
            })
    return jsonify({"ok": False, "message": "!"})


@app.route("/api/transfer", methods=["POST"])
def api_transfer():
    data = request.get_json(force=True)
    from_id = data.get("from_user_id", "user_demo")
    sender = get_user(from_id)

    phone = str(data.get("phone", "")).strip()
    amount = float(data.get("amount", 0))

    if amount <= 0 or sender["wallet_balance"] < amount:
        return jsonify({"ok": False, "message": "በቂ ባላንስ የለህም"})

    clean_phone = phone.replace(" ", "").replace("-", "")
    if not clean_phone:
        return jsonify({"ok": False, "message": "09..."})

    receiver = find_user_by_phone_or_username(clean_phone)
    if not receiver:
        rec_id = f"u_{clean_phone[-6:]}"
        receiver = get_user(rec_id, clean_phone)
        receiver["phone"] = clean_phone

    sender["wallet_balance"] = round(sender["wallet_balance"] - amount, 2)
    receiver["wallet_balance"] = round(receiver["wallet_balance"] + amount, 2)
    record_history(from_id, f"→ {clean_phone}", -amount)
    record_history(receiver["user_id"], f"← {clean_phone}", amount)
    return jsonify({"ok": True, "message": f"→ {clean_phone} ({amount:.2f} ETB)"})


@app.route("/api/referral_register", methods=["POST"])
def api_referral_register():
    data = request.get_json(force=True)
    inviter_id = data.get("inviter_id", "user_demo")
    inviter = get_user(inviter_id)

    new_user_id = data.get("new_user_id", "").strip()
    name = data.get("name", "").strip()
    if not inviter_id or not new_user_id:
        return jsonify({"ok": False, "message": "!"})
    existing = USERS.get(new_user_id)
    if existing and existing.get("registered"):
        return jsonify({"ok": False, "message": "Already registered (0 ETB)"})
    new_user = get_user(new_user_id, name or f"Player_{new_user_id[-4:]}")
    new_user["started"] = True
    new_user["registered"] = True
    new_user["invited_by"] = inviter_id
    new_user["referral_bonus_given"] = True
    inviter.setdefault("invited_users", []).append({"user_id": new_user_id, "name": new_user["name"], "time": time.strftime("%Y-%m-%d %H:%M")})
    inviter["wallet_balance"] = round(inviter["wallet_balance"] + REFERRAL_BONUS_ETB, 2)
    record_history(inviter_id, "+10", REFERRAL_BONUS_ETB, new_user["name"])
    return jsonify({"ok": True, "message": "+10.00 ETB"})


LAST_ANNOUNCE_ROUND = {"round": -1, "last_ts": 0.0}
AUTO_NUDGE_INTERVAL_SEC = 1800.0  # Every 30 minutes automatically


def _broadcast_game_started_nudge():
    if not BOT_TOKEN:
        return
    now_ts = time.time()
    if (now_ts - LAST_ANNOUNCE_ROUND["last_ts"]) < AUTO_NUDGE_INTERVAL_SEC:
        return
    LAST_ANNOUNCE_ROUND["last_ts"] = now_ts

    nudge_text = "🎮 The game has started!\n\nCome let's play together! 🎱✨"
    for uid, u in list(USERS.items()):
        if not str(uid).isdigit():
            continue
        if not u.get("started"):
            continue
        tg_api_call("sendMessage", {
            "chat_id": int(uid),
            "text": nudge_text,
            "reply_markup": build_tg_reply_keyboard(CURRENT_LANG.get("code", "am"), _user_webapp_url(str(uid))),
        })

def _keep_alive_and_webhook_loop():
    base_url = (WEBAPP_URL or "https://ethio-keno-exlm.onrender.com").replace("http://", "https://")
    if BOT_TOKEN:
        tg_api_call("setWebhook", {
            "url": f"{base_url}/webhook/telegram",
            "drop_pending_updates": False,
        })
    import urllib.request
    while True:
        time.sleep(60)
        try:
            sync_all_rooms_to_clock()
            _broadcast_game_started_nudge()
            req = urllib.request.Request(f"{base_url}/api/state", method="GET")
            with urllib.request.urlopen(req, timeout=8) as resp:
                resp.read()
        except Exception:
            pass


threading.Thread(target=_keep_alive_and_webhook_loop, daemon=True).start()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
