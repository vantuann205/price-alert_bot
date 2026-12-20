#!/usr/bin/env python3

import json
import random
import string
import requests
import time
import schedule
import threading
import asyncio
import sys
from decimal import Decimal, ROUND_FLOOR
from datetime import datetime, timezone, timedelta
from websocket import create_connection
from telegram import Bot, Update
from telegram.ext import Application, CommandHandler, ContextTypes
from http.server import HTTPServer, BaseHTTPRequestHandler
import os

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
CHAT_ID_RAW = os.environ.get("CHAT_ID", "").strip()
if not BOT_TOKEN or not CHAT_ID_RAW:
    raise RuntimeError("Set BOT_TOKEN and CHAT_ID environment variables")
try:
    CHAT_ID = int(CHAT_ID_RAW)
except ValueError as exc:
    raise RuntimeError("CHAT_ID must be numeric") from exc

SYMBOLS = {
    "BTC": {"step": 1000},
    "ETH": {"step": 100},
}
CHECK_INTERVAL = 30
CANDLE_CHECK_INTERVAL = 60
TV_SOCKET = "wss://data.tradingview.com/socket.io/websocket"
TV_SYMBOLS = {
    "BTC": "BINANCE:BTCUSDT",
}
TIMEFRAMES = {
    "1h": {"tv": "60", "seconds": 3600},
    "4h": {"tv": "240", "seconds": 14400},
    "1d": {"tv": "1D", "seconds": 86400},
}

# Global state
bot = Bot(token=BOT_TOKEN)
price_state = {}
candle_state = {}
price_check_lock = threading.Lock()
candle_check_lock = threading.Lock()
is_running = True
application = None


class HealthHandler(BaseHTTPRequestHandler):
    """Simple HTTP handler for health checks"""
    def do_GET(self):
        if self.path == '/health':
            self.send_response(200)
            self.send_header('Content-type', 'text/plain')
            self.end_headers()
            self.wfile.write(b'OK - Bot is running')
        elif self.path == '/':
            self.send_response(200)
            self.send_header('Content-type', 'text/html')
            self.end_headers()
            status = "Running" if is_running else "Stopped"
            current_time = get_utc7_time()
            prices = []
            for symbol in SYMBOLS:
                price = get_crypto_price(symbol)
                prices.append(f"{symbol}: ${price:,.2f}" if price else f"{symbol}: Loading...")
            html = f"""
            <html>
            <head><title>Crypto Alert Bot</title></head>
            <body>
                <h1>🤖 Crypto Price Alert Bot</h1>
                <p><strong>Status:</strong> {status}</p>
                <p><strong>Time (UTC+7):</strong> {current_time}</p>
                <p><strong>Current Prices:</strong> {' | '.join(prices)}</p>
                <p><strong>Alert Settings:</strong> BTC $1,000 | ETH $100</p>
            </body>
            </html>
            """
            self.wfile.write(html.encode())
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format, *args):
        # Suppress HTTP server logs
        pass


def run_http_server():
    """Run HTTP server for health checks"""
    port = int(os.environ.get('PORT', 10000))
    server = HTTPServer(('0.0.0.0', port), HealthHandler)
    print(f"🌐 HTTP server started on port {port}")
    server.serve_forever()


def get_crypto_price(symbol):
    try:
        url = f"https://api.coinbase.com/v2/prices/{symbol}-USD/spot"
        response = requests.get(url, timeout=10)
        response.raise_for_status()
        data = response.json()
        return float(data["data"]["amount"])
    except Exception as e:
        print(f"Loi lay gia {symbol}: {e}")
        return None


def get_utc7_time():
    utc7 = timezone(timedelta(hours=7))
    return datetime.now(utc7).strftime('%d/%m/%Y %H:%M:%S')


async def send_telegram_message_async(message):
    return send_telegram_message(message)


async def verify_telegram_delivery():
    if not await send_telegram_message_async(
        "🤖 Bot đã online.\nĐang theo dõi giá BTC, ETH và nến nhấn chìm BTC."
    ):
        raise RuntimeError("Telegram delivery check failed: verify CHAT_ID and send /start to the bot")
    print("✅ Telegram alert delivery verified")


