import math
import random
import time
from typing import Dict, List, Optional, Tuple
from flask import Flask, jsonify, render_template_string, request

app = Flask(__name__)

# ==========================================
# የቢንጎ ካርቴላ አመንጫጭ (Cartela Generator - 75-ball standard)
# ==========================================
def generate_cartela_board(cartela_id: int) -> List[List[Optional[int]]]:
    """
    ለእያንዳንዱ ካርቴላ (1-200) የራሱ የሆነ ወጥ የሆነ 5x5 የቢንጎ ቦርድ ያመነጫል።
    B: 1-15, I: 16-30, N: 31-45 (መሃል FREE), G: 46-60, O: 61-75
    """
    rng = random.Random(cartela_id * 1009 + 77)
    cols = [
        rng.sample(range(1, 16), 5),
        rng.sample(range(16, 31), 5),
        rng.sample(range(31, 46), 5),
        rng.sample(range(46, 61), 5),
        rng.sample(range(61, 76), 5),
    ]
    cols[2][2] = None  # FREE space in center

    # 5x5 row-major board
    board = []
    for r in range(5):
        row = [cols[c][r] for c in range(5)]
        board.append(row)
    return board


CARTELAS: Dict[int, List[List[Optional[int]]]] = {
    cid: generate_cartela_board(cid) for cid in range(1, 201)
}


def check_bingo_win(board: List[List[Optional[int]]], called_set: set) -> Tuple[bool, List[Tuple[int, int]]]:
    """
    የተጠሩ ቁጥሮች በቦርዱ ላይ ሙሉ መስመር (row, column, or diagonal) መፈጠሩን ያረጋግጣል።
    """
    def is_marked(r: int, c: int) -> bool:
        val = board[r][c]
        return val is None or val in called_set

    # Rows
    for r in range(5):
        if all(is_marked(r, c) for c in range(5)):
            return True, [(r, c) for c in range(5)]

    # Columns
    for c in range(5):
        if all(is_marked(r, c) for r in range(5)):
            return True, [(r, c) for r in range(5)]

    # Main diagonal
    if all(is_marked(i, i) for i in range(5)):
        return True, [(i, i) for i in range(5)]

    # Anti-diagonal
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
# የሲስተም ዳታ (In-Memory State)
# ==========================================
USERS: Dict[str, dict] = {
    "user_demo": {
        "user_id": "user_demo",
        "name": "ተጫዋች 1",
        "wallet_balance": 150.0,
        "registered": True,
        "invited_by": None,
        "referral_bonus_given": False,
    }
}

REFERRAL_BONUS_ETB = 10.0
COMMISSION_RATE = 0.20  # 20% የውስጥ ኮሚሽን (በስክሪን ላይ አይታይም)

GAME_STATE = {
    "selected_game": None,         # None | "ethio_bingo" | "ethio_keno"
    "mode": "automatic",           # "automatic" | "manual"
    "bet_amount": 10.0,
    "phase": "lobby",              # "lobby" | "selecting" | "drawing" | "finished"
    "phase_started_at": time.time(),
    "select_duration": 45,
    "taken_cartelas": {},          # cartela_id (int) -> {"user_id": str, "user_name": str}
    "called_numbers": [],          # list of ints (1..75)
    "remaining_pool": list(range(1, 76)),
    "winners": [],                 # list of dicts when finished
    "total_pot": 0.0,
    "net_prize_pool": 0.0,
    "last_draw_time": 0.0,
    "draw_interval": 2.0,
    "keno_selected": [],
    "keno_drawn": [],
    "keno_payout": 0.0,
}


def get_user(user_id: str, name: Optional[str] = None) -> dict:
    if user_id not in USERS:
        USERS[user_id] = {
            "user_id": user_id,
            "name": name or f"ተጫዋች_{user_id[-4:]}",
            "wallet_balance": 0.0,
            "registered": False,
            "invited_by": None,
            "referral_bonus_given": False,
        }
    elif name:
        USERS[user_id]["name"] = name
    return USERS[user_id]


def calculate_dynamic_prize() -> Tuple[float, float, int]:
    """
    ተለዋዋጭ የሽልማት ስሌት፡
    - የተያዙ ካርቴላዎች ብዛት * የመደብ (bet) መጠን = ጠቅላላ ገንዘብ
    - 20% ኮሚሽን ተቀንሶ (80% የተጣራ ገንዘብ) ይሰላል (ኮሚሽን በUI አይታይም)
    """
    cartela_count = len(GAME_STATE["taken_cartelas"])
    bet = GAME_STATE["bet_amount"]
    gross_pool = cartela_count * bet
    net_pool = round(gross_pool * (1.0 - COMMISSION_RATE), 2)
    return gross_pool, net_pool, cartela_count


