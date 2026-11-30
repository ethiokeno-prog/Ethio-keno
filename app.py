import math
import os
import random
import time
from typing import Dict, List, Optional, Tuple
from flask import Flask, jsonify, render_template_string, request

app = Flask(__name__)

# ==========================================
# 75-BALL CARTELA GENERATOR (1-200)
# ==========================================
def generate_cartela_board(cartela_id: int) -> List[List[Optional[int]]]:
    """
    Generates a deterministic 5x5 Bingo board for each cartela_id.
    B: 1-15, I: 16-30, N: 31-45 (center FREE), G: 46-60, O: 61-75
    """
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
    cid: generate_cartela_board(cid) for cid in range(1, 201)
}


def check_bingo_win(board: List[List[Optional[int]]], marked_set: set) -> Tuple[bool, List[Tuple[int, int]]]:
    def is_marked(r: int, c: int) -> bool:
        val = board[r][c]
        return val is None or val in marked_set

    for r in range(5):
        if all(is_marked(r, c) for c in range(5)):
            return True, [(r, c) for c in range(5)]

    for c in range(5):
        if all(is_marked(r, c) for r in range(5)):
            return True, [(r, c) for r in range(5)]

    if all(is_marked(i, i) for i in range(5)):
        return True, [(i, i) for i in range(5)]

    if all(is_marked(i, 4 - i) for i in range(5)):
        return True, [(i, 4 - i) for i in range(5)]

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
# ACCOUNTS, ADMIN & SYSTEM STATE
# ==========================================
ADMIN_USERNAME = "@ethio_keno_play_26"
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

# Balances start at 0.00 ETB (no fake preloaded balance)
USERS: Dict[str, dict] = {
    "user_demo": {
        "user_id": "user_demo",
        "name": "Player 1",
        "wallet_balance": 0.0,
        "registered": True,
        "invited_by": None,
        "referral_bonus_given": False,
        "history": [],
    },
    "user_2": {
        "user_id": "user_2",
        "name": "Player 2",
        "wallet_balance": 0.0,
        "registered": True,
        "invited_by": None,
        "referral_bonus_given": False,
        "history": [],
    },
    "user_3": {
        "user_id": "user_3",
        "name": "Player 3",
        "wallet_balance": 0.0,
        "registered": True,
        "invited_by": None,
        "referral_bonus_given": False,
        "history": [],
    },
}

SUPPORT_MESSAGES: List[dict] = []
REFERRAL_BONUS_ETB = 10.0
COMMISSION_RATE = 0.20
VERIFIED_RECEIPTS: Dict[str, dict] = {}
WITHDRAW_REQUESTS: List[dict] = []
SELECT_DURATION_SEC = 45
BINGO_STAKES = [10.0, 20.0, 30.0, 50.0, 100.0]


def record_history(user_id: str, title: str, amount_delta: float, note: str = ""):
    u = USERS.get(user_id)
    if not u:
        return
    u.setdefault("history", []).append({
        "time": time.strftime("%H:%M:%S"),
        "title": title,
        "amount_delta": amount_delta,
        "note": note,
    })


def make_bingo_room(bet_amount: float) -> dict:
    pool = list(range(1, 76))
    random.shuffle(pool)
    return {
        "bet_amount": bet_amount,
        "mode": "automatic",
        "phase": "selecting",                  # "selecting" | "drawing" | "finished"
        "phase_started_at": time.time(),
        "select_duration": SELECT_DURATION_SEC,
        "taken_cartelas": {},                  # cartela_id (int) -> {"user_id": str, "user_name": str}
        "called_numbers": [],
        "remaining_pool": pool,
        "winners": [],
        "total_pot": 0.0,
        "net_prize_pool": 0.0,
        "last_draw_time": 0.0,
        "draw_interval": 1.8,
        "auto_clear_at": 0.0,
        "auto_clear_delay": 4.0,
    }


BINGO_ROOMS: Dict[float, dict] = {
    stake: make_bingo_room(stake) for stake in BINGO_STAKES
}
BINGO_ACTIVE_BET = {"bet": 10.0}
CURRENT_LANG = {"code": "am"}


def get_current_bingo_room() -> dict:
    bet = BINGO_ACTIVE_BET["bet"]
    if bet not in BINGO_ROOMS:
        BINGO_ROOMS[bet] = make_bingo_room(bet)
    return BINGO_ROOMS[bet]


def get_user(user_id: str, name: Optional[str] = None) -> dict:
    if user_id not in USERS:
        USERS[user_id] = {
            "user_id": user_id,
            "name": name or f"Player_{user_id[-4:]}",
            "wallet_balance": 0.0,
            "registered": False,
            "invited_by": None,
            "referral_bonus_given": False,
            "history": [],
        }
    elif name:
        USERS[user_id]["name"] = name
    return USERS[user_id]


def calculate_room_prize(room: dict) -> Tuple[float, float, int]:
    cartela_count = len(room["taken_cartelas"])
    bet = room["bet_amount"]
    gross_pool = round(cartela_count * bet, 2)
    net_pool = round(gross_pool * (1.0 - COMMISSION_RATE), 2)
    return gross_pool, net_pool, cartela_count


def reset_bingo_room(room: dict):
    pool = list(range(1, 76))
    random.shuffle(pool)
    room["phase"] = "selecting"
    room["phase_started_at"] = time.time()
    room["select_duration"] = SELECT_DURATION_SEC
    room["taken_cartelas"] = {}
    room["called_numbers"] = []
    room["remaining_pool"] = pool
    room["winners"] = []
    room["total_pot"] = 0.0
    room["net_prize_pool"] = 0.0
    room["last_draw_time"] = 0.0
    room["auto_clear_at"] = 0.0


