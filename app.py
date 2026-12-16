import asyncio
import datetime
import logging
import os
import random
import re
import threading
import time
import urllib.request
from typing import Any, Optional
from urllib.parse import quote
import urllib3
from dotenv import load_dotenv
from flask import Flask, jsonify, request, send_from_directory
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    MenuButtonWebApp,
    ReplyKeyboardMarkup,
    WebAppInfo,
)
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)
from database import (
    init_db,
    ensure_user,
    get_user,
    get_balance,
    update_balance,
    transfer_balance,
    get_history,
    increment_games_played,
    set_language,
    parse_receipt_proof,
    is_tx_already_used,
    auto_approve_verified_deposit,
    submit_user_deposit,
    record_incoming_sms,
    admin_approve_deposit,
    admin_reject_deposit,
    create_withdrawal,
    admin_resolve_withdrawal,
)
import payment_verify

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
load_dotenv()

logging.basicConfig(level=logging.INFO)
logging.getLogger("telegram.ext.Updater").setLevel(logging.CRITICAL)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

_raw_webapp_url = os.getenv("WEBAPP_URL", "https://ethio-bingo-bot.onrender.com/app").strip().rstrip("/")
if _raw_webapp_url and not _raw_webapp_url.startswith(("http://", "https://")):
    _raw_webapp_url = "https://" + _raw_webapp_url
WEBAPP_BASE_URL = _raw_webapp_url or "https://ethio-bingo-bot.onrender.com/app"

ADMIN_ID = int((os.getenv("ADMIN_CHAT_ID") or os.getenv("ADMIN_ID") or "0").strip() or "0")
SMS_SECRET = os.getenv("SMS_SECRET", "").strip()

CBE_ACCOUNT_NUMBER = (
    os.getenv("CBE_ACCOUNT")
    or os.getenv("CBE_ACCOUNT_NUMBER")
    or "1000682528641"
).strip()
CBE_ACCOUNT_NAME = (
    os.getenv("CBE_NAME")
    or os.getenv("CBE_ACCOUNT_NAME")
    or os.getenv("ACCOUNT_NAME")
    or "Enyachew Amerga Habite"
).strip()
TELEBIRR_NUMBER = (
    os.getenv("TELEBIRR_NUMBER")
    or os.getenv("TELEBIRR_ACCOUNT")
    or "0944123088"
).strip()
TELEBIRR_NAME = (
    os.getenv("TELEBIRR_NAME")
    or os.getenv("TELEBIRR_ACCOUNT_NAME")
    or os.getenv("ACCOUNT_NAME")
    or "Enyachew Amerga"
).strip()

MIN_DEPOSIT = float(os.getenv("MIN_DEPOSIT", "10"))
MIN_WITHDRAW = float(os.getenv("MIN_WITHDRAW", "50"))
REFERRAL_BONUS = float(os.getenv("REFERRAL_BONUS", "10"))
KEEP_ALIVE_INTERVAL_SEC = int(os.getenv("KEEP_ALIVE_INTERVAL_SEC", "180"))

flask_app = Flask(__name__, static_folder=".")
app = flask_app
bot_application: Application | None = None
bot_loop: asyncio.AbstractEventLoop | None = None
_bg_started = False
_bg_lock = threading.Lock()


def _keep_alive_ping_loop() -> None:
    """Ping the service every 3 minutes so free hosting stays awake."""
    while True:
        time.sleep(KEEP_ALIVE_INTERVAL_SEC)
        targets = []
        render_ext = (os.getenv("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
        if render_ext:
            targets.append(render_ext + "/")
        if WEBAPP_BASE_URL:
            base = WEBAPP_BASE_URL.rsplit("/app", 1)[0].rstrip("/")
            if base:
                targets.append(base + "/")
        port = int(os.getenv("PORT", "10000"))
        targets.append(f"http://127.0.0.1:{port}/")

        for url in dict.fromkeys(targets):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "EthioBingo-KeepAlive/1.0"})
                with urllib.request.urlopen(req, timeout=10) as resp:
                    _ = resp.read(64)
                logger.info("[KEEP_ALIVE] Pinged %s successfully", url)
                break
            except Exception as exc:
                logger.debug("[KEEP_ALIVE] Ping attempt failed for %s: %s", url, exc)


def log_cbe_verification(
    user_id: Any,
    method: Optional[str],
    ver_result: Any,
    message_text: str = "",
) -> None:
    try:
        ref = getattr(ver_result, "reference", None)
        if ref is None and isinstance(ver_result, dict):
            ref = ver_result.get("reference")

        amt = getattr(ver_result, "amount", None)
        if amt is None and isinstance(ver_result, dict):
            amt = ver_result.get("amount")

        decision = getattr(ver_result, "decision", None)
        if decision is None and isinstance(ver_result, dict):
            decision = ver_result.get("decision")

        status = getattr(ver_result, "status", None)
        if status is None and isinstance(ver_result, dict):
            status = ver_result.get("status")

        reason = getattr(ver_result, "reason", None)
        if reason is None and isinstance(ver_result, dict):
            reason = ver_result.get("reason")

        logger.warning(
            "[CBE_DEBUG] user=%s method=%s ref=%s amt=%s decision=%s status=%s reason=%s text_len=%d",
            user_id,
            method,
            ref,
            amt,
            decision,
            status,
            reason,
            len(message_text or ""),
        )
    except Exception as exc:
        logger.warning("[CBE_DEBUG] failed to format verification result: %s | raw=%r", exc, ver_result)


def notify_telegram_async(chat_id: int, text: str, reply_markup=None, parse_mode: str | None = None):
    if not chat_id or not bot_application or not bot_loop:
        return
    try:
        asyncio.run_coroutine_threadsafe(
            bot_application.bot.send_message(
                chat_id=chat_id,
                text=text,
                reply_markup=reply_markup,
                parse_mode=parse_mode,
            ),
            bot_loop,
        )
    except Exception:
        logger.exception("Failed to send async Telegram notification to %s", chat_id)


def format_bingo_ball(num: int) -> str:
    if 1 <= num <= 15:
        letter = "B"
    elif 16 <= num <= 30:
        letter = "I"
    elif 31 <= num <= 45:
        letter = "N"
    elif 46 <= num <= 60:
        letter = "G"
    else:
        letter = "O"
    return f"{letter}-{num}"


def _mulberry32(seed: int):
    a = seed & 0xFFFFFFFF

    def rand() -> float:
        nonlocal a
        a = (a + 0x6D2B79F5) & 0xFFFFFFFF
        t = ((a ^ (a >> 15)) * (a | 1)) & 0xFFFFFFFF
        t = (t ^ (t + (((t ^ (t >> 7)) * (t | 61)) & 0xFFFFFFFF))) & 0xFFFFFFFF
        return ((t ^ (t >> 14)) & 0xFFFFFFFF) / 4294967296.0

    return rand


def generate_card_matrix(card_id: int):
    rand = _mulberry32(card_id * 9301 + 49297)
    ranges = [(1, 15), (16, 30), (31, 45), (46, 60), (61, 75)]
    cols = []
    for low, high in ranges:
        pool = list(range(low, high + 1))
        for i in range(len(pool) - 1, 0, -1):
            j = int(rand() * (i + 1))
            pool[i], pool[j] = pool[j], pool[i]
        cols.append(pool[:5])

    grid = []
    for r in range(5):
        row = []
        for c in range(5):
            row.append("FREE" if (r == 2 and c == 2) else cols[c][r])
        grid.append(row)
    return grid