def reset_bingo_round(keep_game: str = "ethio_bingo"):
    GAME_STATE["selected_game"] = keep_game
    GAME_STATE["phase"] = "selecting"
    GAME_STATE["phase_started_at"] = time.time()
    GAME_STATE["taken_cartelas"] = {}
    GAME_STATE["called_numbers"] = []
    GAME_STATE["remaining_pool"] = list(range(1, 76))
    random.shuffle(GAME_STATE["remaining_pool"])
    GAME_STATE["winners"] = []
    GAME_STATE["total_pot"] = 0.0
    GAME_STATE["net_prize_pool"] = 0.0
    GAME_STATE["last_draw_time"] = 0.0


def evaluate_and_finish_bingo():
    called_set = set(GAME_STATE["called_numbers"])
    gross_pool, net_pool, _ = calculate_dynamic_prize()
    GAME_STATE["total_pot"] = gross_pool
    GAME_STATE["net_prize_pool"] = net_pool

    winning_entries = []
    for cid, holder in GAME_STATE["taken_cartelas"].items():
        won, line_coords = check_bingo_win(CARTELAS[cid], called_set)
        if won:
            winning_entries.append({
                "cartela_id": cid,
                "user_id": holder["user_id"],
                "user_name": holder["user_name"],
                "line_coords": line_coords,
            })

    if winning_entries:
        share = round(net_pool / len(winning_entries), 2)
        for entry in winning_entries:
            entry["prize_won"] = share
            u = get_user(entry["user_id"], entry["user_name"])
            u["wallet_balance"] = round(u["wallet_balance"] + share, 2)
        GAME_STATE["winners"] = winning_entries
        GAME_STATE["phase"] = "finished"
    elif not GAME_STATE["remaining_pool"]:
        GAME_STATE["winners"] = []
        GAME_STATE["phase"] = "finished"


def advance_game_tick():
    """
    የ45 ሰከንድ መቁጠሪያ እና አውቶማቲክ የ1-75 ቁጥር ጥሪ ሂደት
    """
    if GAME_STATE["selected_game"] != "ethio_bingo":
        return

    now = time.time()
    phase = GAME_STATE["phase"]

    if phase == "selecting":
        elapsed = now - GAME_STATE["phase_started_at"]
        if elapsed >= GAME_STATE["select_duration"]:
            if len(GAME_STATE["taken_cartelas"]) > 0:
                GAME_STATE["phase"] = "drawing"
                GAME_STATE["last_draw_time"] = now
                gross_pool, net_pool, _ = calculate_dynamic_prize()
                GAME_STATE["total_pot"] = gross_pool
                GAME_STATE["net_prize_pool"] = net_pool
            else:
                # ተጫዋች ከሌለ አዲስ የ45 ሰከንድ ዙር ይጀምራል
                GAME_STATE["phase_started_at"] = now

    elif phase == "drawing":
        if GAME_STATE["mode"] == "automatic":
            if now - GAME_STATE["last_draw_time"] >= GAME_STATE["draw_interval"]:
                GAME_STATE["last_draw_time"] = now
                if GAME_STATE["remaining_pool"]:
                    next_num = GAME_STATE["remaining_pool"].pop()
                    GAME_STATE["called_numbers"].append(next_num)
                    evaluate_and_finish_bingo()
                else:
                    evaluate_and_finish_bingo()


