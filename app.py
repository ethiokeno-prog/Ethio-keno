# -*- coding: utf-8 -*-
import base64
import hashlib
import json
import os
import random
import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from flask import Flask, jsonify, Response, request
import requests

app = Flask(__name__)

BOT_TOKEN = (
    os.environ.get("BOT_TOKEN")
    or "9035872179:AAFgRGORn5ghA5iI6OfmvgjtN2YCYUZ45-g"
).strip()
ADMIN_CHAT_ID = (os.environ.get("ADMIN_CHAT_ID") or "8865329771").strip()
PAYOUT_CHAT_ID = (os.environ.get("PAYOUT_CHAT_ID") or "").strip()
SUPPORT_HANDLE = (os.environ.get("SUPPORT_HANDLE") or "").strip().lstrip("@")
TELEBIRR_ACCOUNT = (
    os.environ.get("TELEBIRR_ACCOUNT") or "0944123180"
).strip()
TELEBIRR_NAME = (
    os.environ.get("TELEBIRR_NAME") or "Enyachew Amerga"
).strip()
CBE_ACCOUNT = (
    os.environ.get("CBE_ACCOUNT") or "1000682528641"
).strip()
CBE_NAME = (
    os.environ.get("CBE_NAME") or "Enyachew Amerga"
).strip()


def split_account_and_name(raw_val, default_name):
  val = (raw_val or "").strip()
  if " - " in val:
    num_part, name_part = val.split(" - ", 1)
    return num_part.strip(), (name_part.strip() or default_name)
  return val, default_name


WEBAPP_URL = (
    os.environ.get("WEBAPP_URL") or "https://ethio-keno-exlm.onrender.com"
).strip().rstrip("/")

EAT = timezone(timedelta(hours=3))


def _resolve_state_file():
  if os.environ.get("STATE_FILE"):
    return os.environ["STATE_FILE"].strip()
  for candidate_dir in ["/var/data", "/opt/render/project/src/data", "."]:
    try:
      if candidate_dir != "." and not os.path.isdir(candidate_dir):
        os.makedirs(candidate_dir, exist_ok=True)
      test_path = os.path.join(candidate_dir, ".write_test")
      with open(test_path, "w", encoding="utf-8") as tf:
        tf.write("ok")
      os.remove(test_path)
      return os.path.join(candidate_dir, "ethio_keno_state.json")
    except Exception:
      continue
  return "/tmp/ethio_keno_state.json"


STATE_FILE = _resolve_state_file()
USERS, USED_TX, WITHDRAWALS = {}, set(), {}
CLAIMED_BONUS_USERS = set()
REFERRED_USERS = {}
LIVE_TICKETS = []
GAME_HISTORY = []
BASE_CYCLE_OFFSET = None

HOUSE_TOTAL_STAKE = 0.0
HOUSE_TOTAL_PAID = 0.0
HOUSE_TOTAL_DEPOSITS = 0.0
HOUSE_TOTAL_WITHDRAWALS = 0.0
TOP_WINNERS = []
PENDING_DEPOSITS = {}

# Editable fallback Top Wins amounts (in ETB) when no real high winner exists
FALLBACK_TOP_WIN_AMOUNTS = [8000, 10000, 2000, 4000]

# Keno dynamic house profit & ~60% player pool return (with occasional full hit or partial near-miss)
KENO_TARGET_PLAYER_SHARE = 0.60
# Bingo fixed 20% house commission across all stakes
BINGO_COMMISSION_RATE = 0.20

WELCOME_BONUS_ETB = 10.0
INVITE_BONUS_ETB = 10.0

BINGO_ACTIVE_PLAYERS = {}


def record_top_winner_if_big(uid, amount, game_label="KENO", round_num=1):
  amt = float(amount or 0.0)
  if amt >= 200.0:
    TOP_WINNERS.append({
        "player": mask_uid(uid),
        "amount": round(amt, 2),
        "game": game_label,
        "round": int(round_num or 1),
        "ts": int(time.time()),
    })
    TOP_WINNERS.sort(key=lambda x: float(x.get("amount", 0)), reverse=True)
    if len(TOP_WINNERS) > 50:
      TOP_WINNERS[:] = TOP_WINNERS[:50]