def verify_card_win(card_id: int, called_balls: list[int]) -> list[str]:
    grid = generate_card_matrix(card_id)
    called_set = set(called_balls)

    def hit(r: int, c: int) -> bool:
        val = grid[r][c]
        return val == "FREE" or val in called_set

    wins = []
    for r in range(5):
        if all(hit(r, c) for c in range(5)):
            wins.append(f"Row {r + 1}")
    for c in range(5):
        if all(hit(r, c) for r in range(5)):
            wins.append(f"Column {'BINGO'[c]}")
    if all(hit(i, i) for i in range(5)):
        wins.append("Diagonal \\")
    if all(hit(i, 4 - i) for i in range(5)):
        wins.append("Diagonal /")
    if hit(0, 0) and hit(0, 4) and hit(4, 0) and hit(4, 4):
        wins.append("Four Corners")
    if all(hit(2, i) for i in range(5)) and all(hit(i, 2) for i in range(5)):
        wins.append("Center Cross (+)")
    return wins


game_lock = threading.Lock()
game_state = {
    "round_id": 1,
    "status": "countdown",
    "seconds_left": 30,
    "called_balls": [],
    "players": {},
    "total_stake": 0.0,
    "winner": None,
}


def _reset_round_locked():
    game_state["round_id"] += 1
    game_state["status"] = "countdown"
    game_state["seconds_left"] = 30
    game_state["called_balls"] = []
    game_state["players"] = {}
    game_state["total_stake"] = 0.0
    game_state["winner"] = None


def _finalize_auto_winners_locked(winning_hits: list[dict]):
    round_id = game_state["round_id"]
    total_stake = float(game_state["total_stake"])
    total_prize = round(total_stake * 0.80, 2)
    house_fee = round(total_stake - total_prize, 2)
    winning_ball = game_state["called_balls"][-1] if game_state["called_balls"] else 0
    ball_label = format_bingo_ball(winning_ball) if winning_ball else "N/A"
    split_prize = round(total_prize / len(winning_hits), 2)

    winner_records = []
    winner_user_ids = set()

    for hit in winning_hits:
        uid = int(hit["user_id"])
        cid = int(hit["card_id"])
        pname = hit["name"]
        patterns = hit["patterns"]

        new_bal = update_balance(
            uid,
            split_prize,
            kind="Bingo Win",
            note=f"Round #{round_id} Cartela #{cid}",
        )
        winner_user_ids.add(uid)
        winner_records.append({
            "user_id": uid,
            "name": pname,
            "card_id": cid,
            "patterns": patterns,
            "prize": split_prize,
            "new_balance": new_bal,
            "winning_ball": winning_ball,
        })

    primary = winner_records[0]
    if len(winner_records) == 1:
        display_name = primary["name"]
        display_card = primary["card_id"]
        display_patterns = primary["patterns"]
    else:
        display_name = ", ".join(w["name"] for w in winner_records)
        display_card = primary["card_id"]
        display_patterns = [f"Split Win ({len(winner_records)} Cartelas)"] + primary["patterns"]

    game_state["status"] = "winner"
    game_state["winner"] = {
        "user_id": primary["user_id"],
        "name": display_name,
        "card_id": display_card,
        "patterns": display_patterns,
        "prize": primary["prize"],
        "total_prize": total_prize,
        "winning_ball": winning_ball,
        "winners": [
            {
                "user_id": w["user_id"],
                "name": w["name"],
                "card_id": w["card_id"],
                "patterns": w["patterns"],
                "prize": w["prize"],
            }
            for w in winner_records
        ],
    }

    for w in winner_records:
        pat_str = ", ".join(w["patterns"])
        notify_telegram_async(
            w["user_id"],
            f"🎉🏆 *BINGO! YOU WON ROUND #{round_id}!* 🏆🎉\n\n"
            f"🪪 Winning Cartela: *#{w['card_id']}*\n"
            f"✨ Pattern: *{pat_str}*\n"
            f"🎱 Winning Ball: *{ball_label}*\n"
            f"💵 Prize Credited: *+{w['prize']:.2f} ETB*\n"
            f"💰 New Wallet Balance: *{w['new_balance']:.2f} ETB*",
            parse_mode="Markdown",
        )

    summary_lines = [
        f"• *{w['name']}* — Cartela *#{w['card_id']}* (+{w['prize']:.2f} ETB)"
        for w in winner_records
    ]
    others_msg = (
        f"🔔 *Round #{round_id} Finished!*\n\n"
        f"🏆 *Winner(s):*\n" + "\n".join(summary_lines) + "\n"
        f"🎱 Final Ball: *{ball_label}*\n\n"
        f"⏳ Next round opens in 8 seconds!"
    )
    for uid_str in game_state["players"]:
        uid_int = int(uid_str)
        if uid_int not in winner_user_ids:
            notify_telegram_async(uid_int, others_msg, parse_mode="Markdown")

    if ADMIN_ID and str(ADMIN_ID) not in game_state["players"]:
        notify_telegram_async(
            ADMIN_ID,
            f"📊 *Round #{round_id} Settled*\n"
            f"👥 Players: *{len(game_state['players'])}* | Total Pot: *{total_stake:.2f} ETB*\n"
            f"🏆 Winner Payout (80%): *{total_prize:.2f} ETB*\n"
            f"🏦 House Fee (20%): *{house_fee:.2f} ETB*\n" + "\n".join(summary_lines),
            parse_mode="Markdown",
        )


def _game_loop():
    last_tick = time.monotonic()
    last_ball_time = 0.0
    winner_shown_at = 0.0

    while True:
        time.sleep(0.25)
        now = time.monotonic()

        with game_lock:
            status = game_state["status"]
            if status == "countdown":
                if len(game_state["players"]) == 0:
                    game_state["seconds_left"] = 30
                    last_tick = now
                    continue

                if now - last_tick >= 1.0:
                    elapsed = int(now - last_tick)
                    last_tick += elapsed
                    if game_state["seconds_left"] > elapsed:
                        game_state["seconds_left"] -= elapsed
                    else:
                        game_state["seconds_left"] = 0
                        game_state["status"] = "live"
                        last_ball_time = 0.0

            elif status == "live":
                if now - last_ball_time >= 3.5:
                    last_ball_time = now
                    called = set(game_state["called_balls"])
                    remaining = [n for n in range(1, 76) if n not in called]
                    if remaining:
                        new_ball = random.choice(remaining)
                        game_state["called_balls"].append(new_ball)

                        winning_hits = []
                        for uid_str, pdata in game_state["players"].items():
                            for cid in pdata["cards"]:
                                patterns = verify_card_win(cid, game_state["called_balls"])
                                if patterns:
                                    winning_hits.append({
                                        "user_id": int(uid_str),
                                        "name": pdata["name"],
                                        "card_id": cid,
                                        "patterns": patterns,
                                    })

                        if winning_hits:
                            _finalize_auto_winners_locked(winning_hits)
                    else:
                        _reset_round_locked()
                        last_tick = now

            elif status == "winner":
                if winner_shown_at == 0.0:
                    winner_shown_at = now
                elif now - winner_shown_at >= 8.0:
                    winner_shown_at = 0.0
                    _reset_round_locked()
                    last_tick = now