# ==========================================
# HTML / UI TEMPLATE
# ==========================================
HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="am">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>ኢትዮኬኖ & ኢትዮቢንጎ</title>
  <style>
    :root {
      --bg: #0f172a;
      --card: #1e293b;
      --card-soft: #273549;
      --accent: #10b981;
      --accent-2: #3b82f6;
      --danger: #ef4444;
      --warn: #f59e0b;
      --text: #f8fafc;
      --muted: #94a3b8;
      --border: #334155;
    }
    * { box-sizing: border-box; font-family: "Noto Sans Ethiopic", system-ui, -apple-system, sans-serif; }
    body {
      margin: 0;
      background: var(--bg);
      color: var(--text);
      padding: 16px;
    }
    .container {
      max-width: 1120px;
      margin: 0 auto;
    }
    .top-bar {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 14px 18px;
      margin-bottom: 16px;
    }
    .wallet-box {
      display: flex;
      align-items: center;
      gap: 12px;
      flex-wrap: wrap;
    }
    .wallet-pill {
      background: rgba(16, 185, 129, 0.15);
      border: 1px solid var(--accent);
      color: #6ee7b7;
      padding: 8px 14px;
      border-radius: 10px;
      font-weight: 700;
    }
    .btn {
      border: none;
      border-radius: 10px;
      padding: 10px 16px;
      font-weight: 700;
      cursor: pointer;
      transition: transform 0.08s ease, opacity 0.15s ease;
    }
    .btn:active { transform: scale(0.98); }
    .btn-primary { background: var(--accent); color: #06281e; }
    .btn-blue { background: var(--accent-2); color: white; }
    .btn-warn { background: var(--warn); color: #1f1300; }
    .btn-ghost { background: var(--card-soft); color: var(--text); border: 1px solid var(--border); }

    /* የመጀመሪያ ሁለት ምርጫዎች ብቻ */
    .entry-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(280px, 1fr));
      gap: 20px;
      margin-top: 28px;
    }
    .entry-card {
      background: var(--card);
      border: 2px solid var(--border);
      border-radius: 18px;
      padding: 36px 24px;
      text-align: center;
      cursor: pointer;
      transition: border-color 0.2s, transform 0.15s;
    }
    .entry-card:hover {
      border-color: var(--accent);
      transform: translateY(-3px);
    }
    .entry-card h2 { margin: 0 0 8px 0; font-size: 28px; }
    .entry-card p { margin: 0; color: var(--muted); }

    .stats-row {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
      gap: 12px;
      margin-bottom: 16px;
    }
    .stat-card {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 12px 14px;
    }
    .stat-label { font-size: 12px; color: var(--muted); }
    .stat-val { font-size: 20px; font-weight: 800; margin-top: 4px; }

    .game-layout {
      display: grid;
      grid-template-columns: 1.5fr 1fr;
      gap: 16px;
    }
    @media (max-width: 880px) {
      .game-layout { grid-template-columns: 1fr; }
    }

    .panel {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 16px;
    }

    /* 1-200 Cartela Grid */
    .cartela-grid {
      display: grid;
      grid-template-columns: repeat(10, 1fr);
      gap: 6px;
      max-height: 430px;
      overflow-y: auto;
      padding-right: 4px;
    }
    @media (max-width: 600px) {
      .cartela-grid { grid-template-columns: repeat(5, 1fr); }
    }
    .cartela-btn {
      padding: 9px 4px;
      border-radius: 8px;
      border: 1px solid var(--border);
      background: var(--card-soft);
      color: var(--text);
      font-weight: 700;
      font-size: 13px;
      cursor: pointer;
    }
    .cartela-btn.mine {
      background: var(--accent);
      color: #052218;
      border-color: #34d399;
    }
    .cartela-btn.taken {
      opacity: 0.28;
      background: #0b1120;
      color: #64748b;
      cursor: not-allowed;
      text-decoration: line-through;
    }

    /* Player 5x5 Bingo Board */
    .bingo-5x5 {
      display: grid;
      grid-template-columns: repeat(5, 1fr);
      gap: 6px;
      margin-top: 10px;
    }
    .bingo-header {
      text-align: center;
      font-weight: 800;
      padding: 6px;
      border-radius: 6px;
      background: var(--card-soft);
      color: #93c5fd;
    }
    .bingo-cell {
      aspect-ratio: 1 / 1;
      display: flex;
      align-items: center;
      justify-content: center;
      border-radius: 8px;
      background: var(--card-soft);
      border: 1px solid var(--border);
      font-weight: 700;
      font-size: 14px;
    }
    .bingo-cell.marked {
      background: rgba(16, 185, 129, 0.25);
      border-color: var(--accent);
      color: #6ee7b7;
    }
    .bingo-cell.win-cell {
      background: var(--warn);
      color: #111827;
      border-color: #fde68a;
    }

    .called-list {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      margin-top: 10px;
      max-height: 150px;
      overflow-y: auto;
    }
    .call-badge {
      background: var(--card-soft);
      border: 1px solid var(--border);
      padding: 5px 9px;
      border-radius: 8px;
      font-weight: 700;
      font-size: 13px;
    }
    .call-badge.latest {
      background: var(--accent-2);
      border-color: #93c5fd;
      color: white;
    }

    .winner-banner {
      background: rgba(245, 158, 11, 0.14);
      border: 1px solid var(--warn);
      border-radius: 12px;
      padding: 14px;
      margin-top: 14px;
    }
    .modal-backdrop {
      position: fixed;
      inset: 0;
      background: rgba(0,0,0,0.65);
      display: none;
      align-items: center;
      justify-content: center;
      padding: 16px;
      z-index: 50;
    }
    .modal-backdrop.open { display: flex; }
    .modal-card {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 20px;
      width: 100%;
      max-width: 420px;
    }
    input, select {
      width: 100%;
      padding: 10px;
      border-radius: 8px;
      border: 1px solid var(--border);
      background: var(--bg);
      color: var(--text);
      margin-top: 6px;
      margin-bottom: 12px;
    }
    .hidden { display: none !important; }
  </style>