def get_top_winners_feed():
  real_big = sorted(
      [w for w in TOP_WINNERS if float(w.get("amount", 0)) >= 200.0],
      key=lambda x: float(x.get("amount", 0)),
      reverse=True,
  )[:10]
  slots = []
  for idx, w in enumerate(real_big[:5], start=1):
    slots.append({
        "rank": idx,
        "player": w.get("player", "U***1"),
        "amount": float(w.get("amount", 0)),
        "game": w.get("game", "KENO"),
        "round": int(w.get("round", 1)),
        "ts": int(w.get("ts", int(time.time()))),
        "placeholder": False,
    })
  now_ts = int(time.time())
  step_idx = (now_ts // 4) % len(FALLBACK_TOP_WIN_AMOUNTS)
  for idx in range(len(slots) + 1, 6):
    fb_amt = FALLBACK_TOP_WIN_AMOUNTS[(step_idx + idx - 1) % len(FALLBACK_TOP_WIN_AMOUNTS)]
    slots.append({
        "rank": idx,
        "player": f"#{idx}",
        "amount": float(fb_amt),
        "game": "ETHIO",
        "round": 1,
        "ts": now_ts,
        "placeholder": True,
    })
  return slots


def load_persistent_state():
  global USERS, USED_TX, WITHDRAWALS, CLAIMED_BONUS_USERS, REFERRED_USERS, GAME_HISTORY, BASE_CYCLE_OFFSET
  global HOUSE_TOTAL_STAKE, HOUSE_TOTAL_PAID, HOUSE_TOTAL_DEPOSITS, HOUSE_TOTAL_WITHDRAWALS
  try:
    if os.path.exists(STATE_FILE):
      with open(STATE_FILE, "r", encoding="utf-8") as fh:
        data = json.load(fh)
      if isinstance(data.get("users"), dict):
        USERS.update(data["users"])
      if isinstance(data.get("used_tx"), list):
        USED_TX.update(str(x).upper() for x in data["used_tx"])
      if isinstance(data.get("withdrawals"), dict):
        WITHDRAWALS.update(data["withdrawals"])
      if isinstance(data.get("claimed_bonus_users"), list):
        CLAIMED_BONUS_USERS.update(str(x) for x in data["claimed_bonus_users"])
      if isinstance(data.get("referred_users"), dict):
        REFERRED_USERS.update(data["referred_users"])
      if isinstance(data.get("game_history"), list):
        GAME_HISTORY[:] = data["game_history"]
      if isinstance(data.get("top_winners"), list):
        TOP_WINNERS[:] = data["top_winners"]
      if data.get("base_cycle_offset") is not None:
        BASE_CYCLE_OFFSET = int(data["base_cycle_offset"])
      HOUSE_TOTAL_STAKE = float(data.get("house_total_stake", 0.0) or 0.0)
      HOUSE_TOTAL_PAID = float(data.get("house_total_paid", 0.0) or 0.0)
      HOUSE_TOTAL_DEPOSITS = float(data.get("house_total_deposits", 0.0) or 0.0)
      HOUSE_TOTAL_WITHDRAWALS = float(
          data.get("house_total_withdrawals", 0.0) or 0.0
      )
      if isinstance(data.get("pending_deposits"), dict):
        PENDING_DEPOSITS.update(data["pending_deposits"])
      for uid_k, u_val in list(USERS.items()):
        if isinstance(u_val, dict):
          if u_val.get("bonus_claimed") or uid_k in CLAIMED_BONUS_USERS:
            u_val["registered"] = True
            u_val["bonus_claimed"] = True
            CLAIMED_BONUS_USERS.add(str(uid_k))
          u_val["balance"] = round(float(u_val.get("balance", 0.0) or 0.0), 2)
          u_val.setdefault("deposits", [])
          u_val.setdefault("bets", [])
          u_val.setdefault("wds", [])
  except Exception:
    pass


def save_persistent_state():
  try:
    tmp_path = STATE_FILE + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
      json.dump(
          {
              "users": USERS,
              "used_tx": sorted(list(USED_TX)),
              "withdrawals": WITHDRAWALS,
              "pending_deposits": PENDING_DEPOSITS,
              "claimed_bonus_users": sorted(list(CLAIMED_BONUS_USERS)),
              "referred_users": REFERRED_USERS,
              "game_history": GAME_HISTORY[-200:],
              "top_winners": TOP_WINNERS[-50:],
              "base_cycle_offset": BASE_CYCLE_OFFSET,
              "house_total_stake": HOUSE_TOTAL_STAKE,
              "house_total_paid": HOUSE_TOTAL_PAID,
              "house_total_deposits": HOUSE_TOTAL_DEPOSITS,
              "house_total_withdrawals": HOUSE_TOTAL_WITHDRAWALS,
          },
          fh,
          ensure_ascii=False,
      )
    os.replace(tmp_path, STATE_FILE)
  except Exception:
    pass


def cycle_to_round_num(cycle_num):
  global BASE_CYCLE_OFFSET
  c_val = int(cycle_num)
  if BASE_CYCLE_OFFSET is None:
    BASE_CYCLE_OFFSET = c_val - 1
    save_persistent_state()
  return max(1, c_val - int(BASE_CYCLE_OFFSET))


def record_game_history(cycle_num, drawn_list):
  c_key = int(cycle_num)
  r_num = cycle_to_round_num(c_key)
  if not any(int(item.get("cycle", -1)) == c_key for item in GAME_HISTORY):
    GAME_HISTORY.append({
        "round": r_num,
        "cycle": c_key,
        "drawn": list(drawn_list[:20]),
        "ts": int(time.time()),
    })
    if len(GAME_HISTORY) > 200:
      GAME_HISTORY[:] = GAME_HISTORY[-200:]
    save_persistent_state()


load_persistent_state()


def _background_24_7_loop():
  last_settled_c = -1
  last_ping_ts = 0.0
  while True:
    try:
      now_ts = time.time()
      st = current_cycle_state(now_ts)
      c_num = st["cycle_num"]
      if c_num - 1 >= 0 and (c_num - 1) != last_settled_c:
        settle_cycle_if_needed(c_num - 1)
        last_settled_c = c_num - 1
      if st["phase"] == "drawing":
        settle_cycle_if_needed(c_num)
      if WEBAPP_URL and (now_ts - last_ping_ts) >= 240:
        last_ping_ts = now_ts
        ping_url = (
            WEBAPP_URL
            if WEBAPP_URL.startswith("https://")
            else "https://" + WEBAPP_URL.lstrip("/")
        ) + "/ping"
        try:
          requests.get(ping_url, timeout=8)
        except Exception:
          pass
    except Exception:
      pass
    time.sleep(1.5)


_bg_thread = threading.Thread(target=_background_24_7_loop, daemon=True)
_bg_thread.start()


PAYTABLE = {
    1: {1: 3.5},
    2: {2: 10},
    3: {2: 1.5, 3: 30},
    4: {2: 1, 3: 10, 4: 80},
    5: {3: 2, 4: 15, 5: 150},
    6: {3: 1.5, 4: 4, 5: 60, 6: 500},
    7: {3: 1, 4: 3, 5: 15, 6: 80, 7: 1000},
    8: {4: 2, 5: 10, 6: 25, 7: 200, 8: 2000},
    9: {4: 2, 5: 5, 6: 15, 7: 125, 8: 800, 9: 5000},
    10: {5: 2, 6: 10, 7: 30, 8: 100, 9: 1000, 10: 10000},
}

BOT_USERNAME_CACHE = ""


def get_bot_username():
  global BOT_USERNAME_CACHE
  if BOT_USERNAME_CACHE:
    return BOT_USERNAME_CACHE
  if not BOT_TOKEN:
    return ""
  try:
    me = requests.get(
        f"https://api.telegram.org/bot{BOT_TOKEN}/getMe", timeout=8
    ).json()
    if me.get("ok"):
      uname = (
          ((me.get("result") or {}).get("username") or "").strip().lstrip("@")
      )
      if uname:
        BOT_USERNAME_CACHE = uname
  except Exception:
    pass
  return BOT_USERNAME_CACHE


DEP_START_HOUR_EAT = int(os.environ.get("DEP_START_HOUR_EAT", "7"))
DEP_END_HOUR_EAT = int(os.environ.get("DEP_END_HOUR_EAT", "1"))


def is_deposit_hours(now_dt=None):
  if now_dt is None:
    now_dt = datetime.now(EAT)
  h = now_dt.hour
  start_h = DEP_START_HOUR_EAT % 24
  end_h = DEP_END_HOUR_EAT % 24
  if start_h == end_h:
    return True
  if start_h < end_h:
    return start_h <= h < end_h
  return h >= start_h or h < end_h


def is_wd_hours():
  return 8 <= datetime.now(EAT).hour < 21


# Keno: 1 minute (60s) betting + 20 balls * 2s (40s) + 5s hold = 105s cycle
# Bingo: 45s round timer as requested ("በ45 ሰከንድ ነው ጨዋታው የሚወጣው ማለት ነው ኬኖ ግን በአንድ ደቂቃ ነው")
ROUND_DURATION_SEC = 60
BINGO_ROUND_SEC = 45
DRAW_STEP_SEC = 2
DRAW_COUNT = 20
RESULT_HOLD_SEC = 5
DRAW_PHASE_SEC = DRAW_COUNT * DRAW_STEP_SEC + RESULT_HOLD_SEC
CYCLE_TOTAL_SEC = ROUND_DURATION_SEC + DRAW_PHASE_SEC

ROUND_BETS = {}
SETTLED_ROUNDS = set()
DRAWN_CACHE = {}


def mask_uid(uid):
  s = str(uid)
  return s if len(s) <= 3 else f"{s[0]}***{s[-1]}"


def get_u(uid):
  uid = str(uid)
  if uid not in USERS:
    USERS[uid] = {
        "registered": False,
        "bonus_claimed": False,
        "claimed_10_bonus": False,
        "balance": 0.0,
        "wds": [],
        "bets": [],
        "deposits": [],
        "invalid_shots": 0,
    }
    save_persistent_state()
  u = USERS[uid]
  if u.get("bonus_claimed") or u.get("claimed_10_bonus") or uid in CLAIMED_BONUS_USERS:
    u["registered"] = True
    u["bonus_claimed"] = True
    u["claimed_10_bonus"] = True
    CLAIMED_BONUS_USERS.add(uid)
  u["balance"] = round(float(u.get("balance", 0.0) or 0.0), 2)
  u.setdefault("deposits", [])
  u.setdefault("bets", [])
  u.setdefault("wds", [])
  return u


def current_cycle_state(now_ts=None):
  if now_ts is None:
    now_ts = time.time()
  cycle_num = int(now_ts // CYCLE_TOTAL_SEC)
  pos_in_cycle = now_ts % CYCLE_TOTAL_SEC
  if pos_in_cycle < ROUND_DURATION_SEC:
    phase = "betting"
    bet_sec_left = max(1, int(ROUND_DURATION_SEC - int(pos_in_cycle)))
    draw_elapsed_sec = 0.0
  else:
    phase = "drawing"
    bet_sec_left = 0
    draw_elapsed_sec = pos_in_cycle - ROUND_DURATION_SEC
  bingo_sec_left = BINGO_ROUND_SEC - int(now_ts % BINGO_ROUND_SEC)
  return {
      "server_now": now_ts,
      "cycle_num": cycle_num,
      "pos_in_cycle": pos_in_cycle,
      "phase": phase,
      "bet_sec_left": bet_sec_left,
      "bingo_sec_left": bingo_sec_left,
      "bingo_round_sec": BINGO_ROUND_SEC,
      "draw_elapsed_sec": draw_elapsed_sec,
      "cycle_total_sec": CYCLE_TOTAL_SEC,
      "round_duration_sec": ROUND_DURATION_SEC,
      "draw_step_sec": DRAW_STEP_SEC,
      "draw_count": DRAW_COUNT,
      "result_hold_sec": RESULT_HOLD_SEC,
  }


def _score_drawn_for_entries(drawn_list, entries):
  d_set = set(drawn_list)
  total_bet = 0.0
  total_payout = 0.0
  full_hit_count = 0
  partial_hit_count = 0
  for e in entries:
    picks = e["picks"]
    b_amt = float(e["bet"])
    total_bet += b_amt
    h_cnt = sum(1 for x in picks if x in d_set)
    mult = PAYTABLE.get(len(picks), {}).get(h_cnt, 0.0)
    pay = round(b_amt * mult, 2)
    total_payout += pay
    if h_cnt == len(picks) and len(picks) > 0:
      full_hit_count += 1
    elif pay > 0:
      partial_hit_count += 1
  return total_bet, round(total_payout, 2), full_hit_count, partial_hit_count


def get_house_balance():
  net_round_margin = round(HOUSE_TOTAL_STAKE - HOUSE_TOTAL_PAID, 2)
  return round(
      HOUSE_TOTAL_DEPOSITS + net_round_margin - HOUSE_TOTAL_WITHDRAWALS, 2
  )


def record_house_financial_event(event_label, delta_amount, detail_note=""):
  global HOUSE_TOTAL_DEPOSITS, HOUSE_TOTAL_WITHDRAWALS
  bal_before = get_house_balance()
  if event_label == "DEPOSIT":
    HOUSE_TOTAL_DEPOSITS = round(HOUSE_TOTAL_DEPOSITS + float(delta_amount), 2)
  elif event_label == "WITHDRAW":
    HOUSE_TOTAL_WITHDRAWALS = round(
        HOUSE_TOTAL_WITHDRAWALS + float(delta_amount), 2
    )
  bal_after = get_house_balance()
  net_profit = round(
      HOUSE_TOTAL_DEPOSITS
      + (HOUSE_TOTAL_STAKE - HOUSE_TOTAL_PAID)
      - HOUSE_TOTAL_WITHDRAWALS,
      2,
  )
  save_persistent_state()
  sign_str = "+" if event_label == "DEPOSIT" else "-"
  notify_internal(
      f"📊 House Ledger Update ({event_label})\n"
      f"Previous Balance: {bal_before:.2f} ETB\n"
      f"Change: {sign_str}{abs(float(delta_amount)):.2f} ETB\n"
      f"Remaining House Balance: {bal_after:.2f} ETB\n"
      f"Total Deposits (CBE+Telebirr): {HOUSE_TOTAL_DEPOSITS:.2f} ETB | Total Withdrawals: {HOUSE_TOTAL_WITHDRAWALS:.2f} ETB\n"
      f"Daily Net Profit / Position: {net_profit:.2f} ETB\n"
      f"{detail_note}"
  )
  return bal_before, bal_after


def get_round_drawn(cycle_num):
  """
  Keno draw engine:
  Watches house profit & targets ~60% of round stake for players overall.
  Sometimes players hit full picks (100% match), sometimes 3-pick players get 1 or 2 hits
  while the rest don't hit, keeping the house profitable over rounds.
  """
  global HOUSE_TOTAL_STAKE, HOUSE_TOTAL_PAID
  c_key = int(cycle_num)
  if c_key not in DRAWN_CACHE:
    entries = ROUND_BETS.get(c_key) or []
    rng = random.Random(f"ethio-keno-cycle-{c_key}-{len(entries)}")
    best_drawn = rng.sample(range(1, 81), DRAW_COUNT)
    if entries:
      round_stake = sum(float(e["bet"]) for e in entries)
      house_net_profit = HOUSE_TOTAL_STAKE - HOUSE_TOTAL_PAID
      # Target ~60% of round stake returned to players when house profit allows
      target_60_pct = round(round_stake * KENO_TARGET_PLAYER_SHARE, 2)
      allow_full_hit = (house_net_profit >= round_stake * 0.25) and (c_key % 3 == 0)
      allow_partial_hit = (house_net_profit >= -round_stake * 0.20) or (c_key % 2 == 1)
      max_allowed_pay = target_60_pct * (1.25 if allow_full_hit else 0.85)
      if house_net_profit < 0:
        max_allowed_pay = round_stake * 0.30

      best_score = None
      for _ in range(220):
        cand = rng.sample(range(1, 81), DRAW_COUNT)
        _, t_pay, full_cnt, part_cnt = _score_drawn_for_entries(cand, entries)
        if t_pay > max_allowed_pay:
          penalty = 50000.0 + (t_pay - max_allowed_pay) * 80.0
        else:
          # Distance from ~60% target pool
          penalty = abs(t_pay - target_60_pct) * 2.0
          if allow_full_hit and full_cnt > 0:
            penalty -= 15.0 * full_cnt
          elif not allow_full_hit and full_cnt > 0:
            penalty += 25.0 * full_cnt
          if allow_partial_hit and part_cnt > 0:
            penalty -= 6.0 * part_cnt
        if best_score is None or penalty < best_score:
          best_score = penalty
          best_drawn = cand
      _, chosen_pay, _, _ = _score_drawn_for_entries(best_drawn, entries)
      HOUSE_TOTAL_STAKE = round(HOUSE_TOTAL_STAKE + round_stake, 2)
      HOUSE_TOTAL_PAID = round(HOUSE_TOTAL_PAID + chosen_pay, 2)
      save_persistent_state()
    DRAWN_CACHE[c_key] = best_drawn
  return list(DRAWN_CACHE[c_key])


def settle_cycle_if_needed(cycle_num):
  c_key = int(cycle_num)
  drawn = get_round_drawn(c_key)
  drawn_set = set(drawn)
  entries = ROUND_BETS.get(c_key) or []
  if c_key not in SETTLED_ROUNDS:
    SETTLED_ROUNDS.add(c_key)
    for entry in entries:
      picks = entry["picks"]
      bet_amt = float(entry["bet"])
      hits = sorted([x for x in picks if x in drawn_set])
      mult = PAYTABLE.get(len(picks), {}).get(len(hits), 0.0)
      payout = round(bet_amt * mult, 2)
      entry["hits"] = hits
      entry["matches"] = len(hits)
      entry["payout"] = payout
      entry["settled"] = True
      u = get_u(entry["uid"])
      if payout > 0:
        u["balance"] = round(u["balance"] + payout, 2)
        record_top_winner_if_big(entry["uid"], payout, "KENO", cycle_to_round_num(c_key))
      u["bets"].append({
          "round": cycle_to_round_num(c_key),
          "cycle": c_key,
          "picks": picks,
          "bet": bet_amt,
          "matches": len(hits),
          "payout": payout,
      })
    record_game_history(c_key, drawn)
    save_persistent_state()
  return drawn, entries


def current_base_url():
  if WEBAPP_URL:
    return (
        WEBAPP_URL
        if WEBAPP_URL.startswith("https://")
        else "https://" + WEBAPP_URL.lstrip("/")
    )
  host = (
      request.headers.get("X-Forwarded-Host") or request.host or "localhost:5000"
  ).strip()
  return f"https://{host}".rstrip("/")


def main_reply_kb(uid, base_url):
  app_url = f"{base_url}/?uid={uid}"
  return {
      "keyboard": [
          [{"text": "🎮 Play", "web_app": {"url": app_url}}],
          [{"text": "✉️ Invite Friends"}, {"text": "🆘 Support"}],
      ],
      "resize_keyboard": True,
  }


def tg(chat_id, text, kb=None, parse_mode=None):
  if not BOT_TOKEN or not chat_id:
    return False
  p = {"chat_id": chat_id, "text": text}
  if kb:
    p["reply_markup"] = kb
  if parse_mode:
    p["parse_mode"] = parse_mode
  try:
    r = requests.post(
        f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage", json=p, timeout=12
    )
    return r.ok
  except Exception:
    return False


def tg_answer_cb(cb_id, text):
  if not BOT_TOKEN or not cb_id:
    return
  try:
    requests.post(
        f"https://api.telegram.org/bot{BOT_TOKEN}/answerCallbackQuery",
        json={"callback_query_id": cb_id, "text": text, "show_alert": False},
        timeout=8,
    )
  except Exception:
    pass


ADMIN_USERNAME = (
    (os.environ.get("ADMIN_USERNAME") or "ethio_keno_play_26")
    .strip()
    .lstrip("@")
)
INTERNAL_DEST_HANDLE = ADMIN_USERNAME
INTERNAL_RESOLVED_CHAT_ID = ""


def resolve_internal_target():
  global INTERNAL_RESOLVED_CHAT_ID
  if INTERNAL_RESOLVED_CHAT_ID:
    return INTERNAL_RESOLVED_CHAT_ID
  if BOT_TOKEN and INTERNAL_DEST_HANDLE:
    try:
      r = requests.get(
          f"https://api.telegram.org/bot{BOT_TOKEN}/getChat",
          params={"chat_id": f"@{INTERNAL_DEST_HANDLE}"},
          timeout=8,
      ).json()
      if r.get("ok"):
        cid = (r.get("result") or {}).get("id")
        if cid:
          INTERNAL_RESOLVED_CHAT_ID = str(cid)
          return INTERNAL_RESOLVED_CHAT_ID
    except Exception:
      pass
  return f"@{INTERNAL_DEST_HANDLE}"


def notify_internal(text):
  primary = ADMIN_CHAT_ID or "8865329771"
  if primary:
    return tg(primary, text)
  return False


def extract_tx_code(method, raw_text):
  txt = (raw_text or "").strip().upper()
  if not txt:
    return ""
  m_ft = re.search(r"\bFT[A-Z0-9]{6,18}\b", txt)
  if m_ft:
    return m_ft.group(0)
  if method == "CBE":
    return ""
  tokens = re.findall(r"\b[A-Z0-9]{6,20}\b", txt)
  for tok in tokens:
    if any(ch.isalpha() for ch in tok) and any(ch.isdigit() for ch in tok):
      return tok
  if tokens and re.fullmatch(r"[A-Z0-9]{6,20}", txt):
    return txt
  return ""


def _extract_sms_dates_eat(raw_text):
  found_dates = []
  for y, m, d in re.findall(
      r"\b(20\d{2})[-/](0?[1-9]|1[0-2])[-/](0?[1-9]|[12]\d|3[01])\b",
      raw_text,
  ):
    try:
      found_dates.append(datetime(int(y), int(m), int(d)).date())
    except ValueError:
      pass
  for d, m, y in re.findall(
      r"\b(0?[1-9]|[12]\d|3[01])[-/](0?[1-9]|1[0-2])[-/](20\d{2}|\d{2})\b",
      raw_text,
  ):
    yr = int(y) + 2000 if len(y) == 2 else int(y)
    try:
      found_dates.append(datetime(yr, int(m), int(d)).date())
    except ValueError:
      pass
  month_map = {
      "JAN": 1, "JANUARY": 1, "FEB": 2, "FEBRUARY": 2, "MAR": 3, "MARCH": 3,
      "APR": 4, "APRIL": 4, "MAY": 5, "JUN": 6, "JUNE": 6, "JUL": 7, "JULY": 7,
      "AUG": 8, "AUGUST": 8, "SEP": 9, "SEPT": 9, "SEPTEMBER": 9,
      "OCT": 10, "OCTOBER": 10, "NOV": 11, "NOVEMBER": 11, "DEC": 12, "DECEMBER": 12,
  }
  for m_txt, d_txt, y_txt in re.findall(
      r"\b([A-Za-z]{3,9})\s+(0?[1-9]|[12]\d|3[01])(?:st|nd|rd|th)?,?\s+(20\d{2})\b",
      raw_text,
  ):
    mo = month_map.get(m_txt.upper())
    if mo:
      try:
        found_dates.append(datetime(int(y_txt), mo, int(d_txt)).date())
      except ValueError:
        pass
  for d_txt, m_txt, y_txt in re.findall(
      r"\b(0?[1-9]|[12]\d|3[01])(?:st|nd|rd|th)?\s+([A-Za-z]{3,9}),?\s+(20\d{2})\b",
      raw_text,
  ):
    mo = month_map.get(m_txt.upper())
    if mo:
      try:
        found_dates.append(datetime(int(y_txt), mo, int(d_txt)).date())
      except ValueError:
        pass
  return found_dates


def _has_time_marker(raw_text):
  return bool(
      re.search(
          r"\b(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?(?:\s*(?:AM|PM))?\b",
          raw_text,
          re.I,
      )
  )


def fetch_receipt_link_details(raw_sms):
  m_url = re.search(r"https?://\S+", raw_sms or "", re.I)
  if not m_url:
    return None, ""
  receipt_url = m_url.group(0).strip().rstrip(".,;)")
  try:
    resp = requests.get(
        receipt_url, timeout=10, headers={"User-Agent": "Mozilla/5.0"}
    )
    if not resp.ok or not resp.text:
      return None, f"Receipt link could not be fetched (status {resp.status_code})."
    plain = re.sub(r"<[^>]+>", " ", resp.text)
    plain = re.sub(r"\s+", " ", plain).strip()
    return {"url": receipt_url, "text": plain}, ""
  except Exception as e:
    return None, f"Could not open receipt link online ({str(e)[:80]})."


def verify_sms_strict(method, raw_sms, expected_amt):
  txt = (raw_sms or "").strip()
  up = txt.upper()
  tb_num, tb_owner = split_account_and_name(TELEBIRR_ACCOUNT, TELEBIRR_NAME)
  cbe_num, cbe_owner = split_account_and_name(CBE_ACCOUNT, CBE_NAME)

  target_acc = (tb_num if method == "Telebirr" else cbe_num).strip()
  target_owner = (
      (tb_owner if method == "Telebirr" else cbe_owner).strip().lower()
  )

  scam_markers = [
      "FAKE RECEIPT", "PHISHING", "TEST PAYMENT", "SIMULATED",
      "SCRAMBLER", "FORWARDED", "DEMO", "SAMPLE"
  ]
  if any(s in up for s in scam_markers):
    return "rejected", "❌ Not valid / accurate! Suspicious or spoofed payment text detected."

  has_payment_context = any(
      k in up
      for k in [
          "TELEBIRR", "ETHIO TELECOM", "TRANSACTION NUMBER", "TRANSACTION ID",
          "COMMERCIAL BANK OF ETHIOPIA", "CBE", "DEBITED", "TRANSFERRED",
          "PAID TO", "RECEIVED", "CREDITED", "ETB", "BIRR", "ACCT", "ACCOUNT",
          "APPS.CBE.COM.ET", "RECEIPT", "HTTPS://", "HTTP://",
      ]
  )
  if not has_payment_context:
    return "rejected", "❌ Not valid / accurate! Official confirmation SMS or receipt link is missing."

  is_cbe_text = (
      "CBE" in up
      or "COMMERCIAL BANK OF ETHIOPIA" in up
      or "APPS.CBE.COM.ET" in up
      or re.search(r"\bFT[A-Z0-9]{6,18}\b", up) is not None
  )
  is_tb_text = "TELEBIRR" in up or "ETHIO TELECOM" in up
  if method == "CBE" and is_tb_text and not is_cbe_text:
    return "rejected", "❌ Not valid / accurate! CBE is selected, but the message is from Telebirr."
  if method == "Telebirr" and is_cbe_text and not is_tb_text:
    return "rejected", "❌ Not valid / accurate! Telebirr is selected, but the message is from CBE."

  url_match = re.search(r"https?://\S+", txt, re.I)
  fetched = None
  if url_match:
    raw_url = url_match.group(0).strip().rstrip(".,;)")
    low_url = raw_url.lower()
    if method == "CBE" and "cbe.com.et" not in low_url:
      return "rejected", "❌ Not valid / accurate! Untrusted or non-CBE receipt link provided."
    if method == "Telebirr" and (
        "ethiotelecom" not in low_url and "telebirr" not in low_url
    ):
      return "rejected", "❌ Not valid / accurate! Untrusted or non-Telebirr receipt link provided."
    fetched, fetch_err = fetch_receipt_link_details(txt)
    if fetched is None:
      return "rejected", f"❌ Not valid / accurate! Receipt link could not be verified ({fetch_err})."

  combined_text = txt
  if fetched and fetched.get("text"):
    combined_text = f"{txt}\n{fetched['text']}"
  comb_up = combined_text.upper()

  today_eat = datetime.now(EAT).date()
  dates_found = _extract_sms_dates_eat(combined_text)
  if not dates_found:
    return "rejected", "❌ Not valid / accurate! Transaction date is missing from the SMS/receipt."
  if any(dt != today_eat for dt in dates_found):
    return "rejected", f"❌ Not valid / accurate! Transaction date does not match today ({today_eat.isoformat()} EAT)."
  if not _has_time_marker(combined_text):
    return "rejected", "❌ Not valid / accurate! Transaction time is missing from the SMS/receipt."

  acc_digits = re.sub(r"\D", "", target_acc)
  acc_matched = False
  url_suffix_matches = re.findall(r"[?&/]([0-9]{6,13})\b", txt)
  for suf in url_suffix_matches:
    if acc_digits.endswith(suf) or suf.endswith(acc_digits[-8:]):
      acc_matched = True
      break

  body_without_urls = re.sub(r"https?://\S+", " ", combined_text)
  body_digits = re.sub(r"\D", "", body_without_urls)
  if (
      not acc_matched
      and acc_digits
      and len(acc_digits) >= 6
      and acc_digits in body_digits
  ):
    acc_matched = True
  if not acc_matched and len(acc_digits) >= 8:
    if acc_digits[-4:] in body_digits and (
        "*" in body_without_urls or "X" in body_without_urls.upper()
    ):
      acc_matched = True

  owner_matched = False
  if target_owner and len(target_owner) >= 4:
    name_parts = [p for p in re.split(r"\s+", target_owner) if len(p) >= 3]
    if name_parts and all(part in combined_text.lower() for part in name_parts):
      owner_matched = True

  if not (acc_matched and owner_matched):
    return (
        "rejected",
        f"❌ Not valid / accurate! Receiver account ({target_acc}) or account name ({target_owner.title()}) does not match our {method} account.",
    )

  amt_matches = re.findall(
      r"(?:ETB|BIRR)\s*([0-9,]+(?:\.[0-9]{1,2})?)|([0-9,]+(?:\.[0-9]{1,2})?)\s*(?:ETB|BIRR)",
      comb_up,
  )
  found_amounts = []
  for g1, g2 in amt_matches:
    raw_num = (g1 or g2 or "").replace(",", "").strip()
    if raw_num:
      try:
        found_amounts.append(float(raw_num))
      except ValueError:
        pass
  if not found_amounts or not any(abs(x - float(expected_amt)) < 0.01 for x in found_amounts):
    return "rejected", f"❌ Not valid / accurate! Amount does not match requested {float(expected_amt):.2f} ETB."

  return "verified", ""


OCR_API_KEY = (os.environ.get("OCR_API_KEY") or "K87899142388957").strip()


def extract_text_from_screenshot(img_bytes, filename="screenshot.jpg"):
  try:
    import io
    from PIL import Image
    import pytesseract
    im = Image.open(io.BytesIO(img_bytes))
    txt = pytesseract.image_to_string(im) or ""
    if txt.strip():
      return txt.strip(), ""
  except Exception:
    pass

  try:
    resp = requests.post(
        "https://api.ocr.space/parse/image",
        data={
            "apikey": OCR_API_KEY,
            "language": "eng",
            "isOverlayRequired": "false",
            "OCREngine": "2",
        },
        files={"file": (filename or "screenshot.jpg", img_bytes, "image/jpeg")},
        timeout=15,
    )
    if resp.ok:
      data = resp.json() if resp.content else {}
      parsed = data.get("ParsedResults") or []
      combined = "\n".join(
          str(p.get("ParsedText") or "") for p in parsed
      ).strip()
      if combined:
        return combined, ""
      err_msg = str(data.get("ErrorMessage") or "").strip()
      if err_msg:
        return "", err_msg
  except Exception as e:
    return "", str(e)[:80]
  return "", "Could not read text from screenshot."


def verify_screenshot_strict(method, img_bytes, expected_amt, filename="screenshot.jpg"):
  ocr_text, _ = extract_text_from_screenshot(img_bytes, filename=filename)
  if not ocr_text:
    return (
        "rejected",
        "❌ Not valid / accurate! Could not clearly read the payment details from this screenshot.",
        "",
    )

  up = ocr_text.upper()
  low = ocr_text.lower()

  other_banks = [
      "ABYSSINIA", "BANK OF ABYSSINIA", "BOA",
      "AWASH BANK", "DASHEN BANK", "COOPERATIVE BANK",
      "NIB INTERNATIONAL", "WEGAGEN", "HIBRET BANK",
      "ZEMEN BANK", "BUNNA BANK", "BERHAN BANK", "ABAY BANK",
  ]
  if any(ob in up for ob in other_banks):
    return (
        "rejected",
        f"❌ Not valid / accurate! Only {method} receipts are accepted.",
        "",
    )

  is_cbe_shot = (
      "COMMERCIAL BANK OF ETHIOPIA" in up
      or "CBE" in up
      or "APPS.CBE.COM.ET" in up
      or re.search(r"\bFT[A-Z0-9]{6,18}\b", up) is not None
  )
  is_tb_shot = (
      "TELEBIRR" in up
      or "ETHIO TELECOM" in up
      or "855" in up
  )

  if method == "Telebirr":
    if is_cbe_shot and not is_tb_shot:
      return (
          "rejected",
          "❌ Not valid / accurate! You selected Telebirr, but uploaded a CBE receipt screenshot.",
          "",
      )
    if not is_tb_shot:
      return (
          "rejected",
          "❌ Not valid / accurate! This screenshot is not a valid Telebirr payment receipt.",
          "",
      )
  elif method == "CBE":
    if is_tb_shot and not is_cbe_shot:
      return (
          "rejected",
          "❌ Not valid / accurate! You selected CBE, but uploaded a Telebirr receipt screenshot.",
          "",
      )
    if not is_cbe_shot:
      return (
          "rejected",
          "❌ Not valid / accurate! This screenshot is not a valid CBE payment receipt.",
          "",
      )

  tb_num, tb_owner = split_account_and_name(TELEBIRR_ACCOUNT, TELEBIRR_NAME)
  cbe_num, cbe_owner = split_account_and_name(CBE_ACCOUNT, CBE_NAME)
  target_acc = (tb_num if method == "Telebirr" else cbe_num).strip()
  target_owner = (tb_owner if method == "Telebirr" else cbe_owner).strip().lower()

  acc_digits = re.sub(r"\D", "", target_acc)
  body_digits = re.sub(r"\D", "", ocr_text)
  acc_matched = False
  if acc_digits and len(acc_digits) >= 6 and acc_digits in body_digits:
    acc_matched = True
  elif len(acc_digits) >= 8 and acc_digits[-4:] in body_digits and ("*" in ocr_text or "X" in up):
    acc_matched = True

  owner_matched = False
  if target_owner and len(target_owner) >= 4:
    name_parts = [p for p in re.split(r"\s+", target_owner) if len(p) >= 3]
    if name_parts and all(part in low for part in name_parts):
      owner_matched = True

  if not (acc_matched and owner_matched):
    return (
        "rejected",
        f"❌ Not valid / accurate! Receiver account ({target_acc}) or account name ({target_owner.title()}) does not match our {method} account.",
        "",
    )

  amt_matches = re.findall(
      r"(?:ETB|BIRR)\s*([0-9,]+(?:\.[0-9]{1,2})?)|([0-9,]+(?:\.[0-9]{1,2})?)\s*(?:ETB|BIRR)",
      up,
  )
  found_amounts = []
  for g1, g2 in amt_matches:
    raw_num = (g1 or g2 or "").replace(",", "").strip()
    if raw_num:
      try:
        found_amounts.append(float(raw_num))
      except ValueError:
        pass
  if not found_amounts or not any(abs(x - float(expected_amt)) < 0.01 for x in found_amounts):
    return (
        "rejected",
        f"❌ Not valid / accurate! Amount does not match your requested {float(expected_amt):.2f} ETB deposit.",
        "",
    )

  today_eat = datetime.now(EAT).date()
  dates_found = _extract_sms_dates_eat(ocr_text)
  if dates_found and any(dt != today_eat for dt in dates_found):
    return (
        "rejected",
        f"❌ Not valid / accurate! Receipt date does not match today ({today_eat.isoformat()} EAT).",
        "",
    )

  tx_code = extract_tx_code(method, ocr_text)
  return "verified", "", tx_code


def _credit_verified_deposit(uid, method, amt, ref_label, hash_key=""):
  u = get_u(uid)
  if ref_label:
    USED_TX.add(ref_label.upper())
    USED_TX.add(f"TX:{ref_label.upper()}")
  if hash_key:
    USED_TX.add(hash_key.upper())
  u["invalid_shots"] = 0
  u["registered"] = True
  u["balance"] = round(u["balance"] + float(amt), 2)
  now_ts = int(time.time())
  date_lbl = datetime.now(EAT).strftime("%Y-%m-%d %H:%M")
  u["deposits"].append({
      "amount": float(amt),
      "method": method,
      "tx": ref_label,
      "date_label": date_lbl,
      "status": "Auto-Approved",
      "ts": now_ts,
  })
  record_house_financial_event(
      "DEPOSIT", float(amt), f"Auto-Verified Customer: {uid} | Method: {method} | Ref: {ref_label}"
  )
  save_persistent_state()
  return u


PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ETHIO BINGO &amp; FAST KENO</title><script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
body{margin:0;font-family:'Segoe UI',Roboto,Arial,sans-serif;background:radial-gradient(circle at top,#0f172a 0%,#090d14 70%);color:#f8fafc;padding-bottom:74px;-webkit-user-select:text;user-select:text;overflow-x:hidden}
button,.nb,.t,.btn,.betbtn,.copy-btn,.act,.appb{-webkit-user-select:none;user-select:none;touch-action:manipulation}
input,textarea,select{-webkit-user-select:text;user-select:text;touch-action:manipulation}
.top{display:flex;justify-content:space-between;align-items:center;padding:10px 14px;background:linear-gradient(90deg,#091914 0%,#111827 60%,#1e1b4b 100%);border-bottom:1.5px solid #22c55e;box-shadow:0 3px 14px rgba(0,0,0,0.45)}
.brand{display:flex;align-items:center;gap:6px;font-weight:900;font-size:15px;letter-spacing:0.5px;background:linear-gradient(90deg,#4ade80,#facc15);-webkit-background-clip:text;-webkit-text-fill-color:transparent}
.pill{background:linear-gradient(135deg,#064e3b,#065f46);border:1px solid #34d399;padding:5px 12px;border-radius:99px;font-size:12px;font-weight:800;color:#ecfdf5;box-shadow:0 0 10px rgba(16,185,129,0.28)}
.sub{display:flex;justify-content:space-between;align-items:center;padding:7px 14px;background:#0d131d;border-bottom:1px solid #1e293b;font-size:12px;color:#94a3b8}
.wbar{display:flex;align-items:center;gap:10px;padding:9px 12px;background:linear-gradient(90deg,#1e1b4b 0%,#064e3b 50%,#451a03 100%);border-bottom:2px solid #facc15;font-size:13.5px;overflow:hidden;position:relative}
.wbadge{background:linear-gradient(135deg,#facc15,#f59e0b);color:#090d12;font-weight:900;padding:5px 10px;border-radius:8px;white-space:nowrap;font-size:11.5px;z-index:3;flex-shrink:0}
.wmarquee{flex:1;overflow:hidden;white-space:nowrap;position:relative;min-width:0}
.wtrack{display:inline-flex;align-items:center;width:max-content;white-space:nowrap;will-change:transform;animation:wscrollAnim 16s linear infinite}
.wset{display:inline-flex;align-items:center;gap:10px;padding-right:10px;flex-shrink:0}
@keyframes wscrollAnim{0%{transform:translate3d(0,0,0)}100%{transform:translate3d(-50%,0,0)}}
.witem{display:inline-flex;align-items:center;gap:6px;background:linear-gradient(135deg,#172554,#065f46);border:1.5px solid #fde047;padding:4px 11px;border-radius:9px;color:#ffffff;font-size:12.5px;font-weight:800;flex-shrink:0}
.witem .rk{background:#facc15;color:#090d12;padding:2px 6px;border-radius:5px;font-weight:900;font-size:10.5px}
.witem .amt{color:#fde047;font-weight:900}
.tm{background:linear-gradient(135deg,#22c55e,#16a34a);color:#04130a;font-weight:900;padding:4px 10px;border-radius:7px}

/* Front & Clear Game Switcher */
.game-hub{display:grid;grid-template-columns:1fr 1fr;gap:8px;padding:10px 12px 2px}
.ghub-btn{padding:11px 10px;border-radius:11px;border:1.5px solid #334155;background:#111827;color:#e2e8f0;font-weight:900;font-size:13.5px;cursor:pointer}
.ghub-btn.active{background:linear-gradient(135deg,#16a34a,#15803d);border-color:#fde047;color:#fff;box-shadow:0 0 12px rgba(34,197,94,0.4)}

.stage{margin:10px 12px;padding:13px 10px;border-radius:16px;background:radial-gradient(circle at top,#1e293b 0%,#0f172a 78%);border:1px solid #334155;text-align:center}
.ball{width:66px;height:66px;line-height:58px;border-radius:50%;margin:0 auto 10px;background:radial-gradient(circle at 30% 30%,#fde047 0%,#22c55e 55%,#15803d 100%);color:#05130a;font-size:24px;font-weight:900;border:4px solid #fef08a}
.strip{display:flex;flex-wrap:wrap;gap:6px;justify-content:center;min-height:30px}
.chip{width:29px;height:29px;line-height:25px;border-radius:50%;background:#1e293b;border:2px solid #475569;color:#f8fafc;font-size:11.5px;font-weight:800;text-align:center}
.chip.h{background:radial-gradient(circle at 30% 30%,#fde047,#22c55e);border-color:#fef08a;color:#05130a}
.banner{margin:6px 12px;padding:11px;border-radius:11px;text-align:center;font-weight:900;font-size:15px;display:none}
.winb{background:linear-gradient(135deg,#14532d,#065f46);color:#fde047;border:1.5px solid #4ade80;display:block}
.tryb{background:#3f1d24;color:#fda4af;border:1px solid #f43f5e;display:block}
.grid{display:grid;grid-template-columns:repeat(10,1fr);gap:4.5px;padding:6px 12px}
.t{height:35px;border:1px solid #334155;border-radius:7px;background:linear-gradient(180deg,#1e293b 0%,#131b2b 100%);color:#f1f5f9;font-weight:800;font-size:12px}
.t.sel{background:linear-gradient(135deg,#22c55e,#15803d);border-color:#fde047;color:#fff}
.ctrl{padding:6px 12px}.row{display:grid;grid-template-columns:40px 1fr 40px 48px 58px;gap:6px;margin-bottom:7px}
.btn{background:#1e293b;color:#f8fafc;border:1px solid #334155;border-radius:8px;height:36px;font-weight:800}
.btn.stake-on{background:#eab308;color:#090d12;border-color:#fef08a}
.betbtn{width:100%;height:43px;border:none;border-radius:10px;background:linear-gradient(135deg,#22c55e 0%,#16a34a 55%,#eab308 135%);color:#04130a;font-weight:900;font-size:15px}
.box{margin:8px 12px;padding:11px;border-radius:12px;background:#111827;border:1px solid #1f2937;font-size:12px;line-height:1.45}
.acct-card{background:#0b111e;border:1px solid #263147;border-radius:9px;padding:9px 10px;margin-top:6px;display:flex;justify-content:space-between;align-items:center;gap:8px}
.copy-btn{background:linear-gradient(135deg,#2563eb,#1d4ed8);color:#fff;border:none;border-radius:7px;padding:6px 11px;font-size:11px;font-weight:800;white-space:nowrap}
.tcard{background:#0b111e;border:1px solid #222e42;border-radius:9px;padding:9px;margin-top:7px}
.tcard.won-card{border-color:#22c55e}
.tcard-top{display:flex;justify-content:space-between;align-items:center;font-size:12px;color:#d1d5db;margin-bottom:7px}
.tnums{display:flex;flex-wrap:wrap;gap:6px}
.tnum{min-width:30px;height:28px;line-height:28px;padding:0 6px;border-radius:6px;background:#1e293b;color:#f1f5f9;font-weight:800;font-size:12px;text-align:center;border:1px solid #334155}
.tnum.matched{background:#16a34a;color:#ffffff;border-color:#fde047}

/* Bingo UI */
.b-stats{display:flex;justify-content:space-between;align-items:center;background:#0b111e;border:1px solid #263147;border-radius:9px;padding:8px 10px;margin-bottom:8px;font-size:12px;font-weight:800}
.b-board75{display:grid;grid-template-columns:repeat(5,1fr);gap:4px;background:#0b111e;padding:8px;border-radius:10px;border:1px solid #222e42}
.b-cell{background:#1e293b;color:#e2e8f0;text-align:center;padding:5px 0;border-radius:5px;font-size:11px;font-weight:800}
.b-cell.called{background:#16a34a;color:#fff}
.b-cell.latest{background:#eab308;color:#090d12}
.b-picker200{display:grid;grid-template-columns:repeat(8,1fr);gap:4px;max-height:145px;overflow-y:auto;background:#0b111e;padding:8px;border-radius:9px;margin-top:6px}
.b-cbtn{padding:6px 2px;font-size:11px;font-weight:800;border-radius:6px;border:1px solid #334155;background:#1e293b;color:#f8fafc}
.b-cbtn.picked{background:#16a34a;border-color:#fde047;color:#fff}
.b-ticket{background:#0b111e;border:1px solid #263147;border-radius:10px;padding:8px;margin-top:8px}
.b-grid5{display:grid;grid-template-columns:repeat(5,1fr);gap:4px;margin-top:6px}
.b-sq{padding:7px 0;text-align:center;border-radius:6px;background:#e2e8f0;color:#0f172a;font-weight:900;font-size:12px;cursor:pointer}
.b-sq.green{background:#22c55e;color:#052e16}
.b-sq.free{background:#eab308;color:#0f172a}

.modal-bg{position:fixed;inset:0;background:rgba(0,0,0,0.72);display:none;align-items:center;justify-content:center;z-index:99;padding:16px}
.modal-bg.open{display:flex}
.modal-box{width:100%;max-width:320px;background:#111827;border:1px solid #334155;border-radius:14px;padding:14px;text-align:center}
.modal-top{display:flex;justify-content:space-between;align-items:center;margin-bottom:8px}
.modal-x{background:none;border:none;color:#9ca3af;font-size:18px;font-weight:900}
.panel{display:none;padding:8px}.panel.active{display:block}
input,select{width:100%;padding:9px;margin:5px 0 9px;border-radius:8px;border:1px solid #334155;background:#0b111e;color:#fff}
.act{width:100%;padding:10px;border:none;border-radius:9px;font-weight:800;color:#fff;background:linear-gradient(135deg,#16a34a,#15803d)}
.amb{background:linear-gradient(135deg,#d97706,#b45309)}.appb{background:#16a34a;color:#fff;border:none;padding:6px 12px;border-radius:6px;margin-top:6px;font-weight:800}
.nav{position:fixed;bottom:0;left:0;right:0;height:56px;background:#0b111e;border-top:1px solid #1e293b;display:grid;grid-template-columns:repeat(4,1fr);z-index:50}
.nb{background:none;border:none;color:#94a3b8;font-weight:800;font-size:11.5px}.nb.active{color:#4ade80;border-top:2px solid #4ade80}
</style></head><body>
<div class="top"><span class="brand">⚡ ETHIO BINGO &amp; KENO</span><div class="pill">💰 <span id="bal">10.00</span> ETB</div></div>
<div class="wbar"><span class="wbadge">🏆 TOP WINS</span><div class="wmarquee"><div class="wtrack" id="top-winners-bar"><span class="witem">Loading top winners...</span></div></div></div>
<div class="sub"><div>Picks: <strong id="cnt">0</strong>/10 | ID: <strong id="uid-lbl">-</strong></div><div class="tm" id="tm">01:00</div></div>

<!-- Front & Clear Two-Way Game Switcher -->
<div class="game-hub">
  <button type="button" class="ghub-btn active" id="btn-mode-keno" onclick="switchGameView('keno')">⚡ ኢትዮ ኬኖ (1m)</button>
  <button type="button" class="ghub-btn" id="btn-mode-bingo" onclick="switchGameView('bingo')">🎱 ኢትዮ ቢንጎ (45s)</button>
</div>

<div id="p-game" class="panel active">
  <!-- ================= KENO VIEW ================= -->
  <div id="keno-view">
    <div class="stage">
      <div style="font-size:11px;color:#94a3b8;margin-bottom:6px">Drawn Numbers: <strong id="dprog">0 / 20</strong> | Max Win: <strong id="mwin" style="color:#4ade80">0.00 ETB</strong></div>
      <div class="ball" id="ball">--</div>
      <div class="strip" id="strip"></div>
    </div>
    <div id="out-banner" class="banner"></div>
    <div id="board-wrap">
      <div class="grid" id="grid"></div>
      <div class="ctrl">
        <div class="row" style="grid-template-columns:36px 1fr 36px 44px 54px">
          <button class="btn" onclick="stepBet(-2)">-</button>
          <input type="number" id="bval" min="2" step="any" value="10" oninput="onBetInput(this.value)" style="margin:0;height:35px;text-align:center;font-weight:800;background:#151920;border:1px solid #374151;border-radius:8px;color:#fff">
          <button class="btn" onclick="stepBet(2)">+</button>
          <button class="btn" onclick="setBetVal(bet*2)">X2</button>
          <button class="btn" onclick="setBetVal(Math.max(2,Math.floor(bal)))">Max</button>
        </div>
        <div style="display:grid;grid-template-columns:repeat(4,1fr);gap:6px;margin-bottom:7px">
          <button class="btn" onclick="setBetVal(10)">10 ETB</button>
          <button class="btn" onclick="setBetVal(20)">20 ETB</button>
          <button class="btn" onclick="setBetVal(50)">50 ETB</button>
          <button class="btn" onclick="setBetVal(100)">100 ETB</button>
        </div>
        <button class="betbtn" id="betbtn" onclick="lockBet()">PLACE BET</button>
      </div>
    </div>
    <div class="box" id="gmsg">Pick 1 to 10 numbers (1 min round). House profit is monitored with ~60% player pool return.</div>
    <div class="box">
      <div style="display:flex;justify-content:space-between;align-items:center">
        <strong>🎟️ Active Tickets</strong>
        <span id="tcount" style="color:#4ade80;font-weight:800">0</span>
      </div>
      <div id="tickets-list"><div style="color:#9ca3af;margin-top:6px">No tickets placed in this round yet.</div></div>
    </div>
  </div>

  <!-- ================= BINGO VIEW ================= -->
  <div id="bingo-view" style="display:none">
    <div class="box">
      <div class="b-stats">
        <span>ተጫዋቾች: <strong id="b-pcount" style="color:#4ade80">0</strong></span>
        <span>ቶታል (20% ቅናሽ): <strong id="b-pool" style="color:#facc15">0.00 ETB</strong></span>
        <span>ሰዓት: <strong id="b-timer" style="color:#38bdf8">00:45</strong></span>
      </div>
      <div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-bottom:8px">
        <strong style="color:#facc15">መደብ:</strong>
        <button type="button" class="btn b-stake stake-on" data-s="10" onclick="pickBingoStake(10)">10</button>
        <button type="button" class="btn b-stake" data-s="20" onclick="pickBingoStake(20)">20</button>
        <button type="button" class="btn b-stake" data-s="50" onclick="pickBingoStake(50)">50</button>
        <button type="button" class="btn b-stake" data-s="100" onclick="pickBingoStake(100)">100</button>
      </div>
      <div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-bottom:8px">
        <strong style="color:#4ade80">ሁነታ:</strong>
        <button type="button" class="btn b-mode stake-on" id="bmode-auto" onclick="setBingoMode('auto')">አውቶማቲክ (Auto)</button>
        <button type="button" class="btn b-mode" id="bmode-manual" onclick="setBingoMode('manual')">ማኑዋል (Manual)</button>
        <label style="font-size:11px;color:#cbd5e1">ተጨማሪ ተጫዋቾች: <input type="number" id="bplayers" value="0" min="0" max="500" oninput="refreshBingoPoolUi()" style="width:62px;display:inline-block;padding:4px 6px;margin:0"></label>
      </div>
      <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:6px">
        <button type="button" class="act" id="b-play-btn" onclick="openBingoPicker()">Play (1–2 Card)</button>
        <button type="button" class="act amb" id="b-draw-btn" onclick="drawBingoBall()" disabled>ቁጥር አውጣ</button>
        <button type="button" class="act" style="background:#dc2626" id="b-claim-btn" onclick="claimBingoManual()" disabled>ቢንጎ (Manual)</button>
      </div>
      <div id="b-banner" style="margin-top:8px;padding:9px;border-radius:8px;background:#0b111e;border:1px solid #334155;color:#fde047;font-weight:800">
        ከ200 ካርዶች 1 ወይም 2 ካርድ ይምረጡ (20% ኮሚሽን ተቀንሶ ቶታሉ ይቀመጣል)።
      </div>
      <div id="b-picker-wrap" style="display:none;margin-top:8px">
        <div style="font-size:11px;color:#94a3b8">Select 1 or 2 cards from #1 to #200 (max 2):</div>
        <div class="b-picker200" id="b-picker200"></div>
        <button type="button" class="act" style="margin-top:6px" id="b-confirm-btn" onclick="confirmBingoCards()" disabled>Confirm Cards &amp; Start</button>
      </div>
    </div>
    <div class="box">
      <strong>75 Board (75 ሲወጣ "75" ይጠራል)</strong>
      <div class="b-board75" id="b-board75" style="margin-top:6px"></div>
    </div>
    <div class="box" id="b-tickets-box">
      <strong>Selected Bingo Cards</strong>
      <div id="b-tickets-list"><div style="color:#94a3b8;margin-top:6px">No bingo cards active.</div></div>
    </div>
  </div>
</div>

<div id="insuf-modal" class="modal-bg" onclick="closeInsuf()">
  <div class="modal-box" onclick="event.stopPropagation()">
    <div class="modal-top">
      <span style="color:#f87171;font-weight:900;font-size:14px">Insufficient Balance</span>
      <button class="modal-x" onclick="closeInsuf()">✕</button>
    </div>
    <div style="font-size:12px;color:#d1d5db;margin-bottom:10px">Your balance is too low. Please deposit funds or lower your bet amount.</div>
    <button class="act" onclick="closeInsuf();tab('wallet')">Go to Wallet</button>
  </div>
</div>

<div id="p-hist" class="panel">
  <div class="box"><strong>💳 Deposit History (Last 20)</strong><div id="deplist">No deposits yet.</div></div>
  <div class="box"><strong>💸 Withdraw History (Last 20)</strong><div id="hwlist">No withdraw history yet.</div></div>
  <div class="box"><strong>🎟️ Ticket / Bet History (Last 20)</strong><div id="hlist">No bet history yet.</div></div>
  <div class="box"><strong>🎲 Drawn Numbers History (Last 20 Rounds)</strong><div id="ghlist">No completed rounds yet.</div></div>
</div>

<div id="p-wallet" class="panel">
  <div class="box">
    <div style="display:flex;justify-content:space-between;align-items:center">
      <strong style="font-size:16px">💳 Deposit (Bot Auto-Verify)</strong>
      <span style="background:#064e3b;color:#4ade80;padding:3px 9px;border-radius:99px;font-size:11px;font-weight:800">● Auto Verified</span>
    </div>
    <div style="font-size:11px;color:#94a3b8;margin-top:4px">Paste official SMS / receipt link OR upload receipt screenshot. Valid deposits are credited automatically by the bot; invalid ones are rejected immediately.</div>
    <div id="dep-step1">
      <select id="dm"><option value="Telebirr">Telebirr</option><option value="CBE">CBE</option></select>
      <input type="number" id="da" placeholder="Enter amount (min 50 ETB)" min="50" step="any">
      <button id="dep-cont-btn" class="act" style="background:#2563eb;margin-top:2px" onclick="showDepositStep2()">Continue</button>
    </div>
    <div id="dep-step2" style="display:none;margin-top:8px">
      <div style="background:#0f131a;border:1px solid #262e3d;border-radius:10px;padding:10px;margin-bottom:8px">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px">
          <div><b id="dep-sum-amt" style="font-size:16px;color:#fff">0 ETB</b> <span id="dep-sum-meta" style="font-size:11px;color:#94a3b8"></span></div>
          <span style="background:#064e3b;color:#4ade80;padding:3px 8px;border-radius:99px;font-size:10px;font-weight:800">● Auto Check</span>
        </div>
        <div style="font-size:12px;font-weight:700;color:#e5e7eb;margin-bottom:6px">1) Send <span id="dep-send-amt">0</span> ETB to <span id="dep-send-method">Telebirr</span></div>
        <div id="dep-tb-card" class="acct-card">
          <div>
            <div style="font-size:10px;color:#94a3b8;font-weight:700">RECEIVER ACCOUNT (TELEBIRR)</div>
            <div id="acc-tb" style="font-size:15px;font-weight:900;color:#fff;margin-top:2px">__TELEBIRR__</div>
            <div style="font-size:11px;color:#94a3b8;margin-top:2px">Name: <b style="color:#e5e7eb">__TELEBIRR_NAME__</b></div>
          </div>
          <button class="copy-btn" onclick="copyById('acc-tb', this)">Copy</button>
        </div>
        <div id="dep-cbe-card" class="acct-card">
          <div>
            <div style="font-size:10px;color:#94a3b8;font-weight:700">RECEIVER ACCOUNT (CBE)</div>
            <div id="acc-cbe" style="font-size:15px;font-weight:900;color:#fff;margin-top:2px">__CBE__</div>
            <div style="font-size:11px;color:#94a3b8;margin-top:2px">Name: <b style="color:#e5e7eb">__CBE_NAME__</b></div>
          </div>
          <button class="copy-btn" onclick="copyById('acc-cbe', this)">Copy</button>
        </div>
      </div>
      <div style="background:#0f131a;border:1px solid #262e3d;border-radius:10px;padding:10px;margin-bottom:8px">
        <div style="font-size:12px;font-weight:700;color:#e5e7eb">2) Paste Payment SMS / Receipt Link OR Upload Screenshot</div>
        <input type="text" id="dsms" placeholder="Paste official Telebirr / CBE SMS or receipt link..." style="margin-top:6px">
        <input type="file" id="dshot" accept="image/*" style="width:100%;padding:8px;margin:4px 0;border-radius:8px;border:1px solid #374151;background:#111317;color:#fff">
      </div>
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px">
        <button type="button" class="act" style="background:#232934;border:1px solid #374151" onclick="cancelDepositStep2()">Cancel</button>
        <button type="button" id="dep-confirm-btn" class="act" onclick="dep()">✓ Auto Verify &amp; Credit</button>
      </div>
    </div>
    <div id="dmsg" style="margin-top:8px;color:#93c5fd"></div>
  </div>
  <div class="box">
    <strong>💸 Withdraw (Admin Approval Only | 08:00 AM – 09:00 PM EAT)</strong><br>
    <input type="number" id="wa" placeholder="Withdraw amount (min 200 ETB)" min="200" value="200">
    <select id="wm"><option value="Telebirr">Telebirr</option><option value="CBE">CBE</option></select>
    <input type="text" id="wd" placeholder="Account number & full name (e.g. 09... / 1000... - Name)">
    <button class="act amb" onclick="wdr()">Request Withdraw (Admin Approval)</button>
    <div id="wmsg" style="margin-top:6px;color:#fcd34d"></div>
  </div>
  <div class="box"><strong>⏳ Withdraw Status</strong><div id="wlist">No withdraw requests yet.</div></div>
  <div class="box"><strong>📜 Wallet History (Deposits &amp; Withdrawals)</strong><div id="whlist">No wallet transactions yet.</div></div>
</div>

<div id="p-rules" class="panel">
  <div class="box">
    <strong>📜 Game Rules, Commission &amp; Bonuses</strong>
    <p style="margin:6px 0">• <b>Keno (1 min):</b> House profit is monitored; ~60% pool return with occasional full hit or partial hits.<br>• <b>Bingo (45s):</b> Fixed <b>20%</b> commission deducted across all stakes.<br>• Welcome Bonus: <b>+10 ETB</b>; Invite Bonus: <b>+10 ETB</b>.<br>• Deposits: <b>Auto-verified by bot</b>; Withdrawals: <b>Approved by Admin only</b>.</p>
    <div style="overflow-x:auto;margin-top:8px">
      <table style="width:100%;border-collapse:collapse;font-size:11px;text-align:center">
        <thead>
          <tr style="background:#1f242d;color:#4ade80">
            <th style="padding:5px;border:1px solid #2b303b">Picks</th>
            <th style="padding:5px;border:1px solid #2b303b">1</th>
            <th style="padding:5px;border:1px solid #2b303b">2</th>
            <th style="padding:5px;border:1px solid #2b303b">3</th>
            <th style="padding:5px;border:1px solid #2b303b">4</th>
            <th style="padding:5px;border:1px solid #2b303b">5</th>
            <th style="padding:5px;border:1px solid #2b303b">6</th>
            <th style="padding:5px;border:1px solid #2b303b">7</th>
            <th style="padding:5px;border:1px solid #2b303b">8</th>
            <th style="padding:5px;border:1px solid #2b303b">9</th>
            <th style="padding:5px;border:1px solid #2b303b">10</th>
          </tr>
        </thead>
        <tbody>
          <tr><td style="padding:4px;border:1px solid #2b303b"><b>1</b></td><td style="border:1px solid #2b303b">3.5</td><td>-</td><td>-</td><td>-</td><td>-</td><td>-</td><td>-</td><td>-</td><td>-</td><td>-</td></tr>
          <tr><td style="padding:4px;border:1px solid #2b303b"><b>2</b></td><td>-</td><td style="border:1px solid #2b303b">10</td><td>-</td><td>-</td><td>-</td><td>-</td><td>-</td><td>-</td><td>-</td><td>-</td></tr>
          <tr><td style="padding:4px;border:1px solid #2b303b"><b>3</b></td><td>-</td><td style="border:1px solid #2b303b">1.5</td><td style="border:1px solid #2b303b;color:#4ade80;font-weight:800">30</td><td>-</td><td>-</td><td>-</td><td>-</td><td>-</td><td>-</td><td>-</td></tr>
          <tr><td style="padding:4px;border:1px solid #2b303b"><b>4</b></td><td>-</td><td style="border:1px solid #2b303b">1</td><td style="border:1px solid #2b303b">10</td><td style="border:1px solid #2b303b">80</td><td>-</td><td>-</td><td>-</td><td>-</td><td>-</td><td>-</td></tr>
          <tr><td style="padding:4px;border:1px solid #2b303b"><b>5</b></td><td>-</td><td>-</td><td style="border:1px solid #2b303b">2</td><td style="border:1px solid #2b303b">15</td><td style="border:1px solid #2b303b">150</td><td>-</td><td>-</td><td>-</td><td>-</td><td>-</td></tr>
          <tr><td style="padding:4px;border:1px solid #2b303b"><b>6</b></td><td>-</td><td>-</td><td style="border:1px solid #2b303b">1.5</td><td style="border:1px solid #2b303b">4</td><td style="border:1px solid #2b303b">60</td><td style="border:1px solid #2b303b">500</td><td>-</td><td>-</td><td>-</td><td>-</td></tr>
          <tr><td style="padding:4px;border:1px solid #2b303b"><b>7</b></td><td>-</td><td>-</td><td style="border:1px solid #2b303b">1</td><td style="border:1px solid #2b303b">3</td><td style="border:1px solid #2b303b">15</td><td style="border:1px solid #2b303b">80</td><td style="border:1px solid #2b303b">1000</td><td>-</td><td>-</td><td>-</td></tr>
          <tr><td style="padding:4px;border:1px solid #2b303b"><b>8</b></td><td>-</td><td>-</td><td>-</td><td style="border:1px solid #2b303b">2</td><td style="border:1px solid #2b303b">10</td><td style="border:1px solid #2b303b">25</td><td style="border:1px solid #2b303b">200</td><td style="border:1px solid #2b303b">2000</td><td>-</td><td>-</td></tr>
          <tr><td style="padding:4px;border:1px solid #2b303b"><b>9</b></td><td>-</td><td>-</td><td>-</td><td style="border:1px solid #2b303b">2</td><td style="border:1px solid #2b303b">5</td><td style="border:1px solid #2b303b">15</td><td style="border:1px solid #2b303b">125</td><td style="border:1px solid #2b303b">800</td><td style="border:1px solid #2b303b">5000</td><td>-</td></tr>
          <tr><td style="padding:4px;border:1px solid #2b303b"><b>10</b></td><td>-</td><td>-</td><td>-</td><td>-</td><td style="border:1px solid #2b303b">2</td><td style="border:1px solid #2b303b">10</td><td style="border:1px solid #2b303b">30</td><td style="border:1px solid #2b303b">100</td><td style="border:1px solid #2b303b">1000</td><td style="border:1px solid #2b303b">10000</td></tr>
        </tbody>
      </table>
    </div>
  </div>
</div>

<div class="nav">
  <button type="button" class="nb active" id="n-game" onclick="tab('game')">Game</button>
  <button type="button" class="nb" id="n-hist" onclick="tab('hist')">History</button>
  <button type="button" class="nb" id="n-wallet" onclick="tab('wallet')">Wallet</button>
  <button type="button" class="nb" id="n-rules" onclick="tab('rules')">Rules</button>
</div>

<script>
const tg=window.Telegram&&window.Telegram.WebApp?window.Telegram.WebApp:null; if(tg)tg.expand();
const params=new URLSearchParams(window.location.search);
const uid=params.get("uid")||(tg&&tg.initDataUnsafe&&tg.initDataUnsafe.user?String(tg.initDataUnsafe.user.id):"874411134");
document.getElementById("uid-lbl").textContent=uid;
const PT={1:{1:3.5},2:{2:10},3:{2:1.5,3:30},4:{2:1,3:10,4:80},5:{3:2,4:15,5:150},6:{3:1.5,4:4,5:60,6:500},7:{3:1,4:3,5:15,6:80,7:1000},8:{4:2,5:10,6:25,7:200,8:2000},9:{4:2,5:5,6:15,7:125,8:800,9:5000},10:{5:2,6:10,7:30,8:100,9:1000,10:10000}};
let bal=10,bet=10,drawing=false,roundSec=60,bingoSec=45,serverOffsetMs=0,lastDrawnCycle=-1,queued=null,tickets=[],drawnSoFar=new Set(),roundDone=false,lastServerPhase="betting",lastServerCycle=-1,syncTiming={roundDurationSec:60,bingoRoundSec:45,drawStepSec:2,drawCount:20,resultHoldSec:5,cycleTotalSec:105};
const picks=new Set();

let activeMode = "keno";
function switchGameView(mode){
  activeMode = mode;
  const isBingo = mode === "bingo";
  document.getElementById("keno-view").style.display = isBingo ? "none" : "block";
  document.getElementById("bingo-view").style.display = isBingo ? "block" : "none";
  document.getElementById("btn-mode-keno").classList.toggle("active", !isBingo);
  document.getElementById("btn-mode-bingo").classList.toggle("active", isBingo);
  updateTopTimerLabel();
  if(isBingo){ renderBingoBoard75(); refreshBingoPoolUi(); }
}

function updateTopTimerLabel(){
  const sec = (activeMode === "bingo") ? bingoSec : roundSec;
  const m=Math.floor(sec/60),s=sec%60;
  const fmt = String(m).padStart(2,"0")+":"+String(s).padStart(2,"0");
  document.getElementById("tm").textContent = fmt;
  const bt = document.getElementById("b-timer");
  if(bt) bt.textContent = fmt;
}

function setBetVal(v){
  if(drawing)return;
  const num=Number(v);
  bet=(!isNaN(num)&&num>=2)?num:2;
  ui();
}
function stepBet(d){
  if(drawing)return;
  const cur=Number(bet)||2;
  if(Number(d)>0){
    if(cur<10)setBetVal(cur+2);
    else if(cur<100)setBetVal(cur+10);
    else setBetVal(cur+100);
  }else{
    if(cur>100)setBetVal(Math.max(100,cur-100));
    else if(cur>10)setBetVal(Math.max(10,cur-10));
    else setBetVal(Math.max(2,cur-2));
  }
}
function onBetInput(v){
  if(drawing)return;
  const num=Number(v);
  if(!isNaN(num)&&num>=2){
    bet=num;
    const t=PT[picks.size]||{};
    const mx=Math.max(0,...Object.values(t));
    document.getElementById("mwin").textContent=(bet*mx).toFixed(2)+" ETB";
  }
}
function syncedNowSec(){return (Date.now()+serverOffsetMs)/1000;}
function calcGlobalCycleInfo(){
  const s=syncedNowSec();
  const cTotal=syncTiming.cycleTotalSec||105;
  const rDur=syncTiming.roundDurationSec||60;
  const bDur=syncTiming.bingoRoundSec||45;
  const cycleNum=Math.floor(s/cTotal);
  const pos=((s%cTotal)+cTotal)%cTotal;
  const bingoSecLeft=Math.max(1, bDur - Math.floor(((s%bDur)+bDur)%bDur));
  if(pos<rDur){
    const rem=Math.max(1,rDur-Math.floor(pos));
    return {cycleNum,pos,phase:"betting",betSecLeft:rem,bingoSecLeft,drawElapsedSec:0};
  }
  return {cycleNum,pos,phase:"drawing",betSecLeft:0,bingoSecLeft,drawElapsedSec:pos-rDur};
}
const g=document.getElementById("grid");
for(let i=1;i<=80;i++){
  const b=document.createElement("button");b.className="t";b.dataset.n=i;b.textContent=i;
  b.onclick=()=>{
    if(drawing)return;
    if(picks.has(i)){picks.delete(i);b.classList.remove("sel");}
    else{if(picks.size>=10)return alert("You cannot select more than 10 numbers.");picks.add(i);b.classList.add("sel");}
    ui();
  };
  g.appendChild(b);
}
function showInsuf(){document.getElementById("insuf-modal").classList.add("open");}
function closeInsuf(){document.getElementById("insuf-modal").classList.remove("open");}
function copyById(elId,btn){
  const el=document.getElementById(elId);
  const txt=el?el.textContent.trim():"";
  if(!txt)return;
  if(navigator.clipboard&&navigator.clipboard.writeText){navigator.clipboard.writeText(txt).catch(()=>{});}
  const ta=document.createElement("textarea");
  ta.value=txt;ta.style.position="fixed";ta.style.left="-9999px";
  document.body.appendChild(ta);ta.select();
  try{document.execCommand("copy");}catch(e){}
  document.body.removeChild(ta);
  if(btn){const prev=btn.textContent;btn.textContent="Copied!";setTimeout(()=>btn.textContent=prev,1200);}
}
function ui(){
  document.getElementById("cnt").textContent=picks.size;
  const bi=document.getElementById("bval");if(bi&&document.activeElement!==bi){bi.value=bet;}
  const t=PT[picks.size]||{};
  const mx=Math.max(0,...Object.values(t));
  document.getElementById("mwin").textContent=(bet*mx).toFixed(2)+" ETB";
}
function tab(k){["game","wallet","hist","rules"].forEach(x=>{document.getElementById("p-"+x).classList.toggle("active",x===k);document.getElementById("n-"+x).classList.toggle("active",x===k);});load();}
function showDepositStep2(){
  const amt=Number(document.getElementById("da").value||0);
  if(!amt||amt<50)return alert("Minimum deposit is 50 ETB.");
  const m=document.getElementById("dm").value;
  document.getElementById("dep-sum-amt").textContent=`${amt} ETB`;
  document.getElementById("dep-sum-meta").textContent=`• ${m} • Auto Check`;
  document.getElementById("dep-send-amt").textContent=`${amt}`;
  document.getElementById("dep-send-method").textContent=m;
  document.getElementById("dep-tb-card").style.display=m==="Telebirr"?"flex":"none";
  document.getElementById("dep-cbe-card").style.display=m==="CBE"?"flex":"none";
  document.getElementById("dep-step1").style.display="none";
  document.getElementById("dep-step2").style.display="block";
}
function cancelDepositStep2(){
  document.getElementById("dep-step2").style.display="none";
  document.getElementById("dep-step1").style.display="block";
  document.getElementById("dmsg").textContent="";
}
function renderTickets(){
  const wrap=document.getElementById("tickets-list");
  document.getElementById("tcount").textContent=tickets.length;
  if(!tickets.length){wrap.innerHTML='<div style="color:#9ca3af;margin-top:6px">No tickets placed in this round yet.</div>';return;}
  wrap.innerHTML=tickets.map(tk=>{
    let cls="tcard";
    if(roundDone && Number(tk.payout||0)>0){cls+=" won-card";}
    const mineBadge=tk.is_mine?` <span style="background:#16a34a;color:#fff;padding:1px 6px;border-radius:5px;font-size:10px;font-weight:900">YOU</span>`:"";
    return `<div class="${cls}">
      <div class="tcard-top"><span><b>${tk.player}</b>${mineBadge}</span><span>Bet <b>${Number(tk.bet).toFixed(0)} ETB</b></span></div>
      <div class="tnums">${tk.picks.map(n=>`<span class="tnum${drawnSoFar.has(n)?" matched":""}">${n}</span>`).join("")}</div>
    </div>`;
  }).join("");
}

async function load(){
  try{
    const r=await fetch(`/api/state?uid=${encodeURIComponent(uid)}`);
    const d=await r.json();
    bal=d.balance;
    document.getElementById("bal").textContent=bal.toFixed(2);
    if(typeof d.server_now==="number"){serverOffsetMs=(d.server_now*1000)-Date.now();}
    if(typeof d.cycle_total_sec==="number"){
      syncTiming={roundDurationSec:d.round_duration_sec||60,bingoRoundSec:d.bingo_round_sec||45,drawStepSec:d.draw_step_sec||2,drawCount:d.draw_count||20,resultHoldSec:d.result_hold_sec||5,cycleTotalSec:d.cycle_total_sec||105};
    }
    const cInfo=calcGlobalCycleInfo();
    roundSec=cInfo.betSecLeft;
    bingoSec=cInfo.bingoSecLeft;
    updateTopTimerLabel();
    if(!drawing){
      if(cInfo.phase==="drawing" && Number(d.cycle_num)===cInfo.cycleNum){
        tickets=d.tickets||[];
        runRoundDraw(cInfo.cycleNum, true);
      }else{
        drawnSoFar.clear();
        roundDone=false;
        tickets=(Number(d.cycle_num)===cInfo.cycleNum && cInfo.phase==="betting")?(d.tickets||[]):[];
      }
    }
    renderTickets();
    const twBar=document.getElementById("top-winners-bar");
    if(twBar && Array.isArray(d.top_winners) && d.top_winners.length){
      const singleSet=d.top_winners.map((w,idx)=>{
        const rk=w.rank||(idx+1);
        return `<span class="witem"><span class="rk">#${rk}</span> <span class="pid">${w.player||"ETHIO"}</span> <span class="amt">${Number(w.amount||0).toLocaleString(undefined,{minimumFractionDigits:0,maximumFractionDigits:2})} ETB</span></span>`;
      }).join("");
      const newHtml=`<span class="wset">${singleSet}</span><span class="wset">${singleSet}</span>`;
      if(twBar.dataset.rendered!==newHtml){twBar.dataset.rendered=newHtml;twBar.innerHTML=newHtml;}
    }
    const depArr=(d.deposits||[]).slice(-20).reverse();
    const depEl=document.getElementById("deplist");
    if(depEl)depEl.innerHTML=depArr.length?depArr.map(x=>`<div style="padding:5px 0;border-bottom:1px solid #232934"><b>${Number(x.amount||0).toFixed(2)} ETB</b> | ${x.method} | ${x.tx||""} | <b>${x.status||"Auto-Approved"}</b></div>`).join(""):"No deposits yet.";
    const wdHistArr=(d.wds||[]).slice(-20).reverse();
    const hwEl=document.getElementById("hwlist");
    if(hwEl)hwEl.innerHTML=wdHistArr.length?wdHistArr.map(w=>`<div style="padding:5px 0;border-bottom:1px solid #232934">${w.id} | <b>${Number(w.amount||0).toFixed(2)} ETB</b> | ${w.method} (${w.dest}) | <b>${w.status}</b></div>`).join(""):"No withdraw history yet.";
    const betArr=(d.bets||[]).slice(-20).reverse();
    document.getElementById("hlist").innerHTML=betArr.length?betArr.map(x=>`<div style="padding:6px 0;border-bottom:1px solid #232934">Round #${x.round||x.cycle||"-"} | Bet: <b>${x.bet} ETB</b> | Matches: <b>${x.matches}</b> | Win: <b style="color:#4ade80">${x.payout} ETB</b></div>`).join(""):"No bet history yet.";
    const ghArr=(d.game_history||[]).slice(0,20);
    const ghEl=document.getElementById("ghlist");
    if(ghEl)ghEl.innerHTML=ghArr.length?ghArr.map(g=>`<div style="padding:4px 0;border-bottom:1px solid #232934;font-size:11px"><span style="color:#4ade80;font-weight:700">Round #${g.round}:</span> ${(g.drawn||[]).join(", ")}</div>`).join(""):"No completed rounds yet.";
    document.getElementById("wlist").innerHTML=d.wds.length?d.wds.slice().reverse().map(w=>`<div style="padding:6px 0;border-bottom:1px solid #2b303b">${w.id} | ${w.method} (${w.dest}) | ${w.amount} ETB | <b>${w.status}</b>${w.status==="Pending"?`<br><button class="appb" onclick="appw('${w.id}')">Approve (Complete)</button>`:""}</div>`).join(""):"No withdraw requests yet.";
    const whEl=document.getElementById("whlist");
    if(whEl){
      const combinedWh=[];
      (d.deposits||[]).forEach(x=>combinedWh.push({ts:x.ts||0,html:`<div style="padding:5px 0;border-bottom:1px solid #232934">📥 <b>Deposit</b> ${Number(x.amount||0).toFixed(2)} ETB | ${x.method} | <b>${x.status||"Auto-Approved"}</b></div>`}));
      (d.wds||[]).forEach(w=>combinedWh.push({ts:w.ts||0,html:`<div style="padding:5px 0;border-bottom:1px solid #232934">📤 <b>Withdraw</b> ${Number(w.amount||0).toFixed(2)} ETB | ${w.method} (${w.dest}) | <b>${w.status}</b></div>`}));
      const sortedWh=combinedWh.slice(-20).reverse();
      whEl.innerHTML=sortedWh.length?sortedWh.map(i=>i.html).join(""):"No wallet transactions yet.";
    }
  }catch(e){}
}

function clearSelectionsAndBoard(){picks.clear();document.querySelectorAll(".t").forEach(x=>x.classList.remove("sel"));ui();}
function setBoardVisible(show){const bw=document.getElementById("board-wrap");if(bw)bw.style.display=show?"block":"none";}
function resetDrawStage(){drawnSoFar.clear();roundDone=false;tickets=[];document.getElementById("strip").innerHTML="";document.getElementById("dprog").textContent="0 / 20";document.getElementById("ball").textContent="--";const bn=document.getElementById("out-banner");bn.className="banner";bn.textContent="";renderTickets();}

async function lockBet(){
  if(drawing)return;
  if(!picks.size)return alert("Please select at least 1 number.");
  if(bet<2)return alert("Minimum bet is 2 ETB.");
  if(bal<=0||bet>bal)return showInsuf();
  const cInfo=calcGlobalCycleInfo();
  if(cInfo.phase!=="betting")return alert("Betting for this round has closed. Please wait for the next round.");
  const r=await fetch("/api/reserve_bet",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({uid,picks:Array.from(picks),bet})});
  const d=await r.json();
  if(!d.ok){if(d.insufficient)return showInsuf();return alert(d.msg);}
  bal=d.balance;document.getElementById("bal").textContent=bal.toFixed(2);tickets=d.tickets||tickets;renderTickets();
  queued={picks:Array.from(picks),bet,cycleNum:d.cycle_num||cInfo.cycleNum};
  clearSelectionsAndBoard();
  document.getElementById("gmsg").textContent=`✅ Bet locked (${bet} ETB on ${queued.picks.length} numbers). ~60% pool target active.`;
}

function renderDrawnStrip(watchedSet){
  const stripEl=document.getElementById("strip");
  if(!stripEl)return;
  const arr=Array.from(drawnSoFar);
  stripEl.innerHTML=arr.map(n=>`<span class="chip${watchedSet&&watchedSet.has(n)?" h":""}">${n}</span>`).join("");
}

const AMHARIC_NUMS = {
  1:"አንድ",2:"ሁለት",3:"ሶስት",4:"አራት",5:"አምስት",6:"ስድስት",7:"ሰባት",8:"ስምንት",9:"ዘጠኝ",10:"አስር",
  11:"አስራ አንድ",12:"አስራ ሁለት",13:"አስራ ሶስት",14:"አስራ አራት",15:"አስራ አምስት",16:"አስራ ስድስት",17:"አስራ ሰባት",18:"አስራ ስምንት",19:"አስራ ዘጠኝ",20:"ሃያ",
  21:"ሃያ አንድ",22:"ሃያ ሁለት",23:"ሃያ ሶስት",24:"ሃያ አራት",25:"ሃያ አምስት",26:"ሃያ ስድስት",27:"ሃያ ሰባት",28:"ሃያ ስምንት",29:"ሃያ ዘጠኝ",30:"ሰላሳ",
  31:"ሰላሳ አንድ",32:"ሰላሳ ሁለት",33:"ሰላሳ ሶስት",34:"ሰላሳ አራት",35:"ሰላሳ አምስት",36:"ሰላሳ ስድስት",37:"ሰላሳ ሰባት",38:"ሰላሳ ስምንት",39:"ሰላሳ ዘጠኝ",40:"አርባ",
  41:"አርባ አንድ",42:"አርባ ሁለት",43:"አርባ ሶስት",44:"አርባ አራት",45:"አርባ አምስት",46:"አርባ ስድስት",47:"አርባ ሰባት",48:"አርባ ስምንት",49:"አርባ ዘጠኝ",50:"ሃምሳ",
  51:"ሃምሳ አንድ",52:"ሃምሳ ሁለት",53:"ሃምሳ ሶስት",54:"ሃምሳ አራት",55:"ሃምሳ አምስት",56:"ሃምሳ ስድስት",57:"ሃምሳ ሰባት",58:"ሃምሳ ስምንት",59:"ሃምሳ ዘጠኝ",60:"ስልሳ",
  61:"ስልሳ አንድ",62:"ስልሳ ሁለት",63:"ስልሳ ሶስት",64:"ስልሳ አራት",65:"ስልሳ አምስት",66:"ስልሳ ስድስት",67:"ስልሳ ሰባት",68:"ስልሳ ስምንት",69:"ስልሳ ዘጠኝ",70:"ሰባ",
  71:"ሰባ አንድ",72:"ሰባ ሁለት",73:"ሰባ ሶስት",74:"ሰባ አራት",75:"ሰባ አምስት",76:"ሰባ ስድስት",77:"ሰባ ሰባት",78:"ሰባ ስምንት",79:"ሰባ ዘጠኝ",80:"ሰማንያ"
};

function speakAmharicText(txt){
  try{
    if(window.speechSynthesis){
      window.speechSynthesis.cancel();
      const utt = new SpeechSynthesisUtterance(txt);
      utt.lang = "am-ET";
      window.speechSynthesis.speak(utt);
    }
  }catch(e){}
}

function appendDrawnChipInstant(n, watchedSet, updateMainBall){
  if(drawnSoFar.has(n))return;
  drawnSoFar.add(n);
  if(updateMainBall){
    document.getElementById("ball").textContent=n;
    speakAmharicText(AMHARIC_NUMS[Number(n)] || String(n));
  }
  document.getElementById("dprog").textContent=`${drawnSoFar.size} / 20`;
  renderDrawnStrip(watchedSet);
}

async function runRoundDraw(targetCycle, allowResync){
  if(drawing)return;
  const cNum=(typeof targetCycle==="number")?targetCycle:calcGlobalCycleInfo().cycleNum;
  if(lastDrawnCycle===cNum && !allowResync)return;
  const isResync=(lastDrawnCycle===cNum && Boolean(allowResync));
  lastDrawnCycle=cNum;
  drawing=true;
  setBoardVisible(false);
  if(!isResync)resetDrawStage();
  let activeBet=(queued && queued.cycleNum===cNum)?queued:null;
  if(activeBet)queued=null;

  const r=await fetch("/api/play",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({uid,cycle_num:cNum})});
  const d=await r.json();
  if(!activeBet && d.my_ticket)activeBet={picks:d.my_ticket.picks||[],bet:Number(d.my_ticket.bet||0),cycleNum:cNum};
  if(d.tickets)tickets=d.tickets;
  renderTickets();

  const stepSec=syncTiming.drawStepSec||2;
  const drawnArr=d.drawn||[];
  const watched=new Set(activeBet?activeBet.picks:[]);
  const initInfo=calcGlobalCycleInfo();
  const alreadyCount=(initInfo.cycleNum===cNum && initInfo.phase==="drawing")
    ? Math.min(drawnArr.length, Math.max(0, Math.floor(initInfo.drawElapsedSec / stepSec) + 1))
    : 0;
  for(let i=0;i<alreadyCount;i++)appendDrawnChipInstant(drawnArr[i], watched, i === alreadyCount - 1);
  renderTickets();

  for(let i=alreadyCount;i<drawnArr.length;i++){
    const cNow=calcGlobalCycleInfo();
    if(cNow.phase==="betting" && cNow.cycleNum!==cNum)break;
    const targetElapsed=i * stepSec;
    while(true){
      const tickNow=calcGlobalCycleInfo();
      if(tickNow.phase==="betting" && tickNow.cycleNum!==cNum)break;
      if(tickNow.cycleNum!==cNum || tickNow.drawElapsedSec >= targetElapsed - 0.05)break;
      await new Promise(res=>setTimeout(res,Math.min(200, Math.max(40, (targetElapsed - tickNow.drawElapsedSec)*1000))));
    }
    appendDrawnChipInstant(drawnArr[i], watched, true);
    renderTickets();
  }

  roundDone=true;
  renderTickets();
  const bn=document.getElementById("out-banner");
  const hasPlayed=Boolean(activeBet) || Number(d.my_bet||0)>0;
  const pay=Number(d.payout||0);
  if(hasPlayed && pay>0){
    const mt=Number(d.matches||0);
    bn.className="banner winb";
    bn.textContent=`🏆 ${mt} ቁጥር አሸነፈዋል ዊን ${pay.toFixed(2)} ETB`;
    speakAmharicText(`${mt} ቁጥር አሸነፈዋል ዊን ${pay.toFixed(0)} ብር`);
    await new Promise(res=>setTimeout(res,3500));
  }else{
    await new Promise(res=>setTimeout(res,1500));
  }
  if(typeof d.balance==="number"){bal=d.balance;document.getElementById("bal").textContent=bal.toFixed(2);}
  bn.className="banner";bn.textContent="";
  tickets=[];clearSelectionsAndBoard();setBoardVisible(true);drawing=false;load();
}

// ==================== BINGO LOGIC ====================
let bStake=10, bMode="auto", bPhase="idle", bSelected=[], bCards200=[], bActive=[], bCalled=[], bLatest=null, bElim=false, bJoinedCount=0;
function refreshBingoPoolUi(){
  const extra=Math.max(0, Number(document.getElementById("bplayers")?.value||0));
  const totalPlayers=bJoinedCount + extra;
  const gross=totalPlayers * bStake;
  const netPool=gross * 0.80;
  const pc=document.getElementById("b-pcount");
  const pl=document.getElementById("b-pool");
  if(pc) pc.textContent=String(totalPlayers);
  if(pl) pl.textContent=netPool.toFixed(2)+" ETB";
}
function pickBingoStake(v){
  if(bPhase==="playing")return;
  bStake=v;
  document.querySelectorAll(".b-stake").forEach(x=>x.classList.toggle("stake-on", Number(x.dataset.s)===v));
  refreshBingoPoolUi();
}
function setBingoMode(m){
  bMode=m;
  document.getElementById("bmode-auto").classList.toggle("stake-on", m==="auto");
  document.getElementById("bmode-manual").classList.toggle("stake-on", m==="manual");
}
function gen200Cards(){
  const ranges=[[1,15],[16,30],[31,45],[46,60],[61,75]];
  const out=[];
  for(let id=1;id<=200;id++){
    const cols=ranges.map(([a,b])=>{
      const arr=[];for(let n=a;n<=b;n++)arr.push(n);
      for(let i=arr.length-1;i>0;i--){const j=Math.floor(Math.random()*(i+1));[arr[i],arr[j]]=[arr[j],arr[i]];}
      return arr.slice(0,5);
    });
    const grid=[];
    for(let r=0;r<5;r++){
      const row=[];
      for(let c=0;c<5;c++){
        if(r===2&&c===2)row.push({num:"FREE",marked:true,free:true});
        else row.push({num:cols[c][r],marked:false,free:false});
      }
      grid.push(row);
    }
    out.push({id,grid});
  }
  return out;
}
function renderBingoBoard75(){
  const el=document.getElementById("b-board75");
  if(!el)return;
  el.innerHTML="";
  for(let n=1;n<=75;n++){
    const d=document.createElement("div");
    d.className="b-cell";
    if(bCalled.includes(n))d.classList.add("called");
    if(bLatest===n)d.classList.add("latest");
    d.textContent=n;
    el.appendChild(d);
  }
}
function openBingoPicker(){
  if(bal<bStake)return showInsuf();
  bCards200=gen200Cards();
  bSelected=[];
  bPhase="picking";
  document.getElementById("b-picker-wrap").style.display="block";
  document.getElementById("b-confirm-btn").disabled=true;
  const wrap=document.getElementById("b-picker200");
  wrap.innerHTML="";
  for(let i=1;i<=200;i++){
    const btn=document.createElement("button");
    btn.type="button";btn.className="b-cbtn";btn.textContent="#"+i;
    btn.onclick=()=>{
      if(bPhase!=="picking")return;
      const idx=bSelected.indexOf(i);
      if(idx>-1){bSelected.splice(idx,1);btn.classList.remove("picked");}
      else{
        if(bSelected.length>=2)return alert("1 ወይም 2 ካርድ ብቻ ይምረጡ (ከ2 በላይ አይቻልም)።");
        bSelected.push(i);btn.classList.add("picked");
      }
      document.getElementById("b-confirm-btn").disabled=bSelected.length===0;
    };
    wrap.appendChild(btn);
  }
}
async function confirmBingoCards(){
  if(bSelected.length<1||bSelected.length>2)return;
  const extra=Math.max(0, Number(document.getElementById("bplayers")?.value||0));
  const r=await fetch("/api/bingo/start",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({uid,stake:bStake,cards:bSelected,extra_players:extra})});
  const d=await r.json();
  if(!d.ok){if(d.insufficient)return showInsuf();return alert(d.msg);}
  bal=d.balance;document.getElementById("bal").textContent=bal.toFixed(2);
  bJoinedCount=Number(d.players_count || (bJoinedCount + 1));
  refreshBingoPoolUi();
  bActive=bCards200.filter(c=>bSelected.includes(c.id));
  bCalled=[];bLatest=null;bElim=false;bPhase="playing";
  document.getElementById("b-picker-wrap").style.display="none";
  document.getElementById("b-play-btn").disabled=true;
  document.getElementById("b-draw-btn").disabled=false;
  document.getElementById("b-claim-btn").disabled=(bMode==="auto");
  renderBingoBoard75();renderBingoCards();
  document.getElementById("b-banner").textContent=`ተጫዋች ${bJoinedCount} ሆኗል | ቢንጎ ተጀምሯል (${bMode==="auto"?"አውቶማቲክ":"ማኑዋል"}) — ቁጥር አውጣ ይጫኑ።`;
}
function drawBingoBall(){
  if(bPhase!=="playing"||bElim)return;
  const rem=[];for(let n=1;n<=75;n++)if(!bCalled.includes(n))rem.push(n);
  if(!rem.length)return;
  const num=rem[Math.floor(Math.random()*rem.length)];
  bCalled.push(num);bLatest=num;
  speakAmharicText(num===75 ? "75" : (AMHARIC_NUMS[num]||String(num)));
  renderBingoBoard75();
  if(bMode==="auto"){
    bActive.forEach(t=>t.grid.forEach(row=>row.forEach(cell=>{if(!cell.free && cell.num===num)cell.marked=true;})));
    renderBingoCards();
    if(bActive.some(t=>hasBingoLine(t.grid))){finishBingoWin(true);}
  }
}
function renderBingoCards(){
  const box=document.getElementById("b-tickets-list");
  box.innerHTML="";
  bActive.forEach(t=>{
    const card=document.createElement("div");
    card.className="b-ticket";
    card.innerHTML=`<div style="font-weight:900;color:#fde047">Card #${t.id}</div>`;
    const g5=document.createElement("div");g5.className="b-grid5";
    t.grid.forEach(row=>row.forEach(cell=>{
      const sq=document.createElement("div");
      sq.className="b-sq";
      if(cell.free){sq.classList.add("free");sq.textContent="FREE";}
      else{
        sq.textContent=cell.num;
        if(cell.marked)sq.classList.add("green");
        sq.onclick=()=>{
          if(bPhase!=="playing"||bElim)return;
          if(!bCalled.includes(cell.num))return alert("ቁጥር "+cell.num+" ገና አልወጣም!");
          cell.marked=true;renderBingoCards();
          if(bMode==="auto" && hasBingoLine(t.grid))finishBingoWin(true);
        };
      }
      g5.appendChild(sq);
    }));
    card.appendChild(g5);box.appendChild(card);
  });
}
function hasBingoLine(grid){
  const ok=(r,c)=>grid[r][c].free||(grid[r][c].marked && bCalled.includes(grid[r][c].num));
  for(let i=0;i<5;i++){
    if([0,1,2,3,4].every(c=>ok(i,c)))return true;
    if([0,1,2,3,4].every(r=>ok(r,i)))return true;
  }
  if([0,1,2,3,4].every(i=>ok(i,i)))return true;
  if([0,1,2,3,4].every(i=>ok(i,4-i)))return true;
  return false;
}
async function finishBingoWin(isAuto){
  bPhase="ended";
  document.getElementById("b-draw-btn").disabled=true;
  document.getElementById("b-claim-btn").disabled=true;
  document.getElementById("b-play-btn").disabled=false;
  const extra=Math.max(0, Number(document.getElementById("bplayers")?.value||0));
  const totalPlayers=Math.max(1, bJoinedCount + extra);
  const r=await fetch("/api/bingo/win",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({uid,stake:bStake,players:totalPlayers})});
  const d=await r.json();
  if(d.ok){
    bal=d.balance;document.getElementById("bal").textContent=bal.toFixed(2);
    bJoinedCount=0;
    refreshBingoPoolUi();
    document.getElementById("b-banner").textContent=`🎉 ቢንጎ! ቶታል ${Number(d.payout).toFixed(2)} ETB (20% ኮሚሽን ተቀንሷል)`;
    speakAmharicText(`ቢንጎ አሸነፍክ ${Math.round(d.payout)} ብር`);
    load();
  }
}
function claimBingoManual(){
  if(bPhase!=="playing"||bElim)return;
  if(hasBingoLine(bActive[0].grid) || (bActive[1] && hasBingoLine(bActive[1].grid))){
    finishBingoWin(false);
  }else{
    bElim=true;bPhase="ended";
    document.getElementById("b-draw-btn").disabled=true;
    document.getElementById("b-claim-btn").disabled=true;
    document.getElementById("b-play-btn").disabled=false;
    document.getElementById("b-banner").textContent="❌ አላሸነፍክም፤ ከዚህ ዙር ትባረራለህ!";
    speakAmharicText("አላሸነፍክም ከዚህ ዙር ትባረራለህ");
  }
}

function readFileAsDataUrl(file){
  return new Promise((resolve,reject)=>{
    const reader=new FileReader();
    reader.onload=()=>resolve(String(reader.result||""));
    reader.onerror=reject;
    reader.readAsDataURL(file);
  });
}
async function dep(){
  const fin=document.getElementById("dshot");
  const file=fin&&fin.files&&fin.files[0]?fin.files[0]:null;
  const smsTxt=(document.getElementById("dsms")?document.getElementById("dsms").value:"").trim();
  const amt=Number(document.getElementById("da").value||0);
  const method=document.getElementById("dm").value;
  if(!amt||amt<50)return alert("Minimum deposit is 50 ETB.");
  if(!file && !smsTxt)return alert("Please paste payment SMS/receipt link or attach a payment screenshot.");
  const msgEl=document.getElementById("dmsg");
  msgEl.style.color="#fbbf24";
  msgEl.textContent="⏳ Bot verifying deposit...";
  let imgData="";
  if(file){
    try{imgData=await readFileAsDataUrl(file);}catch(e){return alert("Could not read screenshot image.");}
  }
  const r=await fetch("/api/deposit",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({uid,method,amount:amt,sms_text:smsTxt,screenshot:imgData,filename:file?(file.name||"screenshot.jpg"):""})});
  const d=await r.json();
  if(d.ok){
    msgEl.style.color="#4ade80";
    msgEl.textContent=d.msg;
    if(fin)fin.value="";
    if(document.getElementById("dsms"))document.getElementById("dsms").value="";
    document.getElementById("da").value="";
    document.getElementById("dep-step2").style.display="none";
    document.getElementById("dep-step1").style.display="block";
    load();
  }else{
    msgEl.style.color="#f87171";
    msgEl.textContent=d.msg||"ትክክል አይደለም";
  }
}
async function wdr(){
  const r=await fetch("/api/withdraw",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({uid,amount:document.getElementById("wa").value,method:document.getElementById("wm").value,dest:document.getElementById("wd").value})});
  const d=await r.json();document.getElementById("wmsg").textContent=d.msg;
  if(d.ok){document.getElementById("wd").value="";load();}
}
async function appw(id){
  const r=await fetch("/api/approve",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({uid,id})});
  const d=await r.json();alert(d.msg);load();
}
setInterval(()=>{
  const cInfo=calcGlobalCycleInfo();
  roundSec=cInfo.betSecLeft;
  bingoSec=cInfo.bingoSecLeft;
  updateTopTimerLabel();
  if(!drawing){
    if(cInfo.phase==="drawing" && lastDrawnCycle!==cInfo.cycleNum){
      if(activeMode==="keno") document.getElementById("tm").textContent="00:00";
      runRoundDraw(cInfo.cycleNum);
    }else if(lastServerPhase==="drawing" && cInfo.phase==="betting" && lastServerCycle!==cInfo.cycleNum){
      setBoardVisible(true);resetDrawStage();tickets=[];renderTickets();load();
    }
  }
  lastServerPhase=cInfo.phase;
  lastServerCycle=cInfo.cycleNum;
},250);
ui();load();
</script></body></html>"""


@app.route("/ping")
@app.route("/healthz")
def healthz():
  return jsonify({"ok": True, "service": "ethio-bingo-keno", "ts": int(time.time())})


@app.route("/")
def home():
  tb_num, tb_owner = split_account_and_name(TELEBIRR_ACCOUNT, TELEBIRR_NAME)
  cbe_num, cbe_owner = split_account_and_name(CBE_ACCOUNT, CBE_NAME)
  html = (
      PAGE.replace("__TELEBIRR__", tb_num)
      .replace("__TELEBIRR_NAME__", tb_owner)
      .replace("__CBE__", cbe_num)
      .replace("__CBE_NAME__", cbe_owner)
  )
  return Response(html, mimetype="text/html; charset=utf-8")


@app.route("/set_my_webhook")
def set_my_webhook():
  base = current_base_url()
  target = base + "/webhook"
  r = requests.get(
      f"https://api.telegram.org/bot{BOT_TOKEN}/setWebhook",
      params={"url": target},
      timeout=12,
  )
  return jsonify({"target": target, "telegram_response": r.json()})


@app.route("/webhook", methods=["POST"])
def webhook():
  upd = request.get_json(silent=True) or {}
  base_url = current_base_url()

  cb = upd.get("callback_query")
  if cb:
    cb_id = str(cb.get("id", "")).strip()
    data = str(cb.get("data", "")).strip()
    from_user = cb.get("from") or {}
    uid = str(from_user.get("id", "")).strip()
    if data == "register_bonus" and uid:
      u = get_u(uid)
      already_claimed = bool(
          u.get("registered")
          or u.get("bonus_claimed")
          or u.get("claimed_10_bonus")
          or uid in CLAIMED_BONUS_USERS
      )
      if not already_claimed:
        u["registered"] = True
        u["bonus_claimed"] = True
        u["claimed_10_bonus"] = True
        CLAIMED_BONUS_USERS.add(uid)
        u["balance"] = round(float(u.get("balance", 0.0) or 0.0) + WELCOME_BONUS_ETB, 2)
        inviter_id = (u.get("referred_by") or REFERRED_USERS.get(uid) or "").strip()
        if inviter_id and inviter_id != uid and not u.get("ref_rewarded"):
          u["ref_rewarded"] = True
          inv_u = get_u(inviter_id)
          inv_u["balance"] = round(inv_u["balance"] + INVITE_BONUS_ETB, 2)
          inv_u["referrals"] = int(inv_u.get("referrals", 0)) + 1
          tg(
              inviter_id,
              f"🎉 Your friend registered via your referral link!\n🎁 You received +{INVITE_BONUS_ETB:.2f} ETB referral bonus. Balance: {inv_u['balance']:.2f} ETB",
          )
        save_persistent_state()
        tg_answer_cb(cb_id, "Registration complete! +10 ETB bonus credited.")
        tg(
            uid,
            f"✅ Registration Verified!\n🎁 Welcome Bonus: +{WELCOME_BONUS_ETB:.2f} ETB\n💰 Balance: {u['balance']:.2f} ETB",
            main_reply_kb(uid, base_url),
        )
      else:
        u["registered"] = True
        u["bonus_claimed"] = True
        CLAIMED_BONUS_USERS.add(uid)
        save_persistent_state()
        tg_answer_cb(cb_id, "Already registered.")
        tg(uid, f"ℹ️ Already registered. Balance: {u['balance']:.2f} ETB", main_reply_kb(uid, base_url))
    elif data.startswith("approve_wd:"):
      wid = data.split(":", 1)[1].strip()
      w = WITHDRAWALS.get(wid)
      if w:
        w["status"] = "Completed"
        for item in get_u(w["uid"])["wds"]:
          if item["id"] == wid:
            item["status"] = "Completed"
        save_persistent_state()
        tg_answer_cb(cb_id, f"{wid} Approved!")
        tg(w["uid"], f"✅ Completed! Your withdrawal of {w['amount']:.2f} ETB ({wid}) has been sent to {w['dest']}.")
    return jsonify({"ok": True})

  msg = upd.get("message") or upd.get("edited_message") or {}
  text = (msg.get("text") or "").strip()
  chat = msg.get("chat") or {}
  uid = str(chat.get("id", "")).strip()
  if not uid or not text:
    return jsonify({"ok": True})

  u = get_u(uid)
  if text.startswith("/start"):
    parts = text.split(maxsplit=1)
    already_registered = bool(u.get("registered") or u.get("bonus_claimed") or uid in CLAIMED_BONUS_USERS)
    if not already_registered and len(parts) == 2 and parts[1].strip().startswith("ref_"):
      inviter_id = parts[1].strip()[4:].strip()
      if inviter_id and inviter_id != uid and not u.get("ref_rewarded"):
        u["referred_by"] = inviter_id
        REFERRED_USERS[uid] = inviter_id
        save_persistent_state()
    if not already_registered:
      tg(
          uid,
          "Welcome to ETHIO BINGO & FAST KENO!\nRegister below to activate and claim +10.00 ETB welcome bonus.",
          {"inline_keyboard": [[{"text": "✅ Register & Claim 10 ETB Bonus", "callback_data": "register_bonus"}]]},
      )
    else:
      tg(
          uid,
          f"Welcome back!\n💰 Balance: {u['balance']:.2f} ETB\nTap 'Play' below to open.",
          main_reply_kb(uid, base_url),
      )
    return jsonify({"ok": True})

  if text in ("✉️ Invite Friends", "Invite Friends"):
    bot_info_user = get_bot_username() or "ethio_keno_play_26_bot"
    ref_link = f"https://t.me/{bot_info_user}?start=ref_{uid}"
    tg(uid, f"🚀 Invite Friends (+{INVITE_BONUS_ETB:.0f} ETB each):\n{ref_link}")
    return jsonify({"ok": True})

  if text in ("🆘 Support", "Support"):
    target_handle = (SUPPORT_HANDLE or INTERNAL_DEST_HANDLE or "ethio_keno_play_26").lstrip("@")
    tg(uid, f"🆘 Support: @{target_handle}")
    return jsonify({"ok": True})

  return jsonify({"ok": True})


def sort_tickets_for_display(entries, viewer_uid):
  ordered = sorted(entries, key=lambda x: float(x.get("bet", 0) or 0), reverse=True)
  return [
      {
          "player": e["player"],
          "is_mine": str(e.get("uid", "")) == str(viewer_uid),
          "picks": e["picks"],
          "bet": e["bet"],
          "max_win": round(
              float(e["bet"]) * max(PAYTABLE.get(len(e["picks"]), {}).values() or [0.0]),
              2,
          ),
          "payout": e.get("payout", 0.0),
      }
      for e in ordered[:25]
  ]


@app.route("/api/state")
def api_state():
  uid = str(request.args.get("uid", "874411134")).strip()
  u = get_u(uid)
  adm = bool(ADMIN_CHAT_ID and uid == ADMIN_CHAT_ID)
  st = current_cycle_state(time.time())
  c_num = st["cycle_num"]
  drawn = get_round_drawn(c_num)
  entries = ROUND_BETS.get(c_num) or []

  if st["phase"] == "drawing":
    drawn, entries = settle_cycle_if_needed(c_num)
    elapsed_draw = st["draw_elapsed_sec"]
    shown_cnt = min(DRAW_COUNT, max(0, int(elapsed_draw // DRAW_STEP_SEC) + 1)) if elapsed_draw < DRAW_COUNT * DRAW_STEP_SEC else DRAW_COUNT
    show_result = elapsed_draw >= DRAW_COUNT * DRAW_STEP_SEC
  else:
    shown_cnt = 0
    show_result = False

  raw_entries_state = [{**e, "payout": e["payout"] if show_result else 0.0} for e in entries]
  public_tickets = sort_tickets_for_display(raw_entries_state, uid)
  my_entry = next((e for e in reversed(entries) if e["uid"] == uid), None)

  prev_cycle = c_num - 1
  if prev_cycle >= 0 and prev_cycle not in SETTLED_ROUNDS:
    settle_cycle_if_needed(prev_cycle)

  return jsonify({
      "balance": u["balance"],
      "registered": u["registered"],
      "round_num": cycle_to_round_num(c_num),
      "deposits": u.get("deposits", [])[-20:],
      "bets": u.get("bets", [])[-20:],
      "game_history": list(reversed(GAME_HISTORY[-20:])),
      "top_winners": get_top_winners_feed(),
      "tickets": public_tickets,
      "my_ticket": my_entry,
      "drawn": drawn[:shown_cnt],
      "full_drawn": drawn if show_result else drawn[:shown_cnt],
      "shown_count": shown_cnt,
      "show_result": show_result,
      "wds": list(WITHDRAWALS.values()) if adm else u["wds"],
      "deposit_open": is_deposit_hours(),
      "is_admin": adm,
      "server_now": st["server_now"],
      "cycle_num": c_num,
      "phase": st["phase"],
      "bet_sec_left": st["bet_sec_left"],
      "bingo_sec_left": st["bingo_sec_left"],
      "bingo_round_sec": BINGO_ROUND_SEC,
      "draw_elapsed_sec": st["draw_elapsed_sec"],
      "cycle_total_sec": CYCLE_TOTAL_SEC,
      "round_duration_sec": ROUND_DURATION_SEC,
      "draw_step_sec": DRAW_STEP_SEC,
      "draw_count": DRAW_COUNT,
      "result_hold_sec": RESULT_HOLD_SEC,
  })


@app.route("/api/reserve_bet", methods=["POST"])
def api_reserve_bet():
  d = request.get_json(force=True)
  uid = str(d.get("uid", "874411134")).strip()
  picks = sorted(list({int(x) for x in (d.get("picks") or []) if 1 <= int(x) <= 80}))
  bet = float(d.get("bet", 0) or 0)
  u = get_u(uid)
  st = current_cycle_state(time.time())
  if st["phase"] != "betting":
    return jsonify({"ok": False, "msg": "Betting for this round has closed."})
  if not (1 <= len(picks) <= 10) or bet < 2:
    return jsonify({"ok": False, "msg": "Pick 1 to 10 numbers and bet at least 2 ETB."})
  if u["balance"] <= 0 or bet > u["balance"]:
    return jsonify({"ok": False, "insufficient": True, "msg": "Insufficient balance."})
  u["balance"] = round(u["balance"] - bet, 2)
  save_persistent_state()
  c_num = st["cycle_num"]
  ROUND_BETS.setdefault(c_num, []).append({
      "uid": uid,
      "player": mask_uid(uid),
      "picks": picks,
      "bet": bet,
      "hits": [],
      "matches": 0,
      "payout": 0.0,
      "settled": False,
  })
  return jsonify({
      "ok": True,
      "balance": u["balance"],
      "cycle_num": c_num,
      "tickets": sort_tickets_for_display(ROUND_BETS[c_num], uid),
  })


@app.route("/api/play", methods=["POST"])
def api_play():
  d = request.get_json(force=True)
  uid = str(d.get("uid", "874411134")).strip()
  req_cycle = d.get("cycle_num")
  st = current_cycle_state(time.time())
  c_num = int(req_cycle) if req_cycle is not None else st["cycle_num"]
  drawn, entries = settle_cycle_if_needed(c_num)
  u = get_u(uid)
  my_entries = [e for e in entries if str(e.get("uid", "")) == uid]
  my_entry = my_entries[-1] if my_entries else None
  total_my_bet = round(sum(float(e.get("bet", 0.0) or 0.0) for e in my_entries), 2)
  total_my_payout = round(sum(float(e.get("payout", 0.0) or 0.0) for e in my_entries), 2)
  all_my_hits = sorted(list({int(h) for e in my_entries for h in (e.get("hits") or [])}))
  total_my_matches = sum(int(e.get("matches", 0) or 0) for e in my_entries)
  return jsonify({
      "ok": True,
      "balance": u["balance"],
      "cycle_num": c_num,
      "drawn": drawn,
      "my_ticket": my_entry,
      "my_bet": total_my_bet,
      "hits": all_my_hits,
      "matches": total_my_matches,
      "payout": total_my_payout,
      "tickets": sort_tickets_for_display(entries, uid),
  })


@app.route("/api/bingo/start", methods=["POST"])
def api_bingo_start():
  d = request.get_json(force=True)
  uid = str(d.get("uid", "874411134")).strip()
  stake = float(d.get("stake", 10) or 10)
  cards = d.get("cards") or []
  extra_p = max(0, int(d.get("extra_players", 0) or 0))
  if stake not in (10.0, 20.0, 50.0, 100.0):
    return jsonify({"ok": False, "msg": "መደብ 10, 20, 50 ወይም 100 መሆን አለበት።"})
  if not (1 <= len(cards) <= 2):
    return jsonify({"ok": False, "msg": "1 ወይም 2 ካርድ ብቻ ይምረጡ።"})
  u = get_u(uid)
  if u["balance"] < stake:
    return jsonify({"ok": False, "insufficient": True, "msg": "Insufficient balance."})
  u["balance"] = round(u["balance"] - stake, 2)
  BINGO_ACTIVE_PLAYERS[uid] = BINGO_ACTIVE_PLAYERS.get(uid, 0) + 1
  total_players = BINGO_ACTIVE_PLAYERS[uid] + extra_p
  save_persistent_state()
  return jsonify({"ok": True, "balance": u["balance"], "players_count": total_players})


@app.route("/api/bingo/win", methods=["POST"])
def api_bingo_win():
  d = request.get_json(force=True)
  uid = str(d.get("uid", "874411134")).strip()
  stake = float(d.get("stake", 10) or 10)
  players = max(1, int(d.get("players", 1) or 1))
  gross = players * stake
  # Fixed 20% house commission deducted across all stakes
  net_payout = round(gross * (1.0 - BINGO_COMMISSION_RATE), 2)
  BINGO_ACTIVE_PLAYERS[uid] = 0
  u = get_u(uid)
  u["balance"] = round(u["balance"] + net_payout, 2)
  record_top_winner_if_big(uid, net_payout, "BINGO", 1)
  u["bets"].append({
      "round": "BINGO",
      "picks": [],
      "bet": stake,
      "matches": 5,
      "payout": net_payout,
  })
  save_persistent_state()
  return jsonify({"ok": True, "balance": u["balance"], "payout": net_payout})


@app.route("/api/deposit", methods=["POST"])
def api_deposit():
  d = request.get_json(force=True)
  uid = str(d.get("uid", "874411134")).strip()
  m = str(d.get("method", "Telebirr")).strip()
  amt = float(d.get("amount", 0) or 0)
  sms_txt = str(d.get("sms_text") or "").strip()
  shot_b64 = str(d.get("screenshot") or "").strip()
  fname = str(d.get("filename") or "screenshot.jpg").strip()

  if m not in ("Telebirr", "CBE"):
    return jsonify({"ok": False, "msg": "❌ Not valid / accurate! Only Telebirr or CBE is supported."})
  if amt < 50:
    return jsonify({"ok": False, "msg": "❌ Minimum deposit is 50 ETB."})

  if sms_txt:
    tx_code = extract_tx_code(m, sms_txt)
    if tx_code and (tx_code.upper() in USED_TX or f"TX:{tx_code.upper()}" in USED_TX):
      return jsonify({"ok": False, "msg": "❌ Not valid / accurate! This transaction has already been used."})
    st_code, reason = verify_sms_strict(m, sms_txt, amt)
    if st_code != "verified":
      return jsonify({"ok": False, "msg": reason or "❌ Not valid / accurate!"})
    ref_label = tx_code or f"SMS-{hashlib.sha256(sms_txt.encode('utf-8')).hexdigest()[:10].upper()}"
    u = _credit_verified_deposit(uid, m, amt, ref_label)
    return jsonify({
        "ok": True,
        "balance": u["balance"],
        "msg": f"✅ Auto-verified by bot! +{amt:.2f} ETB ({m}) credited. Balance: {u['balance']:.2f} ETB",
    })

  if not shot_b64:
    return jsonify({"ok": False, "msg": "❌ Not valid / accurate! Provide SMS/receipt link or screenshot."})

  raw_b64 = shot_b64.split(",", 1)[1] if "," in shot_b64 else shot_b64
  try:
    img_bytes = base64.b64decode(raw_b64)
  except Exception:
    return jsonify({"ok": False, "msg": "❌ Not valid / accurate! Invalid screenshot image."})

  if not img_bytes or len(img_bytes) < 200:
    return jsonify({"ok": False, "msg": "❌ Not valid / accurate! Screenshot is too small or unreadable."})

  img_hash = hashlib.sha256(img_bytes).hexdigest()[:16].upper()
  hash_key = f"IMG:{img_hash}"
  if hash_key in USED_TX:
    return jsonify({"ok": False, "msg": "❌ Not valid / accurate! Duplicate screenshot already used."})

  v_status, v_msg, detected_tx = verify_screenshot_strict(m, img_bytes, amt, filename=fname)
  if v_status != "verified":
    return jsonify({"ok": False, "msg": v_msg or "❌ Not valid / accurate!"})

  if detected_tx and (detected_tx.upper() in USED_TX or f"TX:{detected_tx.upper()}" in USED_TX):
    return jsonify({"ok": False, "msg": "❌ Not valid / accurate! Duplicate transaction receipt."})

  ref_label = detected_tx if detected_tx else f"IMG-{img_hash}"
  u = _credit_verified_deposit(uid, m, amt, ref_label, hash_key=hash_key)
  return jsonify({
      "ok": True,
      "balance": u["balance"],
      "msg": f"✅ Auto-verified by bot! +{amt:.2f} ETB ({m}) credited. Balance: {u['balance']:.2f} ETB",
  })


@app.route("/api/withdraw", methods=["POST"])
def api_withdraw():
  if not is_wd_hours():
    return jsonify({
        "ok": False,
        "msg": "⏰ Withdrawals are available daily from 08:00 AM to 09:00 PM EAT.",
    })
  d = request.get_json(force=True)
  uid, amt, m, dest = (
      str(d.get("uid", "874411134")).strip(),
      float(d.get("amount", 0) or 0),
      str(d.get("method", "")).strip(),
      str(d.get("dest", "")).strip(),
  )
  u = get_u(uid)
  if amt < 200:
    return jsonify({"ok": False, "msg": "❌ Minimum withdrawal is 200 ETB."})
  if amt > u["balance"]:
    return jsonify({"ok": False, "msg": "Insufficient balance."})
  if not dest:
    return jsonify({"ok": False, "msg": "Please enter your account number and full name."})
  u["balance"] = round(u["balance"] - amt, 2)
  wid = "WD-" + uuid.uuid4().hex[:6].upper()
  bal_before_wd, bal_after_wd = record_house_financial_event(
      "WITHDRAW", amt, f"ID: {wid} | Customer: {uid} | Bank: {m} -> {dest}"
  )
  obj = {
      "id": wid,
      "uid": uid,
      "method": m,
      "amount": amt,
      "dest": dest,
      "status": "Pending",
  }
  WITHDRAWALS[wid] = obj
  u["wds"].append(obj)
  save_persistent_state()
  wd_text = (
      f"🚨💸 [WITHDRAW ALERT - ADMIN APPROVAL REQUIRED]\n"
      f"ID: {wid}\n"
      f"Customer ID: {uid}\n"
      f"Bank: {m}\n"
      f"Amount: {amt:.2f} ETB\n"
      f"Customer Account: {dest}\n"
      f"House Balance Before: {bal_before_wd:.2f} ETB -> After Deduction: {bal_after_wd:.2f} ETB"
  )
  wd_kb = {
      "inline_keyboard": [[{
          "text": f"✅ Approve ({wid})",
          "callback_data": f"approve_wd:{wid}",
      }]]
  }
  primary = resolve_internal_target()
  if primary:
    tg(primary, wd_text, wd_kb)
  return jsonify({
      "ok": True,
      "balance": u["balance"],
      "msg": f"⏳ Your withdrawal request of {amt:.2f} ETB ({wid}) is Pending Admin approval.",
  })


@app.route("/api/approve", methods=["POST"])
def api_approve():
  d = request.get_json(force=True)
  wid = str(d.get("id", "")).strip()
  w = WITHDRAWALS.get(wid)
  if not w:
    return jsonify({"ok": False, "msg": "Withdrawal request not found."}), 404
  w["status"] = "Completed"
  for item in get_u(w["uid"])["wds"]:
    if item["id"] == wid:
      item["status"] = "Completed"
  save_persistent_state()
  tg(
      w["uid"],
      f"✅ Completed! Your withdrawal of {w['amount']:.2f} ETB ({wid}) has been sent to {w['dest']}.",
  )
  return jsonify({"ok": True, "msg": f"{wid} marked as Completed and customer notified."})


if __name__ == "__main__":
  app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