def send_telegram_message(message):
    """Send one alert through Telegram's HTTP API."""
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            json={"chat_id": CHAT_ID, "text": message},
            timeout=15,
        )
        data = response.json()
        if response.ok and data.get("ok"):
            return True
        print(f"Lỗi gửi tin nhắn Telegram: {data.get('description', response.status_code)}")
    except Exception as e:
        print(f"Lỗi gửi tin nhắn Telegram: {e}")
    return False


def format_price(price, step=None):
    decimals = 4 if step is not None and step < 1 else 2
    return f"{float(price):,.{decimals}f}"


def format_level(level, step):
    """Format an absolute alert level without noisy trailing decimals."""
    decimals = 2 if step < 1 else 0
    return f"{float(level):,.{decimals}f}"


def price_index(step, price):
    """Return the absolute step bucket containing price."""
    step_decimal = Decimal(str(step))
    price_decimal = Decimal(str(price))
    return int((price_decimal / step_decimal).to_integral_value(rounding=ROUND_FLOOR))


def build_alert_messages(
    symbol,
    step,
    previous_price,
    current_price,
    previous_direction=None,
    previous_is_alert=False,
):
    step_decimal = Decimal(str(step))
    previous_decimal = Decimal(str(previous_price))
    current_decimal = Decimal(str(current_price))
    previous_index = price_index(step, previous_price)
    current_index = price_index(step, current_price)
    alerts = []

    if current_decimal > previous_decimal:
        # Do not alert when arriving exactly on a level. Alert when leaving
        # an exact level upward, unless that level was already sent.
        start_index = previous_index + 1
        if previous_decimal == step_decimal * previous_index and (
            not previous_is_alert or previous_direction != "up"
        ):
            start_index = previous_index
        end_index = current_index - 1 if current_decimal == step_decimal * current_index else current_index
        step_values = range(start_index, end_index + 1)
        direction = f"🟢 {symbol} đã vượt qua mốc"
    elif current_decimal < previous_decimal:
        # Do not alert when arriving exactly on a level. Alert when leaving
        # an exact level downward, unless that level was already sent.
        start_index = (
            previous_index - 1
            if previous_is_alert and previous_direction == "down"
            else previous_index
        )
        lowest_index = current_index + 1
        step_values = range(start_index, lowest_index - 1, -1)
        direction = f"🔴 {symbol} đã giảm dưới mốc"
    else:
        return alerts

    for step_value in step_values:
        level = step_decimal * step_value
        alerts.append({
            "level": float(level),
            "message": (
                f"{direction} ${format_level(level, step)}!\n"
                f"💰 Giá hiện tại: ${format_price(current_decimal, step)}\n"
                f"🕐 {get_utc7_time()}"
            ),
        })

    return alerts


def _tv_session(prefix):
    suffix = "".join(random.choice(string.ascii_lowercase) for _ in range(12))
    return f"{prefix}_{suffix}"


def _pack_tv(payload):
    return f"~m~{len(payload)}~m~{payload}"


def _send_tv(ws, method, params):
    message = json.dumps({"m": method, "p": params}, separators=(",", ":"))
    ws.send(_pack_tv(message))


def _unpack_tv(raw):
    messages = []
    index = 0
    while raw.startswith("~m~", index):
        index += 3
        marker = raw.find("~m~", index)
        if marker < 0:
            break
        length = int(raw[index:marker])
        index = marker + 3
        messages.append(raw[index:index + length])
        index += length
    return messages


def _parse_tv_bars(payload):
    """Return closed OHLC bars, oldest first. The newest bar is still forming."""
    bars = []
    for item in payload.get("s", []):
        value = item.get("v") or []
        if len(value) < 5:
            continue
        bars.append({
            "time": int(value[0]),
            "open": float(value[1]),
            "high": float(value[2]),
            "low": float(value[3]),
            "close": float(value[4]),
        })
    if bars:
        bars = bars[:-1]
    return bars


