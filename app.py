import math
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
    "cbe": {
        "bank": "CBE",
        "account_number": "1000682528641",
        "account_name": "Enyachew Amerga",
    },
    "telebirr": {
        "bank": "Telebirr",
        "account_number": "0944123180",
        "account_name": "Enyachew",
    },
}

USERS: Dict[str, dict] = {
    "user_demo": {
        "user_id": "user_demo",
        "name": "Player 1",
        "wallet_balance": 200.0,
        "registered": True,
        "invited_by": None,
        "referral_bonus_given": False,
        "history": [],
    },
    "user_2": {
        "user_id": "user_2",
        "name": "Player 2",
        "wallet_balance": 100.0,
        "registered": True,
        "invited_by": None,
        "referral_bonus_given": False,
        "history": [],
    },
    "user_3": {
        "user_id": "user_3",
        "name": "Player 3",
        "wallet_balance": 100.0,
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
SELECT_DURATION_SEC = 60
BINGO_STAKES = [10.0, 20.0, 30.0, 40.0, 50.0, 100.0, 200.0]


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
                f"Bingo Win (#{entry['cartela_id']})",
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


# ==========================================
# VIP BINGO FRONTEND UI
# ==========================================
HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="am">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>VIP Bingo</title>
  <style>
    :root {
      --bg: #070d19;
      --panel: #0e1729;
      --tile: #19243b;
      --tile-border: #273654;
      --gold: #f59e0b;
      --gold-bright: #fbbf24;
      --emerald: #0f766e;
      --emerald-bright: #14b8a6;
      --blue-call: #1d4ed8;
      --text: #f8fafc;
      --muted: #94a3b8;
    }
    * { box-sizing: border-box; font-family: "Noto Sans Ethiopic", system-ui, -apple-system, sans-serif; }
    body {
      margin: 0;
      background: var(--bg);
      color: var(--text);
      padding-bottom: 64px;
      min-height: 100vh;
    }
    .app-shell {
      max-width: 440px;
      margin: 0 auto;
      min-height: 100vh;
    }

    /* Top Bar */
    .top-bar {
      background: #0b1220;
      border-bottom: 1px solid var(--tile-border);
      padding: 10px 12px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      position: sticky;
      top: 0;
      z-index: 30;
    }
    .brand-wrap { display: flex; align-items: center; gap: 7px; }
    .vip-pill {
      background: linear-gradient(135deg, var(--gold-bright), var(--gold));
      color: #070d19;
      font-weight: 900;
      font-size: 11px;
      padding: 2px 7px;
      border-radius: 6px;
    }
    .brand-name { font-weight: 900; font-size: 15px; }
    .player-sel {
      background: var(--tile);
      color: var(--text);
      border: 1px solid var(--tile-border);
      border-radius: 8px;
      padding: 5px 7px;
      font-size: 12px;
      font-weight: 700;
    }

    /* 4 Stat Cards (Live Cartela/Player Count, Prize, Stake, Timer) */
    .stats-row {
      display: grid;
      grid-template-columns: repeat(4, 1fr);
      gap: 6px;
      padding: 10px 12px 6px 12px;
    }
    .stat-card {
      background: var(--panel);
      border: 1px solid var(--tile-border);
      border-radius: 10px;
      padding: 7px 4px;
      text-align: center;
    }
    .stat-lbl { font-size: 10px; color: var(--muted); font-weight: 700; }
    .stat-val { font-size: 12px; color: var(--gold-bright); font-weight: 800; margin-top: 2px; }
    .stat-sel {
      width: 100%;
      margin-top: 2px;
      background: var(--tile);
      color: var(--text);
      border: 1px solid var(--tile-border);
      border-radius: 6px;
      font-size: 11px;
      font-weight: 800;
      padding: 2px 2px;
    }

    /* Wallet + Deposit & Withdraw Row */
    .pad { padding: 4px 12px 12px 12px; }
    .wallet-strip {
      background: var(--panel);
      border: 1px solid rgba(245, 158, 11, 0.4);
      border-radius: 10px;
      padding: 8px 12px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-size: 13px;
      font-weight: 800;
      margin-bottom: 8px;
    }
    .dw-grid {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 8px;
      margin-bottom: 8px;
    }
    .dw-btn {
      border: none;
      border-radius: 10px;
      padding: 10px;
      font-size: 13px;
      font-weight: 900;
      cursor: pointer;
    }
    .dw-btn.dep {
      background: linear-gradient(135deg, #10b981, #059669);
      color: #ffffff;
    }
    .dw-btn.wd {
      background: linear-gradient(135deg, var(--gold-bright), var(--gold));
      color: #070d19;
    }

    /* Utility Actions */
    .util-grid {
      display: grid;
      grid-template-columns: repeat(5, 1fr);
      gap: 5px;
      margin-bottom: 10px;
    }
    .util-btn {
      background: var(--panel);
      border: 1px solid var(--tile-border);
      color: var(--text);
      border-radius: 8px;
      padding: 6px 2px;
      font-size: 10px;
      font-weight: 800;
      cursor: pointer;
    }

    /* Cartela Selection (1-200 | Max 2) */
    .panel-box {
      background: var(--panel);
      border: 1px solid var(--tile-border);
      border-radius: 14px;
      padding: 12px;
      margin-bottom: 10px;
    }
    .panel-hdr {
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 10px;
      font-weight: 900;
      font-size: 14px;
    }
    .badge-info {
      background: var(--tile);
      border: 1px solid var(--tile-border);
      color: var(--gold-bright);
      border-radius: 7px;
      padding: 3px 8px;
      font-size: 11px;
      font-weight: 800;
    }
    .cartela-grid {
      display: grid;
      grid-template-columns: repeat(5, 1fr);
      gap: 7px;
      max-height: 310px;
      overflow-y: auto;
      padding-right: 2px;
    }
    .c-btn {
      background: var(--tile);
      border: 1px solid var(--tile-border);
      color: var(--text);
      border-radius: 999px;
      padding: 8px 2px;
      font-size: 13px;
      font-weight: 800;
      cursor: pointer;
    }
    .c-btn.mine {
      background: linear-gradient(135deg, var(--gold-bright), var(--gold));
      color: #070d19;
      border-color: var(--gold-bright);
    }
    .c-btn.taken {
      background: #111827;
      color: #475569;
      border-color: #1e293b;
      text-decoration: line-through;
      cursor: not-allowed;
    }
    .picked-row {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      margin-top: 8px;
    }
    .picked-chip {
      background: rgba(245, 158, 11, 0.16);
      border: 1px solid var(--gold);
      color: var(--gold-bright);
      border-radius: 8px;
      padding: 4px 9px;
      font-size: 12px;
      font-weight: 800;
    }

    /* Bingo Board & Called Numbers View */
    .board-section-title {
      font-size: 18px;
      font-weight: 900;
      margin: 4px 0 3px 0;
      color: var(--text);
    }
    .board-sub-id {
      font-size: 13px;
      font-weight: 800;
      color: var(--muted);
      margin-bottom: 8px;
    }
    .bingo-card {
      background: var(--panel);
      border: 1px solid var(--tile-border);
      border-radius: 14px;
      padding: 10px;
      margin-bottom: 12px;
    }
    .bingo-5x5 {
      display: grid;
      grid-template-columns: repeat(5, 1fr);
      gap: 7px;
    }
    .col-hdr {
      font-weight: 900;
      font-size: 14px;
      text-align: center;
      padding: 7px 0;
      border-radius: 8px;
    }
    .col-hdr.b { color: #38bdf8; }
    .col-hdr.i { color: #f87171; }
    .col-hdr.n { color: #34d399; }
    .col-hdr.g { color: #a78bfa; }
    .col-hdr.o { color: #fbbf24; }

    .cell-tile {
      background: var(--tile);
      border: 1px solid var(--tile-border);
      border-radius: 9px;
      padding: 10px 2px;
      text-align: center;
      font-size: 15px;
      font-weight: 800;
      color: var(--text);
    }
    .cell-tile.free {
      background: #115e59;
      border-color: var(--emerald-bright);
      color: #ffffff;
      font-size: 11px;
      font-weight: 900;
    }
    .cell-tile.marked {
      background: #0f766e;
      border-color: var(--emerald-bright);
      color: #ffffff;
    }

    .calls-section-title {
      font-size: 18px;
      font-weight: 900;
      margin: 10px 0 8px 0;
      color: var(--text);
    }
    .current-call-box {
      font-size: 26px;
      font-weight: 900;
      color: #38bdf8;
      margin-bottom: 10px;
    }
    .called-pills-grid {
      display: grid;
      grid-template-columns: repeat(4, 1fr);
      gap: 7px;
    }
    .call-pill {
      background: var(--tile);
      border: 1px solid var(--tile-border);
      border-radius: 8px;
      padding: 8px 4px;
      text-align: center;
      font-size: 13px;
      font-weight: 800;
      color: var(--text);
    }
    .call-pill.latest {
      background: var(--blue-call);
      border-color: #60a5fa;
      color: #ffffff;
    }

    .winner-box {
      background: rgba(15, 118, 110, 0.25);
      border: 1.5px solid var(--emerald-bright);
      border-radius: 12px;
      padding: 12px;
      margin-top: 12px;
    }

    /* Bottom Bar */
    .bottom-bar {
      position: fixed;
      bottom: 0;
      left: 50%;
      transform: translateX(-50%);
      width: 100%;
      max-width: 440px;
      background: #0b1220;
      border-top: 1px solid var(--tile-border);
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 8px;
      padding: 8px 12px;
      z-index: 35;
    }
    .b-btn {
      background: var(--tile);
      border: 1px solid var(--tile-border);
      color: var(--text);
      border-radius: 9px;
      padding: 8px;
      font-size: 12px;
      font-weight: 800;
      cursor: pointer;
    }
    .b-btn.gold {
      background: linear-gradient(135deg, var(--gold-bright), var(--gold));
      color: #070d19;
      border: none;
    }

    /* Modals */
    .modal-bg {
      position: fixed;
      inset: 0;
      background: rgba(0, 0, 0, 0.75);
      display: none;
      align-items: center;
      justify-content: center;
      padding: 16px;
      z-index: 70;
    }
    .modal-bg.open { display: flex; }
    .modal-box {
      background: var(--panel);
      border: 1px solid var(--tile-border);
      border-radius: 14px;
      padding: 16px;
      width: 100%;
      max-width: 380px;
      max-height: 88vh;
      overflow-y: auto;
      color: var(--text);
    }
    .modal-box input, .modal-box select, .modal-box textarea {
      width: 100%;
      background: var(--tile);
      color: var(--text);
      border: 1px solid var(--tile-border);
      border-radius: 8px;
      padding: 8px 10px;
      margin: 6px 0 12px 0;
      font-size: 13px;
    }
    .info-box {
      background: var(--tile);
      border: 1px solid var(--tile-border);
      border-radius: 9px;
      padding: 8px 10px;
      font-size: 12px;
      line-height: 1.5;
      margin-bottom: 10px;
    }
    .hidden { display: none !important; }
  </style>
</head>
<body>
  <div class="app-shell">
    <div class="top-bar">
      <div class="brand-wrap">
        <span class="vip-pill">VIP</span>
        <span class="brand-name" id="headerTitle">VIP Bingo</span>
      </div>
      <select id="userSelect" class="player-sel" onchange="onUserChange()">
        <option value="user_demo">Player 1</option>
        <option value="user_2">Player 2</option>
        <option value="user_3">Player 3</option>
      </select>
    </div>

    <div class="stats-row">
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
          <option value="40">40 ETB</option>
          <option value="50">50 ETB</option>
          <option value="100">100 ETB</option>
          <option value="200">200 ETB</option>
        </select>
      </div>
      <div class="stat-card">
        <div class="stat-lbl" id="lblTimer">ሰዓት</div>
        <div class="stat-val" id="timerVal">60s</div>
      </div>
    </div>

    <div class="pad">
      <div class="wallet-strip">
        <span id="walletText">200.00 ETB</span>
        <span style="font-size:11px; color:var(--muted);">@ethio_keno_play_26</span>
      </div>

      <div class="dw-grid">
        <button class="dw-btn dep" id="btnDeposit" onclick="openModal('depositModal')">+ ዲፖዚት</button>
        <button class="dw-btn wd" id="btnWithdraw" onclick="openModal('withdrawModal')">- ዊዝድሮው</button>
      </div>

      <div class="util-grid">
        <button class="util-btn" id="btnTransfer" onclick="openModal('transferModal')">⇄ ማስተላለፍ</button>
        <button class="util-btn" id="btnHistory" onclick="openModal('historyModal')">📜 ታሪክ</button>
        <button class="util-btn" id="btnInvite" onclick="openModal('referralModal')">🎁 +10</button>
        <button class="util-btn" id="btnLang" onclick="openModal('langModal')">🌐 ቋንቋ</button>
        <button class="util-btn" id="btnSupport" onclick="openModal('supportModal')">📩 ሰፖርት</button>
      </div>

      <!-- Cartela Selection (1-200 | Max 2) -->
      <div id="selectPanel" class="panel-box">
        <div class="panel-hdr">
          <span id="lblSelectCartela">ካርቴላ (1–200)</span>
          <span class="badge-info">Max 2 • Auto</span>
        </div>
        <div id="cartelaGrid" class="cartela-grid"></div>
        <div id="pickedRow" class="picked-row"></div>
      </div>

      <!-- Active Board & Called Numbers View -->
      <div id="activeBoardPanel" class="hidden">
        <div class="board-section-title" id="lblBoardTitle">የተመረጡ ቢንጎ ቦርድ</div>
        <div id="myBoardsList"></div>

        <div class="calls-section-title" id="lblCallsTitle">የወጡ ቁጥሮች (1–75)</div>
        <div class="current-call-box" id="currentCallText">-</div>
        <div id="calledPillsGrid" class="called-pills-grid"></div>
      </div>

      <div id="winnerPanel" class="winner-box hidden">
        <div style="font-weight:900; font-size:14px; color:var(--emerald-bright);">🏆 Bingo</div>
        <div id="winnerDetails" style="font-size:12px; margin-top:6px;"></div>
      </div>
    </div>

    <div class="bottom-bar">
      <button class="b-btn" id="btnNewRound" onclick="newRound()">↻ New Round</button>
      <button class="b-btn gold" id="btnRefresh" onclick="pollState()">⟳ Refresh</button>
    </div>
  </div>

  <!-- Modals -->
  <div id="alertModal" class="modal-bg">
    <div class="modal-box" style="text-align:center;">
      <div id="alertMsg" style="font-size:14px; font-weight:800; margin-bottom:14px;"></div>
      <button class="b-btn gold" style="padding:7px 22px;" onclick="closeModal('alertModal')">OK</button>
    </div>
  </div>

  <div id="depositModal" class="modal-bg">
    <div class="modal-box">
      <div style="font-weight:900; font-size:15px; margin-bottom:8px;">+ ዲፖዚት</div>
      <div class="info-box">
        <div><strong>CBE:</strong> 1000682528641 — Enyachew Amerga</div>
        <div><strong>Telebirr:</strong> 0944123180 — Enyachew</div>
      </div>
      <select id="bankSelect">
        <option value="CBE">CBE (1000682528641)</option>
        <option value="Telebirr">Telebirr (0944123180)</option>
      </select>
      <input type="number" id="depositAmount" value="100" min="1" />
      <input type="text" id="receiptRef" placeholder="Receipt / Ref" />
      <div style="display:flex; gap:8px; justify-content:flex-end;">
        <button class="b-btn" onclick="closeModal('depositModal')">Close</button>
        <button class="b-btn gold" onclick="submitDeposit()">Confirm</button>
      </div>
    </div>
  </div>

  <div id="withdrawModal" class="modal-bg">
    <div class="modal-box">
      <div style="font-weight:900; font-size:15px; margin-bottom:8px;">- ዊዝድሮው (@ethio_keno_play_26)</div>
      <select id="withdrawMethod">
        <option value="Telebirr">Telebirr (0944123180)</option>
        <option value="CBE">CBE (1000682528641)</option>
      </select>
      <input type="number" id="withdrawAmount" value="50" min="1" />
      <div style="display:flex; gap:8px; justify-content:flex-end; margin-bottom:10px;">
        <button class="b-btn" onclick="closeModal('withdrawModal')">Close</button>
        <button class="b-btn gold" onclick="submitWithdraw()">Request</button>
      </div>
      <div id="withdrawAdminList"></div>
    </div>
  </div>

  <div id="transferModal" class="modal-bg">
    <div class="modal-box">
      <div style="font-weight:900; font-size:15px; margin-bottom:8px;">⇄ ማስተላለፍ</div>
      <select id="transferTo">
        <option value="user_2">Player 2</option>
        <option value="user_3">Player 3</option>
        <option value="user_demo">Player 1</option>
      </select>
      <input type="number" id="transferAmount" value="20" min="1" />
      <div style="display:flex; gap:8px; justify-content:flex-end;">
        <button class="b-btn" onclick="closeModal('transferModal')">Close</button>
        <button class="b-btn gold" onclick="submitTransfer()">Send</button>
      </div>
    </div>
  </div>

  <div id="historyModal" class="modal-bg">
    <div class="modal-box">
      <div style="font-weight:900; font-size:15px; margin-bottom:8px;">📜 ታሪክ</div>
      <div id="historyList" style="font-size:12px;"></div>
      <div style="display:flex; justify-content:flex-end; margin-top:10px;">
        <button class="b-btn" onclick="closeModal('historyModal')">Close</button>
      </div>
    </div>
  </div>

  <div id="referralModal" class="modal-bg">
    <div class="modal-box">
      <div style="font-weight:900; font-size:15px; margin-bottom:8px;">🎁 +10 ETB (Once)</div>
      <select id="inviterSelect">
        <option value="user_demo">Player 1</option>
        <option value="user_2">Player 2</option>
        <option value="user_3">Player 3</option>
      </select>
      <input type="text" id="newInviteId" placeholder="New User ID" />
      <input type="text" id="newInviteName" placeholder="Name" />
      <div style="display:flex; gap:8px; justify-content:flex-end;">
        <button class="b-btn" onclick="closeModal('referralModal')">Close</button>
        <button class="b-btn gold" onclick="submitReferral()">Register</button>
      </div>
    </div>
  </div>

  <div id="supportModal" class="modal-bg">
    <div class="modal-box">
      <div style="font-weight:900; font-size:15px; margin-bottom:8px;">📩 @ethio_keno_play_26</div>
      <div class="info-box">
        <div><strong>CBE:</strong> 1000682528641 — Enyachew Amerga</div>
        <div><strong>Telebirr:</strong> 0944123180 — Enyachew</div>
      </div>
      <textarea id="supportInput" rows="3" placeholder="@ethio_keno_play_26"></textarea>
      <div style="display:flex; gap:8px; justify-content:flex-end; margin-bottom:10px;">
        <button class="b-btn" onclick="closeModal('supportModal')">Close</button>
        <button class="b-btn gold" onclick="submitSupport()">Send</button>
      </div>
      <div id="supportList" style="font-size:11px;"></div>
    </div>
  </div>

  <div id="langModal" class="modal-bg">
    <div class="modal-box">
      <div style="font-weight:900; font-size:15px; margin-bottom:8px;">🌐 ቋንቋ</div>
      <select id="langSelect" onchange="onLangChange()">
        <option value="am">አማርኛ</option>
        <option value="en">English</option>
        <option value="om">Afaan Oromo</option>
      </select>
      <div style="display:flex; justify-content:flex-end;">
        <button class="b-btn gold" onclick="closeModal('langModal')">OK</button>
      </div>
    </div>
  </div>

  <script>
    let currentUserId = "user_demo";
    let currentLang = "am";
    let latestState = null;

    const I18N = {
      am: {
        title: "VIP Bingo", players: "ተጫዋች", prize: "አሸናፊ", bet: "ስቴክ", timer: "ሰዓት",
        dep: "+ ዲፖዚት", wd: "- ዊዝድሮው", tr: "⇄ ማስተላለፍ", hist: "📜 ታሪክ",
        inv: "🎁 +10", lang: "🌐 ቋንቋ", sup: "📩 ሰፖርት", cartela: "ካርቴላ (1–200)",
        boardTitle: "የተመረጡ ቢንጎ ቦርድ", callsTitle: "የወጡ ቁጥሮች (1–75)"
      },
      en: {
        title: "VIP Bingo", players: "Players", prize: "Prize", bet: "Stake", timer: "Timer",
        dep: "+ Deposit", wd: "- Withdraw", tr: "⇄ Transfer", hist: "📜 History",
        inv: "🎁 +10", lang: "🌐 Lang", sup: "📩 Support", cartela: "Cartela (1–200)",
        boardTitle: "Selected Bingo Boards", callsTitle: "Called Numbers (1–75)"
      },
      om: {
        title: "VIP Bingo", players: "Taphattoota", prize: "Badhaasa", bet: "Hanga", timer: "Yeroo",
        dep: "+ Galchi", wd: "- Baasuu", tr: "⇄ Dabarsuu", hist: "📜 Seenaa",
        inv: "🎁 +10", lang: "🌐 Afaan", sup: "📩 Deeggarsa", cartela: "Kaartelaa (1–200)",
        boardTitle: "Gabatee Biingoo", callsTitle: "Lakkoofsota Ba'an (1–75)"
      }
    };

    function applyLang(lang) {
      currentLang = lang;
      const t = I18N[lang] || I18N.am;
      document.getElementById("langSelect").value = lang;
      document.getElementById("headerTitle").textContent = t.title;
      document.getElementById("lblPlayers").textContent = t.players;
      document.getElementById("lblPrize").textContent = t.prize;
      document.getElementById("lblBet").textContent = t.bet;
      document.getElementById("lblTimer").textContent = t.timer;
      document.getElementById("btnDeposit").textContent = t.dep;
      document.getElementById("btnWithdraw").textContent = t.wd;
      document.getElementById("btnTransfer").textContent = t.tr;
      document.getElementById("btnHistory").textContent = t.hist;
      document.getElementById("btnInvite").textContent = t.inv;
      document.getElementById("btnLang").textContent = t.lang;
      document.getElementById("btnSupport").textContent = t.sup;
      document.getElementById("lblSelectCartela").textContent = t.cartela;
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
      const bank = document.getElementById("bankSelect").value;
      const amount = parseFloat(document.getElementById("depositAmount").value);
      const receipt_ref = document.getElementById("receiptRef").value.trim();
      fetch("/api/deposit", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({ user_id: currentUserId, bank, amount, receipt_ref })
      }).then(r => r.json()).then(res => {
        closeModal("depositModal");
        showAlert(res.message);
        if (res.ok) document.getElementById("receiptRef").value = "";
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
      if (!new_user_id) { showAlert("ID"); return; }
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
      document.getElementById("walletText").textContent = `${bal} ETB`;

      const hist = (u && u.history) ? u.history.slice().reverse() : [];
      document.getElementById("historyList").innerHTML = hist.map(h =>
        `<div style="padding:5px 0; border-bottom:1px solid #273654;">
          <strong>[${h.time}] ${h.title}</strong>: ${h.amount_delta >= 0 ? "+" : ""}${h.amount_delta.toFixed(2)} ETB
        </div>`
      ).join("");

      const reqs = state.withdraw_requests || [];
      document.getElementById("withdrawAdminList").innerHTML = reqs.slice().reverse().map(r =>
        `<div class="info-box">
          <div>${r.user_name} — ${r.amount.toFixed(2)} ETB (${r.method}) • ${r.status}</div>
          ${r.status === "pending" ? `<button class="b-btn gold" style="margin-top:6px; padding:4px 10px;" onclick="approveWithdraw('${r.id}')">Approve</button>` : ""}
        </div>`
      ).join("");

      const sup = state.support_messages || [];
      document.getElementById("supportList").innerHTML = sup.slice().reverse().map(s =>
        `<div style="padding:4px 0; border-bottom:1px solid #273654;"><strong>${s.user_name}:</strong> ${s.message}</div>`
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

      document.getElementById("pickedRow").innerHTML = myCartelas.map(cid =>
        `<span class="picked-chip">#${cid}</span>`
      ).join("");

      const boardsList = document.getElementById("myBoardsList");
      boardsList.innerHTML = "";
      const calledSet = new Set(b.called_numbers);
      myCartelas.forEach(cid => {
        const board = b.cartela_boards[String(cid)];
        const sub = document.createElement("div");
        sub.className = "board-sub-id";
        sub.textContent = `ካርቴላ #${cid}`;
        boardsList.appendChild(sub);

        const card = document.createElement("div");
        card.className = "bingo-card";
        const g = document.createElement("div");
        g.className = "bingo-5x5";

        [["B", "b"], ["I", "i"], ["N", "n"], ["G", "g"], ["O", "o"]].forEach(([lbl, cls]) => {
          const h = document.createElement("div");
          h.className = `col-hdr ${cls}`;
          h.textContent = lbl;
          g.appendChild(h);
        });

        for (let r = 0; r < 5; r++) {
          for (let c = 0; c < 5; c++) {
            const val = board[r][c];
            const cell = document.createElement("div");
            cell.className = "cell-tile";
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
        pill.className = "call-pill";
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
        return jsonify({"ok": False, "message": "0.00 ETB"})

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
    bank = data.get("bank", "CBE")
    amount = float(data.get("amount", 0))
    receipt_ref = str(data.get("receipt_ref", "")).strip()
    if amount <= 0 or not receipt_ref:
        return jsonify({"ok": False, "message": "!"})
    norm_ref = receipt_ref.upper()
    if norm_ref in VERIFIED_RECEIPTS:
        return jsonify({"ok": False, "message": "Duplicate"})
    user = get_user(user_id)
    user["registered"] = True
    VERIFIED_RECEIPTS[norm_ref] = {"user_id": user_id, "bank": bank, "amount": amount, "verified_at": time.time()}
    user["wallet_balance"] = round(user["wallet_balance"] + amount, 2)
    record_history(user_id, f"+ {bank}", amount, norm_ref)
    return jsonify({"ok": True, "wallet_balance": user["wallet_balance"], "message": f"+{amount:.2f} ETB"})


@app.route("/api/withdraw", methods=["POST"])
def api_withdraw():
    data = request.get_json(force=True)
    user_id = data.get("user_id", "user_demo")
    method = data.get("method", "Telebirr")
    amount = float(data.get("amount", 0))
    user = get_user(user_id)
    if amount <= 0 or user["wallet_balance"] < amount:
        return jsonify({"ok": False, "message": "0.00 ETB"})
    user["wallet_balance"] = round(user["wallet_balance"] - amount, 2)
    record_history(user_id, f"- {method}", -amount, ADMIN_USERNAME)
    WITHDRAW_REQUESTS.append({
        "id": f"wd_{len(WITHDRAW_REQUESTS) + 1}_{int(time.time())}",
        "user_id": user_id,
        "user_name": user["name"],
        "method": method,
        "amount": amount,
        "status": "pending",
    })
    return jsonify({"ok": True, "wallet_balance": user["wallet_balance"], "message": ADMIN_USERNAME})


@app.route("/api/withdraw/approve", methods=["POST"])
def api_withdraw_approve():
    data = request.get_json(force=True)
    req_id = data.get("request_id")
    for req in WITHDRAW_REQUESTS:
        if req["id"] == req_id:
            req["status"] = "completed"
            record_history(req["user_id"], f"✓ {req['method']}", 0.0, f"{req['amount']:.2f} ETB")
            return jsonify({"ok": True, "message": "✓"})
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
        return jsonify({"ok": False, "message": "0.00 ETB"})
    sender["wallet_balance"] = round(sender["wallet_balance"] - amount, 2)
    receiver["wallet_balance"] = round(receiver["wallet_balance"] + amount, 2)
    record_history(from_id, f"→ {receiver['name']}", -amount)
    record_history(to_id, f"← {sender['name']}", amount)
    return jsonify({"ok": True, "message": f"{amount:.2f} ETB"})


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
        return jsonify({"ok": False, "message": "Already registered"})
    new_user = get_user(new_user_id, name or f"Player_{new_user_id[-4:]}")
    new_user["registered"] = True
    new_user["invited_by"] = inviter_id
    new_user["referral_bonus_given"] = True
    inviter["wallet_balance"] = round(inviter["wallet_balance"] + REFERRAL_BONUS_ETB, 2)
    record_history(inviter_id, "+10", REFERRAL_BONUS_ETB, new_user["name"])
    return jsonify({"ok": True, "message": "+10.00 ETB"})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)
