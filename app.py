import hashlib
import math
import os
import random
import time
from typing import Dict, List, Optional, Tuple
from flask import Flask, jsonify, render_template_string, request

app = Flask(__name__)

# ==========================================
# FIXED GLOBAL CLOCK & ROUND SCHEDULE
# ==========================================
SELECT_DURATION_SEC = 45
DRAW_INTERVAL_SEC = 2.0
FINISHED_HOLD_SEC = 6.0
MAX_CARTELAS = 200
BINGO_STAKES = [10.0, 20.0, 30.0, 50.0, 100.0]
COMMISSION_RATE = 0.20
WELCOME_BONUS_ETB = 10.0
REFERRAL_BONUS_ETB = 10.0
ADMIN_USERNAME = "@ethio_keno_play_26"
BOT_USERNAME = "ethio_bingo_play_26_bot"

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
        "name": "",
        "phone": "",
        "wallet_balance": 0.0,
        "started": False,
        "registered": False,
        "welcome_bonus_claimed": False,
        "invited_by": None,
        "referral_bonus_given": False,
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


def get_user(user_id: str, name: Optional[str] = None) -> dict:
    if user_id not in USERS:
        USERS[user_id] = {
            "user_id": user_id,
            "name": name or "",
            "phone": "",
            "wallet_balance": 0.0,
            "started": False,
            "registered": False,
            "welcome_bonus_claimed": False,
            "invited_by": None,
            "referral_bonus_given": False,
            "history": [],
        }
    elif name:
        USERS[user_id]["name"] = name
    return USERS[user_id]


def find_user_by_phone_or_id(target: str) -> Optional[dict]:
    clean = (target or "").strip()
    if not clean:
        return None
    if clean in USERS:
        return USERS[clean]
    norm = clean.replace(" ", "").replace("-", "")
    for u in USERS.values():
        uphone = (u.get("phone") or "").replace(" ", "").replace("-", "")
        if uphone and uphone == norm:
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
    if cartela_count > 10:
        net_pool = round(gross_pool * (1.0 - COMMISSION_RATE), 2)
    else:
        fee_total = round(cartela_count * flat_fee_per_cartela(bet), 2)
        net_pool = max(0.0, round(gross_pool - fee_total, 2))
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
        for entry in winning_entries:
            entry["prize_won"] = share
            entry["bet_amount"] = room["bet_amount"]
            entry["winning_call"] = format_call(room["called_numbers"][-1]) if room["called_numbers"] else "-"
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

        # Ensure draw sequence for this stake reflects its stake value and chosen cartelas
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

    if amount < 10:
        return False, "ዝቅተኛው የተቀማጭ ገንዘብ 10 ETB ነው (Min 10 ETB)።"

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
            return False, "አይቀበልም፡ ይህ የስክሪንሾት ፎቶ ቀደም ሲል ጥቅም ላይ ውሏል (Duplicate)።"

    proof_key = clean_alnum if len(clean_alnum) >= 6 else f"IMG_{screenshot_name.strip().upper()}_{int(amount)}"
    if proof_key in VERIFIED_RECEIPTS:
        return False, "አይቀበልም፡ ይህ ደረሰኝ/ስክሪንሾት ቀደም ሲል ጥቅም ላይ ውሏል (Duplicate)።"

    if screenshot_digest:
        USED_IMAGE_HASHES[screenshot_digest] = {
            "proof_key": proof_key,
            "date": clean_date or today_str,
            "time": clean_time,
            "verified_at": time.time(),
        }

    return True, proof_key