def _fetch_one_series(tv_symbol, resolution, timeout):
    """One public chart socket allows a single series."""
    ws = create_connection(
        TV_SOCKET,
        timeout=timeout,
        header={"Origin": "https://www.tradingview.com"},
    )
    try:
        ws.recv()
        chart_session = _tv_session("cs")
        _send_tv(ws, "set_auth_token", ["unauthorized_user_token"])
        _send_tv(ws, "chart_create_session", [chart_session, ""])
        resolve = json.dumps({
            "symbol": tv_symbol,
            "adjustment": "splits",
            "session": "regular",
        }, separators=(",", ":"))
        _send_tv(ws, "resolve_symbol", [chart_session, "sym_0", f"={resolve}"])
        _send_tv(ws, "create_series", [chart_session, "sds_0", "s1", "sym_0", resolution, 12])
        deadline = time.time() + timeout
        while time.time() < deadline:
            raw = ws.recv()
            if not raw:
                continue
            for message in _unpack_tv(raw):
                if message.startswith("~h~"):
                    ws.send(_pack_tv(message))
                    continue
                try:
                    data = json.loads(message)
                except json.JSONDecodeError:
                    continue
                if data.get("m") in {"symbol_error", "series_error", "critical_error"}:
                    raise RuntimeError(f"TradingView {tv_symbol} {resolution}: {data.get('p')}")
                if data.get("m") != "timescale_update":
                    continue
                payload = data.get("p", [{}, {}])[1].get("sds_0")
                if payload:
                    return _parse_tv_bars(payload)
        raise TimeoutError(f"TradingView timeout for {tv_symbol} {resolution}")
    finally:
        ws.close()


def fetch_closed_candles(timeout=20):
    """Load recent closed candles from TradingView's public chart socket."""
    candles = {}
    errors = []
    for symbol, tv_symbol in TV_SYMBOLS.items():
        for label, config in TIMEFRAMES.items():
            try:
                candles[(symbol, label)] = _fetch_one_series(tv_symbol, config["tv"], timeout)
            except Exception as exc:
                errors.append(f"{symbol} {label}: {exc}")
    if errors and not candles:
        raise RuntimeError("; ".join(errors))
    for error in errors:
        print(f"⚠️ {error}")
    return candles


def detect_engulfing(first, second, third):
    """Classify a three-candle engulfing pattern.

    Two closed candles in one direction, then a third closed candle that
    reverses and covers the body of the second candle. Strong means the
    close also clears both previous candles. Weak means it only clears
    the second candle.
    """
    def direction(candle):
        if candle["close"] > candle["open"]:
            return "up"
        if candle["close"] < candle["open"]:
            return "down"
        return "flat"

    first_dir = direction(first)
    second_dir = direction(second)
    third_dir = direction(third)
    if first_dir == "down" and second_dir == "down" and third_dir == "up":
        covers_body = third["open"] <= second["close"] and third["close"] >= second["open"]
        clears_second = third["close"] > second["high"]
        clears_both = clears_second and third["close"] > first["high"]
        side = "bullish"
        name = "Bullish Engulfing"
        icon = "🟢"
    elif first_dir == "up" and second_dir == "up" and third_dir == "down":
        covers_body = third["open"] >= second["close"] and third["close"] <= second["open"]
        clears_second = third["close"] < second["low"]
        clears_both = clears_second and third["close"] < first["low"]
        side = "bearish"
        name = "Bearish Engulfing"
        icon = "🔴"
    else:
        return None
    if not covers_body or not clears_second:
        return None
    return {
        "icon": icon,
        "name": name,
        "side": side,
        "strength": "Strong" if clears_both else "Weak",
    }


def format_engulfing_message(symbol, pattern, timeframe, candle):
    tz = timezone(timedelta(hours=7))
    open_at = datetime.fromtimestamp(candle["time"], tz)
    close_at = datetime.fromtimestamp(
        candle["time"] + TIMEFRAMES[timeframe]["seconds"],
        tz,
    )
    return (
        f"{pattern['icon']} ({pattern['strength']}) {symbol} mô hình nến {pattern['name']}\n"
        f"Khung: {timeframe}\n"
        f"Nến: {open_at.strftime('%H:%M')}–{close_at.strftime('%H:%M')}\n"
        f"💰 Giá đóng: ${candle['close']:,.2f}\n"
        f"🕐 {close_at.strftime('%d/%m/%Y %H:%M:%S')}"
    )