</head>
<body>
  <div class="container">
    <!-- ዋና ሜኑ፡ ዋሌት ሂሳብ፣ ዲፖዚት፣ ዊዝድሮው፣ ሪፈራል -->
    <div class="top-bar">
      <div class="wallet-box">
        <button class="btn btn-ghost" onclick="goHome()">🏠 ዋና ምርጫ</button>
        <div>
          <label style="font-size:12px; color:var(--muted);">ተጫዋች</label>
          <select id="userSelect" onchange="switchUser()" style="margin:0; padding:6px 10px; width:auto;">
            <option value="user_demo">ተጫዋች 1 (user_demo)</option>
            <option value="user_2">ተጫዋች 2 (user_2)</option>
            <option value="user_3">ተጫዋች 3 (user_3)</option>
          </select>
        </div>
        <div class="wallet-pill" id="walletDisplay">ዋሌት፡ 0.00 ብር</div>
      </div>
      <div class="wallet-box">
        <button class="btn btn-primary" onclick="openModal('depositModal')">➕ ዲፖዚት</button>
        <button class="btn btn-warn" onclick="openModal('withdrawModal')">➖ ዊዝድሮው</button>
        <button class="btn btn-blue" onclick="openModal('referralModal')">🎁 ሪፈራል (+10 ብር)</button>
      </div>
    </div>

    <!-- መጀመሪያ ሲገባ ሁለት አማራጮች ብቻ -->
    <div id="lobbyScreen" class="entry-grid">
      <div class="entry-card" onclick="selectGame('ethio_bingo')">
        <h2>🎲 ኢትዮቢንጎ</h2>
        <p>ከ1–200 ካርቴላ ይምረጡ (ቢበዛ 2)፣ በ45 ሰከንድ ዙር ይጫወቱ</p>
      </div>
      <div class="entry-card" onclick="selectGame('ethio_keno')">
        <h2>⚡ ኢትዮኬኖ</h2>
        <p>የኬኖ ጨዋታ አሰራር (ያለ ኬኖ ዋሌት)</p>
      </div>
    </div>

    <!-- የኢትዮቢንጎ ስክሪን -->
    <div id="bingoScreen" class="hidden">
      <div class="stats-row">
        <div class="stat-card">
          <div class="stat-label">የተጫዋች / ካርቴላ ብዛት</div>
          <div class="stat-val" id="statPlayers">0</div>
        </div>
        <div class="stat-card">
          <div class="stat-label">አጠቃላይ ገንዘብ (ተለዋዋጭ)</div>
          <div class="stat-val" id="statPrize">0.00 ብር</div>
        </div>
        <div class="stat-card">
          <div class="stat-label">መደብ (Bet)</div>
          <div class="stat-val">
            <select id="betSelect" onchange="changeBet()" style="margin:0; padding:4px 8px; font-size:16px;">
              <option value="10">10 ብር</option>
              <option value="20">20 ብር</option>
              <option value="50">50 ብር</option>
            </select>
          </div>
        </div>
        <div class="stat-card">
          <div class="stat-label">ሁኔታ / ሰዓት</div>
          <div class="stat-val" id="statPhase">45s</div>
        </div>
        <div class="stat-card">
          <div class="stat-label">የጥሪ ሁነታ</div>
          <div class="stat-val">
            <select id="modeSelect" onchange="changeMode()" style="margin:0; padding:4px 8px; font-size:16px;">
              <option value="automatic">አውቶማቲካሊ (Automatic)</option>
              <option value="manual">ማኑዋል (Manual)</option>
            </select>
          </div>
        </div>
      </div>

      <div id="manualControls" class="panel hidden" style="margin-bottom:14px; display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px;">
        <div><strong>ማኑዋል ሁነታ፡</strong> የሚቀጥለውን ቁጥር (1–75) በእጅዎ ይጥሩ</div>
        <button class="btn btn-blue" onclick="manualDraw()">🎯 ቁጥር ጥራ (Draw Next)</button>
      </div>

      <div class="game-layout">
        <!-- ግራ፡ ከ1 እስከ 200 ካርቴላ መምረጫ -->
        <div class="panel">
          <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px;">
            <h3 style="margin:0;">ካርቴላ ይምረጡ (1–200 | ቢበዛ 2)</h3>
            <button class="btn btn-ghost" onclick="newRound()">🔄 አዲስ ዙር</button>
          </div>
          <div id="cartelaGrid" class="cartela-grid"></div>
        </div>

        <!-- ቀኝ፡ የጨዋታ ቦርድ / የተጠሩ ቁጥሮች / አሸናፊዎች -->
        <div class="panel">
          <h3 style="margin:0 0 8px 0;">የተጫዋች ቢንጎ ቦርድ</h3>
          <div id="myBoardsContainer">የመረጡት ካርቴላ ሲኖር ቦርዱ እዚህ ይታያል።</div>

          <hr style="border-color:var(--border); margin:16px 0;" />

          <div id="activeDrawArea">
            <h3 style="margin:0;">የሚወጡ ቁጥሮች (1–75)</h3>
            <div style="font-size:32px; font-weight:900; color:#93c5fd; margin:8px 0;" id="latestCallDisplay">-</div>
            <div id="calledNumbersList" class="called-list"></div>
          </div>

          <div id="finishedWinnersArea" class="winner-banner hidden">
            <h3 style="margin:0 0 8px 0; color:#fcd34d;">🏆 አሸናፊዎች</h3>
            <div id="winnersList"></div>
          </div>
        </div>
      </div>
    </div>

    <!-- የኢትዮኬኖ ስክሪን (ያለ ኬኖ ዋሌት) -->
    <div id="kenoScreen" class="panel hidden" style="margin-top:20px;">
      <h2>⚡ ኢትዮኬኖ</h2>
      <p style="color:var(--muted);">የኬኖ ጨዋታ አሰራር እዚህ ይሰራል። (የኬኖ ዋሌት አማራጭ ተወግዷል።)</p>
      <button class="btn btn-ghost" onclick="goHome()">← ወደ ዋና ምርጫ ይመለሱ</button>
    </div>
  </div>

  <!-- Deposit Modal -->
  <div id="depositModal" class="modal-backdrop">
    <div class="modal-card">
      <h3 style="margin-top:0;">➕ ዲፖዚት (Deposit)</h3>
      <label>የገንዘብ መጠን (ብር)</label>
      <input type="number" id="depositAmount" value="100" min="1" />
      <div style="display:flex; gap:10px; justify-content:flex-end;">
        <button class="btn btn-ghost" onclick="closeModal('depositModal')">ዝጋ</button>
        <button class="btn btn-primary" onclick="submitDeposit()">አስገባ</button>
      </div>
    </div>
  </div>

  <!-- Withdraw Modal -->
  <div id="withdrawModal" class="modal-backdrop">
    <div class="modal-card">
      <h3 style="margin-top:0;">➖ ዊዝድሮው (Withdraw)</h3>
      <label>የሚወጣ የገንዘብ መጠን (ብር)</label>
      <input type="number" id="withdrawAmount" value="50" min="1" />
      <div style="display:flex; gap:10px; justify-content:flex-end;">
        <button class="btn btn-ghost" onclick="closeModal('withdrawModal')">ዝጋ</button>
        <button class="btn btn-warn" onclick="submitWithdraw()">አውጣ</button>
      </div>
    </div>
  </div>

  <!-- Referral Modal -->
  <div id="referralModal" class="modal-backdrop">
    <div class="modal-card">
      <h3 style="margin-top:0;">🎁 ሪፈራል ምዝገባ (+10 ብር)</h3>
      <p style="font-size:13px; color:var(--muted);">
        አዲስ ተጠቃሚ ሲመዘገብ ብቻ ለጋባዡ 10 ብር ቦነስ ይሰጣል። ቀድሞ የተመዘገበ ሰው ቦነስ አያስገኝም።
      </p>
      <label>ጋባዥ ተጠቃሚ (Inviter)</label>
      <select id="inviterSelect">
        <option value="user_demo">ተጫዋች 1 (user_demo)</option>
        <option value="user_2">ተጫዋች 2 (user_2)</option>
        <option value="user_3">ተጫዋች 3 (user_3)</option>
      </select>
      <label>አዲስ ተጋባዥ ID (New User ID)</label>
      <input type="text" id="newInviteUserId" placeholder="ለምሳሌ፡ new_user_101" />
      <label>ስም</label>
      <input type="text" id="newInviteUserName" placeholder="ለምሳሌ፡ አቤል" />
      <div style="display:flex; gap:10px; justify-content:flex-end;">
        <button class="btn btn-ghost" onclick="closeModal('referralModal')">ዝጋ</button>
        <button class="btn btn-blue" onclick="submitReferralRegister()">ተመዝገብና ቦነስ ስጥ</button>
      </div>
    </div>
  </div>

  <script>
    let currentUserId = "user_demo";
    let latestState = null;

    function openModal(id) { document.getElementById(id).classList.add("open"); }
    function closeModal(id) { document.getElementById(id).classList.remove("open"); }

    function switchUser() {
      currentUserId = document.getElementById("userSelect").value;
      pollState();
    }

    function goHome() {
      fetch("/api/select_game", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({ game: null })
      }).then(() => pollState());
    }

    function selectGame(game) {
      fetch("/api/select_game", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({ game })
      }).then(() => pollState());
    }

    function changeMode() {
      const mode = document.getElementById("modeSelect").value;
      fetch("/api/set_mode", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({ mode })
      }).then(() => pollState());
    }

    function changeBet() {
      const bet = parseFloat(document.getElementById("betSelect").value);
      fetch("/api/set_bet", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({ bet })
      }).then(() => pollState());
    }

    function pickCartela(cid) {
      fetch("/api/pick_cartela", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({ user_id: currentUserId, cartela_id: cid })
      })
      .then(r => r.json())
      .then(data => {
        if (!data.ok) alert(data.message);
        pollState();
      });
    }

    function manualDraw() {
      fetch("/api/manual_draw", { method: "POST" })
        .then(r => r.json())
        .then(data => {
          if (!data.ok) alert(data.message);
          pollState();
        });
    }

    function newRound() {
      fetch("/api/new_round", { method: "POST" }).then(() => pollState());
    }

    function submitDeposit() {
      const amount = parseFloat(document.getElementById("depositAmount").value);
      fetch("/api/deposit", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({ user_id: currentUserId, amount })
      })
      .then(r => r.json())
      .then(data => {
        if (!data.ok) alert(data.message);
        closeModal("depositModal");
        pollState();
      });
    }

    function submitWithdraw() {
      const amount = parseFloat(document.getElementById("withdrawAmount").value);
      fetch("/api/withdraw", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({ user_id: currentUserId, amount })
      })
      .then(r => r.json())
      .then(data => {
        if (!data.ok) alert(data.message);
        closeModal("withdrawModal");
        pollState();
      });
    }

    function submitReferralRegister() {
      const inviter_id = document.getElementById("inviterSelect").value;
      const new_user_id = document.getElementById("newInviteUserId").value.trim();
      const name = document.getElementById("newInviteUserName").value.trim();
      if (!new_user_id) {
        alert("እባክዎ አዲስ ተጋባዥ ID ያስገቡ");
        return;
      }
      fetch("/api/referral_register", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({ inviter_id, new_user_id, name })
      })
      .then(r => r.json())
      .then(data => {
        alert(data.message);
        if (data.ok) {
          closeModal("referralModal");
          pollState();
        }
      });
    }

    function renderAll(state) {
      latestState = state;
      const user = state.users[currentUserId];
      document.getElementById("walletDisplay").textContent =
        `ዋሌት፡ ${user ? user.wallet_balance.toFixed(2) : "0.00"} ብር`;

      const lobby = document.getElementById("lobbyScreen");
      const bingo = document.getElementById("bingoScreen");
      const keno = document.getElementById("kenoScreen");

      lobby.classList.add("hidden");
      bingo.classList.add("hidden");
      keno.classList.add("hidden");

      if (!state.selected_game) {
        lobby.classList.remove("hidden");
        return;
      }
      if (state.selected_game === "ethio_keno") {
        keno.classList.remove("hidden");
        return;
      }

      bingo.classList.remove("hidden");
      document.getElementById("modeSelect").value = state.mode;
      document.getElementById("betSelect").value = String(state.bet_amount);

      const manualBar = document.getElementById("manualControls");
      if (state.mode === "manual" && state.phase === "drawing") {
        manualBar.classList.remove("hidden");
      } else {
        manualBar.classList.add("hidden");
      }

      document.getElementById("statPlayers").textContent = `${state.cartela_count} ካርቴላ`;
      document.getElementById("statPrize").textContent = `${state.net_prize_pool.toFixed(2)} ብር`;

      if (state.phase === "selecting") {
        document.getElementById("statPhase").textContent = `መምረጫ (${state.seconds_left}s)`;
      } else if (state.phase === "drawing") {
        document.getElementById("statPhase").textContent = "ቁጥር እየወጣ ነው";
      } else {
        document.getElementById("statPhase").textContent = "ጨዋታው አልቋል";
      }

      // 1-200 Cartelas
      const grid = document.getElementById("cartelaGrid");
      grid.innerHTML = "";
      for (let cid = 1; cid <= 200; cid++) {
        const holder = state.taken_cartelas[String(cid)];
        const btn = document.createElement("button");
        btn.className = "cartela-btn";
        btn.textContent = cid;

        if (holder) {
          if (holder.user_id === currentUserId) {
            btn.classList.add("mine");
            btn.title = `የእርስዎ ካርቴላ #${cid}`;
          } else {
            btn.classList.add("taken");
            btn.disabled = true;
            btn.title = `ተይዟል (${holder.user_name})`;
          }
        } else {
          btn.onclick = () => pickCartela(cid);
        }
        grid.appendChild(btn);
      }

      // Player's own 5x5 boards
      const boardsDiv = document.getElementById("myBoardsContainer");
      const myCartelas = Object.entries(state.taken_cartelas)
        .filter(([_, h]) => h.user_id === currentUserId)
        .map(([cid, _]) => parseInt(cid, 10));

      if (myCartelas.length === 0) {
        boardsDiv.innerHTML = "<div style='color:var(--muted);'>እስካሁን ካርቴላ አልመረጡም።</div>";
      } else {
        boardsDiv.innerHTML = "";
        const calledSet = new Set(state.called_numbers);
        myCartelas.forEach(cid => {
          const board = state.cartela_boards[String(cid)];
          const wrap = document.createElement("div");
          wrap.style.marginBottom = "12px";
          wrap.innerHTML = `<div style="font-weight:700; font-size:13px;">ካርቴላ #${cid}</div>`;
          const grid5 = document.createElement("div");
          grid5.className = "bingo-5x5";
          ["B", "I", "N", "G", "O"].forEach(h => {
            const hd = document.createElement("div");
            hd.className = "bingo-header";
            hd.textContent = h;
            grid5.appendChild(hd);
          });
          for (let r = 0; r < 5; r++) {
            for (let c = 0; c < 5; c++) {
              const val = board[r][c];
              const cell = document.createElement("div");
              cell.className = "bingo-cell";
              if (val === null) {
                cell.textContent = "FREE";
                cell.classList.add("marked");
              } else {
                cell.textContent = val;
                if (calledSet.has(val)) {
                  cell.classList.add("marked");
                }
              }
              grid5.appendChild(cell);
            }
          }
          wrap.appendChild(grid5);
          boardsDiv.appendChild(wrap);
        });
      }

      // Called numbers & Winners
      const activeArea = document.getElementById("activeDrawArea");
      const finishedArea = document.getElementById("finishedWinnersArea");

      if (state.phase === "finished") {
        activeArea.classList.add("hidden");
        finishedArea.classList.remove("hidden");
        const wList = document.getElementById("winnersList");
        if (!state.winners || state.winners.length === 0) {
          wList.innerHTML = "<div>በዚህ ዙር አሸናፊ አልተገኘም።</div>";
        } else {
          wList.innerHTML = state.winners.map(w => `
            <div style="padding:8px 0; border-bottom:1px solid rgba(255,255,255,0.12);">
              <strong>${w.user_name}</strong> — ካርቴላ #${w.cartela_id} —
              <span style="color:#6ee7b7; font-weight:800;">${w.prize_won.toFixed(2)} ብር አሸንፏል</span>
            </div>
          `).join("");
        }
      } else {
        finishedArea.classList.add("hidden");
        activeArea.classList.remove("hidden");
        const latestEl = document.getElementById("latestCallDisplay");
        const listEl = document.getElementById("calledNumbersList");
        listEl.innerHTML = "";

        if (state.called_formatted.length === 0) {
          latestEl.textContent = "-";
        } else {
          const last = state.called_formatted[state.called_formatted.length - 1];
          latestEl.textContent = last;
          state.called_formatted.slice().reverse().forEach((item, idx) => {
            const badge = document.createElement("span");
            badge.className = "call-badge" + (idx === 0 ? " latest" : "");
            badge.textContent = item;
            listEl.appendChild(badge);
          });
        }
      }
    }

    function pollState() {
      fetch("/api/state")
        .then(r => r.json())
        .then(data => renderAll(data))
        .catch(() => {});
    }

    pollState();
    setInterval(pollState, 1000);
  </script>
