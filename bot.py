import json
import os
import socket
import time
import requests
import urllib3.util.connection as urllib3_cn
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# Ép dùng IPv4 để tránh lỗi SSL handshake bị ngắt trên GitHub Actions
urllib3_cn.allowed_gai_family = lambda: socket.AF_INET

TOKEN = os.environ["TELEGRAM_TOKEN"]
CHAT_ID = str(os.environ["TELEGRAM_CHAT_ID"])
STATE_FILE = "state.json"
TG_API = f"https://api.telegram.org/bot{TOKEN}"


def build_session():
    session = requests.Session()
    retry = Retry(
        total=3,
        connect=3,
        read=3,
        backoff_factor=1.5,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET", "POST"],
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


SESSION = build_session()


def load_state():
    if not os.path.exists(STATE_FILE):
        return {"last_update_id": 0, "next_id": 1, "zones": []}
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)


def send_tg(text):
    for attempt in range(1, 4):
        try:
            r = SESSION.post(
                f"{TG_API}/sendMessage",
                json={"chat_id": CHAT_ID, "text": text, "parse_mode": "HTML"},
                timeout=20,
            )
            if r.status_code == 200:
                time.sleep(0.3)
                return True
            print(f"[Telegram] HTTP {r.status_code}: {r.text}")
        except requests.RequestException as e:
            print(f"[Telegram] Lỗi gửi tin (lần {attempt}/3): {e}")
        time.sleep(1.5 * attempt)
    return False


def fetch_candles_15m(limit=60):
    """Lấy nến BTC 15m, tự động fallback nếu server GitHub bị chặn IP Binance."""
    # 1. Binance Futures
    try:
        r = SESSION.get(
            "https://fapi.binance.com/fapi/v1/klines",
            params={"symbol": "BTCUSDT", "interval": "15m", "limit": limit},
            timeout=15,
        )
        if r.status_code == 200:
            return [
                {
                    "time": int(k[0]),
                    "open": float(k[1]),
                    "high": float(k[2]),
                    "low": float(k[3]),
                    "close": float(k[4]),
                }
                for k in r.json()
            ]
    except Exception as e:
        print(f"[Market] Binance Futures fallback: {e}")

    # 2. Hyperliquid BTC Perp
    try:
        now_ms = int(time.time() * 1000)
        start_ms = now_ms - limit * 15 * 60 * 1000
        r = SESSION.post(
            "https://api.hyperliquid.xyz/info",
            json={
                "type": "candleSnapshot",
                "req": {
                    "coin": "BTC",
                    "interval": "15m",
                    "startTime": start_ms,
                    "endTime": now_ms,
                },
            },
            timeout=15,
        )
        if r.status_code == 200 and r.json():
            return [
                {
                    "time": int(k["t"]),
                    "open": float(k["o"]),
                    "high": float(k["h"]),
                    "low": float(k["l"]),
                    "close": float(k["c"]),
                }
                for k in r.json()
            ]
    except Exception as e:
        print(f"[Market] Hyperliquid fallback: {e}")

    # 3. Binance Market Data Vision
    r = SESSION.get(
        "https://data-api.binance.vision/api/v3/klines",
        params={"symbol": "BTCUSDT", "interval": "15m", "limit": limit},
        timeout=15,
    )
    r.raise_for_status()
    return [
        {
            "time": int(k[0]),
            "open": float(k[1]),
            "high": float(k[2]),
            "low": float(k[3]),
            "close": float(k[4]),
        }
        for k in r.json()
    ]


def find_swings(candles, n=2):
    """Xác định Swing High / Swing Low trên khung 15m bằng Fractal (n=2)."""
    swing_highs, swing_lows = [], []
    for i in range(n, len(candles) - n):
        window_h = [candles[j]["high"] for j in range(i - n, i + n + 1)]
        window_l = [candles[j]["low"] for j in range(i - n, i + n + 1)]
        if candles[i]["high"] == max(window_h):
            swing_highs.append((i, candles[i]["time"], candles[i]["high"]))
        if candles[i]["low"] == min(window_l):
            swing_lows.append((i, candles[i]["time"], candles[i]["low"]))
    return swing_highs, swing_lows


def format_tf_badge(tf):
    return "🔥🔥 TRÙNG 4H+15M" if "15" in tf.upper() else "🔥 4H"