@flask_app.route("/")
def health():
    return jsonify({
        "ok": True,
        "service": "ETHIO BINGO",
        "round_id": game_state["round_id"],
        "status": game_state["status"],
        "players": len(game_state["players"]),
    })


@flask_app.route("/app")
def mini_app():
    return send_from_directory(".", "ethio_bingo_mini_app.html")


@flask_app.route("/api/sms-webhook", methods=["POST"])
def sms_webhook():
    if SMS_SECRET:
        token = request.headers.get("X-SMS-Secret") or request.args.get("secret", "")
        if token != SMS_SECRET:
            return jsonify({"ok": False, "error": "Unauthorized"}), 401

    data = request.get_json(silent=True) or request.form.to_dict() or {}
    sender = str(data.get("sender") or data.get("from") or "")
    body = str(data.get("message") or data.get("text") or data.get("body") or "")

    _, tx_id = parse_receipt_proof(body)
    amt_match = re.search(
        r"(?:ETB|Birr)\s*([0-9]+(?:\.[0-9]{1,2})?)|([0-9]+(?:\.[0-9]{1,2})?)\s*(?:ETB|Birr)",
        body,
        re.IGNORECASE,
    )
    amount = round(float(amt_match.group(1) or amt_match.group(2)), 2) if amt_match else 0.0

    if not tx_id:
        return jsonify({"ok": False, "error": "Could not parse tx_id"}), 400

    method = "CBE" if ("cbe" in sender.lower() or tx_id.startswith("FT")) else "Telebirr"
    res = record_incoming_sms(method=method, tx_id=tx_id, amount=amount, raw_text=body)
    if res["status"] == "matched_user":
        notify_telegram_async(
            res["user_id"],
            f"✅ Deposit Confirmed ({method})!\n"
            f"🧾 Ref: {tx_id}\n"
            f"💵 Credited: +{res['amount']:.2f} ETB\n"
            f"💰 New Balance: {res['balance']:.2f} ETB",
        )
    return jsonify({"ok": True, **res})


@flask_app.route("/api/state", methods=["GET"])
def api_state():
    user_id = request.args.get("user_id", type=int)
    name = request.args.get("name", default="Player", type=str)
    lang = request.args.get("lang", default="en", type=str)

    wallet = 0.0
    if user_id:
        user = ensure_user(user_id, name=name, lang=lang)
        wallet = float(user["balance"])

    with game_lock:
        uid_key = str(user_id) if user_id else ""
        my_entry = game_state["players"].get(uid_key)
        taken_cards = [c for p in game_state["players"].values() for c in p["cards"]]
        prize_pool = round(game_state["total_stake"] * 0.80, 2)

        return jsonify({
            "round_id": game_state["round_id"],
            "status": game_state["status"],
            "seconds_left": game_state["seconds_left"],
            "players_count": len(game_state["players"]),
            "prize_pool": prize_pool,
            "called_balls": list(game_state["called_balls"]),
            "taken_cards": taken_cards,
            "my_cards": my_entry["cards"] if my_entry else [],
            "winner": game_state["winner"],
            "wallet_balance": wallet,
        })


@flask_app.route("/api/wallet", methods=["GET"])
def api_wallet():
    user_id = request.args.get("user_id", type=int)
    if not user_id:
        return jsonify({"ok": False, "error": "Missing user_id"}), 400
    return jsonify({"ok": True, "wallet_balance": get_balance(user_id)})


@flask_app.route("/api/join", methods=["POST"])
def api_join():
    data = request.get_json(silent=True) or {}
    user_id = int(data.get("user_id") or 0)
    name = str(data.get("name") or "Player")
    raw_cards = data.get("cards") or []
    bet_per_card = float(data.get("bet_per_card") or 10)

    if not user_id or not raw_cards:
        return jsonify({"ok": False, "error": "Invalid user or cards"}), 400

    cards = list(dict.fromkeys(int(c) for c in raw_cards if 1 <= int(c) <= 600))[:2]
    if not cards:
        return jsonify({"ok": False, "error": "Select 1 or 2 valid cartelas"}), 400

    stake = round(len(cards) * bet_per_card, 2)
    ensure_user(user_id, name=name)

    with game_lock:
        if game_state["status"] != "countdown":
            return jsonify({"ok": False, "error": "Round already locked"}), 400
        uid_key = str(user_id)
        if uid_key in game_state["players"]:
            return jsonify({"ok": False, "error": "Already entered this round"}), 400

        taken = {c for p in game_state["players"].values() for c in p["cards"]}
        conflict = [c for c in cards if c in taken]
        if conflict:
            return jsonify({"ok": False, "error": f"Cartela #{conflict[0]} already taken"}), 400

        bal = get_balance(user_id)
        if bal < stake:
            return jsonify({"ok": False, "error": "Insufficient wallet balance"}), 400

        new_bal = update_balance(user_id, -stake, kind="Bingo Bet", note=f"Cartela #{','.join(map(str, cards))}")
        increment_games_played(user_id)
        game_state["players"][uid_key] = {
            "name": name,
            "cards": cards,
            "stake": stake,
        }
        game_state["total_stake"] = round(game_state["total_stake"] + stake, 2)

        return jsonify({
            "ok": True,
            "wallet_balance": new_bal,
            "players_count": len(game_state["players"]),
            "prize_pool": round(game_state["total_stake"] * 0.80, 2),
            "my_cards": cards,
        })


@flask_app.route("/api/win", methods=["POST"])
def api_win():
    data = request.get_json(silent=True) or {}
    user_id = int(data.get("user_id") or 0)
    card_id = int(data.get("card_id") or 0)

    if not user_id or not card_id:
        return jsonify({"ok": False, "error": "Missing winner info"}), 400

    with game_lock:
        if game_state["status"] == "winner" and game_state["winner"]:
            return jsonify({
                "ok": True,
                "wallet_balance": get_balance(user_id),
                "winner": game_state["winner"],
            })

        if game_state["status"] != "live":
            return jsonify({"ok": False, "error": "Round is not live"}), 400

        uid_key = str(user_id)
        player_entry = game_state["players"].get(uid_key)
        if not player_entry or card_id not in player_entry["cards"]:
            return jsonify({"ok": False, "error": "Cartela does not belong to you in this round"}), 403

        verified_patterns = verify_card_win(card_id, game_state["called_balls"])
        if not verified_patterns:
            return jsonify({
                "ok": False,
                "error": "Not a valid BINGO yet! Required numbers have not all been called."
            }), 400

        _finalize_auto_winners_locked([{
            "user_id": user_id,
            "name": player_entry["name"],
            "card_id": card_id,
            "patterns": verified_patterns,
        }])

        return jsonify({
            "ok": True,
            "wallet_balance": get_balance(user_id),
            "winner": game_state["winner"],
        })


def build_mini_app_url(user_id: int, name: str, lang: str, balance: float) -> str:
    safe_name = quote(name or "Player")
    return f"{WEBAPP_BASE_URL}?user_id={user_id}&name={safe_name}&lang={lang}&balance={balance:.2f}"


