import os
import time
import json
import csv
import logging
import requests
import ccxt
from datetime import datetime, timedelta
from dotenv import load_dotenv
try:
    import fcntl
except ImportError:
    fcntl = None

load_dotenv("/home/vale/.env")

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

TELEGRAM_TOKEN = "8864696569:AAH77c3tRbpYpDdaccF2q_pVtwf6pXy1U5A"
TELEGRAM_CHAT_ID = "305025287"

STATE_FILE = "/home/vale/paper_bot_state.json"
STATE_LOCK_FILE = "/tmp/paper_bot_state.lock"
HISTORY_FILE = "/home/vale/paper_bot_history.csv"
TRADES_FILE = "/home/vale/paper_trades.csv"
LEGACY_TP_PCT = 1.0  # Exit pre-recalibration legacy positions cleanly at +1.0% to free capital for v2 engine

# Quantitative Recalibrated Multi-Pair Engine (Hybrid Option D — Nov 30, 2026)
# Backtested over 12m multi-regime Bitget history + 30d high-frequency Data Lake (9/9 plateau stability)
# Modes: "PAPER" (simulation) or "REAL" (Bitget Spot API)
PAIRS = {
    "SOL/USDT": {
        "name": "SOL",
        "mode": os.getenv("SOL_MODE", "REAL"),
        "timeframe": "5m",
        "initial_usdt": 140.0,
        "rsi_buy": 22.0,
        "confirm_bounce": False,
        "min_slope4h": -1.5,            # Pause Tranche 1 if 4h EMA50 dropped >1.5% in 24h
        "dca_tranches": [0.40, 0.30, 0.30],
        "dca_drops": [0.0, 2.5, 5.0],
        "dca_rsi_max": 35.0,
        "take_profit_pct": 4.5,         # Static TP (+4.5%)
        "trailing_trigger_pct": None,   # Disabled for SOL (clean static TP plateau)
        "trailing_delta_pct": 0.0,
        "trailing_floor_pct": 0.8,
        "rsi_sell": None,               # Disabled (prevents cutting winners early)
        "min_rsi_pnl": 1.5,
        "time_stop_hours": 48.0,        # Wick-proof Time-Stop (48h)
        "time_stop_mode": "loss_only",  # Close at 48h only if PnL < +0.5%
        "disaster_sl_pct": 8.0,         # Catastrophe SL confirmed on 1h close (full DCA only)
        "cooldown_hours": 2.0,
    },
    "SUI/USDT": {
        "name": "SUI",
        "mode": os.getenv("SUI_MODE", "REAL"),
        "timeframe": "15m",
        "initial_usdt": 110.0,
        "rsi_buy": 24.0,
        "confirm_bounce": True,         # Wait for RSI hook-up + green candle (anti-knife)
        "min_slope4h": -2.0,
        "dca_tranches": [0.50, 0.50],   # 2 fast tranches (50% / 50%)
        "dca_drops": [0.0, 2.5],
        "dca_rsi_max": 35.0,
        "take_profit_pct": 7.5,         # Hybrid TP (+7.5%) + Trailing from +3.5%
        "trailing_trigger_pct": 3.5,
        "trailing_delta_pct": 1.2,
        "trailing_floor_pct": 1.5,      # Hard profit floor (+1.5%)
        "rsi_sell": None,
        "min_rsi_pnl": 1.5,
        "time_stop_hours": 36.0,        # Wick-proof Time-Stop (36h hard)
        "time_stop_mode": "hard",
        "disaster_sl_pct": 8.0,         # Catastrophe SL confirmed on 1h close (full DCA only)
        "cooldown_hours": 2.0,
    },
    "PEPE/USDT": {
        "name": "PEPE",
        "mode": os.getenv("PEPE_MODE", "REAL"),
        "timeframe": "15m",
        "initial_usdt": 80.0,
        "rsi_buy": 22.0,
        "confirm_bounce": False,
        "min_slope4h": -2.0,
        "dca_tranches": [0.40, 0.30, 0.30],
        "dca_drops": [0.0, 4.0, 8.0],
        "dca_rsi_max": 35.0,
        "take_profit_pct": 15.0,        # Pure Trailing Stop (lets meme pumps run)
        "trailing_trigger_pct": 2.5,
        "trailing_delta_pct": 1.0,
        "trailing_floor_pct": 1.0,      # Hard profit floor (+1.0%)
        "rsi_sell": None,
        "min_rsi_pnl": 1.5,
        "time_stop_hours": 48.0,        # Wick-proof Time-Stop (48h hard)
        "time_stop_mode": "hard",
        "disaster_sl_pct": 8.0,         # Catastrophe SL confirmed on 1h close (full DCA only)
        "cooldown_hours": 2.0,
    },
}