def _record_bingo_winners(room: dict, winning_entries: List[dict]):
    gross_pool, net_pool, _ = calculate_room_prize(room)
    room["total_pot"] = gross_pool
    room["net_prize_pool"] = net_pool

    if winning_entries:
        share = round(net_pool / len(winning_entries), 2)
        for entry in winning_entries:
            entry["prize_won"] = share
            u = get_user(entry["user_id"], entry["user_name"])
            u["wallet_balance"] = round(u["wallet_balance"] + share, 2)
            record_history(
                entry["user_id"],
                f"ኢትዮ ቢንጎ Win (#{entry['cartela_id']})",
                share,
                f"{room['bet_amount']} ETB",
            )
        room["winners"] = winning_entries
        room["phase"] = "finished"
        room["auto_clear_at"] = time.time() + room["auto_clear_delay"]
    elif not room["remaining_pool"]:
        room["winners"] = []
        room["phase"] = "finished"
        room["auto_clear_at"] = time.time() + room["auto_clear_delay"]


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
        _record_bingo_winners(room, winning_entries)


def advance_bingo_tick():
    now = time.time()
    for room in BINGO_ROOMS.values():
        phase = room["phase"]
        if phase == "selecting":
            elapsed = now - room["phase_started_at"]
            if elapsed >= room["select_duration"]:
                if len(room["taken_cartelas"]) > 0:
                    room["phase"] = "drawing"
                    room["last_draw_time"] = now
                    gross_pool, net_pool, _ = calculate_room_prize(room)
                    room["total_pot"] = gross_pool
                    room["net_prize_pool"] = net_pool
                else:
                    room["phase_started_at"] = now

        elif phase == "drawing":
            if now - room["last_draw_time"] >= room["draw_interval"]:
                room["last_draw_time"] = now
                if room["remaining_pool"]:
                    next_num = room["remaining_pool"].pop()
                    room["called_numbers"].append(next_num)
                    evaluate_auto_bingo(room)
                else:
                    _record_bingo_winners(room, [])

        elif phase == "finished":
            if room["auto_clear_at"] and now >= room["auto_clear_at"]:
                reset_bingo_room(room)


def verify_deposit_proof(
    bank: str,
    receipt_text: str,
    screenshot_name: str,
    amount: float,
) -> Tuple[bool, str]:
    """
    Verifies deposit screenshot or receipt text/reference before crediting balance.
    Returns (is_valid, result_message_or_key).
    """
    acct_info = PAYMENT_ACCOUNTS.get(bank, PAYMENT_ACCOUNTS["CBE"])
    expected_acct = acct_info["account_number"]
    raw_text = (receipt_text or "").strip()
    clean_alnum = "".join(ch for ch in raw_text.upper() if ch.isalnum())
    has_screenshot = bool(screenshot_name and screenshot_name.strip())

    if amount <= 0:
        return False, "ትክክል አይደለም፡ እባክዎ ትክክለኛ የብር መጠን (Amount) ያስገቡ።"

    if not clean_alnum and not has_screenshot:
        return False, "ትክክል አይደለም፡ የክፍያ ስክሪንሾት ያያይዙ ወይም የደረሰኝ ቁጥር/ጽሁፍ ይላኩ።"

    # If text is provided, check for obviously invalid/short/fake text
    if raw_text and not has_screenshot:
        if any(bad in raw_text.lower() for bad in ["fake", "test", "invalid", "fail", "0000"]):
            return False, f"ትክክል አይደለም፡ የ{bank} ({expected_acct}) ደረሰኝ መረጃ ተቀባይነት አላገኘም።"
        if len(clean_alnum) < 6:
            return False, "ትክክል አይደለም፡ የደረሰኝ ኮድ/ጽሁፍ በጣም አጭር ነው።"

    if has_screenshot:
        ext = os.path.splitext(screenshot_name.strip().lower())[1]
        if ext and ext not in {".png", ".jpg", ".jpeg", ".webp", ".heic"}:
            return False, "ትክክል አይደለም፡ የሚፈቀደው የስክሪንሾት ፎቶ ፋይል ብቻ ነው።"

    proof_key = clean_alnum if len(clean_alnum) >= 6 else f"IMG_{screenshot_name.strip().upper()}_{int(amount)}"
    if proof_key in VERIFIED_RECEIPTS:
        return False, "ትክክል አይደለም፡ ይህ ደረሰኝ/ስክሪንሾት ቀደም ሲል ጥቅም ላይ ውሏል።"

    return True, proof_key