def smart_menu_keyboard(user_id: int, name: str, lang: str, balance: float) -> ReplyKeyboardMarkup:
    url = build_mini_app_url(user_id, name, lang, balance)
    return ReplyKeyboardMarkup(
        [
            [
                KeyboardButton(text="🎮 Play Bingo (Start)", web_app=WebAppInfo(url=url)),
                KeyboardButton(text="💰 Balance"),
            ],
            [
                KeyboardButton(text="💳 Deposit"),
                KeyboardButton(text="💸 Withdraw"),
            ],
            [
                KeyboardButton(text="🔁 Transfer"),
                KeyboardButton(text="📜 History"),
            ],
            [
                KeyboardButton(text="👥 Invite"),
                KeyboardButton(text="🌐 Language"),
            ],
            [
                KeyboardButton(text="🆘 Help & Rules"),
            ],
        ],
        resize_keyboard=True,
    )


def deposit_amount_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("50 ETB", callback_data="dep_amt_50"),
            InlineKeyboardButton("100 ETB", callback_data="dep_amt_100"),
            InlineKeyboardButton("200 ETB", callback_data="dep_amt_200"),
        ],
        [
            InlineKeyboardButton("500 ETB", callback_data="dep_amt_500"),
            InlineKeyboardButton("1,000 ETB", callback_data="dep_amt_1000"),
            InlineKeyboardButton("✍️ Other Amount", callback_data="dep_amt_other"),
        ],
        [
            InlineKeyboardButton("❌ Cancel", callback_data="flow_cancel"),
        ],
    ])


def cancel_inline_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="flow_cancel")]])


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    user = update.effective_user
    if not user or not update.message:
        return

    ref_id = 0
    if context.args and context.args[0].isdigit():
        ref_id = int(context.args[0])

    try:
        profile = ensure_user(
            user.id,
            name=user.first_name or "Player",
            referrer_id=ref_id,
            referral_bonus=REFERRAL_BONUS,
        )
    except TypeError:
        profile = ensure_user(user.id, name=user.first_name or "Player")

    bal = float(profile.get("balance", 0.0))
    lang = profile.get("lang", "en")

    if profile.get("is_new") and ref_id and ref_id != user.id:
        notify_telegram_async(
            ref_id,
            f"🎉 New Referral Joined!\n👤 {user.first_name} joined using your invite link.\n🎁 Bonus Credited: +{REFERRAL_BONUS:.2f} ETB",
        )

    welcome_text = (
        f'Welcome "{user.first_name}"!\n\n'
        f"🎮 ETHIO BINGO — Live Shared Room (1–600 Cartelas)!\n"
        f"💰 Current Balance: {bal:.2f} ETB\n\n"
        f"👇 Choose an action from the smart menu below:"
    )

    try:
        await update.message.reply_text(
            welcome_text,
            reply_markup=smart_menu_keyboard(user.id, user.first_name or "Player", lang, bal),
        )
    except Exception:
        fallback_kb = ReplyKeyboardMarkup(
            [
                [KeyboardButton("💰 Balance"), KeyboardButton("💳 Deposit")],
                [KeyboardButton("💸 Withdraw"), KeyboardButton("🔁 Transfer")],
                [KeyboardButton("📜 History"), KeyboardButton("👥 Invite")],
                [KeyboardButton("🌐 Language"), KeyboardButton("🆘 Help & Rules")],
            ],
            resize_keyboard=True,
        )
        await update.message.reply_text(welcome_text, reply_markup=fallback_kb)