_slope4h_cache = {}  # symbol -> (timestamp_epoch, slope_pct)


def send_telegram(text):
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
        payload = {"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "Markdown"}
        requests.post(url, json=payload, timeout=8)
    except Exception as e:
        logging.error(f"Telegram error: {e}")


def _default_pair_state(cfg):
    return {
        "mode": cfg["mode"],
        "usdt_balance": cfg["initial_usdt"],
        "token_balance": 0.0,
        "buy_price": 0.0,
        "state": "WAITING_BUY",
        "trades_count": 0,
        "realized_pnl_usd": 0.0,
        "tranches_filled": 0,
        "max_pnl_seen": 0.0,
        "trailing_stop_pnl": None,
        "buy_time": None,
        "cooldown_until": None,
        "legacy_position": False,
    }


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            if fcntl is not None:
                with open(STATE_LOCK_FILE, "a+") as lf:
                    fcntl.flock(lf, fcntl.LOCK_SH)
                    try:
                        with open(STATE_FILE, "r") as f:
                            state = json.load(f)
                    finally:
                        fcntl.flock(lf, fcntl.LOCK_UN)
            else:
                with open(STATE_FILE, "r") as f:
                    state = json.load(f)
            for symbol, cfg in PAIRS.items():
                if symbol not in state:
                    state[symbol] = _default_pair_state(cfg)
                else:
                    state[symbol]["mode"] = cfg["mode"]
                    state[symbol].setdefault("cooldown_until", None)
                    state[symbol].setdefault("legacy_position", False)
            return state
        except Exception as e:
            logging.error(f"Error loading state: {e}")

    state = {symbol: _default_pair_state(cfg) for symbol, cfg in PAIRS.items()}
    save_state(state)
    return state


def save_state(state):
    try:
        tmp_path = STATE_FILE + ".tmp"
        if fcntl is not None:
            with open(STATE_LOCK_FILE, "a+") as lf:
                fcntl.flock(lf, fcntl.LOCK_EX)
                try:
                    with open(tmp_path, "w") as f:
                        json.dump(state, f, indent=2)
                    os.replace(tmp_path, STATE_FILE)
                finally:
                    fcntl.flock(lf, fcntl.LOCK_UN)
        else:
            with open(tmp_path, "w") as f:
                json.dump(state, f, indent=2)
            os.replace(tmp_path, STATE_FILE)
    except Exception as e:
        logging.error(f"Error saving paper state: {e}")


def log_trade(symbol, action, price, amount, usdt_value, profit_pct=0.0, mode="PAPER"):
    file_exists = os.path.isfile(TRADES_FILE)
    try:
        with open(TRADES_FILE, mode="a", newline="") as f:
            writer = csv.writer(f)
            if not file_exists:
                writer.writerow(["timestamp", "symbol", "action", "price", "amount", "usdt_value", "profit_pct", "mode"])
            writer.writerow([
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                symbol, action, f"{price:.8f}", f"{amount:.4f}", f"{usdt_value:.2f}", f"{profit_pct:.2f}%", mode
            ])
    except Exception as e:
        logging.error(f"Error logging trade: {e}")


def calculate_rsi_series(prices, period=14):
    """Returns full Wilder RSI series (exact 1:1 parity with quantitative backtester)."""
    n = len(prices)
    if n < period + 1:
        return [50.0] * n
    gains = []
    losses = []
    for i in range(1, n):
        change = prices[i] - prices[i - 1]
        if change > 0:
            gains.append(change)
            losses.append(0.0)
        else:
            gains.append(0.0)
            losses.append(-change)

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    rsis = [50.0] * period
    rsis.append(100.0 if avg_loss == 0 else 100.0 - (100.0 / (1.0 + avg_gain / avg_loss)))

    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        if avg_loss == 0:
            rsis.append(100.0)
        else:
            rsis.append(100.0 - (100.0 / (1.0 + avg_gain / avg_loss)))
    return rsis


def calculate_rsi(prices, period=14):
    series = calculate_rsi_series(prices, period)
    return float(series[-1]) if series else 50.0


def calculate_ema_series(prices, span=50):
    if not prices:
        return []
    alpha = 2.0 / (span + 1.0)
    one_m = 1.0 - alpha
    out = [float(prices[0])]
    for p in prices[1:]:
        out.append(alpha * float(p) + one_m * out[-1])
    return out


def fetch_candles_and_rsi(exchange, symbol, timeframe="15m"):
    """Fetches strictly closed candles to avoid intrabar wick noise and look-ahead artifacts."""
    try:
        ohlcv = exchange.fetch_ohlcv(symbol, timeframe=timeframe, limit=100)
        if not ohlcv or len(ohlcv) < 25:
            return None, None, None, None
        # Drop the currently forming (unclosed) candle at index -1
        closed = ohlcv[:-1]
        closes = [float(x[4]) for x in closed]
        last_close = closes[-1]
        last_open = float(closed[-1][1])
        rsi_series = calculate_rsi_series(closes, period=14)
        curr_rsi = float(rsi_series[-1])
        prev_rsi = float(rsi_series[-2])
        return last_close, last_open, curr_rsi, prev_rsi
    except Exception as e:
        logging.error(f"Error fetching {timeframe} OHLCV for {symbol}: {e}")
        return None, None, None, None


def fetch_slope4h(exchange, symbol):
    """Computes 24h percentage slope of completed 4h EMA50 (cached 30 min per symbol)."""
    now_ts = time.time()
    cached = _slope4h_cache.get(symbol)
    if cached and (now_ts - cached[0]) < 1800:
        return cached[1]
    try:
        ohlcv_4h = exchange.fetch_ohlcv(symbol, timeframe="4h", limit=120)
        if not ohlcv_4h or len(ohlcv_4h) < 20:
            return None
        # Strictly completed 4h bars only (exclude forming candle)
        closes_4h = [float(x[4]) for x in ohlcv_4h[:-1]]
        ema50 = calculate_ema_series(closes_4h, span=50)
        if len(ema50) < 7 or ema50[-7] <= 0:
            return None
        slope_pct = ((ema50[-1] / ema50[-7]) - 1.0) * 100.0
        _slope4h_cache[symbol] = (now_ts, slope_pct)
        return slope_pct
    except Exception as e:
        logging.warning(f"Error fetching 4h slope for {symbol}: {e}")
        return None


def execute_real_order(exchange, symbol, side, amount, price):
    try:
        base_coin = symbol.split("/")[0]
        if side == "BUY":
            limit_price = float(exchange.price_to_precision(symbol, price * 1.01))
            amt = float(exchange.amount_to_precision(symbol, amount))
            order = exchange.create_limit_buy_order(symbol, amt, limit_price)
        else:
            try:
                b = exchange.fetch_balance()
                actual_free = float(b["free"].get(base_coin, 0.0))
                amount = min(amount, actual_free)
            except Exception as e:
                logging.warning(f"Could not verify free balance for {symbol}: {e}")

            amt = float(exchange.amount_to_precision(symbol, amount))
            limit_price = float(exchange.price_to_precision(symbol, price * 0.99))
            try:
                order = exchange.create_limit_sell_order(symbol, amt, limit_price)
            except Exception as e:
                logging.warning(f"Limit sell failed for {symbol} ({e}), trying market sell...")
                order = exchange.create_market_sell_order(symbol, amt)

        time.sleep(2)
        try:
            order_info = exchange.fetch_order(order["id"], symbol)
            raw = order_info.get("info", {})
            if raw.get("avgPrice") and float(raw["avgPrice"]) > 0:
                real_p = float(raw["avgPrice"])
            elif raw.get("cumExecValue") and raw.get("cumExecQty") and float(raw.get("cumExecQty", 0)) > 0:
                real_p = float(raw["cumExecValue"]) / float(raw["cumExecQty"])
            else:
                real_p = float(order_info.get("average") or order_info.get("price") or price)
        except Exception:
            raw = order.get("info", {})
            if raw.get("avgPrice") and float(raw["avgPrice"]) > 0:
                real_p = float(raw["avgPrice"])
            else:
                real_p = float(order.get("average") or order.get("price") or price)
        return real_p, amt
    except Exception as e:
        logging.error(f"Bitget Real Order Failed for {symbol} ({side}): {e}")
        return None, 0.0


def _in_cooldown(p_state, now):
    cd_str = p_state.get("cooldown_until")
    if not cd_str:
        return False
    try:
        cd_dt = datetime.strptime(cd_str, "%Y-%m-%d %H:%M:%S")
        return now < cd_dt
    except Exception:
        return False


def _hours_held(p_state, now):
    bt_str = p_state.get("buy_time")
    if not bt_str:
        return 0.0
    try:
        bt_dt = datetime.strptime(bt_str, "%Y-%m-%d %H:%M:%S")
        return max(0.0, (now - bt_dt).total_seconds() / 3600.0)
    except Exception:
        return 0.0


def run_multi_bot_cycle(exchange, state, allowed_timeframes=None, is_hour_end=False):
    file_exists = os.path.isfile(HISTORY_FILE)
    now = datetime.now()

    for symbol, cfg in PAIRS.items():
        tf = cfg.get("timeframe", "15m")
        if allowed_timeframes is not None and tf not in allowed_timeframes:
            continue

        price, last_open, rsi, prev_rsi = fetch_candles_and_rsi(exchange, symbol, timeframe=tf)
        if price is None or rsi is None:
            continue

        p_state = state[symbol]
        token_name = cfg["name"]
        mode = cfg["mode"]
        max_tranches = len(cfg["dca_tranches"])
        is_legacy = bool(p_state.get("legacy_position", False))

        # Log cycle
        try:
            with open(HISTORY_FILE, mode="a", newline="") as f:
                writer = csv.writer(f)
                if not file_exists:
                    writer.writerow(["timestamp", "symbol", "price", "rsi", "state", "token_bal", "usdt_bal"])
                    file_exists = True
                writer.writerow([
                    now.strftime("%Y-%m-%d %H:%M:%S"),
                    symbol, f"{price:.8f}", f"{rsi:.2f}", p_state["state"],
                    f"{p_state['token_balance']:.4f}", f"{p_state['usdt_balance']:.2f}"
                ])
        except Exception as e:
            logging.error(f"Error writing history: {e}")

        # --- STRATEGY LOGIC ---

        # 1. WAITING_BUY (Initial Entry / Tranche 1)
        if p_state["state"] == "WAITING_BUY":
            if _in_cooldown(p_state, now):
                logging.info(f"[{mode} {token_name} {tf}] ${price:.6f} | RSI: {rsi:.2f} | COOLDOWN hasta {p_state['cooldown_until']}")
                continue

            if cfg.get("confirm_bounce", False):
                entry_signal = (prev_rsi < cfg["rsi_buy"]) and (rsi > prev_rsi) and (price >= last_open)
            else:
                entry_signal = rsi < cfg["rsi_buy"]

            if entry_signal and p_state["usdt_balance"] > 5.0:
                # Trend filter: 24h slope of 4h EMA50
                min_slope = cfg.get("min_slope4h")
                slope4h = None
                if min_slope is not None:
                    slope4h = fetch_slope4h(exchange, symbol)
                    if slope4h is None:
                        logging.warning(f"[{mode} {token_name} {tf}] No se pudo verificar slope4h; pausando entrada por seguridad.")
                        continue
                    if slope4h < min_slope:
                        logging.info(
                            f"[{mode} {token_name} {tf}] Señal RSI ({rsi:.2f}) filtrada por tendencia bajista "
                            f"(slope4h: {slope4h:+.2f}% < {min_slope:+.2f}%)."
                        )
                        continue

                tranche_pct = cfg["dca_tranches"][0]
                usdt_to_spend = p_state["usdt_balance"] * tranche_pct
                real_p = price
                tokens_bought = 0.0

                if mode == "REAL":
                    try:
                        b = exchange.fetch_balance()
                        free_usdt = b["free"].get("USDT", 0.0)
                        if free_usdt >= 5.0:
                            actual_spend = min(usdt_to_spend, free_usdt * 0.98)
                            target_tokens = actual_spend / price
                            real_p, tokens_bought = execute_real_order(exchange, symbol, "BUY", target_tokens, price)
                            if not real_p:
                                logging.error(f"Real buy order failed for {symbol}")
                                continue
                            usdt_to_spend = actual_spend
                        else:
                            logging.warning(f"[REAL {token_name}] Free USDT in Bitget is ${free_usdt:.2f} (< $5). Waiting for funds.")
                            continue
                    except Exception as e:
                        logging.error(f"Error checking real balance: {e}")
                        continue
                else:
                    sim_fee = usdt_to_spend * 0.001
                    tokens_bought = (usdt_to_spend - sim_fee) / price

                p_state["usdt_balance"] -= usdt_to_spend
                p_state["token_balance"] = tokens_bought
                p_state["buy_price"] = real_p
                p_state["tranches_filled"] = 1
                p_state["buy_time"] = now.strftime("%Y-%m-%d %H:%M:%S")
                p_state["max_pnl_seen"] = 0.0
                p_state["trailing_stop_pnl"] = None
                p_state["cooldown_until"] = None
                p_state["legacy_position"] = False
                p_state["state"] = "WAITING_SELL"
                p_state["trades_count"] += 1
                save_state(state)

                try:
                    with open(HISTORY_FILE, mode="a", newline="") as hf:
                        hwriter = csv.writer(hf)
                        hwriter.writerow([
                            now.strftime("%Y-%m-%d %H:%M:%S"),
                            symbol, f"{real_p:.8f}", f"{rsi:.2f}", "WAITING_SELL",
                            f"{p_state['token_balance']:.4f}", f"{p_state['usdt_balance']:.2f}"
                        ])
                except Exception:
                    pass

                log_trade(symbol, "BUY", real_p, tokens_bought, usdt_to_spend, mode=mode)
                logging.info(f"🔵 [{mode} {token_name} {tf}] COMPRA Tramo 1/{max_tranches} a ${real_p:.6f} | RSI: {rsi:.2f} | slope4h: {slope4h}")
                trail_txt = (
                    f"Trailing desde `+{cfg['trailing_trigger_pct']}%` (piso `+{cfg['trailing_floor_pct']}%`)"
                    if cfg.get("trailing_trigger_pct") is not None
                    else f"TP fijo `+{cfg['take_profit_pct']}%`"
                )
                send_telegram(
                    f"🔵 *[{mode} {token_name} {tf}] COMPRA (Tramo 1/{max_tranches} EJECUTADO)*\n"
                    f"🔹 Inversión: `${usdt_to_spend:.2f} USDT`\n"
                    f"🔹 Precio: `${real_p:.6f}`\n"
                    f"🔹 RSI: `{rsi:.2f}` (Filtro 4h: `{slope4h:+.2f}%`)\n"
                    f"🎯 Salida: {trail_txt} | Time-Stop: `{int(cfg['time_stop_hours'])}h`"
                )
            else:
                logging.info(f"[{mode} {token_name} {tf}] ${price:.6f} | RSI: {rsi:.2f} (prev {prev_rsi:.2f}) | WAITING_BUY | USDT: ${p_state['usdt_balance']:.2f}")

        # 2. WAITING_SELL (DCA Scale-In + Dynamic Exits + Time-Stop + 1h Catastrophe SL)
        elif p_state["state"] == "WAITING_SELL":
            buy_price = p_state["buy_price"]
            profit_pct = ((price - buy_price) / buy_price) * 100.0 if buy_price > 0 else 0.0
            tranches = p_state.get("tranches_filled", 1)

            # --- DCA SCALE-IN (skip for legacy already-full positions) ---
            if (not is_legacy) and tranches < max_tranches and p_state["usdt_balance"] >= 5.0:
                next_tranche_idx = tranches
                drop_target = cfg["dca_drops"][next_tranche_idx]
                dca_rsi_max = cfg.get("dca_rsi_max", 35.0)
                rsi_ok = True if dca_rsi_max is None else (rsi < dca_rsi_max)

                if profit_pct <= -drop_target and rsi_ok:
                    tranche_pct = cfg["dca_tranches"][next_tranche_idx] / sum(cfg["dca_tranches"][next_tranche_idx:])
                    usdt_to_spend = p_state["usdt_balance"] * tranche_pct
                    real_p = price
                    tokens_bought = 0.0

                    if mode == "REAL":
                        try:
                            b = exchange.fetch_balance()
                            free_usdt = b["free"].get("USDT", 0.0)
                            if free_usdt >= 5.0:
                                actual_spend = min(usdt_to_spend, free_usdt * 0.98)
                                target_tokens = actual_spend / price
                                real_p, tokens_bought = execute_real_order(exchange, symbol, "BUY", target_tokens, price)
                                if not real_p:
                                    continue
                                usdt_to_spend = actual_spend
                            else:
                                logging.warning(f"[REAL {token_name}] Free USDT is ${free_usdt:.2f} (< $5) for DCA.")
                                continue
                        except Exception as e:
                            logging.error(f"Error checking balance: {e}")
                            continue
                    else:
                        sim_fee = usdt_to_spend * 0.001
                        tokens_bought = (usdt_to_spend - sim_fee) / price

                    old_tokens = p_state["token_balance"]
                    old_price = p_state["buy_price"]
                    total_tokens = old_tokens + tokens_bought
                    new_avg = ((old_tokens * old_price) + (tokens_bought * real_p)) / total_tokens if total_tokens > 0 else real_p

                    p_state["usdt_balance"] -= usdt_to_spend
                    p_state["token_balance"] = total_tokens
                    p_state["buy_price"] = new_avg
                    p_state["tranches_filled"] = tranches + 1
                    tranches = p_state["tranches_filled"]
                    save_state(state)

                    log_trade(symbol, "BUY", real_p, tokens_bought, usdt_to_spend, mode=mode)
                    logging.info(f"🔵 [{mode} {token_name} {tf}] COMPRA DCA Tramo {tranches}/{max_tranches} a ${real_p:.6f} | Nuevo Promedio: ${new_avg:.6f}")
                    send_telegram(
                        f"🔵 *[{mode} {token_name} {tf}] COMPRA DCA (Tramo {tranches}/{max_tranches})*\n"
                        f"🔹 Inversión: `${usdt_to_spend:.2f} USDT`\n"
                        f"🔹 Precio nuevo tramo: `${real_p:.6f}`\n"
                        f"📊 *Nuevo Precio Promedio:* `${new_avg:.6f}`\n"
                        f"🔹 Reducción de coste: `{((new_avg - old_price)/old_price)*100:+.2f}%`"
                    )
                    profit_pct = ((price - new_avg) / new_avg) * 100.0

            # --- DYNAMIC TRAILING STOP TRACKING (with Hard Profit Floor) ---
            trig = cfg.get("trailing_trigger_pct")
            floor = cfg.get("trailing_floor_pct", 0.8)
            if profit_pct > p_state.get("max_pnl_seen", 0.0):
                p_state["max_pnl_seen"] = profit_pct
                if trig is not None and profit_pct >= trig:
                    new_trailing = max(floor, profit_pct - cfg["trailing_delta_pct"])
                    p_state["trailing_stop_pnl"] = max(p_state.get("trailing_stop_pnl") or 0.0, new_trailing)
                save_state(state)

            # --- EVALUATE EXIT CONDITIONS ---
            exit_reason = None
            trigger_cooldown = False
            hold_h = _hours_held(p_state, now)

            # Rule 0: Safe Transition exit for pre-recalibration legacy positions (+1.0% clean profit)
            if is_legacy:
                if profit_pct >= LEGACY_TP_PCT:
                    exit_reason = f"Salida Transición Legacy (+{profit_pct:.2f}% >= +{LEGACY_TP_PCT:.1f}%)"

            # Rule 1: Fixed Take-Profit milestone
            elif profit_pct >= cfg["take_profit_pct"]:
                exit_reason = f"Target alcanzado (+{profit_pct:.2f}% >= +{cfg['take_profit_pct']}%)"

            # Rule 2: Trailing Stop with Hard Profit Floor & Flash-Dump Defense
            elif p_state.get("trailing_stop_pnl") is not None and profit_pct <= p_state["trailing_stop_pnl"]:
                if profit_pct >= floor:
                    exit_reason = f"Trailing Stop Activado (+{profit_pct:.2f}%, pico fue +{p_state['max_pnl_seen']:.2f}%)"
                else:
                    logging.warning(
                        f"⚠️ [{token_name}] Flash dump debajo del piso de trailing (+{floor:.1f}%): "
                        f"PnL {profit_pct:+.2f}%. Desarmando trailing para evitar venta en mechazo."
                    )
                    p_state["trailing_stop_pnl"] = None
                    save_state(state)

            # Rule 3: Optional RSI Overbought Exit (disabled when rsi_sell is None)
            elif cfg.get("rsi_sell") is not None and rsi >= cfg["rsi_sell"] and profit_pct >= cfg.get("min_rsi_pnl", 1.5):
                exit_reason = f"Sobrecompra Técnica RSI ({rsi:.2f} >= {cfg['rsi_sell']} y PnL +{profit_pct:.2f}%)"

            # Rule 4 & 5: Risk Controls — STRICTLY SKIPPED FOR LEGACY POSITIONS (Safe Transition)
            if exit_reason is None and not is_legacy:
                # Rule 4: Catastrophe SL (-8.0%) confirmed strictly on 1h candle close with full DCA
                dsl = cfg.get("disaster_sl_pct")
                if dsl is not None and tranches >= max_tranches and is_hour_end and profit_pct <= -dsl:
                    exit_reason = f"SL Catástrofe 1h ({profit_pct:+.2f}% <= -{dsl:.1f}% al cierre horario)"
                    trigger_cooldown = True

                # Rule 5: Wick-Proof Time-Stop (36h / 48h)
                tsh = cfg.get("time_stop_hours")
                if exit_reason is None and tsh is not None and hold_h >= tsh:
                    tsm = cfg.get("time_stop_mode", "hard")
                    if tsm == "hard":
                        exit_reason = f"Time-Stop ({hold_h:.1f}h >= {int(tsh)}h | PnL {profit_pct:+.2f}%)"
                        trigger_cooldown = True
                    elif tsm == "loss_only" and profit_pct < 0.5:
                        exit_reason = f"Time-Stop en pérdida ({hold_h:.1f}h >= {int(tsh)}h | PnL {profit_pct:+.2f}%)"
                        trigger_cooldown = True

            if exit_reason:
                tokens_to_sell = p_state["token_balance"]
                real_sell_p = price
                net_usdt = tokens_to_sell * price

                if mode == "REAL":
                    real_sell_p, executed_amt = execute_real_order(exchange, symbol, "SELL", tokens_to_sell, price)
                    if not real_sell_p:
                        logging.error(f"Real sell order failed for {symbol}")
                        continue
                    tokens_to_sell = executed_amt
                    net_usdt = executed_amt * real_sell_p
                else:
                    sim_fee = net_usdt * 0.001
                    net_usdt -= sim_fee

                real_pnl_pct = ((real_sell_p - p_state["buy_price"]) / p_state["buy_price"]) * 100.0 if p_state["buy_price"] > 0 else profit_pct
                pnl_usd = net_usdt - (p_state["buy_price"] * tokens_to_sell)
                p_state["usdt_balance"] += net_usdt
                p_state["token_balance"] = 0.0
                p_state["buy_price"] = 0.0
                p_state["tranches_filled"] = 0
                p_state["max_pnl_seen"] = 0.0
                p_state["trailing_stop_pnl"] = None
                p_state["buy_time"] = None
                p_state["legacy_position"] = False
                p_state["state"] = "WAITING_BUY"
                p_state["realized_pnl_usd"] += pnl_usd
                p_state["trades_count"] += 1
                if trigger_cooldown and cfg.get("cooldown_hours", 0) > 0:
                    cd_dt = now + timedelta(hours=cfg["cooldown_hours"])
                    p_state["cooldown_until"] = cd_dt.strftime("%Y-%m-%d %H:%M:%S")
                else:
                    p_state["cooldown_until"] = None
                save_state(state)

                try:
                    with open(HISTORY_FILE, mode="a", newline="") as hf:
                        hwriter = csv.writer(hf)
                        hwriter.writerow([
                            now.strftime("%Y-%m-%d %H:%M:%S"),
                            symbol, f"{real_sell_p:.8f}", f"{rsi:.2f}", "WAITING_BUY",
                            "0.0000", f"{p_state['usdt_balance']:.2f}"
                        ])
                except Exception:
                    pass

                log_trade(symbol, "SELL", real_sell_p, tokens_to_sell, net_usdt, real_pnl_pct, mode=mode)
                is_win = pnl_usd >= 0
                sell_icon = "💰" if is_win else "🔴"
                sell_title = "VENTA EN GANANCIA" if is_win else "VENTA EN PÉRDIDA"
                pnl_icon = "🟢" if is_win else "🔴"
                cd_line = f"\n⏳ Cooldown hasta: `{p_state['cooldown_until']}`" if p_state["cooldown_until"] else ""
                logging.info(f"{sell_icon} [{mode} {token_name} {tf}] {sell_title} a ${real_sell_p:.6f} | PnL: {real_pnl_pct:+.2f}% | Motivo: {exit_reason}")
                send_telegram(
                    f"{sell_icon} *[{mode} {token_name} {tf}] {sell_title}*\n"
                    f"🔹 Precio de venta: `${real_sell_p:.6f}`\n"
                    f"🔹 Motivo: `{exit_reason}`\n"
                    f"📈 *Rendimiento:* `{real_pnl_pct:+.2f}%` {pnl_icon}\n"
                    f"💵 PnL neto: `{pnl_usd:+.2f} USDT`\n"
                    f"💰 Saldo actual: `${p_state['usdt_balance']:.2f} USDT`{cd_line}"
                )
            else:
                leg_tag = f" [LEGACY TP +{LEGACY_TP_PCT:.1f}%]" if is_legacy else f" [Hold {hold_h:.1f}h/{int(cfg['time_stop_hours'])}h]"
                tr_denom = 3 if is_legacy else max_tranches
                t_info = f" (Tranches: {tranches}/{tr_denom}, Peak: +{p_state.get('max_pnl_seen', 0.0):.1f}%{leg_tag})"
                logging.info(f"[{mode} {token_name} {tf}] ${price:.6f} | RSI: {rsi:.2f} | WAITING_SELL | PnL: {profit_pct:+.2f}%{t_info}")


def sleep_until_next_5m_boundary(offset_sec=8):
    """Sleeps until the next 5-minute clock boundary + offset_sec so closed candles are finalized."""
    now = time.time()
    next_slot = ((int(now) // 300) + 1) * 300 + offset_sec
    wait = max(5.0, next_slot - now)
    time.sleep(wait)


def main():
    logging.info("Starting Multi-Pair Swing Bot v2 (Hybrid 5m/15m Quantitative Recalibration)...")
    send_telegram(
        "🤖 *Bot Multi-Par v2 Iniciado (Motor Recalibrado — Opción D)*\n"
        "☀️ *SOL (`5m`):* RSI<22 | 3T (2,5/5%) | TP +4,5% | Time-Stop 48h (solo pérdida)\n"
        "🟢 *SUI (`15m`):* RSI<24+Rebote | 2T (2,5%) | Trailing +3,5% / TP +7,5% | Time-Stop 36h\n"
        "🐸 *PEPE (`15m`):* RSI<22 | 3T (4/8%) | Trailing +2,5% | Time-Stop 48h\n"
        "🛡️ Filtro tendencia 4h + SL catástrofe 1h (-8%) | Posiciones previas [LEGACY] cierran en +1,0%."
    )

    exchange = ccxt.bitget({
        "apiKey": os.getenv("BITGET_API_KEY"),
        "secret": os.getenv("BITGET_SECRET"),
        "password": os.getenv("BITGET_PASSWORD"),
        "enableRateLimit": True,
    })

    state = load_state()

    # Initial immediate evaluation on startup across all timeframes
    try:
        run_multi_bot_cycle(exchange, state, allowed_timeframes={"5m", "15m"}, is_hour_end=False)
    except Exception as e:
        logging.error(f"Error in initial multi-pair cycle: {e}")

    while True:
        try:
            sleep_until_next_5m_boundary(offset_sec=8)
            # Reload state from disk every cycle so Dashboard reallocations apply live without restart
            state = load_state()
            now = datetime.now()
            allowed = {"5m"}
            if (now.minute % 15) == 0:
                allowed.add("15m")
            is_hour_end = (now.minute == 0)
            run_multi_bot_cycle(exchange, state, allowed_timeframes=allowed, is_hour_end=is_hour_end)
        except Exception as e:
            logging.error(f"Error in multi-pair cycle: {e}")
            time.sleep(60)


if __name__ == "__main__":
    main()