def process_telegram_commands(state):
    """Đọc các lệnh mới bạn nhắn trên Telegram và cập nhật danh sách vùng."""
    try:
        r = SESSION.get(
            f"{TG_API}/getUpdates",
            params={"offset": state["last_update_id"] + 1, "timeout": 5},
            timeout=20,
        )
        if r.status_code != 200:
            print(f"[Telegram] getUpdates HTTP {r.status_code}: {r.text}")
            return
    except requests.RequestException as e:
        print(f"[Telegram] Lỗi getUpdates: {e}")
        return

    updates = r.json().get("result", [])
    print(f"[Telegram] Nhận {len(updates)} tin nhắn mới.")

    for upd in updates:
        state["last_update_id"] = upd["update_id"]
        msg = upd.get("message") or {}
        if str(msg.get("chat", {}).get("id", "")) != CHAT_ID:
            continue

        text = (msg.get("text") or "").strip()
        if not text.startswith("/"):
            continue

        parts = text.split()
        cmd = parts[0].lower()

        if cmd == "/add":
            if len(parts) < 3:
                send_tg(
                    "⚠️ Sai cú pháp. Ví dụ:\n"
                    "<code>/add short 98200 98800 4h+15m</code>\n"
                    "<code>/add long 94000 94500 4h</code>"
                )
                continue

            side = parts[1].lower()
            if side not in ("short", "long"):
                send_tg("⚠️ Hướng lệnh phải là <b>short</b> hoặc <b>long</b>.")
                continue

            nums = []
            tf = "4H"
            for token in parts[2:]:
                cleaned = token.replace(",", "")
                try:
                    nums.append(float(cleaned))
                except ValueError:
                    tf = token.upper()

            if len(nums) == 1:
                low = round(nums[0] * 0.9985, 1)
                high = round(nums[0] * 1.0015, 1)
            elif len(nums) >= 2:
                low, high = min(nums[0], nums[1]), max(nums[0], nums[1])
            else:
                send_tg("⚠️ Không đọc được mức giá. Vui lòng nhập lại.")
                continue

            zone = {
                "id": state["next_id"],
                "side": side,
                "low": low,
                "high": high,
                "tf": tf,
                "status": "WAITING",
                "swept_at": None,
                "choch_level": None,
            }
            state["next_id"] += 1
            state["zones"].append(zone)

            direction_txt = (
                "Canh đảo chiều SHORT 📉" if side == "short" else "Canh đảo chiều LONG 📈"
            )
            send_tg(
                f"✅ Đã thêm vùng <b>#{zone['id']}</b> [{format_tf_badge(tf)}]\n"
                f"• Vùng giá: <b>{low:,.1f} – {high:,.1f}</b>\n"
                f"• Chiến lược: {direction_txt}"
            )

        elif cmd == "/list":
            if not state["zones"]:
                send_tg("📭 Chưa có vùng Liquidation Zone nào đang canh.")
                continue
            status_map = {
                "WAITING": "⏳ Đang canh quét vùng",
                "SWEPT": "⚡ Đã quét — Chờ CHoCH 15m",
                "CONFIRMED": "✅ Đã xác nhận CHoCH",
            }
            lines = ["📋 <b>DANH SÁCH LIQUIDATION ZONE</b>\n"]
            for z in state["zones"]:
                choch_txt = (
                    f" | Mốc CHoCH: {z['choch_level']:,.1f}" if z["choch_level"] else ""
                )
                lines.append(
                    f"<b>#{z['id']}</b> [{format_tf_badge(z['tf'])}] {z['side'].upper()}\n"
                    f"   Vùng: {z['low']:,.1f} – {z['high']:,.1f}\n"
                    f"   Trạng thái: {status_map.get(z['status'], z['status'])}{choch_txt}"
                )
            send_tg("\n".join(lines))

        elif cmd == "/del" and len(parts) >= 2:
            try:
                zid = int(parts[1])
                before = len(state["zones"])
                state["zones"] = [z for z in state["zones"] if z["id"] != zid]
                if len(state["zones"]) < before:
                    send_tg(f"🗑 Đã xóa vùng <b>#{zid}</b>.")
                else:
                    send_tg(f"⚠️ Không tìm thấy vùng #{zid}.")
            except ValueError:
                send_tg("⚠️ Nhập ID hợp lệ, ví dụ: <code>/del 1</code>")

        elif cmd == "/clear":
            state["zones"] = []
            send_tg("🧹 Đã xóa toàn bộ danh sách Liquidation Zone.")

        elif cmd in ("/start", "/help"):
            send_tg(
                "🤖 <b>BTC Liquidation + 15m CHoCH Bot</b>\n\n"
                "• Thêm vùng: <code>/add short 98200 98800 4h+15m</code>\n"
                "• Thêm vùng: <code>/add long 94000 94500 4h</code>\n"
                "• Xem danh sách: <code>/list</code>\n"
                "• Xóa vùng: <code>/del 1</code> hoặc <code>/clear</code>"
            )