async def approve_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if ADMIN_ID and update.effective_user.id != ADMIN_ID:
        return
    if len(context.args) < 2:
        await update.message.reply_text("Usage: /approve <deposit_id> <amount_etb>")
        return
    dep_id = int(context.args[0])
    amount = float(context.args[1])
    res = admin_approve_deposit(dep_id, override_amount=amount)
    if not res or "error" in res:
        await update.message.reply_text(res["error"] if res else "Deposit not found or already processed.")
        return
    await update.message.reply_text(f"✅ Approved Deposit #{dep_id} (+{res['amount']:.2f} ETB) for User {res['user_id']}.")
    await context.bot.send_message(
        chat_id=res["user_id"],
        text=f"✅ Deposit Approved!\n🧾 Ref: {res['tx_id']}\n💵 Credited: +{res['amount']:.2f} ETB\n💰 New Balance: {res['balance']:.2f} ETB",
    )


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data or ""
    user = query.from_user

    if data == "flow_cancel":
        context.user_data.clear()
        await query.edit_message_text("❌ Operation cancelled.")
        return

    if data.startswith("lang_"):
        lang = data.replace("lang_", "")
        set_language(user.id, lang)
        bal = get_balance(user.id)
        await query.edit_message_text(f"✅ Language updated to {lang.upper()}.")
        await query.message.reply_text(
            "Smart menu updated:",
            reply_markup=smart_menu_keyboard(user.id, user.first_name or "Player", lang, bal),
        )
        return

    if data in ("dep_method_cbe", "dep_method_telebirr"):
        if data == "dep_method_cbe":
            method = "CBE"
            acc_num = CBE_ACCOUNT_NUMBER
            acc_name = CBE_ACCOUNT_NAME
            header = "💳 CBE"
        else:
            method = "Telebirr"
            acc_num = TELEBIRR_NUMBER
            acc_name = TELEBIRR_NAME
            header = "📱 Telebirr"

        context.user_data["dep_method"] = method
        context.user_data["step"] = "awaiting_dep_amount"
        await query.edit_message_text(
            f"{header}\n\n"
            f"Transfer to:\n"
            f"👉 `{acc_num}`\n"
            f"👤 Account Name: *{acc_name}*\n\n"
            f"After sending, select or enter the *exact amount* you transferred (min {MIN_DEPOSIT:.0f} ETB):",
            parse_mode="Markdown",
            reply_markup=deposit_amount_keyboard(),
        )
        return

    if data.startswith("dep_amt_"):
        method = context.user_data.get("dep_method", "CBE")
        val = data.replace("dep_amt_", "")
        if val == "other":
            context.user_data["step"] = "awaiting_dep_custom_amount"
            await query.edit_message_text(
                f"✍️ Enter the exact amount in ETB you transferred via *{method}* (min {MIN_DEPOSIT:.0f} ETB):",
                parse_mode="Markdown",
                reply_markup=cancel_inline_keyboard(),
            )
            return

        amount = float(val)
        context.user_data["dep_amount"] = amount
        context.user_data["step"] = "awaiting_dep_proof"
        await query.edit_message_text(
            f"✅ *{amount:.2f} ETB — {method}*\n\n"
            f"👉 Send the *official {method} receipt link (full SMS)* or a clear *Receipt Screenshot* below:\n"
            f"_(Note: Plain text without a receipt link or screenshot is not accepted.)_",
            parse_mode="Markdown",
            reply_markup=cancel_inline_keyboard(),
        )
        return

    if data in ("wd_method_cbe", "wd_method_telebirr"):
        method = "CBE" if data == "wd_method_cbe" else "Telebirr"
        context.user_data["step"] = "awaiting_wd_amount"
        context.user_data["wd_method"] = method
        bal = get_balance(user.id)
        await query.edit_message_text(
            f"💸 *{method} Withdrawal*\n"
            f"💰 Available Balance: *{bal:.2f} ETB*\n"
            f"📌 Minimum Withdrawal: *{MIN_WITHDRAW:.0f} ETB*\n\n"
            f"Enter the amount in ETB you want to withdraw:",
            parse_mode="Markdown",
            reply_markup=cancel_inline_keyboard(),
        )
        return

    if data.startswith("adm_dep_ok_"):
        if ADMIN_ID and user.id != ADMIN_ID:
            return
        dep_id = int(data.replace("adm_dep_ok_", ""))
        res = admin_approve_deposit(dep_id)
        if not res:
            await query.message.reply_text("⚠️ Deposit already processed.")
            return
        if "error" in res:
            await query.message.reply_text(f"⚠️ Use `/approve {dep_id} <amount>`", parse_mode="Markdown")
            return
        confirm_txt = f"✅ Deposit #{dep_id} Approved (+{res['amount']:.2f} ETB) for User `{res['user_id']}`."
        if query.message.caption:
            await query.edit_message_caption(caption=confirm_txt, parse_mode="Markdown")
        else:
            await query.edit_message_text(confirm_txt, parse_mode="Markdown")
        await context.bot.send_message(
            chat_id=res["user_id"],
            text=f"✅ Deposit Approved!\n🧾 Ref: {res['tx_id']}\n💵 Credited: +{res['amount']:.2f} ETB\n💰 New Balance: {res['balance']:.2f} ETB",
        )
        return

    if data.startswith("adm_dep_no_"):
        if ADMIN_ID and user.id != ADMIN_ID:
            return
        dep_id = int(data.replace("adm_dep_no_", ""))
        res = admin_reject_deposit(dep_id)
        if not res:
            await query.message.reply_text("⚠️ Deposit already processed.")
            return
        reject_txt = f"❌ Deposit #{dep_id} Rejected."
        if query.message.caption:
            await query.edit_message_caption(caption=reject_txt)
        else:
            await query.edit_message_text(reject_txt)
        if res.get("user_id"):
            await context.bot.send_message(
                chat_id=res["user_id"],
                text="❌ Your deposit receipt could not be verified and was rejected.",
            )
        return

    if data.startswith("adm_wd_paid_"):
        if ADMIN_ID and user.id != ADMIN_ID:
            return
        wd_id = int(data.replace("adm_wd_paid_", ""))
        res = admin_resolve_withdrawal(wd_id, paid=True)
        if not res:
            await query.edit_message_text("⚠️ Withdrawal already processed.")
            return
        await query.edit_message_text(f"✅ Withdrawal #{wd_id} marked PAID ({res['amount']:.2f} ETB).")
        await context.bot.send_message(
            chat_id=res["user_id"],
            text=f"✅ Withdrawal Completed!\n💸 Sent: {res['amount']:.2f} ETB\n💰 Remaining Balance: {res['balance']:.2f} ETB",
        )
        return

    if data.startswith("adm_wd_refund_"):
        if ADMIN_ID and user.id != ADMIN_ID:
            return
        wd_id = int(data.replace("adm_wd_refund_", ""))
        res = admin_resolve_withdrawal(wd_id, paid=False)
        if not res:
            await query.edit_message_text("⚠️ Withdrawal already processed.")
            return
        await query.edit_message_text(f"↩️ Withdrawal #{wd_id} Rejected & Refunded ({res['amount']:.2f} ETB).")
        await context.bot.send_message(
            chat_id=res["user_id"],
            text=f"❌ Withdrawal Rejected.\n↩️ Refunded: +{res['amount']:.2f} ETB\n💰 Balance: {res['balance']:.2f} ETB",
        )
        return


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    step = context.user_data.get("step")
    if step != "awaiting_dep_proof":
        return

    method = context.user_data.get("dep_method", "CBE")
    amount = float(context.user_data.get("dep_amount", 0))
    photo = update.message.photo[-1]
    caption = (update.message.caption or "").strip()

    _, parsed_tx = parse_receipt_proof(caption)
    tx_id = parsed_tx or f"IMG_{user.id}_{int(time.time())}"

    res = submit_user_deposit(
        user_id=user.id,
        method=method,
        tx_id=tx_id,
        amount=amount,
        raw_text=caption or "[Screenshot Receipt]",
        photo_file_id=photo.file_id,
    )
    context.user_data.clear()

    if res["status"] == "duplicate":
        await update.message.reply_text("🚫 This receipt reference has already been submitted.")
        return

    dep_id = res["deposit_id"]
    await update.message.reply_text(
        f"⏳ *Receipt Screenshot Submitted!*\n"
        f"💳 Method: {method}\n"
        f"💵 Amount: *{amount:.2f} ETB*\n\n"
        f"Your balance will be updated immediately once verified.",
        parse_mode="Markdown",
    )

    if ADMIN_ID:
        admin_kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ Approve", callback_data=f"adm_dep_ok_{dep_id}"),
                InlineKeyboardButton("❌ Reject", callback_data=f"adm_dep_no_{dep_id}"),
            ]
        ])
        await context.bot.send_photo(
            chat_id=ADMIN_ID,
            photo=photo.file_id,
            caption=(
                f"📥 *Deposit Screenshot #{dep_id}*\n"
                f"👤 User: {user.first_name} (`{user.id}`)\n"
                f"💳 Method: {method}\n"
                f"💵 Claimed Amount: *{amount:.2f} ETB*\n"
                f"📝 Caption: {caption or 'None'}"
            ),
            parse_mode="Markdown",
            reply_markup=admin_kb,
        )