def check_candles_and_alert():
    with candle_check_lock:
        try:
            candles = fetch_closed_candles()
        except Exception as exc:
            print(f"⚠️ Không lấy được nến TradingView: {exc}")
            return

        for (symbol, timeframe), closed in candles.items():
            if not closed:
                continue
            key = (symbol, timeframe)
            latest_time = closed[-1]["time"]
            state = candle_state.get(key)
            if state is None:
                candle_state[key] = {"last_time": latest_time}
                print(f"📌 Ghi nhận nến {symbol} {timeframe}, chưa gửi mô hình cũ")
                continue

            for index, candle in enumerate(closed):
                if candle["time"] <= state["last_time"]:
                    continue
                pattern = None
                if index >= 2:
                    pattern = detect_engulfing(closed[index - 2], closed[index - 1], candle)
                if pattern is None:
                    state["last_time"] = candle["time"]
                    continue
                message = format_engulfing_message(symbol, pattern, timeframe, candle)
                if not send_telegram_message(message):
                    print(f"⚠️ Không gửi được nến {symbol} {timeframe}; sẽ gửi lại đúng nến này")
                    return
                state["last_time"] = candle["time"]
                print(f"✅ Đã báo {pattern['strength']} {symbol} {timeframe}")


def check_price_and_alert():
    with price_check_lock:
        for symbol, config in SYMBOLS.items():
            price = get_crypto_price(symbol)
            if price is None:
                continue

            current_price = float(price)
            print(f"[{time.strftime('%H:%M:%S')}] Giá {symbol}: ${format_price(current_price, config['step'])}")

            state = price_state.get(symbol)
            if state is None:
                price_state[symbol] = {
                    "previous": current_price,
                    "direction": None,
                }
                print(f"📌 Giá khởi tạo {symbol}: ${format_price(current_price, config['step'])}")
                continue

            movement = (
                "up" if current_price > state["previous"]
                else "down" if current_price < state["previous"]
                else state.get("direction")
            )
            alerts = build_alert_messages(
                symbol,
                config["step"],
                state["previous"],
                current_price,
                state.get("direction"),
                state.get("previous_is_alert", False),
            )
            for alert in alerts:
                if not send_telegram_message(alert["message"]):
                    print(f"⚠️ Không gửi được thông báo {symbol}; sẽ thử lại mốc chưa gửi")
                    break
                state["previous"] = alert["level"]
                state["direction"] = movement
                state["previous_is_alert"] = True
                print(f"✅ Đã thông báo {symbol}: ${format_price(alert['level'], config['step'])}")
            else:
                state["previous"] = current_price
                state["direction"] = movement
                state["previous_is_alert"] = False


async def price_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    prices = {}
    for symbol in SYMBOLS:
        price = get_crypto_price(symbol)
        if price is None:
            await update.message.reply_text(f"❌ Khong lay duoc gia {symbol}!")
            return
        prices[symbol] = price

    lines = [
        f"💰 Gia {symbol} hien tai: ${format_price(price, SYMBOLS[symbol]['step'])}"
        for symbol, price in prices.items()
    ]
    lines.append(f"🕐 Thoi gian (UTC+7): {get_utc7_time()}")
    await update.message.reply_text("\n".join(lines))


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = "🤖 Bot cảnh báo giá crypto\n\n📋 Lệnh có sẵn:\n/price - Xem giá BTC và ETH\n\n🔔 Mốc tuyệt đối: BTC mỗi $1,000 | ETH mỗi $100\n🕯️ Nến nhấn chìm: chỉ BTC, khung 1h, 4h, 1d\n📌 Chỉ báo khi giá vượt qua hoặc giảm xuống dưới mốc số tròn."
    await update.message.reply_text(message)


def price_monitoring():
    """Price monitoring loop running in separate thread"""
    print("🚀 Starting price monitoring...")
    print("📊 Alert steps: BTC $1,000 | ETH $100")
    print(f"⏱️  Check interval: {CHECK_INTERVAL} seconds\n")

    check_price_and_alert()
    schedule.every(CHECK_INTERVAL).seconds.do(check_price_and_alert)
    check_candles_and_alert()
    schedule.every(CANDLE_CHECK_INTERVAL).seconds.do(check_candles_and_alert)
    print("🕯️  Engulfing scan: BTC trên TradingView 1h, 4h, 1d sau khi nến đóng")

    # Self-ping to keep alive (every 10 minutes)
    def self_ping():
        try:
            base_url = os.environ.get('RENDER_EXTERNAL_URL')
            if not base_url:
                return
            url = f"{base_url}/health"
            requests.get(url, timeout=5)
            print(f"[{time.strftime('%H:%M:%S')}] 🏓 Keep-alive ping sent to {url}")
        except Exception as e:
            print(f"[{time.strftime('%H:%M:%S')}] ⚠️ Keep-alive ping failed: {e}")

    schedule.every(10).minutes.do(self_ping)

    while is_running:
        try:
            schedule.run_pending()
            time.sleep(1)
        except Exception as e:
            print(f"⚠️  Monitoring error (will retry): {e}")
            time.sleep(5)