</body>
</html>
"""


@app.route("/")
def index():
    return render_template_string(HTML_TEMPLATE)


@app.route("/api/state")
def api_state():
    advance_game_tick()
    gross_pool, net_pool, cartela_count = calculate_dynamic_prize()
    if GAME_STATE["phase"] == "selecting":
        GAME_STATE["total_pot"] = gross_pool
        GAME_STATE["net_prize_pool"] = net_pool

    seconds_left = 0
    if GAME_STATE["phase"] == "selecting":
        seconds_left = max(0, int(math.ceil(GAME_STATE["select_duration"] - (time.time() - GAME_STATE["phase_started_at"]))))

    # Include boards for taken cartelas
    taken_boards = {
        str(cid): CARTELAS[int(cid)]
        for cid in GAME_STATE["taken_cartelas"].keys()
    }

    return jsonify({
        "selected_game": GAME_STATE["selected_game"],
        "mode": GAME_STATE["mode"],
        "bet_amount": GAME_STATE["bet_amount"],
        "phase": GAME_STATE["phase"],
        "seconds_left": seconds_left,
        "cartela_count": cartela_count,
        "total_pot": GAME_STATE["total_pot"],
        "net_prize_pool": GAME_STATE["net_prize_pool"],
        "taken_cartelas": {str(k): v for k, v in GAME_STATE["taken_cartelas"].items()},
        "cartela_boards": taken_boards,
        "called_numbers": GAME_STATE["called_numbers"],
        "called_formatted": [format_call(n) for n in GAME_STATE["called_numbers"]],
        "winners": GAME_STATE["winners"],
        "users": USERS,
    })


@app.route("/api/select_game", methods=["POST"])
def api_select_game():
    data = request.get_json(force=True)
    game = data.get("game")
    GAME_STATE["selected_game"] = game
    if game == "ethio_bingo" and GAME_STATE["phase"] == "lobby":
        reset_bingo_round("ethio_bingo")
    return jsonify({"ok": True})


@app.route("/api/set_mode", methods=["POST"])
def api_set_mode():
    data = request.get_json(force=True)
    mode = data.get("mode")
    if mode in ("automatic", "manual"):
        GAME_STATE["mode"] = mode
        GAME_STATE["last_draw_time"] = time.time()
    return jsonify({"ok": True})


@app.route("/api/set_bet", methods=["POST"])
def api_set_bet():
    data = request.get_json(force=True)
    bet = float(data.get("bet", 10.0))
    if bet > 0 and GAME_STATE["phase"] == "selecting":
        GAME_STATE["bet_amount"] = bet
    return jsonify({"ok": True})


@app.route("/api/pick_cartela", methods=["POST"])
def api_pick_cartela():
    data = request.get_json(force=True)
    user_id = data.get("user_id", "user_demo")
    cid = int(data.get("cartela_id", 0))
    user = get_user(user_id)

    if GAME_STATE["phase"] != "selecting":
        return jsonify({"ok": False, "message": "የመምረጫ ሰዓት አልቋል ወይም ጨዋታው ጀምሯል"})

    if cid < 1 or cid > 200:
        return jsonify({"ok": False, "message": "የካርቴላ ቁጥር ከ1 እስከ 200 መሆን አለበት"})

    if cid in GAME_STATE["taken_cartelas"]:
        return jsonify({"ok": False, "message": f"ካርቴላ #{cid} ቀድሞ ተይዟል"})

    # ተጫዋች ቢበዛ 2 ካርቴላ ብቻ እንዲይዝ
    user_cartelas = [k for k, v in GAME_STATE["taken_cartelas"].items() if v["user_id"] == user_id]
    if len(user_cartelas) >= 2:
        return jsonify({"ok": False, "message": "ከ2 በላይ ካርቴላ መምረጥ አይቻልም"})

    bet = GAME_STATE["bet_amount"]
    if user["wallet_balance"] < bet:
        return jsonify({"ok": False, "message": "በዋሌትዎ በቂ ሂሳብ የለም። እባክዎ ዲፖዚት ያድርጉ"})

    user["wallet_balance"] = round(user["wallet_balance"] - bet, 2)
    GAME_STATE["taken_cartelas"][cid] = {
        "user_id": user["user_id"],
        "user_name": user["name"],
    }
    return jsonify({"ok": True})


@app.route("/api/manual_draw", methods=["POST"])
def api_manual_draw():
    if GAME_STATE["phase"] != "drawing":
        return jsonify({"ok": False, "message": "ጨዋታው በቁጥር ጥሪ ደረጃ ላይ አይደለም"})
    if GAME_STATE["mode"] != "manual":
        return jsonify({"ok": False, "message": "ወደ ማኑዋል ሁነታ ይቀይሩ"})
    if not GAME_STATE["remaining_pool"]:
        evaluate_and_finish_bingo()
        return jsonify({"ok": True})

    next_num = GAME_STATE["remaining_pool"].pop()
    GAME_STATE["called_numbers"].append(next_num)
    evaluate_and_finish_bingo()
    return jsonify({"ok": True, "called": format_call(next_num)})


@app.route("/api/new_round", methods=["POST"])
def api_new_round():
    reset_bingo_round("ethio_bingo")
    return jsonify({"ok": True})


@app.route("/api/deposit", methods=["POST"])
def api_deposit():
    data = request.get_json(force=True)
    user_id = data.get("user_id", "user_demo")
    amount = float(data.get("amount", 0))
    if amount <= 0:
        return jsonify({"ok": False, "message": "ትክክለኛ የገንዘብ መጠን ያስገቡ"})
    user = get_user(user_id)
    user["wallet_balance"] = round(user["wallet_balance"] + amount, 2)
    return jsonify({"ok": True, "wallet_balance": user["wallet_balance"]})


@app.route("/api/withdraw", methods=["POST"])
def api_withdraw():
    data = request.get_json(force=True)
    user_id = data.get("user_id", "user_demo")
    amount = float(data.get("amount", 0))
    user = get_user(user_id)
    if amount <= 0 or user["wallet_balance"] < amount:
        return jsonify({"ok": False, "message": "በቂ የዋሌት ሂሳብ የለም"})
    user["wallet_balance"] = round(user["wallet_balance"] - amount, 2)
    return jsonify({"ok": True, "wallet_balance": user["wallet_balance"]})


@app.route("/api/referral_register", methods=["POST"])
def api_referral_register():
    data = request.get_json(force=True)
    inviter_id = data.get("inviter_id")
    new_user_id = data.get("new_user_id", "").strip()
    name = data.get("name", "").strip()

    if not inviter_id or not new_user_id:
        return jsonify({"ok": False, "message": "መረጃዎችን በትክክል ያስገቡ"})

    inviter = get_user(inviter_id)
    existing = USERS.get(new_user_id)

    # ቀድሞ ተመዝግቦ ከነበረ ምንም ቦነስ አይሰጥም
    if existing and existing.get("registered"):
        return jsonify({
            "ok": False,
            "message": "ይህ ተጠቃሚ ቀድሞ ተመዝግቧል። የ10 ብር ቦነስ አይሰጥም።"
        })

    new_user = get_user(new_user_id, name or f"ተጫዋች_{new_user_id[-4:]}")
    new_user["registered"] = True
    new_user["invited_by"] = inviter_id

    inviter["wallet_balance"] = round(inviter["wallet_balance"] + REFERRAL_BONUS_ETB, 2)
    return jsonify({
        "ok": True,
        "message": f"ተመዝግቧል! ለ {inviter['name']} የ10 ብር ሪፈራል ቦነስ ተሰጥቷል።"
    })


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)