def check_market(state):
    """Quét nến 15m kiểm tra Sweep vùng thanh lý và tín hiệu CHoCH."""
    active_zones = [z for z in state["zones"] if z["status"] in ("WAITING", "SWEPT")]
    if not active_zones:
        return

    candles = fetch_candles_15m(limit=60)
    closed_candles = candles[:-1]
    live_candle = candles[-1]
    last_closed = closed_candles[-1]
    current_price = live_candle["close"]

    swing_highs, swing_lows = find_swings(closed_candles, n=2)

    for z in active_zones:
        badge = format_tf_badge(z["tf"])

        # TẦNG 1: Kiểm tra giá quét vào vùng Liquidation Zone
        if z["status"] == "WAITING":
            swept = False
            sweep_time = live_candle["time"]

            if z["side"] == "short":
                if last_closed["high"] >= z["low"]:
                    swept, sweep_time = True, last_closed["time"]
                elif live_candle["high"] >= z["low"]:
                    swept, sweep_time = True, live_candle["time"]
            else:
                if last_closed["low"] <= z["high"]:
                    swept, sweep_time = True, last_closed["time"]
                elif live_candle["low"] <= z["high"]:
                    swept, sweep_time = True, live_candle["time"]

            if swept:
                z["status"] = "SWEPT"
                z["swept_at"] = sweep_time
                if z["side"] == "short" and swing_lows:
                    z["choch_level"] = swing_lows[-1][2]
                elif z["side"] == "long" and swing_highs:
                    z["choch_level"] = swing_highs[-1][2]

                choch_info = (
                    f"Nến 15m đóng {'dưới' if z['side'] == 'short' else 'trên'} <b>{z['choch_level']:,.1f}</b>"
                    if z["choch_level"]
                    else "Đang chờ hình thành swing 15m"
                )
                send_tg(
                    f"⚡ <b>GIÁ ĐÃ QUÉT LIQUIDATION ZONE #{z['id']}</b>\n"
                    f"• Ưu tiên: <b>{badge}</b>\n"
                    f"• Vùng thanh lý: <b>{z['low']:,.1f} – {z['high']:,.1f}</b>\n"
                    f"• Giá BTC hiện tại: <b>{current_price:,.1f}</b>\n"
                    f"• Hướng canh: <b>Đảo chiều {z['side'].upper()}</b>\n"
                    f"• Chờ xác nhận CHoCH 15m: {choch_info}"
                )

        # TẦNG 2: Đã quét vùng -> Kiểm tra nến 15m đóng cửa tạo CHoCH
        if z["status"] == "SWEPT":
            if z["side"] == "short" and swing_lows:
                latest_sl = swing_lows[-1][2]
                if z["choch_level"] is None or latest_sl > z["choch_level"]:
                    z["choch_level"] = latest_sl

                if (
                    z["choch_level"] is not None
                    and last_closed["time"] >= z["swept_at"]
                    and last_closed["close"] < z["choch_level"]
                ):
                    z["status"] = "CONFIRMED"
                    send_tg(
                        f"🚨 <b>XÁC NHẬN CHoCH 15M — TÍN HIỆU SHORT 📉</b>\n"
                        f"• Vùng #{z['id']} [{badge}]: <b>{z['low']:,.1f} – {z['high']:,.1f}</b>\n"
                        f"• Đã phá vỡ Swing Low 15m: <b>{z['choch_level']:,.1f}</b>\n"
                        f"• Giá đóng nến 15m: <b>{last_closed['close']:,.1f}</b>\n"
                        f"👉 Mở chart kiểm tra cấu trúc và quản lý vốn trước khi vào lệnh."
                    )

            elif z["side"] == "long" and swing_highs:
                latest_sh = swing_highs[-1][2]
                if z["choch_level"] is None or latest_sh < z["choch_level"]:
                    z["choch_level"] = latest_sh

                if (
                    z["choch_level"] is not None
                    and last_closed["time"] >= z["swept_at"]
                    and last_closed["close"] > z["choch_level"]
                ):
                    z["status"] = "CONFIRMED"
                    send_tg(
                        f"🚨 <b>XÁC NHẬN CHoCH 15M — TÍN HIỆU LONG 📈</b>\n"
                        f"• Vùng #{z['id']} [{badge}]: <b>{z['low']:,.1f} – {z['high']:,.1f}</b>\n"
                        f"• Đã phá vỡ Swing High 15m: <b>{z['choch_level']:,.1f}</b>\n"
                        f"• Giá đóng nến 15m: <b>{last_closed['close']:,.1f}</b>\n"
                        f"👉 Mở chart kiểm tra cấu trúc và quản lý vốn trước khi vào lệnh."
                    )


if __name__ == "__main__":
    state = load_state()
    process_telegram_commands(state)
    check_market(state)
    save_state(state)