def _run_receipt_verification(user_id: int, amount: float, method: str, text: str):
    _, parsed_tx, _ = payment_verify.extract_payment_details(text, expected_amount=amount, method=method)

    used_refs: set[str] = set()
    if parsed_tx and is_tx_already_used([parsed_tx]):
        used_refs.add(parsed_tx.strip().upper())

    outcome = payment_verify.evaluate_deposit_message(
        message_text=text,
        used_references=used_refs,
        expected_amount=amount,
        method=method,
    )
    log_cbe_verification(
        user_id=user_id,
        method=method,
        ver_result=outcome,
        message_text=text,
    )

    decision = (getattr(outcome, "decision", "") or "").strip().lower()
    provider_name = (getattr(outcome, "provider", "") or method or "").strip().lower()
    reference = (getattr(outcome, "reference", "") or parsed_tx or "").strip().upper()
    reason = getattr(outcome, "reason", "") or "Awaiting confirmation."
    raw_amt = getattr(outcome, "verified_amount", None)
    if raw_amt is None:
        raw_amt = getattr(outcome, "amount", None)

    if decision == "pending":
        if provider_name == "cbe":
            return "PENDING_SMS", reason, reference, amount
        if "queued" in reason.lower() or "processing" in reason.lower() or "verify.et" in reason.lower():
            return "PENDING_VERIFY", reason, reference, amount
        return "PENDING_SMS", reason, reference, amount

    if decision != "approved":
        return "REJECTED", reason, reference, 0.0

    if reference and is_tx_already_used([reference]):
        return "REJECTED", f"Receipt reference `{reference}` has already been used.", reference, 0.0

    credited = float(raw_amt) if (raw_amt is not None and float(raw_amt) > 0) else 0.0
    if credited <= 0:
        return "REJECTED", "Could not confirm a valid verified amount for this receipt.", reference, 0.0

    reply_msg = (
        f"⚡ *Deposit Auto-Approved!*\n\n"
        f"💰 Credited: *{credited:.2f} ETB*\n"
        f"🧾 Receipt ID: `{reference}`"
    )
    return "APPROVED", reply_msg, reference, credited


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    text = (update.message.text or "").strip()
    profile = get_user(user.id)
    lang = profile["lang"]
    bal = float(profile["balance"])

    menu_buttons = {
        "💰 Balance", "💰 Wallet",
        "💳 Deposit", "➕ Deposit",
        "💸 Withdraw", "➖ Withdraw",
        "🔁 Transfer",
        "📜 History",
        "👥 Invite",
        "🌐 Language",
        "🆘 Help & Rules",
    }
    if text in menu_buttons:
        context.user_data.clear()

    if text in ("💰 Balance", "💰 Wallet"):
        await update.message.reply_text(
            f"💰 *Account Balance*\n\n"
            f"👤 Player: *{user.first_name}* (`{user.id}`)\n"
            f"💵 Current Balance: *{bal:.2f} ETB*\n"
            f"🎲 Rounds Played: *{profile['games_played']}*\n"
            f"👥 Invites: *{profile['referral_count']}* (+{float(profile['referral_earned']):.2f} ETB)",
            parse_mode="Markdown",
            reply_markup=smart_menu_keyboard(user.id, user.first_name or "Player", lang, bal),
        )
        return

    if text in ("💳 Deposit", "➕ Deposit"):
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("💳 CBE", callback_data="dep_method_cbe"),
                InlineKeyboardButton("📱 Telebirr", callback_data="dep_method_telebirr"),
            ],
            [
                InlineKeyboardButton("❌ Cancel", callback_data="flow_cancel"),
            ],
        ])
        await update.message.reply_text("💳 Select your deposit method:", reply_markup=kb)
        return

    if text in ("💸 Withdraw", "➖ Withdraw"):
        if bal < MIN_WITHDRAW:
            await update.message.reply_text(
                f"⚠️ Minimum withdrawal is *{MIN_WITHDRAW:.0f} ETB*.\nYour current balance is *{bal:.2f} ETB*.",
                parse_mode="Markdown",
            )
            return
        if int(profile["games_played"]) < 1:
            await update.message.reply_text("⚠️ Please play at least 1 Bingo round before withdrawing.")
            return
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("💳 CBE", callback_data="wd_method_cbe"),
                InlineKeyboardButton("📱 Telebirr", callback_data="wd_method_telebirr"),
            ],
            [
                InlineKeyboardButton("❌ Cancel", callback_data="flow_cancel"),
            ],
        ])
        await update.message.reply_text("💸 Select your withdrawal method:", reply_markup=kb)
        return

    if text == "🔁 Transfer":
        context.user_data["step"] = "awaiting_transfer_target"
        await update.message.reply_text(
            f"🔁 *Transfer Balance*\n"
            f"💰 Available: *{bal:.2f} ETB*\n\n"
            f"Enter the recipient's *Telegram User ID*:",
            parse_mode="Markdown",
            reply_markup=cancel_inline_keyboard(),
        )
        return

    if text == "📜 History":
        rows = get_history(user.id, limit=10)
        if not rows:
            await update.message.reply_text("📜 No transactions yet.")
            return
        lines = ["📜 *Recent Transactions*\n"]
        for r in rows:
            dt = datetime.datetime.fromtimestamp(r["created_at"]).strftime("%b %d %H:%M")
            sign = "+" if r["amount"] >= 0 else ""
            lines.append(f"• `{dt}` | *{r['kind']}*: {sign}{r['amount']:.2f} ETB ({r['note']})")
        await update.message.reply_text("\n".join(lines), parse_mode="Markdown")
        return

    if text == "👥 Invite":
        bot_username = context.bot.username or "EthioBingoBot"
        invite_link = f"https://t.me/{bot_username}?start={user.id}"
        await update.message.reply_text(
            f"👥 *Invite Friends & Earn {REFERRAL_BONUS:.0f} ETB!*\n\n"
            f"Share your personal invite link:\n`{invite_link}`\n\n"
            f"📊 Total Invited: *{profile['referral_count']}*\n"
            f"🎁 Total Earned: *{float(profile['referral_earned']):.2f} ETB*",
            parse_mode="Markdown",
        )
        return

    if text == "🌐 Language":
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("English (EN)", callback_data="lang_en"),
                InlineKeyboardButton("አማርኛ (AM)", callback_data="lang_am"),
            ],
            [
                InlineKeyboardButton("Afaan Oromoo (OM)", callback_data="lang_om"),
                InlineKeyboardButton("ትግርኛ (TI)", callback_data="lang_ti"),
            ],
        ])
        await update.message.reply_text("🌐 Choose your language:", reply_markup=kb)
        return

    if text == "🆘 Help & Rules":
        await update.message.reply_text(
            "🆘 *ETHIO BINGO — Help & Rules*\n\n"
            "1️⃣ *Instant Auto-Deposit:* Tap `💳 Deposit`, choose CBE or Telebirr, transfer the exact amount, and send the official receipt link or full SMS — verified and credited automatically.\n"
            "2️⃣ *Join Live Room:* Tap `Play Bingo` at the bottom-left (or `🎮 Play Bingo (Start)`), pick 1–2 cartelas (1–600) during the 30s countdown, and tap *Enter Round*.\n"
            "3️⃣ *Automatic Win Detection:* Numbers are marked and checked automatically—the first cartela to complete any Row, Column, Diagonal, Four Corners, or Center Cross (+) wins instantly!\n"
            "4️⃣ *Payouts:* 80% of the total round pot goes straight to the winner's wallet with an instant Telegram alert.",
            parse_mode="Markdown",
        )
        return

    step = context.user_data.get("step")

    if step == "awaiting_dep_custom_amount":
        try:
            amount = round(float(text), 2)
        except ValueError:
            await update.message.reply_text(
                f"⚠️ Enter a valid number (min {MIN_DEPOSIT:.0f} ETB):",
                reply_markup=cancel_inline_keyboard(),
            )
            return
        if amount < MIN_DEPOSIT:
            await update.message.reply_text(
                f"⚠️ Minimum deposit is *{MIN_DEPOSIT:.0f} ETB*.",
                parse_mode="Markdown",
                reply_markup=cancel_inline_keyboard(),
            )
            return

        method = context.user_data.get("dep_method", "CBE")
        context.user_data["dep_amount"] = amount
        context.user_data["step"] = "awaiting_dep_proof"
        await update.message.reply_text(
            f"✅ *{amount:.2f} ETB — {method}*\n\n"
            f"👉 Send the *official {method} receipt link (full SMS)* or a clear *Receipt Screenshot* below:\n"
            f"_(Note: Plain text without a receipt link or screenshot is not accepted.)_",
            parse_mode="Markdown",
            reply_markup=cancel_inline_keyboard(),
        )
        return

    if step == "awaiting_dep_proof":
        method = context.user_data.get("dep_method", "CBE")
        amount = float(context.user_data.get("dep_amount", 0))

        checking_msg = await update.message.reply_text("🔍 Verifying receipt details...")
        loop = asyncio.get_running_loop()

        try:
            status_code, reply_msg, verified_tx, credited_amt = await asyncio.wait_for(
                loop.run_in_executor(
                    None,
                    _run_receipt_verification,
                    user.id,
                    amount,
                    method,
                    text,
                ),
                timeout=45.0,
            )
        except asyncio.TimeoutError:
            await checking_msg.edit_text(
                "⚠️ *Verification Timed Out*\nPlease try sending the receipt again.",
                parse_mode="Markdown",
                reply_markup=cancel_inline_keyboard(),
            )
            return
        except re.error as e:
            logger.exception("Regex error during receipt verification for user %s: %s", user.id, e)
            await checking_msg.edit_text(
                f"⚠️ *Pattern Error* (`{type(e).__name__}`)\n`{e}`",
                parse_mode="Markdown",
                reply_markup=cancel_inline_keyboard(),
            )
            return
        except Exception as e:
            logger.exception(
                "Receipt verification failed (%s) for user %s: %s",
                type(e).__name__,
                user.id,
                e,
            )
            await checking_msg.edit_text(
                f"⚠️ *Verification Error* (`{type(e).__name__}`)\nPlease try again.\n`{e}`",
                parse_mode="Markdown",
                reply_markup=cancel_inline_keyboard(),
            )
            return

        if status_code == "PENDING_VERIFY":
            await checking_msg.edit_text(
                f"⏳ *Verification Still Processing*\n\n"
                f"🧾 Ref: `{verified_tx}`\n"
                f"💵 Amount: *{amount:.2f} ETB*\n\n"
                f"{reply_msg}\n"
                f"Please wait a few seconds and send the receipt again.",
                parse_mode="Markdown",
                reply_markup=cancel_inline_keyboard(),
            )
            return

        if status_code == "PENDING_SMS":
            safe_tx_id = verified_tx or f"PENDING_CBE_{user.id}_{int(time.time())}"
            try:
                sub_res = submit_user_deposit(
                    user_id=user.id,
                    method=method,
                    tx_id=safe_tx_id,
                    amount=amount,
                    raw_text=text,
                )
            except Exception as e:
                logger.exception("submit_user_deposit failed: %s", e)
                await checking_msg.edit_text(
                    f"⚠️ *Queue Error* (`{type(e).__name__}`)\n`{e}`",
                    parse_mode="Markdown",
                    reply_markup=cancel_inline_keyboard(),
                )
                return

            context.user_data.clear()

            if sub_res.get("status") == "duplicate":
                await checking_msg.edit_text(
                    f"🚫 Receipt reference `{safe_tx_id}` has already been used.",
                    parse_mode="Markdown",
                )
                return

            if sub_res.get("status") in ("matched_sms", "auto_approved"):
                new_bal = float(sub_res["balance"])
                await checking_msg.edit_text(
                    f"⚡ *Deposit Auto-Approved (SMS Matched)!*\n\n"
                    f"💰 Credited: *{float(sub_res['amount']):.2f} ETB*\n"
                    f"🧾 Receipt ID: `{safe_tx_id}`\n"
                    f"💳 New Balance: *{new_bal:.2f} ETB*",
                    parse_mode="Markdown",
                )
                await update.message.reply_text(
                    "Ready to play! 🎱",
                    reply_markup=smart_menu_keyboard(user.id, user.first_name or "Player", lang, new_bal),
                )
                return

            dep_id = sub_res.get("deposit_id", "N/A")
            ref_display = verified_tx or "Awaiting Reference No. (FT...)"
            await checking_msg.edit_text(
                f"⏳ *{method} Receipt Submitted (#{dep_id})!*\n\n"
                f"🧾 Ref: `{ref_display}`\n"
                f"💵 Amount: *{amount:.2f} ETB*\n\n"
                f"Queued for SMS match or admin approval.",
                parse_mode="Markdown",
            )
            await update.message.reply_text(
                "👇 Menu:",
                reply_markup=smart_menu_keyboard(user.id, user.first_name or "Player", lang, bal),
            )
            if ADMIN_ID:
                admin_kb = InlineKeyboardMarkup([
                    [
                        InlineKeyboardButton("✅ Approve", callback_data=f"adm_dep_ok_{dep_id}"),
                        InlineKeyboardButton("❌ Reject", callback_data=f"adm_dep_no_{dep_id}"),
                    ]
                ])
                notify_telegram_async(
                    ADMIN_ID,
                    f"📥 *{method} Deposit #{dep_id}*\n"
                    f"👤 User: {user.first_name} (`{user.id}`)\n"
                    f"💵 Amount: *{amount:.2f} ETB*\n"
                    f"🧾 Ref: `{ref_display}`",
                    reply_markup=admin_kb,
                    parse_mode="Markdown",
                )
            return

        if status_code != "APPROVED":
            context.user_data.clear()
            await checking_msg.edit_text(
                f"❌ *Deposit Rejected*\n\n{reply_msg}",
                parse_mode="Markdown",
            )
            await update.message.reply_text(
                "👇 Menu:",
                reply_markup=smart_menu_keyboard(user.id, user.first_name or "Player", lang, bal),
            )
            return

        if is_tx_already_used([verified_tx]):
            context.user_data.clear()
            await checking_msg.edit_text(
                f"🚫 Receipt reference `{verified_tx}` has already been used.",
                parse_mode="Markdown",
            )
            return

        auto_res = auto_approve_verified_deposit(
            user_id=user.id,
            method=method,
            tx_id=verified_tx,
            amount=credited_amt,
            raw_text=text,
            verification_note="PaymentVerify Auto-Verified",
        )
        context.user_data.clear()

        if auto_res["status"] == "duplicate":
            await checking_msg.edit_text(
                f"🚫 Receipt reference `{verified_tx}` has already been used.",
                parse_mode="Markdown",
            )
            return

        new_bal = float(auto_res["balance"])
        await checking_msg.edit_text(
            f"{reply_msg}\n💳 New Balance: *{new_bal:.2f} ETB*",
            parse_mode="Markdown",
        )
        await update.message.reply_text(
            "Ready to play! 🎱",
            reply_markup=smart_menu_keyboard(user.id, user.first_name or "Player", lang, new_bal),
        )

        if ADMIN_ID:
            notify_telegram_async(
                ADMIN_ID,
                f"🤖 *Auto-Verified Deposit #{auto_res['deposit_id']}*\n"
                f"👤 User: {user.first_name} (`{user.id}`)\n"
                f"💳 Method: {method}\n"
                f"💵 Credited: *+{credited_amt:.2f} ETB*\n"
                f"🧾 Ref: `{verified_tx}`",
                parse_mode="Markdown",
            )
        return

    if step == "awaiting_wd_amount":
        try:
            wd_amount = round(float(text), 2)
        except ValueError:
            await update.message.reply_text("⚠️ Enter a valid number in ETB:", reply_markup=cancel_inline_keyboard())
            return

        if wd_amount < MIN_WITHDRAW or wd_amount > bal:
            await update.message.reply_text(
                f"⚠️ Enter an amount between *{MIN_WITHDRAW:.0f} ETB* and *{bal:.2f} ETB*.",
                parse_mode="Markdown",
                reply_markup=cancel_inline_keyboard(),
            )
            return

        context.user_data["wd_amount"] = wd_amount
        context.user_data["step"] = "awaiting_wd_account"
        method = context.user_data.get("wd_method", "CBE")
        await update.message.reply_text(
            f"Enter your *{method}* account/phone number to receive *{wd_amount:.2f} ETB*:",
            parse_mode="Markdown",
            reply_markup=cancel_inline_keyboard(),
        )
        return

    if step == "awaiting_wd_account":
        account = text
        method = context.user_data.get("wd_method", "CBE")
        wd_amount = float(context.user_data.get("wd_amount", 0))
        context.user_data.clear()

        wd_res = create_withdrawal(user.id, method, account, wd_amount)
        if not wd_res:
            await update.message.reply_text("⚠️ Insufficient balance.")
            return

        wd_id = wd_res["withdrawal_id"]
        new_bal = wd_res["balance"]
        await update.message.reply_text(
            f"⏳ *Withdrawal Request #{wd_id} Submitted!*\n"
            f"💳 Method: {method}\n"
            f"📱 Account: `{account}`\n"
            f"💸 Amount: *{wd_amount:.2f} ETB*\n"
            f"💰 Remaining Balance: *{new_bal:.2f} ETB*",
            parse_mode="Markdown",
            reply_markup=smart_menu_keyboard(user.id, user.first_name or "Player", lang, new_bal),
        )
        if ADMIN_ID:
            admin_kb = InlineKeyboardMarkup([
                [
                    InlineKeyboardButton("✅ Mark Paid", callback_data=f"adm_wd_paid_{wd_id}"),
                    InlineKeyboardButton("❌ Reject & Refund", callback_data=f"adm_wd_refund_{wd_id}"),
                ]
            ])
            await context.bot.send_message(
                chat_id=ADMIN_ID,
                text=(
                    f"📤 *New Withdrawal #{wd_id}*\n"
                    f"👤 User: {user.first_name} (`{user.id}`)\n"
                    f"💳 Method: {method}\n"
                    f"📱 Account: `{account}`\n"
                    f"💸 Amount: *{wd_amount:.2f} ETB*"
                ),
                parse_mode="Markdown",
                reply_markup=admin_kb,
            )
        return

    if step == "awaiting_transfer_target":
        if not text.isdigit():
            await update.message.reply_text("⚠️ Enter a numeric Telegram User ID:", reply_markup=cancel_inline_keyboard())
            return
        target_id = int(text)
        if target_id == user.id:
            await update.message.reply_text("⚠️ You cannot transfer to yourself.", reply_markup=cancel_inline_keyboard())
            return
        context.user_data["transfer_target"] = target_id
        context.user_data["step"] = "awaiting_transfer_amount"
        await update.message.reply_text(
            f"Enter amount in ETB to send to User `{target_id}` (Available: *{bal:.2f} ETB*):",
            parse_mode="Markdown",
            reply_markup=cancel_inline_keyboard(),
        )
        return

    if step == "awaiting_transfer_amount":
        try:
            amt = round(float(text), 2)
        except ValueError:
            await update.message.reply_text("⚠️ Enter a valid number in ETB:", reply_markup=cancel_inline_keyboard())
            return
        if amt < 1 or amt > bal:
            await update.message.reply_text(
                f"⚠️ Enter an amount between *1 ETB* and *{bal:.2f} ETB*.",
                parse_mode="Markdown",
                reply_markup=cancel_inline_keyboard(),
            )
            return

        target_id = int(context.user_data.get("transfer_target", 0))
        context.user_data.clear()
        res = transfer_balance(user.id, target_id, amt)
        if not res or not res.get("ok"):
            err_msg = res.get("error", "Transfer failed. Check your balance.") if isinstance(res, dict) else "Transfer failed."
            await update.message.reply_text(f"⚠️ {err_msg}")
            return

        await update.message.reply_text(
            f"✅ *Transfer Successful!*\n"
            f"💸 Sent: *{amt:.2f} ETB* to User `{target_id}`\n"
            f"💰 New Balance: *{res['sender_balance']:.2f} ETB*",
            parse_mode="Markdown",
            reply_markup=smart_menu_keyboard(user.id, user.first_name or "Player", lang, res["sender_balance"]),
        )
        try:
            await context.bot.send_message(
                chat_id=target_id,
                text=(
                    f"🎁 *Balance Received!*\n"
                    f"👤 From: *{user.first_name}* (`{user.id}`)\n"
                    f"💵 Amount: *+{amt:.2f} ETB*\n"
                    f"💰 New Balance: *{res['recipient_balance']:.2f} ETB*"
                ),
                parse_mode="Markdown",
            )
        except Exception:
            pass
        return

    await update.message.reply_text(
        "👇 Use the smart menu below:",
        reply_markup=smart_menu_keyboard(user.id, user.first_name or "Player", lang, bal),
    )


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    err = context.error
    err_str = str(err or "")
    if "_get_updates_cleanup" in err_str or "get_updates one more time" in err_str:
        logger.info("Polling cleanup during restart: %s", err_str)
        return
    logger.error("Telegram update error: %s", err)