# ==========================================
# BINGO — TELEGRAM /START -> ONE-TAP CONTACT REGISTER (+10 ONCE) -> BOTTOM MENU
# ==========================================
HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="am">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Bingo Bot</title>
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
    .shell {
      max-width: 460px;
      margin: 0 auto;
      background: var(--chat-bg);
      min-height: 100vh;
      display: flex;
      flex-direction: column;
      border-left: 1px solid var(--border);
      border-right: 1px solid var(--border);
    }

    /* Telegram Top Header */
    .top-bar {
      background: var(--white);
      border-bottom: 1px solid var(--border);
      padding: 10px 12px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      position: sticky;
      top: 0;
      z-index: 30;
    }
    .brand-title { font-weight: 900; font-size: 16px; color: var(--ink); }
    .top-sel {
      background: var(--soft);
      color: var(--ink);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 4px 7px;
      font-size: 12px;
      font-weight: 800;
    }

    /* Chat Area */
    .chat-area {
      flex: 1;
      padding: 12px;
      overflow-y: auto;
    }
    .tg-bubble {
      background: var(--white);
      border-radius: 12px;
      padding: 12px;
      box-shadow: 0 1px 2px rgba(15, 23, 42, 0.08);
      margin-bottom: 10px;
      font-size: 13px;
      line-height: 1.5;
    }
    .start-link-btn {
      display: inline-block;
      background: var(--blue);
      color: #ffffff;
      border: none;
      border-radius: 8px;
      padding: 7px 14px;
      font-size: 13px;
      font-weight: 800;
      cursor: pointer;
    }
    .contact-sheet {
      background: var(--white);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 12px;
      margin-top: 8px;
    }
    .contact-share-btn {
      width: 100%;
      background: var(--blue);
      color: #ffffff;
      border: none;
      border-radius: 10px;
      padding: 11px 12px;
      font-size: 13px;
      font-weight: 900;
      cursor: pointer;
      display: flex;
      align-items: center;
      justify-content: center;
      gap: 6px;
    }

    /* 4 Live Stat Cards */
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

    /* Cartela Grid (1-200) */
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
    .pill-tag {
      background: var(--soft);
      border: 1px solid var(--border);
      color: var(--ink);
      border-radius: 7px;
      padding: 2px 7px;
      font-size: 11px;
      font-weight: 800;
    }
    .cartela-grid {
      display: grid;
      grid-template-columns: repeat(5, 1fr);
      gap: 6px;
      max-height: 280px;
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

    /* Side-by-side 1..75 Ordered Grid + Compact 5x5 Cartela Board */
    .sec-title {
      font-size: 14px;
      font-weight: 900;
      margin: 8px 0 6px 0;
      color: var(--ink);
    }
    .live-split {
      display: grid;
      grid-template-columns: 1.15fr 1fr;
      gap: 8px;
      align-items: start;
      margin-bottom: 10px;
    }
    .master-card, .board-card {
      background: var(--white);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 7px;
    }
    .master-5col {
      display: grid;
      grid-template-columns: repeat(5, 1fr);
      gap: 3px;
    }
    .m-hdr {
      text-align: center;
      font-weight: 900;
      font-size: 11px;
      padding: 3px 0;
      border-radius: 5px;
      color: #ffffff;
    }
    .m-hdr.b { background: #2563eb; }
    .m-hdr.i { background: #dc2626; }
    .m-hdr.n { background: #475569; }
    .m-hdr.g { background: #16a34a; }
    .m-hdr.o { background: #d97706; }
    .m-cell {
      text-align: center;
      font-size: 10px;
      font-weight: 800;
      padding: 4px 1px;
      border-radius: 5px;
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
      font-size: 12px;
      font-weight: 900;
      margin-bottom: 5px;
      color: var(--ink);
      display: flex;
      justify-content: space-between;
      align-items: center;
    }
    .board-5x5 {
      display: grid;
      grid-template-columns: repeat(5, 1fr);
      gap: 3px;
    }
    .b-hdr {
      text-align: center;
      font-weight: 900;
      font-size: 10px;
      padding: 3px 0;
      background: var(--soft);
      border-radius: 5px;
    }
    .b-cell {
      background: var(--soft);
      border: 1px solid var(--border);
      border-radius: 5px;
      aspect-ratio: 1 / 1;
      display: flex;
      align-items: center;
      justify-content: center;
      font-size: 11px;
      font-weight: 800;
      color: var(--ink);
    }
    .b-cell.free, .b-cell.marked {
      background: #16a34a;
      border-color: #14532d;
      color: #ffffff;
    }
    .b-cell.win-line {
      background: #d97706;
      border-color: #92400e;
      color: #ffffff;
    }

    /* Winning Formations Section below the board */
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

    /* Winner Card */
    .win-box {
      margin-top: 10px;
    }
    .win-card-item {
      background: #ffffff;
      border: 2px solid #16a34a;
      border-radius: 12px;
      padding: 10px;
      margin-bottom: 8px;
    }

    .play-now-bubble-btn {
      width: 100%;
      background: #4e9a51;
      color: #ffffff;
      border: none;
      border-radius: 10px;
      padding: 10px 12px;
      font-size: 13px;
      font-weight: 900;
      cursor: pointer;
      margin-top: 8px;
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

    /* Bottom Telegram Menu Keyboard (Shown ONLY after registration, on outer chat view) */
    .bottom-menu-wrap {
      background: var(--soft);
      border-top: 1px solid var(--border);
      padding: 8px;
      position: sticky;
      bottom: 0;
      z-index: 25;
    }
    .menu-two-col {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 6px;
    }
    .menu-full-btn {
      width: 100%;
      margin-top: 6px;
      background: var(--white);
      color: var(--ink);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 9px 10px;
      font-size: 12px;
      font-weight: 800;
      cursor: pointer;
      text-align: center;
      box-shadow: 0 1px 1px rgba(15, 23, 42, 0.05);
    }
    .m-btn {
      background: var(--white);
      color: var(--ink);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 9px 8px;
      font-size: 12px;
      font-weight: 800;
      cursor: pointer;
      text-align: center;
      box-shadow: 0 1px 1px rgba(15, 23, 42, 0.05);
    }
    .m-btn.play-primary {
      background: var(--white);
      color: var(--ink);
      border-color: var(--border);
      font-weight: 900;
    }

    /* Modals */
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
    .modal-box input, .modal-box select, .modal-box textarea {
      width: 100%;
      background: var(--soft);
      color: var(--ink);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 8px 10px;
      margin: 6px 0 10px 0;
      font-size: 13px;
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
    .b-btn.danger {
      background: var(--red);
      color: #ffffff;
      border: none;
    }
    .b-btn.gold {
      background: var(--gold);
      color: #ffffff;
      border: none;
    }
    .info-card {
      background: var(--soft);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 8px 10px;
      font-size: 12px;
      line-height: 1.5;
      margin-bottom: 8px;
    }
    .copy-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      background: var(--white);
      border: 1px solid var(--border);
      border-radius: 7px;
      padding: 6px 8px;
      margin-top: 6px;
      font-size: 12px;
    }
    .choice-row {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 8px;
      margin: 8px 0 10px 0;
    }
    .choice-btn {
      background: var(--soft);
      color: var(--ink);
      border: 1.5px solid var(--border);
      border-radius: 9px;
      padding: 9px 6px;
      font-size: 12px;
      font-weight: 900;
      cursor: pointer;
    }
    .choice-btn.active {
      background: var(--green);
      color: #ffffff;
      border-color: var(--green-dark);
    }
    .hidden { display: none !important; }
  </style>
</head>
<body>
  <div class="shell">
    <!-- Outer Telegram Chat Header -->
    <div class="top-bar">
      <div class="brand-title" id="appTitle">ቢንጎ</div>
      <select id="langSelect" class="top-sel" onchange="onLangChange()">
        <option value="am">አማርኛ</option>
        <option value="en">English</option>
        <option value="ti">ትግርኛ</option>
        <option value="om">Afaan Oromoo</option>
      </select>
    </div>

    <!-- Outer Telegram Chat Area (Clean chat bubbles only; NO Mini App welcome box inside) -->
    <div class="chat-area">
      <!-- Before /start -->
      <div id="botStartGate" class="tg-bubble" style="text-align:center; margin-top:24px;">
        <div style="font-weight:900; font-size:15px; margin-bottom:6px;">Ethio-keno</div>
        <div style="color:var(--muted); margin-bottom:12px;">
          ቦቱን ለመጀመር ከታች ያለውን <strong>Start</strong> ይንኩ።
        </div>
        <button type="button" class="start-link-btn" style="width:100%; padding:12px; font-size:15px; border-radius:12px;" onclick="tapBotStart()">Start</button>
      </div>

      <!-- After /start: Ask user to register via Share Contact -->
      <div id="registrationGate" class="hidden">
        <div class="tg-bubble">
          <div style="font-weight:900; margin-bottom:4px;">እንኳን ደህና መጡ!</div>
          <div style="color:var(--muted);">
            ለመመዝገብ ከታች ያለውን <strong>Share Contact</strong> በተን አንድ ጊዜ ይንኩ።
          </div>
        </div>
        <div class="contact-sheet">
          <button type="button" class="contact-share-btn" onclick="registerWithTelegramContact()">
            📱 Share Contact & Register (09...)
          </button>
        </div>
      </div>

      <!-- After Registration: Outer Telegram Chat Welcome Message -->
      <div id="outerBotHome" class="hidden">
        <div class="tg-bubble">
          <div style="font-weight:900; margin-bottom:4px;">እንኳን ደህና መጡ!</div>
          <div id="outerWelcomeText" style="color:var(--muted);">
            ተመዝግበዋል (+10 ETB)። ከታች ካሉት ሜኑዎች ይጠቀሙ።
          </div>
        </div>
      </div>
    </div>

    <!-- Chat Composer Bar with Grid Menu Toggle Button -->
    <div style="background:var(--white); border-top:1px solid var(--border); padding:6px 8px; display:flex; align-items:center; gap:6px;">
      
      <div style="flex:1; background:var(--soft); border:1px solid var(--border); border-radius:16px; padding:6px 10px; font-size:12px; color:var(--muted);">Message</div>
      <button type="button" title="Menu" onclick="toggleChatMenuDrawer()" style="width:32px; height:32px; border-radius:50%; border:2px solid #16a34a; background:#f0fdf4; color:#0f172a; font-size:13px; font-weight:900; cursor:pointer; display:flex; align-items:center; justify-content:center;">⊞</button>
    </div>

    <!-- Outer Telegram Reply Keyboard / Menu (Shown ONLY after registration when outside game) -->
    <div id="bottomMenuWrap" class="bottom-menu-wrap hidden">
      <div class="menu-two-col">
        <button class="m-btn play-primary" id="menuPlayStart" onclick="openGameView()">🎮 Play Bingo (Start)</button>
        <button class="m-btn" id="menuBalance" onclick="openBalanceModal()">💰 Balance</button>
        <button class="m-btn" id="menuDeposit" onclick="openDepositFlow()">💳 Deposit</button>
        <button class="m-btn" id="menuWithdraw" onclick="openWithdrawFlow()">💸 Withdraw</button>
        <button class="m-btn" id="menuTransfer" onclick="openModal('transferModal')">⇄ Transfer</button>
        <button class="m-btn" id="menuHistory" onclick="openModal('historyModal')">📜 History</button>
        <button class="m-btn" id="menuInvite" onclick="openModal('referralModal')">👥 Invite</button>
        <button class="m-btn" id="menuLangBtn" onclick="cycleLanguage()">🌐 Language</button>
      </div>
      <button class="menu-full-btn" id="menuHelpRules" onclick="openModal('rulesModal')">🆘 Help & Rules</button>
    </div>
  </div>

  <!-- Mini App Sheet / Game View (Opened ONLY when Play Bingo (Start) / Play Now is tapped) -->
  <div id="gameSection" class="modal-bg">
    <div class="modal-box" style="max-width:440px; width:100%; background:var(--chat-bg);">
      <div class="back-lobby-bar">
        <span id="liveBingoTitle" style="font-size:12px; font-weight:900;">🎮 ቀጥታ ቢንጎ</span>
        <button type="button" class="b-btn" style="padding:4px 9px;" onclick="backToOuterMenu()">← Menu</button>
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

      <!-- Cartela Grid (1-200) during 45s countdown -->
      <div id="selectPanel" class="card-box">
        <div class="card-hdr">
          <span id="lblCartela">Cartela (1–200)</span>
          <input type="text" id="jumpCartelaInput" class="jump-input" placeholder="🔍 Search #" oninput="renderCartelaGrid()" />
        </div>
        <div id="cartelaGrid" class="cartela-grid"></div>
      </div>

      <!-- After 45s countdown: 1..75 ordered number grid beside 5x5 cartela boards -->
      <div id="activeBoardPanel" class="hidden">
        <div class="call-banner">
          <div>
            <div style="font-size:10px; font-weight:800; color:var(--muted);" id="lblCurrentCall">CURRENT CALL</div>
            <div class="current-call" id="currentCallText">-</div>
          </div>
          <button type="button" id="voiceToggleBtn" class="voice-btn on" onclick="toggleVoice()">🔊 ON</button>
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

      <!-- Winner Card -->
      <div id="winnerPanel" class="win-box hidden">
        <div id="winnerDetails"></div>
      </div>

      <!-- Winning Formations / Patterns Section below the board -->
      <div class="formations-box">
        <div id="formationsHeading" class="sec-title" style="margin:0;">የማሸነፊያ አወቃቀሮች (Winning Formations)</div>
        <div id="formationsGrid" class="formations-grid"></div>
      </div>
    </div>
  </div>

  <!-- Modals -->
  <div id="alertModal" class="modal-bg">
    <div class="modal-box" style="text-align:center;">
      <div id="alertMsg" style="font-size:13px; font-weight:800; line-height:1.5; margin-bottom:12px;"></div>
      <button class="b-btn primary" style="padding:7px 20px;" onclick="closeModal('alertModal')">OK</button>
    </div>
  </div>

  <!-- Deposit Modal -->
  <div id="depositModal" class="modal-bg">
    <div class="modal-box">
      <div style="font-weight:900; font-size:14px; margin-bottom:6px;" id="depTitle">💳 Deposit (Min 10 ETB)</div>
      <div class="choice-row">
        <button type="button" id="choiceTelebirr" class="choice-btn active" onclick="selectDepositBank('Telebirr')">Telebirr</button>
        <button type="button" id="choiceCBE" class="choice-btn" onclick="selectDepositBank('CBE')">CBE</button>
      </div>
      <div id="depositAccountBox" class="info-card"></div>
      <input type="number" id="depositAmount" value="50" min="10" placeholder="Amount (Min 10 ETB)" />
      <input type="date" id="depositDate" />
      <input type="text" id="depositTime" placeholder="Time (e.g. 12:45)" />
      <input type="text" id="depositRecipient" placeholder="Recipient Name (ተቀባይ ስም)" />
      <input type="text" id="depositQr" placeholder="QR Scan Data / Payload (QR ኮድ መረጃ)" />
      <input type="file" id="receiptFile" accept="image/*" />
      <input type="text" id="receiptRef" placeholder="Receipt Link / Transaction ID" />
      <div style="display:flex; gap:8px; justify-content:flex-end;">
        <button class="b-btn" onclick="closeModal('depositModal')">Close</button>
        <button class="b-btn primary" id="depSubmitBtn" onclick="submitDeposit()">Verify</button>
      </div>
    </div>
  </div>

  <!-- Withdraw Modal -->
  <div id="withdrawModal" class="modal-bg">
    <div class="modal-box">
      <div style="font-weight:900; font-size:14px; margin-bottom:6px;" id="wdTitle">💸 Withdraw (Min 10 ETB)</div>
      <div id="wdBalanceHint" class="info-card"></div>
      <div class="choice-row">
        <button type="button" id="wdChoiceTelebirr" class="choice-btn active" onclick="selectWithdrawBank('Telebirr')">Telebirr</button>
        <button type="button" id="wdChoiceCBE" class="choice-btn" onclick="selectWithdrawBank('CBE')">CBE</button>
      </div>
      <input type="number" id="withdrawAmount" value="20" min="10" placeholder="Amount (Min 10 ETB)" />
      <input type="text" id="withdrawAccount" placeholder="09... / Account" />
      <input type="text" id="withdrawFullName" placeholder="Full Name" />
      <div style="display:flex; gap:8px; justify-content:flex-end; margin-bottom:10px;">
        <button class="b-btn" onclick="closeModal('withdrawModal')">Close</button>
        <button class="b-btn gold" id="wdSubmitBtn" onclick="submitWithdraw()">Confirm</button>
      </div>
      <div id="withdrawAdminList"></div>
    </div>
  </div>

  <div id="balanceModal" class="modal-bg">
    <div class="modal-box">
      <div style="font-weight:900; font-size:14px; margin-bottom:8px;">💰 Balance</div>
      <div id="balanceDetailCard" class="info-card"></div>
      <div style="display:flex; justify-content:flex-end;">
        <button class="b-btn primary" onclick="closeModal('balanceModal')">OK</button>
      </div>
    </div>
  </div>

  <div id="transferModal" class="modal-bg">
    <div class="modal-box">
      <div style="font-weight:900; font-size:14px; margin-bottom:8px;">⇄ Transfer</div>
      <input type="text" id="transferPhone" placeholder="ID / 09... / @username" />
      <input type="number" id="transferAmount" value="10" min="1" placeholder="Amount (ETB)" />
      <div style="display:flex; gap:8px; justify-content:flex-end;">
        <button class="b-btn" onclick="closeModal('transferModal')">Close</button>
        <button class="b-btn primary" onclick="submitTransfer()">Send</button>
      </div>
    </div>
  </div>

  <div id="historyModal" class="modal-bg">
    <div class="modal-box">
      <div style="font-weight:900; font-size:14px; margin-bottom:8px;">📜 History</div>
      <div id="historyList" style="font-size:12px;"></div>
      <div style="display:flex; justify-content:flex-end; margin-top:10px;">
        <button class="b-btn" onclick="closeModal('historyModal')">Close</button>
      </div>
    </div>
  </div>

  <div id="referralModal" class="modal-bg">
    <div class="modal-box">
      <div style="font-weight:900; font-size:14px; margin-bottom:8px;">👥 Invite (+10 ETB)</div>
      <div class="info-card">
        <div>Bot: <strong>@ethio_bingo_play_26_bot</strong></div>
        <div class="copy-row">
          <span id="inviteLinkText" style="word-break:break-all;"></span>
          <button type="button" class="b-btn" style="padding:4px 8px;" onclick="copyInviteLink()">Copy</button>
        </div>
      </div>
      <input type="text" id="newInviteId" placeholder="New User ID" />
      <input type="text" id="newInviteName" placeholder="Full Name" />
      <div style="display:flex; gap:8px; justify-content:flex-end;">
        <button class="b-btn" onclick="closeModal('referralModal')">Close</button>
        <button class="b-btn primary" onclick="submitReferral()">Register</button>
      </div>
    </div>
  </div>

  <!-- Full Gameplay & Payout Guide Rules Modal (1-200 Cartelas, 45 Seconds) -->
  <div id="rulesModal" class="modal-bg">
    <div class="modal-box">
      <div style="font-weight:900; font-size:14px; margin-bottom:8px;">🆘 Ethio-bingo — Full Gameplay & Payout Guide</div>
      <div class="info-card">
        <div><strong>1️⃣ Getting Started (/start)</strong></div>
        <div>• Open the bot and tap /start.</div>
        <div>• Pick any of 6 languages (Amharic, English, Afaan Oromoo, Tigrigna, Sidaamu Afoo, Gedeuffa).</div>
        <div>• Tap Share Contact once to register directly from your Telegram account (+10 ETB once on first registration).</div>
        <hr style="border:none; border-top:1px solid #cbd5e1; margin:6px 0;" />
        <div><strong>2️⃣ Fast Deposit (Min 10 ETB)</strong></div>
        <div>• Tap 💳 Deposit and choose Telebirr or CBE.</div>
        <div>• Transfer funds, enter the exact amount, and paste the official receipt link (or full SMS containing the link — plain text only is not accepted).</div>
        <div>• Both Transaction ID and official link are verified live (if the bank server is slow, it routes safely to Pending Admin review).</div>
        <hr style="border:none; border-top:1px solid #cbd5e1; margin:6px 0;" />
        <div><strong>3️⃣ Joining a Round & Cartelas (45 Seconds)</strong></div>
        <div>• Tap 🎮 Play Bingo to launch the live game.</div>
        <div>• Select your stake (10, 20, 30, 50, or 100 ETB).</div>
        <div>• Within 45 sec, pick 1 or up to 2 Cartelas (1–200) — typing a number jumps it to the top.</div>
        <div>• Tap a selected cartela again before the timer ends for an instant 100% refund!</div>
        <hr style="border:none; border-top:1px solid #cbd5e1; margin:6px 0;" />
        <div><strong>4️⃣ Live B-I-N-G-O & 6 Winning Patterns</strong></div>
        <div>• Balls 1–75 are drawn every 2 sec; center ⭐ FREE is pre-marked (play Auto or Manual).</div>
        <div>• First card to complete any of these 6 patterns wins:</div>
        <div>1. Horizontal Row • 2. Vertical Column • 3. Diagonal from Top-Right • 4. Four Corners • 5. Center Cross (+) • 6. Diagonal from Top-Left</div>
        <hr style="border:none; border-top:1px solid #cbd5e1; margin:6px 0;" />
        <div><strong>5️⃣ Fair Payouts & Commission</strong></div>
        <div>• Above 10 Cartelas (&gt;10): 80% Winner Prize (Derash) / 20% Service Fee.</div>
        <div>• 10 or Fewer Cartelas (≤10): Flat fee per cartela: 10 ETB → 2 ETB, 20 ETB → 2 ETB, 30 ETB → 3 ETB, 50 ETB → 4 ETB, 100 ETB → 6 ETB.</div>
        <div>• Split Win: Multiple simultaneous winners share the prize; if all 75 balls finish with no winner, 100% is refunded.</div>
        <hr style="border:none; border-top:1px solid #cbd5e1; margin:6px 0;" />
        <div><strong>8️⃣ Withdraw, Transfer & Referral</strong></div>
        <div>• 💸 Withdraw: From 10 ETB to Telebirr (09...), CBE Birr (09...), or CBE (100...).</div>
        <div>• 🔁 Transfer: Send balance to players via Telegram ID, phone, or @username.</div>
        <div>• 👥 Invite Friends: Earn a +10 ETB bonus when your friend joins via your link!</div>
        <div style="margin-top:6px;">👤 24/7 Support: <strong>@ethio_keno_play_26</strong></div>
      </div>
      <div style="display:flex; justify-content:flex-end;">
        <button class="b-btn primary" onclick="closeModal('rulesModal')">OK</button>
      </div>
    </div>
  </div>

  <div id="supportModal" class="modal-bg">
    <div class="modal-box">
      <div style="font-weight:900; font-size:14px; margin-bottom:8px;">📩 @ethio_keno_play_26</div>
      <div class="info-card">
        <div>Support Account: <strong>@ethio_keno_play_26</strong></div>
        <div style="margin-top:6px;">
          <a href="https://t.me/ethio_keno_play_26" target="_blank" rel="noopener noreferrer" style="display:inline-block; background:#1d4ed8; color:#fff; text-decoration:none; padding:6px 10px; border-radius:7px; font-weight:800; font-size:12px;">Open Telegram Support (@ethio_keno_play_26)</a>
        </div>
      </div>
      <textarea id="supportInput" rows="3" placeholder="Write to @ethio_keno_play_26..."></textarea>
      <div style="display:flex; gap:8px; justify-content:flex-end; margin-bottom:10px;">
        <button class="b-btn" onclick="closeModal('supportModal')">Close</button>
        <button class="b-btn primary" onclick="submitSupport()">Send</button>
      </div>
      <div id="supportList" style="font-size:11px;"></div>
    </div>
  </div>

  <script>
    const currentUserId = "user_demo";
    let currentLang = "am";
    let selectedDepositBank = "Telebirr";
    let selectedWithdrawBank = "Telebirr";
    let latestState = null;
    let voiceEnabled = true;
    let lastSpokenCall = "";
    let gameVisible = false;

    const ACCOUNTS = {
      Telebirr: { title: "Telebirr", num: "0944123180", owner: "Enyachew" },
      CBE: { title: "CBE", num: "1000682528641", owner: "Enyachew Amerga" }
    };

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
        title: "ቢንጎ", playStart: "🎮 Play Bingo (Start)",
        balance: "💰 Balance", deposit: "💳 Deposit", withdraw: "💸 Withdraw",
        transfer: "⇄ Transfer", history: "📜 History", invite: "👥 Invite",
        langBtn: "🌐 Language", helpRules: "🆘 Help & Rules",
        players: "ተጫዋቾች", prize: "ሽልማት", bet: "መደብ", timer: "ሰዓት",
        cartela: "ካርቴላ (1–200)", boardTitle: "የካርቴላ ቦርድ",
        currentCall: "የአሁኑ ጥሪ", liveBingo: "🎮 ቀጥታ ቢንጎ",
        formationsTitle: "የማሸነፊያ አወቃቀሮች (Winning Formations)",
        welcomeMsg: "ተመዝግበዋል (+10 ETB)። ከታች ካሉት በተኖች ይጠቀሙ ወይም ጨዋታውን ይጀምሩ።"
      },
      en: {
        title: "Bingo", playStart: "🎮 Play Bingo (Start)",
        balance: "💰 Balance", deposit: "💳 Deposit", withdraw: "💸 Withdraw",
        transfer: "⇄ Transfer", history: "📜 History", invite: "👥 Invite",
        langBtn: "🌐 Language", helpRules: "🆘 Help & Rules",
        players: "Players", prize: "Prize", bet: "Stake", timer: "Timer",
        cartela: "Cartela (1–200)", boardTitle: "Cartela Board",
        currentCall: "CURRENT CALL", liveBingo: "🎮 Live Bingo",
        formationsTitle: "Winning Formations",
        welcomeMsg: "Registered (+10 ETB). Use the menu buttons below or start the game."
      },
      ti: {
        title: "ቢንጎ", playStart: "🎮 Play Bingo (Start)",
        balance: "💰 Balance", deposit: "💳 Deposit", withdraw: "💸 Withdraw",
        transfer: "⇄ Transfer", history: "📜 History", invite: "👥 Invite",
        langBtn: "🌐 Language", helpRules: "🆘 Help & Rules",
        players: "ተጻወትቲ", prize: "ሽልማት", bet: "መደብ", timer: "ሰዓት",
        cartela: "ካርቴላ (1–200)", boardTitle: "ቦርድ ካርቴላ",
        currentCall: "ሕጂ ዝተጸውዐ", liveBingo: "🎮 ቀጥታ ቢንጎ",
        formationsTitle: "ናይ ምዕዋት ቅርጽታት (Winning Formations)",
        welcomeMsg: "ተመዝጊብኩም (+10 ETB)። ካብ ታሕቲ ዘለዉ መተሓላለፊ ተጠቀሙ ወይ ጸወታ ጀምሩ።"
      },
      om: {
        title: "Biingoo", playStart: "🎮 Play Bingo (Start)",
        balance: "💰 Balance", deposit: "💳 Deposit", withdraw: "💸 Withdraw",
        transfer: "⇄ Transfer", history: "📜 History", invite: "👥 Invite",
        langBtn: "🌐 Language", helpRules: "🆘 Help & Rules",
        players: "Taphattoota", prize: "Badhaasa", bet: "Qooda", timer: "Yeroo",
        cartela: "Kaartelaa (1–200)", boardTitle: "Gabatee Kaartelaa",
        currentCall: "WAAMICHA AMMAA", liveBingo: "🎮 Biingoo Kallattii",
        formationsTitle: "Kallattii Injifannoo (Winning Formations)",
        welcomeMsg: "Galmooftaniittu (+10 ETB). Tapha jalqabuuf ykn menuu gadii fayyadamaa."
      }
    };

    function isUserUnlocked() {
      const u = latestState && latestState.users ? latestState.users[currentUserId] : null;
      return Boolean(u && u.started && u.registered);
    }

    function tapBotStart() {
      fetch("/api/bot_start", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({ user_id: currentUserId })
      }).then(r => r.json()).then(() => {
        pollState();
      });
    }

    function registerWithTelegramContact() {
      const tgUser = (window.Telegram && window.Telegram.WebApp && window.Telegram.WebApp.initDataUnsafe && window.Telegram.WebApp.initDataUnsafe.user) ? window.Telegram.WebApp.initDataUnsafe.user : null;
      const name = tgUser ? ([tgUser.first_name, tgUser.last_name].filter(Boolean).join(" ") || tgUser.username || "Telegram User") : "Enyachew Amerga";
      const phone = (tgUser && tgUser.phone_number) ? tgUser.phone_number : "0944123180";
      fetch("/api/register_contact", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({ user_id: currentUserId, name, phone })
      }).then(r => r.json()).then(res => {
        if (res.message) showAlert(res.message);
        pollState();
      });
    }

    function openGameView() {
      if (!isUserUnlocked()) return;
      gameVisible = true;
      if (latestState) render(latestState);
    }

    function backToOuterMenu() {
      gameVisible = false;
      if (latestState) render(latestState);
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

    function formatAmharicCallSpeech(callCode) {
      if (!callCode || !callCode.includes("-")) return callCode;
      const parts = callCode.split("-");
      const letterMap = { B: "ቢ", I: "አይ", N: "ኤን", G: "ጂ", O: "ኦ" };
      const prefix = letterMap[parts[0]] || parts[0];
      return `${prefix} ${parts[1]}`;
    }

    function speakCall(callCode) {
      if (!voiceEnabled || !callCode || callCode === "-" || callCode === lastSpokenCall) return;
      lastSpokenCall = callCode;
      if (!("speechSynthesis" in window)) return;
      try {
        window.speechSynthesis.cancel();
        const utter = new SpeechSynthesisUtterance(formatAmharicCallSpeech(callCode));
        utter.lang = "am-ET";
        utter.rate = 0.95;
        window.speechSynthesis.speak(utter);
      } catch (e) {}
    }

    function toggleVoice() {
      voiceEnabled = !voiceEnabled;
      const btn = document.getElementById("voiceToggleBtn");
      btn.textContent = voiceEnabled ? "🔊 ON" : "🔇 OFF";
      btn.classList.toggle("on", voiceEnabled);
      if (voiceEnabled && lastSpokenCall) {
        const prev = lastSpokenCall;
        lastSpokenCall = "";
        speakCall(prev);
      }
    }

    function cycleLanguage() {
      const order = ["am", "en", "ti", "om"];
      const idx = order.indexOf(currentLang);
      const next = order[(idx + 1) % order.length];
      fetch("/api/set_language", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({ lang: next })
      }).then(() => applyLang(next));
    }

    function updateInviteLinkPreview() {
      document.getElementById("inviteLinkText").textContent =
        `https://t.me/ethio_bingo_play_26_bot?start=inv_${currentUserId}`;
    }

    function copyInviteLink() {
      const txt = document.getElementById("inviteLinkText").textContent;
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(txt).catch(() => {});
      }
      showAlert(txt);
    }

    function renderDepositAccount() {
      const a = ACCOUNTS[selectedDepositBank] || ACCOUNTS.Telebirr;
      document.getElementById("choiceTelebirr").classList.toggle("active", selectedDepositBank === "Telebirr");
      document.getElementById("choiceCBE").classList.toggle("active", selectedDepositBank === "CBE");
      document.getElementById("depositAccountBox").innerHTML = `
        <div><strong>${a.title}</strong> • <strong>${a.num}</strong> • <strong>${a.owner}</strong></div>
      `;
    }

    function selectDepositBank(bank) {
      selectedDepositBank = bank;
      renderDepositAccount();
    }

    function selectWithdrawBank(bank) {
      selectedWithdrawBank = bank;
      document.getElementById("wdChoiceTelebirr").classList.toggle("active", bank === "Telebirr");
      document.getElementById("wdChoiceCBE").classList.toggle("active", bank === "CBE");
      document.getElementById("withdrawAccount").placeholder =
        bank === "Telebirr" ? "09..." : "CBE Account";
    }

    function openDepositFlow() {
      if (!isUserUnlocked()) return;
      renderDepositAccount();
      const dateEl = document.getElementById("depositDate");
      if (dateEl && !dateEl.value) {
        const now = new Date();
        dateEl.value = now.toISOString().slice(0, 10);
      }
      openModal("depositModal");
    }

    function openWithdrawFlow() {
      if (!isUserUnlocked()) return;
      const u = latestState && latestState.users ? latestState.users[currentUserId] : null;
      const bal = u ? u.wallet_balance.toFixed(2) : "0.00";
      document.getElementById("wdBalanceHint").innerHTML = `<strong>${bal} ETB</strong>`;
      selectWithdrawBank(selectedWithdrawBank);
      openModal("withdrawModal");
      pollState();
    }

    function openBalanceModal() {
      if (!isUserUnlocked()) return;
      const u = latestState && latestState.users ? latestState.users[currentUserId] : null;
      const bal = u ? u.wallet_balance.toFixed(2) : "0.00";
      const count = (u && u.history) ? u.history.length : 0;
      document.getElementById("balanceDetailCard").innerHTML =
        `<div style="font-size:15px;"><strong>${bal} ETB</strong></div>
         <div style="font-size:11px; color:var(--muted); margin-top:4px;">Transactions: ${count}</div>`;
      openModal("balanceModal");
    }

    function copyText(txt) {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(txt).catch(() => {});
      }
      showAlert(txt);
    }

    function applyLang(lang) {
      currentLang = lang || "am";
      const t = I18N[currentLang] || I18N.am;
      const setText = (id, val) => {
        const el = document.getElementById(id);
        if (el && val !== undefined) el.textContent = val;
      };
      const lSel = document.getElementById("langSelect");
      if (lSel) lSel.value = currentLang;
      setText("appTitle", t.title);
      setText("lblPlayers", t.players);
      setText("lblPrize", t.prize);
      setText("lblBet", t.bet);
      setText("lblTimer", t.timer);
      setText("lblCartela", t.cartela);
      setText("lblBoardTitle", t.boardTitle);
      setText("lblCurrentCall", t.currentCall);
      setText("liveBingoTitle", t.liveBingo);
      setText("formationsHeading", t.formationsTitle);
      setText("menuPlayStart", t.playStart);
      setText("menuBalance", t.balance);
      setText("menuDeposit", t.deposit);
      setText("menuWithdraw", t.withdraw);
      setText("menuTransfer", t.transfer);
      setText("menuHistory", t.history);
      setText("menuInvite", t.invite);
      setText("menuLangBtn", t.langBtn);
      setText("menuHelpRules", t.helpRules);
      setText("outerWelcomeText", t.welcomeMsg);
      if (latestState) render(latestState);
    }

    function onLangChange() {
      const lang = document.getElementById("langSelect").value;
      fetch("/api/set_language", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({ lang })
      }).then(() => applyLang(lang));
    }

    function onGameLangChange() {
      const lang = document.getElementById("gameLangSelect").value;
      fetch("/api/set_language", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({ lang })
      }).then(() => applyLang(lang));
    }

    function toggleChatMenuDrawer() {
      if (!isUserUnlocked()) {
        tapBotStart();
        return;
      }
      const wrap = document.getElementById("bottomMenuWrap");
      wrap.classList.toggle("hidden");
    }

    function showAlert(msg) {
      document.getElementById("alertMsg").textContent = msg;
      openModal("alertModal");
    }
    function openModal(id) {
      if (id !== "alertModal" && !isUserUnlocked()) return;
      // Always close game overlay when opening outer chat menu actions
      if (id !== "gameSection" && id !== "alertModal") {
        gameVisible = false;
        const gSec = document.getElementById("gameSection");
        if (gSec) gSec.classList.remove("open");
      }
      document.getElementById(id).classList.add("open");
      if (id === "referralModal") updateInviteLinkPreview();
      if (id === "withdrawModal" || id === "historyModal" || id === "supportModal") pollState();
    }
    function closeModal(id) { document.getElementById(id).classList.remove("open"); }

    function onBetChange() {
      const bet = parseFloat(document.getElementById("betSelect").value);
      fetch("/api/bingo/set_bet", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({ user_id: currentUserId, bet })
      }).then(() => pollState());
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

    async function computeFileDigest(file) {
      if (!file) return "";
      const buf = await file.arrayBuffer();
      if (window.crypto && window.crypto.subtle) {
        const hashBuf = await window.crypto.subtle.digest("SHA-256", buf);
        const hashArr = Array.from(new Uint8Array(hashBuf));
        return hashArr.map(b => b.toString(16).padStart(2, "0")).join("");
      }
      return `${file.name}_${file.size}_${file.lastModified}`;
    }

    async function submitDeposit() {
      const amount = parseFloat(document.getElementById("depositAmount").value);
      const receipt_date = document.getElementById("depositDate").value.trim();
      const receipt_time = document.getElementById("depositTime").value.trim();
      const recipient_name = document.getElementById("depositRecipient").value.trim();
      const qr_payload = document.getElementById("depositQr").value.trim();
      const receipt_ref = document.getElementById("receiptRef").value.trim();
      const fileInput = document.getElementById("receiptFile");
      const fileObj = (fileInput && fileInput.files && fileInput.files[0]) ? fileInput.files[0] : null;
      const screenshot_name = fileObj ? fileObj.name : "";
      const screenshot_digest = await computeFileDigest(fileObj);

      fetch("/api/deposit", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({
          user_id: currentUserId,
          bank: selectedDepositBank,
          amount,
          receipt_date,
          receipt_time,
          recipient_name,
          qr_payload,
          receipt_ref,
          screenshot_name,
          screenshot_digest
        })
      }).then(r => r.json()).then(res => {
        closeModal("depositModal");
        showAlert(res.message);
        if (res.ok) {
          document.getElementById("receiptRef").value = "";
          document.getElementById("depositQr").value = "";
          if (fileInput) fileInput.value = "";
        }
        pollState();
      });
    }

    function submitWithdraw() {
      const amount = parseFloat(document.getElementById("withdrawAmount").value);
      const account_number = document.getElementById("withdrawAccount").value.trim();
      const full_name = document.getElementById("withdrawFullName").value.trim();
      fetch("/api/withdraw", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({
          user_id: currentUserId,
          method: selectedWithdrawBank,
          amount,
          account_number,
          full_name
        })
      }).then(r => r.json()).then(res => {
        closeModal("withdrawModal");
        showAlert(res.message);
        if (res.ok) {
          document.getElementById("withdrawAccount").value = "";
          document.getElementById("withdrawFullName").value = "";
        }
        pollState();
      });
    }

    function approveWithdraw(reqId) {
      fetch("/api/withdraw/approve", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({ request_id: reqId })
      }).then(r => r.json()).then(res => {
        showAlert(res.message);
        pollState();
      });
    }

    function rejectWithdraw(reqId) {
      fetch("/api/withdraw/reject", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({ request_id: reqId })
      }).then(r => r.json()).then(res => {
        showAlert(res.message);
        pollState();
      });
    }

    function submitTransfer() {
      const phone = document.getElementById("transferPhone").value.trim();
      const amount = parseFloat(document.getElementById("transferAmount").value);
      fetch("/api/transfer", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({ from_user_id: currentUserId, phone, amount })
      }).then(r => r.json()).then(res => {
        closeModal("transferModal");
        showAlert(res.message);
        if (res.ok) document.getElementById("transferPhone").value = "";
        pollState();
      });
    }

    function submitReferral() {
      const new_user_id = document.getElementById("newInviteId").value.trim();
      const name = document.getElementById("newInviteName").value.trim();
      if (!new_user_id) { showAlert("ID"); return; }
      fetch("/api/referral_register", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({ inviter_id: currentUserId, new_user_id, name })
      }).then(r => r.json()).then(res => {
        closeModal("referralModal");
        showAlert(res.message);
        pollState();
      });
    }

    function submitSupport() {
      const message = document.getElementById("supportInput").value.trim();
      fetch("/api/support/send", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({ user_id: currentUserId, message })
      }).then(r => r.json()).then(res => {
        showAlert(res.message);
        if (res.ok) document.getElementById("supportInput").value = "";
        pollState();
      });
    }

    function build5x5BoardElement(board, calledSet, winCoordsSet) {
      const g = document.createElement("div");
      g.className = "board-5x5";
      ["B", "I", "N", "G", "O"].forEach(lbl => {
        const h = document.createElement("div");
        h.className = "b-hdr";
        h.textContent = lbl;
        g.appendChild(h);
      });
      for (let r = 0; r < 5; r++) {
        for (let c = 0; c < 5; c++) {
          const val = board[r][c];
          const cell = document.createElement("div");
          cell.className = "b-cell";
          const coordKey = `${r},${c}`;
          if (val === null) {
            cell.textContent = "FREE";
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

    function render(state) {
      latestState = state;
      const u = state.users[currentUserId];
      const isStarted = Boolean(u && u.started);
      const isReg = Boolean(u && u.registered);

      document.getElementById("botStartGate").classList.toggle("hidden", isStarted);
      document.getElementById("registrationGate").classList.toggle("hidden", !isStarted || isReg);
      const showOuter = isStarted && isReg;
      const showGame = isStarted && isReg && gameVisible;
      document.getElementById("outerBotHome").classList.toggle("hidden", !showOuter);
      document.getElementById("bottomMenuWrap").classList.toggle("hidden", !showOuter);
      document.getElementById("gameSection").classList.toggle("open", showGame);

      if (!(isStarted && isReg)) {
        return;
      }

      const hist = (u && u.history) ? u.history.slice().reverse() : [];
      document.getElementById("historyList").innerHTML = hist.map(h =>
        `<div style="padding:5px 0; border-bottom:1px solid #cbd5e1;">
          <strong>[${h.time}] ${h.title}</strong>: ${h.amount_delta >= 0 ? "+" : ""}${h.amount_delta.toFixed(2)} ETB
        </div>`
      ).join("");

      const reqs = state.withdraw_requests || [];
      document.getElementById("withdrawAdminList").innerHTML = reqs.slice().reverse().map(r => {
        const copyVal = `${r.account_number} - ${r.full_name} (${r.amount.toFixed(2)} ETB)`;
        const safeCopy = copyVal.replace(/'/g, "\\'");
        const statusLabel = r.status === "pending"
          ? "ፕሮሰስ ላይ ነው / ፔንዲንግ ላይ ነው (Pending)"
          : "ሰክሰስ (Approved / ብሩ ገብቷል)";
        return `<div class="info-card">
          <div><strong>${r.amount.toFixed(2)} ETB</strong> (${r.method}) • <strong>${statusLabel}</strong></div>
          <div class="copy-row">
            <span><strong>${r.account_number}</strong> | <strong>${r.full_name}</strong></span>
            <button type="button" class="b-btn" style="padding:4px 8px;" onclick="copyText('${safeCopy}')">Copy</button>
          </div>
          ${r.status === "pending"
            ? `<div style="display:flex; gap:6px; margin-top:6px;">
                 <button class="b-btn primary" style="padding:5px 12px;" onclick="approveWithdraw('${r.id}')">Approve</button>
               </div>`
            : `<div style="color:var(--green-dark); font-weight:800; margin-top:4px;">✓ Success (${r.amount.toFixed(2)} ETB)</div>`
          }
        </div>`;
      }).join("");

      const sup = state.support_messages || [];
      document.getElementById("supportList").innerHTML = sup.slice().reverse().map(s =>
        `<div style="padding:4px 0; border-bottom:1px solid #cbd5e1;"><strong>${s.user_name}:</strong> ${s.message}</div>`
      ).join("");

      const b = state.bingo;
      const maxC = b.max_cartelas || 200;
      document.getElementById("playersVal").textContent = String(b.cartela_count);
      document.getElementById("prizeVal").textContent = `${b.net_prize_pool.toFixed(2)} ETB`;
      document.getElementById("betSelect").value = String(Math.round(b.bet_amount));
      document.getElementById("timerVal").textContent = b.phase === "selecting" ? `${b.seconds_left}s` : b.phase.toUpperCase();

      const selPanel = document.getElementById("selectPanel");
      const activeBoardPanel = document.getElementById("activeBoardPanel");
      if (b.phase === "selecting") {
        selPanel.classList.remove("hidden");
        activeBoardPanel.classList.add("hidden");
        lastSpokenCall = "";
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

      const calledArr = b.called_numbers || [];
      const calledSet = new Set(calledArr);
      const latestNum = calledArr.length ? calledArr[calledArr.length - 1] : null;
      const calls = b.called_formatted || [];
      const latestCall = calls.length ? calls[calls.length - 1] : "-";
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

      const winPanel = document.getElementById("winnerPanel");
      const winDetails = document.getElementById("winnerDetails");
      if (b.phase === "finished" && b.winners && b.winners.length > 0) {
        winPanel.classList.remove("hidden");
        winDetails.innerHTML = "";
        b.winners.forEach(w => {
          const item = document.createElement("div");
          item.className = "win-card-item";
          const winSet = new Set((w.line_coords || []).map(pt => `${pt[0]},${pt[1]}`));
          item.innerHTML = `
            <div style="font-weight:900; font-size:13px;">${w.user_name} — Cartela #${w.cartela_id}</div>
            <div style="font-size:11px; color:var(--muted); margin:2px 0 6px 0;">
              Bet ${Number(w.bet_amount || b.bet_amount).toFixed(0)} • Won <strong>${Number(w.prize_won).toFixed(2)} ETB</strong>
            </div>
          `;
          if (w.board) {
            item.appendChild(build5x5BoardElement(w.board, calledSet, winSet));
          }
          winDetails.appendChild(item);
        });
      } else {
        winPanel.classList.add("hidden");
      }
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

    renderFormationsGrid();
    renderDepositAccount();
    updateInviteLinkPreview();
    pollState();
    setInterval(pollState, 600);
  </script>
</body>
</html>
"""



# ==========================================
# TELEGRAM BOT API MENU & WEBHOOK / POLLING HANDLER
# ==========================================
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
WEBAPP_URL = os.environ.get("WEBAPP_URL", "").strip()


def build_tg_reply_keyboard(lang: str = "am", web_app_url: str = "") -> dict:
    labels = {
        "am": {
            "play": "🎮 Play Bingo",
            "bal": "💰 Balance",
            "dep": "💳 Deposit",
            "wd": "💸 Withdraw",
            "tr": "⇄ Transfer",
            "hist": "📜 History",
            "inv": "👥 Invite",
            "lang": "🌐 Language",
            "rules": "🆘 Help & Rules",
        },
        "en": {
            "play": "🎮 Play Bingo",
            "bal": "💰 Balance",
            "dep": "💳 Deposit",
            "wd": "💸 Withdraw",
            "tr": "⇄ Transfer",
            "hist": "📜 History",
            "inv": "👥 Invite",
            "lang": "🌐 Language",
            "rules": "🆘 Help & Rules",
        },
        "ti": {
            "play": "🎮 Play Bingo",
            "bal": "💰 Balance",
            "dep": "💳 Deposit",
            "wd": "💸 Withdraw",
            "tr": "⇄ Transfer",
            "hist": "📜 History",
            "inv": "👥 Invite",
            "lang": "🌐 Language",
            "rules": "🆘 Help & Rules",
        },
        "om": {
            "play": "🎮 Play Bingo",
            "bal": "💰 Balance",
            "dep": "💳 Deposit",
            "wd": "💸 Withdraw",
            "tr": "⇄ Transfer",
            "hist": "📜 History",
            "inv": "👥 Invite",
            "lang": "🌐 Language",
            "rules": "🆘 Help & Rules",
        },
    }
    L = labels.get(lang, labels["am"])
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


def tg_api_call(method: str, payload: dict):
    if not BOT_TOKEN:
        return None
    import urllib.request, json
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def handle_telegram_update(update: dict):
    msg = update.get("message") or update.get("edited_message")
    if not msg:
        return
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    from_user = msg.get("from") or {}
    tg_uid = str(from_user.get("id") or chat_id or "tg_user")
    full_name = " ".join([p for p in [from_user.get("first_name"), from_user.get("last_name")] if p]) or from_user.get("username") or "Telegram User"

    user = get_user(tg_uid, full_name)
    lang = CURRENT_LANG.get("code", "am")

    if msg.get("contact"):
        contact = msg.get("contact") or {}
        phone = str(contact.get("phone_number") or "").strip()
        c_name = " ".join([p for p in [contact.get("first_name"), contact.get("last_name")] if p]) or full_name
        user["started"] = True
        first_reg = not bool(user.get("registered"))
        user["registered"] = True
        user["name"] = c_name
        if phone:
            user["phone"] = phone
        bonus_msg = ""
        if first_reg and not user.get("welcome_bonus_claimed"):
            user["welcome_bonus_claimed"] = True
            user["wallet_balance"] = round(user["wallet_balance"] + WELCOME_BONUS_ETB, 2)
            record_history(tg_uid, "Welcome Bonus (+10 ETB)", WELCOME_BONUS_ETB, "Telegram contact registration")
            bonus_msg = f"\n🎁 +{WELCOME_BONUS_ETB:.0f} ETB Welcome Bonus!"
        tg_api_call("sendMessage", {
            "chat_id": chat_id,
            "text": f"ተመዝግበዋል ({c_name})!{bonus_msg}\nከታች ባለው ሜኑ ይጠቀሙ፦",
            "reply_markup": build_tg_reply_keyboard(lang, WEBAPP_URL),
        })
        return

    text = (msg.get("text") or "").strip()
    if text.startswith("/start"):
        user["started"] = True
        if not user.get("registered"):
            tg_api_call("sendMessage", {
                "chat_id": chat_id,
                "text": "እንኳን ደህና መጡ! ለመመዝገብ ከታች ያለውን 📱 Share Contact ይንኩ።",
                "reply_markup": build_tg_contact_keyboard(),
            })
        else:
            tg_api_call("sendMessage", {
                "chat_id": chat_id,
                "text": f"እንኳን ደህና መጡ {user['name']}! ባላንስ: {user['wallet_balance']:.2f} ETB",
                "reply_markup": build_tg_reply_keyboard(lang, WEBAPP_URL),
            })
        return

    if not user.get("registered"):
        tg_api_call("sendMessage", {
            "chat_id": chat_id,
            "text": "መጀመሪያ 📱 Share Contact በመንካት ይመዝገቡ።",
            "reply_markup": build_tg_contact_keyboard(),
        })
        return

    low = text.lower()
    if "balance" in low or "ባላንስ" in low:
        tg_api_call("sendMessage", {
            "chat_id": chat_id,
            "text": f"💰 Balance: {user['wallet_balance']:.2f} ETB",
            "reply_markup": build_tg_reply_keyboard(lang, WEBAPP_URL),
        })
    elif "deposit" in low or "ዲፖዚት" in low:
        lines = [f"💳 Deposit (Min 10 ETB):"]
        for k, v in PAYMENT_ACCOUNTS.items():
            lines.append(f"• {v['bank']}: {v['account_number']} ({v['account_name']})")
        tg_api_call("sendMessage", {
            "chat_id": chat_id,
            "text": "\n".join(lines),
            "reply_markup": build_tg_reply_keyboard(lang, WEBAPP_URL),
        })
    elif "withdraw" in low or "ዊዝድሮው" in low:
        tg_api_call("sendMessage", {
            "chat_id": chat_id,
            "text": f"💸 Withdraw (Min 10 ETB): Balance {user['wallet_balance']:.2f} ETB. Support: {ADMIN_USERNAME}",
            "reply_markup": build_tg_reply_keyboard(lang, WEBAPP_URL),
        })
    elif "history" in low or "ታሪክ" in low:
        hist = user.get("history") or []
        if not hist:
            htxt = "📜 History: ባዶ ነው።"
        else:
            htxt = "📜 History:\n" + "\n".join([f"• {h['title']}: {h['amount_delta']:+.2f} ETB" for h in hist[-8:]])
        tg_api_call("sendMessage", {
            "chat_id": chat_id,
            "text": htxt,
            "reply_markup": build_tg_reply_keyboard(lang, WEBAPP_URL),
        })
    elif "invite" in low or "ጋብዝ" in low:
        link = f"https://t.me/{BOT_USERNAME}?start=inv_{tg_uid}"
        tg_api_call("sendMessage", {
            "chat_id": chat_id,
            "text": f"👥 Invite (+10 ETB):\n{link}",
            "reply_markup": build_tg_reply_keyboard(lang, WEBAPP_URL),
        })
    elif "language" in low or "ቋንቋ" in low:
        order = ["am", "en", "ti", "om"]
        nxt = order[(order.index(lang) + 1) % len(order)]
        CURRENT_LANG["code"] = nxt
        tg_api_call("sendMessage", {
            "chat_id": chat_id,
            "text": f"🌐 Language: {nxt.upper()}",
            "reply_markup": build_tg_reply_keyboard(nxt, WEBAPP_URL),
        })
    elif "help" in low or "rules" in low or "ህግ" in low:
        tg_api_call("sendMessage", {
            "chat_id": chat_id,
            "text": f"🆘 Help & Rules:\n• Cartelas 1–200 (45s selection)\n• Min Deposit/Withdraw: 10 ETB\n• Support: {ADMIN_USERNAME}",
            "reply_markup": build_tg_reply_keyboard(lang, WEBAPP_URL),
        })
    else:
        tg_api_call("sendMessage", {
            "chat_id": chat_id,
            "text": "ከታች ካሉት ሜኑዎች ይምረጡ።",
            "reply_markup": build_tg_reply_keyboard(lang, WEBAPP_URL),
        })


@app.route("/webhook/telegram", methods=["POST"])
def webhook_telegram():
    handle_telegram_update(request.get_json(force=True) or {})
    return jsonify({"ok": True})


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

    first_registration = not bool(user.get("registered"))
    user["name"] = name
    if phone:
        user["phone"] = phone
    user["registered"] = True

    bonus_text = ""
    if first_registration and not user.get("welcome_bonus_claimed"):
        user["welcome_bonus_claimed"] = True
        user["wallet_balance"] = round(user["wallet_balance"] + WELCOME_BONUS_ETB, 2)
        record_history(user_id, "Welcome Bonus (+10 ETB)", WELCOME_BONUS_ETB, "First time /start registration")
        bonus_text = f" የመጀመሪያ ጊዜ ምዝገባ ስለሆነ +{WELCOME_BONUS_ETB:.0f} ETB ተሰጥቶዎታል።"

    return jsonify({
        "ok": True,
        "wallet_balance": user["wallet_balance"],
        "message": f"ተመዝግበዋል! ከታች ባለው ሜኑ Deposit፣ Withdraw፣ History፣ Invite፣ Language፣ Help & Rules ወይም Play Bingo (Start) መጠቀም ይችላሉ።{bonus_text}",
    })


@app.route("/api/set_language", methods=["POST"])
def api_set_language():
    data = request.get_json(force=True)
    lang = data.get("lang", "am")
    if lang in ("am", "en", "ti", "om"):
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
    if not (u.get("started") and u.get("registered")):
        return jsonify({"ok": False, "message": "መጀመሪያ /start ብለው ይመዝገቡ።"})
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
    user_id = data.get("user_id", "user_demo")
    u = get_user(user_id)
    if not (u.get("started") and u.get("registered")):
        return jsonify({"ok": False, "message": "መጀመሪያ /start ብለው ይመዝገቡ።"})
    bet = float(data.get("bet", 10.0))
    if bet not in BINGO_ROOMS:
        BINGO_ROOMS[bet] = make_bingo_room(bet, 0)
    BINGO_ACTIVE_BET["bet"] = bet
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

    if not (user.get("started") and user.get("registered")):
        return jsonify({"ok": False, "message": "መጀመሪያ /start ብለው ይመዝገቡ።"})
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
    if not (user.get("started") and user.get("registered")):
        return jsonify({"ok": False, "message": "መጀመሪያ /start ብለው ይመዝገቡ።"})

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
    if not (user.get("started") and user.get("registered")):
        return jsonify({"ok": False, "message": "መጀመሪያ /start ብለው ይመዝገቡ።"})

    method = data.get("method", "Telebirr")
    amount = float(data.get("amount", 0))
    account_number = str(data.get("account_number", "")).strip()
    full_name = str(data.get("full_name", "")).strip()

    if amount < 10:
        return jsonify({"ok": False, "message": "ዝቅተኛው የማውጣት መጠን 10 ETB ነው (Min 10 ETB)።"})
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
        "message": f"ጥያቄዎ ወደ አድሚን ({ADMIN_USERNAME}) ተልኳል። ፕሮሰስ ላይ ነው / ፔንዲንግ ላይ ነው ({amount:.2f} ETB - {method})።",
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
    if not (sender.get("started") and sender.get("registered")):
        return jsonify({"ok": False, "message": "መጀመሪያ /start ብለው ይመዝገቡ።"})

    phone = str(data.get("phone", "")).strip()
    amount = float(data.get("amount", 0))

    if amount <= 0 or sender["wallet_balance"] < amount:
        return jsonify({"ok": False, "message": "በቂ ባላንስ የለህም"})

    clean_phone = phone.replace(" ", "").replace("-", "")
    if not clean_phone:
        return jsonify({"ok": False, "message": "09..."})

    receiver = find_user_by_phone_or_id(clean_phone)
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
    if not (inviter.get("started") and inviter.get("registered")):
        return jsonify({"ok": False, "message": "መጀመሪያ /start ብለው ይመዝገቡ።"})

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
    inviter["wallet_balance"] = round(inviter["wallet_balance"] + REFERRAL_BONUS_ETB, 2)
    record_history(inviter_id, "+10", REFERRAL_BONUS_ETB, new_user["name"])
    return jsonify({"ok": True, "message": "+10.00 ETB"})


if __name__ == "__main__":
    if BOT_TOKEN:
        import threading
        def _poll_tg():
            offset = None
            while True:
                params = {"timeout": 25}
                if offset is not None:
                    params["offset"] = offset
                res = tg_api_call("getUpdates", params)
                if res and res.get("ok"):
                    for upd in res.get("result") or []:
                        offset = upd["update_id"] + 1
                        handle_telegram_update(upd)
                time.sleep(0.5)
        threading.Thread(target=_poll_tg, daemon=True).start()
    app.run(host="0.0.0.0", port=5000, debug=True)