async def run_bot_polling():
    """Main async bot runner with polling"""
    global application

    print("🧹 Cleaning up old bot updates...")
    try:
        # Get all pending updates to clear offset - this forces Telegram to forget old connections
        updates = await bot.get_updates(offset=-1, allowed_updates=Update.ALL_TYPES, timeout=1)
        if updates:
            print(f"   Cleared {len(updates)} old updates")
    except Exception as e:
        print(f"   (cleanup note: {type(e).__name__})")

    application = Application.builder().token(BOT_TOKEN).build()

    # Add command handlers
    application.add_handler(CommandHandler("price", price_command))
    application.add_handler(CommandHandler("start", start_command))

    print("🤖 Initializing bot...")
    await application.initialize()
    await application.start()
    await verify_telegram_delivery()

    monitoring_thread = threading.Thread(target=price_monitoring, daemon=True)
    monitoring_thread.start()
    print("✅ Monitoring thread started")

    print("⏳ Waiting for old connections to fully timeout (15 seconds)...")
    await asyncio.sleep(15)  # CRITICAL: give old instances maximum time to die

    print("🤖 Starting polling (only one instance allowed)...")
    print("⚠️  Make sure NO other bot instances are running!")

    max_retries = 5
    retry_count = 0

    while retry_count < max_retries and is_running:
        try:
            # Start polling with aggressive cleanup settings
            await application.updater.start_polling(
                allowed_updates=Update.ALL_TYPES,
                drop_pending_updates=True,
                poll_interval=1.0,
                timeout=15
            )
            print("✅ Polling started successfully")

            # Keep polling until shutdown
            while is_running:
                await asyncio.sleep(1)

        except Exception as e:
            error_str = str(e)
            if "Conflict" in error_str and retry_count < max_retries - 1:
                retry_count += 1
                print(f"\n⚠️  Conflict detected (attempt {retry_count}/{max_retries})")
                print(f"   Old instance still running - waiting 20 seconds for forced disconnect...")

                # Stop current polling
                try:
                    await application.updater.stop()
                    print("   Stopped current polling")
                except Exception as stop_err:
                    print(f"   (stop error: {type(stop_err).__name__})")

                # Wait for Telegram server to timeout old connection (30 seconds)
                await asyncio.sleep(20)

                # Reset offset to clear connection state
                try:
                    await bot.get_updates(offset=-1, timeout=1)
                    print("   Reset connection state")
                except:
                    pass

                # Reinitialize application
                try:
                    await application.start()
                    print("   Reinitializing bot for retry...")
                except Exception as init_err:
                    print(f"   (init error: {type(init_err).__name__})")
            else:
                print(f"\n❌ Fatal error: {error_str}")
                raise

    # Cleanup
    try:
        await application.updater.stop()
        await application.stop()
        await application.shutdown()
    except:
        pass


def signal_handler(sig, frame):
    """Handle shutdown signals"""
    print("\n🛑 Nhan tin hieu tat bot...")
    global is_running
    is_running = False
    sys.exit(0)


def main():
    """Main entry point"""
    global is_running

    print("\n" + "="*60)
    print("🚀 Crypto Price Alert Bot Starting...")
    print("="*60)

    # Set up signal handlers
    import signal
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    print("\n🧹 Step 1: Cleaning up any old bot instances...")
    print("   (waiting 3 seconds for Render cleanup)")
    time.sleep(3)

    # Start HTTP server thread
    print("\n🌐 Step 2: Starting HTTP server for health checks...")
    http_thread = threading.Thread(target=run_http_server, daemon=True)
    http_thread.start()
    print("✅ HTTP server started")

    print("\n🤖 Step 3: Starting Telegram bot polling...")
    try:
        # Run the async bot
        asyncio.run(run_bot_polling())
    except KeyboardInterrupt:
        print("\n🛑 Bot stopped by user")
    except Exception as e:
        print(f"\n❌ Bot error: {e}")
        import traceback
        traceback.print_exc()
    finally:
        is_running = False
        print("\n👋 Bot shutdown complete")
        print("="*60)


if __name__ == '__main__':
    main()