async def _post_init(application: Application):
    global bot_loop
    bot_loop = asyncio.get_running_loop()
    try:
        await application.bot.delete_webhook(drop_pending_updates=True)
    except Exception:
        pass
    try:
        await application.bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(
                text="Play Bingo",
                web_app=WebAppInfo(url=WEBAPP_BASE_URL),
            )
        )
    except Exception:
        pass


_polling_lock = threading.Lock()
_polling_active = False


def _run_bot_polling():
    global bot_application, _polling_active
    if not BOT_TOKEN:
        logger.warning("[BOT] BOT_TOKEN is empty; bot polling will not start.")
        return
    with _polling_lock:
        if _polling_active:
            logger.info("[BOT] Polling already active in this process.")
            return
        _polling_active = True

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    try:
        logger.info("[BOT] Starting Telegram polling loop...")
        bot_application = (
            Application.builder()
            .token(BOT_TOKEN)
            .post_init(_post_init)
            .build()
        )
        bot_application.add_error_handler(error_handler)
        bot_application.add_handler(CommandHandler("start", start))
        bot_application.add_handler(CommandHandler("approve", approve_command))
        bot_application.add_handler(CallbackQueryHandler(handle_callback))
        bot_application.add_handler(MessageHandler(filters.PHOTO, handle_photo))
        bot_application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

        bot_application.run_polling(drop_pending_updates=True)
    except Exception:
        logger.exception("[BOT] Telegram polling crashed")
    finally:
        with _polling_lock:
            _polling_active = False


def _start_background_services():
    global _bg_started
    with _bg_lock:
        if not _bg_started:
            _bg_started = True
            init_db()
            threading.Thread(target=_game_loop, daemon=True).start()
            threading.Thread(target=_keep_alive_ping_loop, daemon=True).start()
        if BOT_TOKEN and not _polling_active:
            threading.Thread(target=_run_bot_polling, daemon=True).start()


_start_background_services()


def main():
    _start_background_services()
    port = int(os.getenv("PORT", "10000"))
    flask_app.run(host="0.0.0.0", port=port, use_reloader=False)


if __name__ == "__main__":
    main()