# ==========================================
# ETHIO BINGO — LIGHT MINI APP + BOT FLOW
# ==========================================
HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="am">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>ኢትዮ ቢንጎ</title>
  <style>
    :root {
      --bg: #f3f5f8;
      --white: #ffffff;
      --soft: #eef2f6;
      --border: #d8e0e8;
      --ink: #0f172a;
      --muted: #526071;
      --green: #0f766e;
      --green-dark: #115e59;
      --gold: #d97706;
      --blue: #1d4ed8;
    }
    * { box-sizing: border-box; font-family: "Noto Sans Ethiopic", system-ui, -apple-system, sans-serif; }
    body {
      margin: 0;
      background: var(--bg);
      color: var(--ink);
      padding-bottom: 64px;
      min-height: 100vh;
    }
    .shell {
      max-width: 440px;
      margin: 0 auto;
      background: var(--white);
      min-height: 100vh;
      border-left: 1px solid var(--border);
      border-right: 1px solid var(--border);
    }

    /* Header */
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
    .top-controls { display: flex; gap: 6px; }
    .top-sel {
      background: var(--soft);
      color: var(--ink);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 4px 7px;
      font-size: 12px;
      font-weight: 800;
    }

    /* 4 Stat Cards: Players, Winner Prize, Bet (Stake), Timer */
    .stats-grid {
      display: grid;
      grid-template-columns: repeat(4, 1fr);
      gap: 6px;
      padding: 10px 12px 6px 12px;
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

    .pad { padding: 4px 12px 12px 12px; }

    /* Balance Bar + Deposit / Withdraw */
    .bal-bar {
      background: var(--green-dark);
      color: #ffffff;
      border-radius: 10px;
      padding: 9px 12px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-size: 13px;
      font-weight: 900;
      margin-bottom: 8px;
    }
    .dw-row {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 8px;
      margin-bottom: 8px;
    }
    .btn-dep {
      background: var(--green);
      color: #ffffff;
      border: none;
      border-radius: 10px;
      padding: 10px;
      font-size: 13px;
      font-weight: 900;
      cursor: pointer;
    }
    .btn-wd {
      background: var(--gold);
      color: #ffffff;
      border: none;
      border-radius: 10px;
      padding: 10px;
      font-size: 13px;
      font-weight: 900;
      cursor: pointer;
    }

    /* Utility Buttons */
    .util-row {
      display: grid;
      grid-template-columns: repeat(5, 1fr);
      gap: 5px;
      margin-bottom: 10px;
    }
    .util-btn {
      background: var(--soft);
      color: var(--ink);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 6px 2px;
      font-size: 10px;
      font-weight: 800;
      cursor: pointer;
    }

    /* Cartela Selection (1-200 | Max 2) */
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
      max-height: 290px;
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

    /* Board & Called Numbers */
    .sec-title {
      font-size: 16px;
      font-weight: 900;
      margin: 8px 0 3px 0;
      color: var(--ink);
    }
    .sub-cartela {
      font-size: 12px;
      font-weight: 800;
      color: var(--muted);
      margin-bottom: 6px;
    }
    .board-card {
      background: var(--white);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 8px;
      margin-bottom: 10px;
    }
    .board-5x5 {
      display: grid;
      grid-template-columns: repeat(5, 1fr);
      gap: 6px;
    }
    .b-hdr {
      text-align: center;
      font-weight: 900;
      font-size: 13px;
      padding: 6px 0;
      background: var(--soft);
      border-radius: 7px;
    }
    .b-cell {
      background: var(--soft);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 9px 2px;
      text-align: center;
      font-size: 14px;
      font-weight: 800;
      color: var(--ink);
    }
    .b-cell.free, .b-cell.marked {
      background: var(--green);
      border-color: var(--green-dark);
      color: #ffffff;
    }
    .current-call {
      font-size: 24px;
      font-weight: 900;
      color: var(--blue);
      margin-bottom: 8px;
    }
    .calls-grid {
      display: grid;
      grid-template-columns: repeat(4, 1fr);
      gap: 6px;
    }
    .call-item {
      background: var(--soft);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 7px 4px;
      text-align: center;
      font-size: 12px;
      font-weight: 800;
    }
    .call-item.latest {
      background: var(--blue);
      border-color: var(--blue);
      color: #ffffff;
    }
    .win-box {
      background: #ecfdf5;
      border: 1.5px solid var(--green);
      border-radius: 10px;
      padding: 10px;
      margin-top: 10px;
      font-size: 12px;
    }

    /* Bottom Bar */
    .bottom-bar {
      position: fixed;
      bottom: 0;
      left: 50%;
      transform: translateX(-50%);
      width: 100%;
      max-width: 440px;
      background: var(--white);
      border-top: 1px solid var(--border);
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 8px;
      padding: 8px 12px;
      z-index: 35;
    }
    .b-btn {
      background: var(--soft);
      color: var(--ink);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 8px;
      font-size: 12px;
      font-weight: 800;
      cursor: pointer;
    }
    .b-btn.primary {
      background: var(--green);
      color: #ffffff;
      border: none;
    }
    .b-btn.gold {
      background: var(--gold);
      color: #ffffff;
      border: none;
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
      max-width: 380px;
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
    .info-card {
      background: var(--soft);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 8px 10px;
      font-size: 12px;
      line-height: 1.5;
      margin-bottom: 8px;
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
    <div class="top-bar">
      <div class="brand-title" id="appTitle">ኢትዮ ቢንጎ</div>
      <div class="top-controls">
        <select id="userSelect" class="top-sel" onchange="onUserChange()">
          <option value="user_demo">Player 1</option>
          <option value="user_2">Player 2</option>
          <option value="user_3">Player 3</option>
        </select>
        <select id="langSelect" class="top-sel" onchange="onLangChange()">
          <option value="am">አማርኛ</option>
          <option value="en">English</option>
          <option value="om">Afaan Oromo</option>
        </select>
      </div>
    </div>

    <div class="stats-grid">
      <div class="stat-card">
        <div class="stat-lbl" id="lblPlayers">ተጫዋች</div>
        <div class="stat-val" id="playersVal">0</div>
      </div>
      <div class="stat-card">
        <div class="stat-lbl" id="lblPrize">አሸናፊ</div>
        <div class="stat-val" id="prizeVal">0.00 ETB</div>
      </div>
      <div class="stat-card">
        <div class="stat-lbl" id="lblBet">ስቴክ</div>
        <select id="betSelect" class="stat-sel" onchange="onBetChange()">
          <option value="10">10 ETB</option>
          <option value="20">20 ETB</option>
          <option value="30">30 ETB</option>
          <option value="50">50 ETB</option>
          <option value="100">100 ETB</option>
        </select>
      </div>
      <div class="stat-card">
        <div class="stat-lbl" id="lblTimer">ሰዓት</div>
        <div class="stat-val" id="timerVal">45s</div>
      </div>
    </div>

    <div class="pad">
      <div class="bal-bar">
        <span id="walletBalText">0.00 ETB</span>
        <span id="tgBalText" style="font-size:11px; opacity:0.9;">Telegram: 0.00 ETB</span>
      </div>

      <div class="dw-row">
        <button class="btn-dep" id="btnDeposit" onclick="openDepositFlow()">+ ዲፖዚት</button>
        <button class="btn-wd" id="btnWithdraw" onclick="openWithdrawFlow()">- ዊዝድሮው</button>
      </div>

      <div class="util-row">
        <button class="util-btn" id="btnTransfer" onclick="openModal('transferModal')">⇄ ማስተላለፍ</button>
        <button class="util-btn" id="btnHistory" onclick="openModal('historyModal')">📜 ታሪክ</button>
        <button class="util-btn" id="btnInvite" onclick="openModal('referralModal')">🎁 +10</button>
        <button class="util-btn" id="btnRules" onclick="openModal('rulesModal')">📖 ህግ</button>
        <button class="util-btn" id="btnSupport" onclick="openModal('supportModal')">📩 ሰፖርት</button>
      </div>

      <div id="selectPanel" class="card-box">
        <div class="card-hdr">
          <span id="lblCartela">ካርቴላ (1–200)</span>
          <span class="pill-tag">Max 2 • Auto</span>
        </div>
        <div id="cartelaGrid" class="cartela-grid"></div>
      </div>

      <div id="activeBoardPanel" class="hidden">
        <div class="sec-title" id="lblBoardTitle">የተመረጡ ቢንጎ ቦርድ</div>
        <div id="myBoardsList"></div>

        <div class="sec-title" id="lblCallsTitle">የወጡ ቁጥሮች (1–75)</div>
        <div class="current-call" id="currentCallText">-</div>
        <div id="calledPillsGrid" class="calls-grid"></div>
      </div>

      <div id="winnerPanel" class="win-box hidden">
        <div style="font-weight:900;">🏆 Bingo</div>
        <div id="winnerDetails" style="margin-top:4px;"></div>
      </div>
    </div>

    <div class="bottom-bar">
      <button class="b-btn" onclick="newRound()">↻ New Round</button>
      <button class="b-btn primary" onclick="pollState()">⟳ Refresh</button>
    </div>
  </div>

  <!-- Modals -->
  <div id="alertModal" class="modal-bg">
    <div class="modal-box" style="text-align:center;">
      <div id="alertMsg" style="font-size:13px; font-weight:800; line-height:1.5; margin-bottom:12px;"></div>
      <button class="b-btn primary" style="padding:7px 20px;" onclick="closeModal('alertModal')">OK</button>
    </div>
  </div>

  <!-- Step-by-Step Deposit Modal (Bank Choice -> Amount & Account -> Screenshot / Receipt Verification) -->
  <div id="depositModal" class="modal-bg">
    <div class="modal-box">
      <div style="font-weight:900; font-size:14px; margin-bottom:6px;">+ ዲፖዚት (Bot Verification)</div>
      <div style="font-size:12px; font-weight:800; color:var(--muted);">1. የክፍያ አማራጭ ይምረጡ (ቴሌብር ወይም ንግድ ባንክ)</div>
      <div class="choice-row">
        <button type="button" id="choiceTelebirr" class="choice-btn active" onclick="selectDepositBank('Telebirr')">ቴሌብር (Telebirr)</button>
        <button type="button" id="choiceCBE" class="choice-btn" onclick="selectDepositBank('CBE')">ንግድ ባንክ (CBE)</button>
      </div>

      <div id="depositAccountBox" class="info-card"></div>

      <div style="font-size:12px; font-weight:800; color:var(--muted);">2. የብር መጠን (Amount) ያስገቡ</div>
      <input type="number" id="depositAmount" value="50" min="1" placeholder="Amount (ETB)" />

      <div style="font-size:12px; font-weight:800; color:var(--muted);">3. ስክሪንሾት ወይም የደረሰኝ ጽሁፍ ለቦቱ ይላኩ</div>
      <input type="file" id="receiptFile" accept="image/*" />
      <input type="text" id="receiptRef" placeholder="Paste receipt text / reference (or screenshot)" />

      <div style="display:flex; gap:8px; justify-content:flex-end;">
        <button class="b-btn" onclick="closeModal('depositModal')">ዝጋ</button>
        <button class="b-btn primary" onclick="submitDeposit()">ለቦቱ ላክና አረጋግጥ</button>
      </div>
    </div>
  </div>

  <!-- Step-by-Step Withdraw Modal (Enter Amount -> Pending -> Admin Approve) -->
  <div id="withdrawModal" class="modal-bg">
    <div class="modal-box">
      <div style="font-weight:900; font-size:14px; margin-bottom:6px;">- ዊዝድሮው (@ethio_keno_play_26)</div>
      <div id="wdBalanceHint" class="info-card"></div>
      <select id="withdrawMethod">
        <option value="Telebirr">Telebirr (0944123180)</option>
        <option value="CBE">CBE (1000682528641)</option>
      </select>
      <input type="number" id="withdrawAmount" value="20" min="1" placeholder="የሚወጣውን አማውንት ይጻፉ" />
      <div style="display:flex; gap:8px; justify-content:flex-end; margin-bottom:10px;">
        <button class="b-btn" onclick="closeModal('withdrawModal')">ዝጋ</button>
        <button class="b-btn gold" onclick="submitWithdraw()">ጥያቄ ላክ (Pending)</button>
      </div>
      <div id="withdrawAdminList"></div>
    </div>
  </div>

  <div id="transferModal" class="modal-bg">
    <div class="modal-box">
      <div style="font-weight:900; font-size:14px; margin-bottom:8px;">⇄ ማስተላለፍ</div>
      <select id="transferTo">
        <option value="user_2">Player 2</option>
        <option value="user_3">Player 3</option>
        <option value="user_demo">Player 1</option>
      </select>
      <input type="number" id="transferAmount" value="10" min="1" />
      <div style="display:flex; gap:8px; justify-content:flex-end;">
        <button class="b-btn" onclick="closeModal('transferModal')">Close</button>
        <button class="b-btn primary" onclick="submitTransfer()">Send</button>
      </div>
    </div>
  </div>

  <div id="historyModal" class="modal-bg">
    <div class="modal-box">
      <div style="font-weight:900; font-size:14px; margin-bottom:8px;">📜 ታሪክ</div>
      <div id="historyList" style="font-size:12px;"></div>
      <div style="display:flex; justify-content:flex-end; margin-top:10px;">
        <button class="b-btn" onclick="closeModal('historyModal')">Close</button>
      </div>
    </div>
  </div>

  <div id="referralModal" class="modal-bg">
    <div class="modal-box">
      <div style="font-weight:900; font-size:14px; margin-bottom:8px;">🎁 +10 ETB (Once)</div>
      <select id="inviterSelect">
        <option value="user_demo">Player 1</option>
        <option value="user_2">Player 2</option>
        <option value="user_3">Player 3</option>
      </select>
      <input type="text" id="newInviteId" placeholder="New User ID" />
      <input type="text" id="newInviteName" placeholder="Name" />
      <div style="display:flex; gap:8px; justify-content:flex-end;">
        <button class="b-btn" onclick="closeModal('referralModal')">Close</button>
        <button class="b-btn primary" onclick="submitReferral()">Register</button>
      </div>
    </div>
  </div>

  <div id="rulesModal" class="modal-bg">
    <div class="modal-box">
      <div style="font-weight:900; font-size:14px; margin-bottom:8px;">📖 ህግ (@ethio_keno_play_26)</div>
      <div class="info-card">
        <div>• 1–200 Cartela • Max 2 • Automatic</div>
        <div>• Commission: 20% • Stake: 10–100 ETB</div>
        <div>• Referral: +10 ETB (once)</div>
        <div>• CBE: 1000682528641 — Enyachew Amerga</div>
        <div>• Telebirr: 0944123180 — Enyachew</div>
      </div>
      <div style="display:flex; justify-content:flex-end;">
        <button class="b-btn primary" onclick="closeModal('rulesModal')">OK</button>
      </div>
    </div>
  </div>

  <div id="supportModal" class="modal-bg">
    <div class="modal-box">
      <div style="font-weight:900; font-size:14px; margin-bottom:8px;">📩 @ethio_keno_play_26</div>
      <textarea id="supportInput" rows="3" placeholder="@ethio_keno_play_26"></textarea>
      <div style="display:flex; gap:8px; justify-content:flex-end; margin-bottom:10px;">
        <button class="b-btn" onclick="closeModal('supportModal')">Close</button>
        <button class="b-btn primary" onclick="submitSupport()">Send</button>
      </div>
      <div id="supportList" style="font-size:11px;"></div>
    </div>
  </div>

  <script>
    let currentUserId = "user_demo";
    let currentLang = "am";
    let selectedDepositBank = "Telebirr";
    let latestState = null;

    const ACCOUNTS = {
      Telebirr: { title: "ቴሌብር (Telebirr)", num: "0944123180", owner: "Enyachew" },
      CBE: { title: "ንግድ ባንክ (CBE)", num: "1000682528641", owner: "Enyachew Amerga" }
    };

    const I18N = {
      am: {
        title: "ኢትዮ ቢንጎ", players: "ተጫዋች", prize: "አሸናፊ", bet: "ስቴክ", timer: "ሰዓት",
        dep: "+ ዲፖዚት", wd: "- ዊዝድሮው", tr: "⇄ ማስተላለፍ", hist: "📜 ታሪክ",
        inv: "🎁 +10", rules: "📖 ህግ", sup: "📩 ሰፖርት", cartela: "ካርቴላ (1–200)",
        boardTitle: "የተመረጡ ቢንጎ ቦርድ", callsTitle: "የወጡ ቁጥሮች (1–75)"
      },
      en: {
        title: "Ethio Bingo", players: "Players", prize: "Prize", bet: "Stake", timer: "Timer",
        dep: "+ Deposit", wd: "- Withdraw", tr: "⇄ Transfer", hist: "📜 History",
        inv: "🎁 +10", rules: "📖 Rules", sup: "📩 Support", cartela: "Cartela (1–200)",
        boardTitle: "Selected Bingo Boards", callsTitle: "Called Numbers (1–75)"
      },
      om: {
        title: "Ethio Bingo", players: "Taphattoota", prize: "Badhaasa", bet: "Hanga", timer: "Yeroo",
        dep: "+ Galchi", wd: "- Baasuu", tr: "⇄ Dabarsuu", hist: "📜 Seenaa",
        inv: "🎁 +10", rules: "📖 Seera", sup: "📩 Deeggarsa", cartela: "Kaartelaa (1–200)",
        boardTitle: "Gabatee Biingoo", callsTitle: "Lakkoofsota Ba'an (1–75)"
      }
    };

    function renderDepositAccount() {
      const a = ACCOUNTS[selectedDepositBank] || ACCOUNTS.Telebirr;
      document.getElementById("choiceTelebirr").classList.toggle("active", selectedDepositBank === "Telebirr");
      document.getElementById("choiceCBE").classList.toggle("active", selectedDepositBank === "CBE");
      document.getElementById("depositAccountBox").innerHTML = `
        <div><strong>${a.title}</strong></div>
        <div>አካውንት፡ <strong>${a.num}</strong></div>
        <div>ስም፡ <strong>${a.owner}</strong></div>
      `;
    }

    function selectDepositBank(bank) {
      selectedDepositBank = bank;
      renderDepositAccount();
    }

    function openDepositFlow() {
      renderDepositAccount();
      openModal("depositModal");
    }

    function openWithdrawFlow() {
      const u = latestState && latestState.users ? latestState.users[currentUserId] : null;
      const bal = u ? u.wallet_balance.toFixed(2) : "0.00";
      document.getElementById("wdBalanceHint").innerHTML =
        `የአሁን ባላንስ፡ <strong>${bal} ETB</strong> • ጥያቄ ሲላክ መጀመሪያ <strong>Pending</strong> ይሆናል፣ ከዚያ አድሚን (@ethio_keno_play_26) ያጸድቃል።`;
      openModal("withdrawModal");
      pollState();
    }

    function applyLang(lang) {
      currentLang = lang;
      const t = I18N[lang] || I18N.am;
      document.getElementById("langSelect").value = lang;
      document.getElementById("appTitle").textContent = t.title;
      document.getElementById("lblPlayers").textContent = t.players;
      document.getElementById("lblPrize").textContent = t.prize;
      document.getElementById("lblBet").textContent = t.bet;
      document.getElementById("lblTimer").textContent = t.timer;
      document.getElementById("btnDeposit").textContent = t.dep;
      document.getElementById("btnWithdraw").textContent = t.wd;
      document.getElementById("btnTransfer").textContent = t.tr;
      document.getElementById("btnHistory").textContent = t.hist;
      document.getElementById("btnInvite").textContent = t.inv;
      document.getElementById("btnRules").textContent = t.rules;
      document.getElementById("btnSupport").textContent = t.sup;
      document.getElementById("lblCartela").textContent = t.cartela;
      document.getElementById("lblBoardTitle").textContent = t.boardTitle;
      document.getElementById("lblCallsTitle").textContent = t.callsTitle;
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

    function showAlert(msg) {
      document.getElementById("alertMsg").textContent = msg;
      openModal("alertModal");
    }
    function openModal(id) {
      document.getElementById(id).classList.add("open");
      if (id === "withdrawModal" || id === "historyModal" || id === "supportModal") pollState();
    }
    function closeModal(id) { document.getElementById(id).classList.remove("open"); }

    function onUserChange() {
      currentUserId = document.getElementById("userSelect").value;
      pollState();
    }

    function onBetChange() {
      const bet = parseFloat(document.getElementById("betSelect").value);
      fetch("/api/bingo/set_bet", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({ bet })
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

    function newRound() {
      fetch("/api/bingo/new_round", { method: "POST" }).then(() => pollState());
    }

    function submitDeposit() {
      const amount = parseFloat(document.getElementById("depositAmount").value);
      const receipt_ref = document.getElementById("receiptRef").value.trim();
      const fileInput = document.getElementById("receiptFile");
      const screenshot_name = (fileInput && fileInput.files && fileInput.files[0]) ? fileInput.files[0].name : "";
      fetch("/api/deposit", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({
          user_id: currentUserId,
          bank: selectedDepositBank,
          amount,
          receipt_ref,
          screenshot_name
        })
      }).then(r => r.json()).then(res => {
        closeModal("depositModal");
        showAlert(res.message);
        if (res.ok) {
          document.getElementById("receiptRef").value = "";
          if (fileInput) fileInput.value = "";
        }
        pollState();
      });
    }

    function submitWithdraw() {
      const method = document.getElementById("withdrawMethod").value;
      const amount = parseFloat(document.getElementById("withdrawAmount").value);
      fetch("/api/withdraw", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({ user_id: currentUserId, method, amount })
      }).then(r => r.json()).then(res => {
        closeModal("withdrawModal");
        showAlert(res.message);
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

    function submitTransfer() {
      const to_user_id = document.getElementById("transferTo").value;
      const amount = parseFloat(document.getElementById("transferAmount").value);
      fetch("/api/transfer", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({ from_user_id: currentUserId, to_user_id, amount })
      }).then(r => r.json()).then(res => {
        closeModal("transferModal");
        showAlert(res.message);
        pollState();
      });
    }

    function submitReferral() {
      const inviter_id = document.getElementById("inviterSelect").value;
      const new_user_id = document.getElementById("newInviteId").value.trim();
      const name = document.getElementById("newInviteName").value.trim();
      if (!new_user_id) { showAlert("ID ያስገቡ"); return; }
      fetch("/api/referral_register", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({ inviter_id, new_user_id, name })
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

    function render(state) {
      latestState = state;
      const u = state.users[currentUserId];
      const bal = u ? u.wallet_balance.toFixed(2) : "0.00";
      document.getElementById("walletBalText").textContent = `${bal} ETB`;
      document.getElementById("tgBalText").textContent = `Telegram: ${bal} ETB`;

      const hist = (u && u.history) ? u.history.slice().reverse() : [];
      document.getElementById("historyList").innerHTML = hist.map(h =>
        `<div style="padding:5px 0; border-bottom:1px solid #d8e0e8;">
          <strong>[${h.time}] ${h.title}</strong>: ${h.amount_delta >= 0 ? "+" : ""}${h.amount_delta.toFixed(2)} ETB
        </div>`
      ).join("");

      const reqs = state.withdraw_requests || [];
      document.getElementById("withdrawAdminList").innerHTML = reqs.slice().reverse().map(r =>
        `<div class="info-card">
          <div>${r.user_name} — <strong>${r.amount.toFixed(2)} ETB</strong> (${r.method}) • <strong>${r.status.toUpperCase()}</strong></div>
          ${r.status === "pending"
            ? `<button class="b-btn primary" style="margin-top:6px; padding:5px 10px;" onclick="approveWithdraw('${r.id}')">አድሚን ያጽድቅ (@ethio_keno_play_26)</button>`
            : `<div style="color:var(--green-dark); font-weight:800; margin-top:4px;">ጸድቋል (Approved)</div>`
          }
        </div>`
      ).join("");

      const sup = state.support_messages || [];
      document.getElementById("supportList").innerHTML = sup.slice().reverse().map(s =>
        `<div style="padding:4px 0; border-bottom:1px solid #d8e0e8;"><strong>${s.user_name}:</strong> ${s.message}</div>`
      ).join("");

      const b = state.bingo;
      document.getElementById("playersVal").textContent = String(b.cartela_count);
      document.getElementById("prizeVal").textContent = `${b.net_prize_pool.toFixed(2)} ETB`;
      document.getElementById("betSelect").value = String(Math.round(b.bet_amount));
      document.getElementById("timerVal").textContent = b.phase === "selecting" ? `${b.seconds_left}s` : b.phase.toUpperCase();

      const selPanel = document.getElementById("selectPanel");
      const activeBoardPanel = document.getElementById("activeBoardPanel");
      if (b.phase === "selecting") {
        selPanel.classList.remove("hidden");
        activeBoardPanel.classList.add("hidden");
      } else {
        selPanel.classList.add("hidden");
        activeBoardPanel.classList.remove("hidden");
      }

      const grid = document.getElementById("cartelaGrid");
      grid.innerHTML = "";
      const myCartelas = [];
      for (let cid = 1; cid <= 200; cid++) {
        const holder = b.taken_cartelas[String(cid)];
        const btn = document.createElement("button");
        btn.className = "c-btn";
        btn.textContent = cid;
        if (holder) {
          if (holder.user_id === currentUserId) {
            btn.classList.add("mine");
            myCartelas.push(cid);
          } else {
            btn.classList.add("taken");
          }
        }
        btn.onclick = () => pickCartela(cid);
        grid.appendChild(btn);
      }

      const boardsList = document.getElementById("myBoardsList");
      boardsList.innerHTML = "";
      const calledSet = new Set(b.called_numbers);
      myCartelas.forEach(cid => {
        const board = b.cartela_boards[String(cid)];
        const sub = document.createElement("div");
        sub.className = "sub-cartela";
        sub.textContent = `ካርቴላ #${cid}`;
        boardsList.appendChild(sub);

        const card = document.createElement("div");
        card.className = "board-card";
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
            if (val === null) {
              cell.textContent = "FREE";
              cell.classList.add("free");
            } else {
              cell.textContent = val;
              if (calledSet.has(val)) cell.classList.add("marked");
            }
            g.appendChild(cell);
          }
        }
        card.appendChild(g);
        boardsList.appendChild(card);
      });

      const calls = b.called_formatted || [];
      const latestCall = calls.length ? calls[calls.length - 1] : "-";
      document.getElementById("currentCallText").textContent = latestCall;

      const pillsGrid = document.getElementById("calledPillsGrid");
      pillsGrid.innerHTML = "";
      calls.forEach((lbl, idx) => {
        const pill = document.createElement("div");
        pill.className = "call-item";
        if (idx === calls.length - 1) pill.classList.add("latest");
        pill.textContent = lbl;
        pillsGrid.appendChild(pill);
      });

      const winPanel = document.getElementById("winnerPanel");
      const winDetails = document.getElementById("winnerDetails");
      if (b.phase === "finished") {
        winPanel.classList.remove("hidden");
        winDetails.innerHTML = (b.winners && b.winners.length)
          ? b.winners.map(w => `<div><strong>${w.user_name}</strong> (#${w.cartela_id}) — <strong>${w.prize_won.toFixed(2)} ETB</strong></div>`).join("")
          : "—";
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

    renderDepositAccount();
    pollState();
    setInterval(pollState, 750);
  </script>
</body>
</html>
"""


@app.route("/")
def index():
    return render_template_string(HTML_TEMPLATE)


@app.route("/api/set_language", methods=["POST"])
def api_set_language():
    data = request.get_json(force=True)
    lang = data.get("lang", "am")
    if lang in ("am", "en", "om"):
        CURRENT_LANG["code"] = lang
    return jsonify({"ok": True, "lang": CURRENT_LANG["code"]})


@app.route("/api/state")
def api_state():
    advance_bingo_tick()
    room = get_current_bingo_room()
    gross_pool, net_pool, cartela_count = calculate_room_prize(room)
    if room["phase"] == "selecting":
        room["total_pot"] = gross_pool
        room["net_prize_pool"] = net_pool

    seconds_left = 0
    if room["phase"] == "selecting":
        seconds_left = max(
            0,
            int(math.ceil(room["select_duration"] - (time.time() - room["phase_started_at"]))),
        )

    taken_boards = {
        str(cid): CARTELAS[int(cid)]
        for cid in room["taken_cartelas"].keys()
    }

    return jsonify({
        "lang": CURRENT_LANG["code"],
        "admin_username": ADMIN_USERNAME,
        "payment_accounts": PAYMENT_ACCOUNTS,
        "support_messages": SUPPORT_MESSAGES,
        "users": USERS,
        "withdraw_requests": WITHDRAW_REQUESTS,
        "bingo": {
            "mode": room["mode"],
            "bet_amount": room["bet_amount"],
            "phase": room["phase"],
            "seconds_left": seconds_left,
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
    msg = str(data.get("message", "")).strip()
    if not msg:
        return jsonify({"ok": False, "message": "!"})
    u = get_user(user_id)
    SUPPORT_MESSAGES.append({
        "user_id": user_id,
        "user_name": u["name"],
        "admin": ADMIN_USERNAME,
        "message": msg,
        "time": time.strftime("%H:%M:%S"),
    })
    return jsonify({"ok": True, "message": ADMIN_USERNAME})


@app.route("/api/bingo/set_bet", methods=["POST"])
def api_bingo_set_bet():
    data = request.get_json(force=True)
    bet = float(data.get("bet", 10.0))
    if bet not in BINGO_ROOMS:
        BINGO_ROOMS[bet] = make_bingo_room(bet)
    BINGO_ACTIVE_BET["bet"] = bet
    return jsonify({"ok": True})


@app.route("/api/bingo/pick_cartela", methods=["POST"])
def api_bingo_pick_cartela():
    room = get_current_bingo_room()
    data = request.get_json(force=True)
    user_id = data.get("user_id", "user_demo")
    cid = int(data.get("cartela_id", 0))
    user = get_user(user_id)

    if room["phase"] != "selecting":
        return jsonify({"ok": False, "message": "!"})
    if cid < 1 or cid > 200:
        return jsonify({"ok": False, "message": "1–200"})
    if cid in room["taken_cartelas"]:
        return jsonify({"ok": False, "message": "ካርቴላው ተይዟል"})

    user_cartelas = [k for k, v in room["taken_cartelas"].items() if v["user_id"] == user_id]
    if len(user_cartelas) >= 2:
        return jsonify({"ok": False, "message": "Max 2"})

    bet = room["bet_amount"]
    if user["wallet_balance"] < bet:
        return jsonify({"ok": False, "message": "0.00 ETB (መጀመሪያ ዲፖዚት ያድርጉ)"})

    user["wallet_balance"] = round(user["wallet_balance"] - bet, 2)
    room["taken_cartelas"][cid] = {"user_id": user["user_id"], "user_name": user["name"]}
    record_history(user_id, f"#{cid}", -bet, f"{bet} ETB")
    return jsonify({"ok": True})


@app.route("/api/bingo/new_round", methods=["POST"])
def api_bingo_new_round():
    room = get_current_bingo_room()
    reset_bingo_room(room)
    return jsonify({"ok": True})


@app.route("/api/deposit", methods=["POST"])
def api_deposit():
    data = request.get_json(force=True)
    user_id = data.get("user_id", "user_demo")
    bank = data.get("bank", "Telebirr")
    amount = float(data.get("amount", 0))
    receipt_ref = str(data.get("receipt_ref", "")).strip()
    screenshot_name = str(data.get("screenshot_name", "")).strip()

    ok, result_info = verify_deposit_proof(bank, receipt_ref, screenshot_name, amount)
    if not ok:
        return jsonify({"ok": False, "message": result_info})

    proof_key = result_info
    user = get_user(user_id)
    user["registered"] = True
    VERIFIED_RECEIPTS[proof_key] = {
        "user_id": user_id,
        "bank": bank,
        "amount": amount,
        "verified_at": time.time(),
    }
    user["wallet_balance"] = round(user["wallet_balance"] + amount, 2)
    record_history(user_id, f"+ {bank}", amount, proof_key)
    return jsonify({
        "ok": True,
        "wallet_balance": user["wallet_balance"],
        "message": f"ትክክል ነው! +{amount:.2f} ETB ወደ ባላንስዎ ገብቷል።",
    })


@app.route("/api/withdraw", methods=["POST"])
def api_withdraw():
    data = request.get_json(force=True)
    user_id = data.get("user_id", "user_demo")
    method = data.get("method", "Telebirr")
    amount = float(data.get("amount", 0))
    user = get_user(user_id)
    if amount <= 0 or user["wallet_balance"] < amount:
        return jsonify({"ok": False, "message": "በቂ ባላንስ የለም (0.00 ETB)"})
    user["wallet_balance"] = round(user["wallet_balance"] - amount, 2)
    record_history(user_id, f"- {method}", -amount, "Pending")
    WITHDRAW_REQUESTS.append({
        "id": f"wd_{len(WITHDRAW_REQUESTS) + 1}_{int(time.time())}",
        "user_id": user_id,
        "user_name": user["name"],
        "method": method,
        "amount": amount,
        "status": "pending",
    })
    return jsonify({
        "ok": True,
        "wallet_balance": user["wallet_balance"],
        "message": f"የ {amount:.2f} ETB ዊዝድሮው ጥያቄ በ Pending ላይ ነው። አድሚን ({ADMIN_USERNAME}) ሲያጸድቅ ይጠናቀቃል።",
    })


@app.route("/api/withdraw/approve", methods=["POST"])
def api_withdraw_approve():
    data = request.get_json(force=True)
    req_id = data.get("request_id")
    for req in WITHDRAW_REQUESTS:
        if req["id"] == req_id:
            req["status"] = "approved"
            record_history(req["user_id"], f"✓ {req['method']}", 0.0, f"{req['amount']:.2f} ETB")
            return jsonify({"ok": True, "message": f"ጸድቋል! {req['amount']:.2f} ETB ተከፍሏል።"})
    return jsonify({"ok": False, "message": "!"})


@app.route("/api/transfer", methods=["POST"])
def api_transfer():
    data = request.get_json(force=True)
    from_id = data.get("from_user_id", "user_demo")
    to_id = data.get("to_user_id")
    amount = float(data.get("amount", 0))
    if not to_id or from_id == to_id:
        return jsonify({"ok": False, "message": "!"})
    sender = get_user(from_id)
    receiver = get_user(to_id)
    if amount <= 0 or sender["wallet_balance"] < amount:
        return jsonify({"ok": False, "message": "በቂ ባላንስ የለም"})
    sender["wallet_balance"] = round(sender["wallet_balance"] - amount, 2)
    receiver["wallet_balance"] = round(receiver["wallet_balance"] + amount, 2)
    record_history(from_id, f"→ {receiver['name']}", -amount)
    record_history(to_id, f"← {sender['name']}", amount)
    return jsonify({"ok": True, "message": f"{amount:.2f} ETB ተላልፏል።"})


@app.route("/api/referral_register", methods=["POST"])
def api_referral_register():
    data = request.get_json(force=True)
    inviter_id = data.get("inviter_id")
    new_user_id = data.get("new_user_id", "").strip()
    name = data.get("name", "").strip()
    if not inviter_id or not new_user_id:
        return jsonify({"ok": False, "message": "!"})
    inviter = get_user(inviter_id)
    existing = USERS.get(new_user_id)
    if existing and existing.get("registered"):
        return jsonify({"ok": False, "message": "ቀደም ሲል ተመዝግቧል"})
    new_user = get_user(new_user_id, name or f"Player_{new_user_id[-4:]}")
    new_user["registered"] = True
    new_user["invited_by"] = inviter_id
    new_user["referral_bonus_given"] = True
    inviter["wallet_balance"] = round(inviter["wallet_balance"] + REFERRAL_BONUS_ETB, 2)
    record_history(inviter_id, "+10", REFERRAL_BONUS_ETB, new_user["name"])
    return jsonify({"ok": True, "message": "+10.00 ETB"})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)
