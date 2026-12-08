import html
import json
import os
import socket
import time
import requests
import urllib3.util.connection as urllib3_cn
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# Ép dùng IPv4 để tránh lỗi ngắt SSL trên GitHub Actions
urllib3_cn.allowed_gai_family = lambda: socket.AF_INET

TOKEN = os.environ["TELEGRAM_TOKEN"]
CHAT_ID = str(os.environ["TELEGRAM_CHAT_ID"])
STATE_FILE = "state.json"
TG_API = f"https://api.telegram.org/bot{TOKEN}"

# --- CẤU HÌNH NGƯỠNG TỰ HỦY VÙNG & POI (có thể tự chỉnh) ---
LIQ_INVALIDATION_PCT = 0.005   # 0.5% vượt mép ngoài (đóng nến 15m) -> Hủy Liquidation Zone
POI_INVALIDATION_PCT = 0.010   # 1.0% vượt mép ngoài (đóng nến 15m) -> Hủy 4H POI
POI_TOUCH_BUFFER_PCT = 0.002   # Biên chạm ±0.2% quanh mốc giá POI đơn
CONFLUENCE_PCT = 0.015         # Báo hợp lưu nếu vùng Liquidation nằm cách 4H POI <= 1.5%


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


def format_badge(z):
    kind = z.get("kind", "LIQ")
    if kind == "POI":
        return "📍 4H SWING HIGH" if z["side"] == "short" else "📍 4H SWING LOW"
    tf = z.get("tf", "4H").upper()
    return "🔥🔥 TRÙNG 4H+15M" if "15" in tf else "🔥 4H"


def format_price_range(z):
    if z.get("kind") == "POI" and z.get("poi_level") is not None:
        return f"{z['poi_level']:,.1f} (vùng chạm {z['low']:,.1f} – {z['high']:,.1f})"
    return f"{z['low']:,.1f} – {z['high']:,.1f}"


def get_invalidation_level(z):
    kind = z.get("kind", "LIQ")
    pct = POI_INVALIDATION_PCT if kind == "POI" else LIQ_INVALIDATION_PCT
    if z["side"] == "short":
        return round(z["high"] * (1 + pct), 1)
    return round(z["low"] * (1 - pct), 1)


def find_nearby_pois(zone, all_zones):
    """Tìm các mốc 4H POI cùng hướng nằm gần vùng Liquidation Zone để báo hợp lưu."""
    if zone.get("kind", "LIQ") != "LIQ":
        return []
    mid = (zone["low"] + zone["high"]) / 2
    matches = []
    for other in all_zones:
        if other.get("kind") != "POI":
            continue
        if other["status"] == "INVALIDATED" or other["side"] != zone["side"]:
            continue
        ref = other.get("poi_level") or (other["low"] + other["high"]) / 2
        if abs(ref - mid) / mid <= CONFLUENCE_PCT:
            note_txt = f" ({html.escape(other['note'])})" if other.get("note") else ""
            matches.append(f"#{other['id']} {format_badge(other)} tại {ref:,.1f}{note_txt}")
    return matches


def process_telegram_commands(state):
    """Đọc lệnh từ Telegram để thêm/xóa Liquidation Zone và 4H POI."""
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
                    "<code>/add short 48800 49050 4h+15m</code>\n"
                    "<code>/add long 44800 45500 4h</code>"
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
                "kind": "LIQ",
                "side": side,
                "low": low,
                "high": high,
                "tf": tf,
                "note": "",
                "status": "WAITING",
                "swept_at": None,
                "choch_level": None,
            }
            state["next_id"] += 1
            state["zones"].append(zone)

            inv_lv = get_invalidation_level(zone)
            direction_txt = "Canh đảo chiều SHORT 📉" if side == "short" else "Canh đảo chiều LONG 📈"
            send_tg(
                f"✅ Đã thêm Liquidation Zone <b>#{zone['id']}</b> [{format_badge(zone)}]\n"
                f"• Vùng giá: <b>{low:,.1f} – {high:,.1f}</b>\n"
                f"• Chiến lược: {direction_txt}\n"
                f"• Tự hủy nếu nến 15m đóng {'trên' if side == 'short' else 'dưới'}: <b>{inv_lv:,.1f}</b>"
            )

        elif cmd == "/poi":
            if len(parts) < 3:
                send_tg(
                    "⚠️ Sai cú pháp. Ví dụ:\n"
                    "<code>/poi high 55000 4H swing high</code>\n"
                    "<code>/poi low 41580 Weekly</code>"
                )
                continue

            raw_type = parts[1].lower()
            if raw_type in ("high", "sh", "short"):
                side = "short"
            elif raw_type in ("low", "sl", "long"):
                side = "long"
            else:
                send_tg("⚠️ Loại POI phải là <b>high</b> (hoặc sh) / <b>low</b> (hoặc sl).")
                continue

            nums = []
            note_tokens = []
            for token in parts[2:]:
                if not note_tokens and len(nums) < 2:
                    try:
                        nums.append(float(token.replace(",", "")))
                        continue
                    except ValueError:
                        pass
                note_tokens.append(token)

            if not nums:
                send_tg("⚠️ Không đọc được mức giá POI. Vui lòng nhập lại.")
                continue

            note = " ".join(note_tokens).strip()
            if len(nums) == 1:
                poi_level = nums[0]
                low = round(poi_level * (1 - POI_TOUCH_BUFFER_PCT), 1)
                high = round(poi_level * (1 + POI_TOUCH_BUFFER_PCT), 1)
            else:
                low, high = min(nums[0], nums[1]), max(nums[0], nums[1])
                poi_level = None

            zone = {
                "id": state["next_id"],
                "kind": "POI",
                "side": side,
                "poi_level": poi_level,
                "low": low,
                "high": high,
                "tf": "4H",
                "note": note,
                "status": "WAITING",
                "swept_at": None,
                "choch_level": None,
            }
            state["next_id"] += 1
            state["zones"].append(zone)

            inv_lv = get_invalidation_level(zone)
            note_line = f"\n• Ghi chú: <i>{html.escape(note)}</i>" if note else ""
            direction_txt = "Canh phản ứng SHORT 📉" if side == "short" else "Canh phản ứng LONG 📈"
            send_tg(
                f"📍 Đã lưu POI <b>#{zone['id']}</b> [{format_badge(zone)}]\n"
                f"• Mốc giá: <b>{format_price_range(zone)}</b>{note_line}\n"
                f"• Chiến lược: {direction_txt}\n"
                f"• Tự hủy nếu nến 15m đóng {'trên' if side == 'short' else 'dưới'}: <b>{inv_lv:,.1f}</b>"
            )

        elif cmd == "/list":
            if not state["zones"]:
                send_tg("📭 Chưa có Liquidation Zone hoặc 4H POI nào đang lưu.")
                continue

            status_map = {
                "WAITING": "⏳ Đang canh",
                "SWEPT": "⚡ Đã quét — Chờ CHoCH 15m",
                "CONFIRMED": "✅ Đã xác nhận CHoCH",
                "INVALIDATED": "❌ Đã phá vỡ / Hủy vùng",
            }
            liq_zones = [z for z in state["zones"] if z.get("kind", "LIQ") == "LIQ"]
            poi_zones = [z for z in state["zones"] if z.get("kind") == "POI"]

            lines = []
            if liq_zones:
                lines.append("📋 <b>LIQUIDATION ZONES</b>")
                for z in liq_zones:
                    inv_lv = get_invalidation_level(z)
                    choch_txt = f" | CHoCH: {z['choch_level']:,.1f}" if z.get("choch_level") else ""
                    lines.append(
                        f"<b>#{z['id']}</b> [{format_badge(z)}] {z['side'].upper()}\n"
                        f"   Vùng: {z['low']:,.1f} – {z['high']:,.1f} (Hủy: {inv_lv:,.1f})\n"
                        f"   {status_map.get(z['status'], z['status'])}{choch_txt}"
                    )

            if poi_zones:
                if lines:
                    lines.append("")
                lines.append("📍 <b>4H POI (SWING HIGH / LOW)</b>")
                for z in poi_zones:
                    inv_lv = get_invalidation_level(z)
                    note_txt = f" — <i>{html.escape(z['note'])}</i>" if z.get("note") else ""
                    choch_txt = f" | CHoCH: {z['choch_level']:,.1f}" if z.get("choch_level") else ""
                    lines.append(
                        f"<b>#{z['id']}</b> [{format_badge(z)}]{note_txt}\n"
                        f"   Mốc: {format_price_range(z)} (Hủy: {inv_lv:,.1f})\n"
                        f"   {status_map.get(z['status'], z['status'])}{choch_txt}"
                    )

            send_tg("\n".join(lines))

        elif cmd == "/del" and len(parts) >= 2:
            try:
                zid = int(parts[1])
                before = len(state["zones"])
                state["zones"] = [z for z in state["zones"] if z["id"] != zid]
                if len(state["zones"]) < before:
                    send_tg(f"🗑 Đã xóa mục <b>#{zid}</b>.")
                else:
                    send_tg(f"⚠️ Không tìm thấy mục #{zid}.")
            except ValueError:
                send_tg("⚠️ Nhập ID hợp lệ, ví dụ: <code>/del 1</code>")

        elif cmd == "/clear":
            target = parts[1].lower() if len(parts) >= 2 else "all"
            if target == "liq":
                state["zones"] = [z for z in state["zones"] if z.get("kind") == "POI"]
                send_tg("🧹 Đã xóa toàn bộ Liquidation Zone (giữ lại các mốc 4H POI).")
            elif target == "poi":
                state["zones"] = [z for z in state["zones"] if z.get("kind", "LIQ") == "LIQ"]
                send_tg("🧹 Đã xóa toàn bộ 4H POI (giữ lại các Liquidation Zone).")
            else:
                state["zones"] = []
                send_tg("🧹 Đã xóa toàn bộ Liquidation Zone và 4H POI.")

        elif cmd in ("/start", "/help"):
            send_tg(
                "🤖 <b>BTC Liquidation + 4H POI + 15m CHoCH Bot</b>\n\n"
                "• Thêm Liq Zone: <code>/add short 48800 49050 4h+15m</code>\n"
                "• Lưu 4H Swing High: <code>/poi high 55000 ghi chú</code>\n"
                "• Lưu 4H Swing Low: <code>/poi low 41580 Weekly</code>\n"
                "• Xem danh sách: <code>/list</code>\n"
                "• Xóa 1 mục: <code>/del 1</code>\n"
                "• Xóa nhanh: <code>/clear liq</code> | <code>/clear poi</code> | <code>/clear</code>"
            )


def check_market(state):
    """Quét nến 15m kiểm tra Auto-Invalidation, Sweep và tín hiệu CHoCH."""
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
        kind = z.get("kind", "LIQ")
        badge = format_badge(z)
        inv_lv = get_invalidation_level(z)
        label = "4H POI" if kind == "POI" else "LIQUIDATION ZONE"
        note_line = f"\n• Ghi chú: <i>{html.escape(z['note'])}</i>" if z.get("note") else ""

        # KIỂM TRA HỦY VÙNG (AUTO-INVALIDATION) TRÊN NẾN 15M ĐÃ ĐÓNG
        invalidated = (
            (z["side"] == "short" and last_closed["close"] > inv_lv)
            or (z["side"] == "long" and last_closed["close"] < inv_lv)
        )
        if invalidated:
            z["status"] = "INVALIDATED"
            send_tg(
                f"❌ <b>ĐÃ PHÁ VỠ & TỰ HỦY {label} #{z['id']}</b>\n"
                f"• Phân loại: <b>{badge}</b>{note_line}\n"
                f"• Vùng đã đặt: <b>{format_price_range(z)}</b>\n"
                f"• Ngưỡng hủy: <b>{inv_lv:,.1f}</b> | Nến 15m đóng: <b>{last_closed['close']:,.1f}</b>\n"
                f"👉 Bot đã ngừng canh kèo này."
            )
            continue

        # TẦNG 1: Kiểm tra giá quét vào vùng Liquidation Zone hoặc 4H POI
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
                pois = find_nearby_pois(z, state["zones"])
                poi_line = f"\n• 🎯 Hợp lưu gần POI: {', '.join(pois)}" if pois else ""

                send_tg(
                    f"⚡ <b>GIÁ ĐÃ CHẠM {label} #{z['id']}</b>\n"
                    f"• Phân loại: <b>{badge}</b>{note_line}\n"
                    f"• Vùng canh: <b>{format_price_range(z)}</b>{poi_line}\n"
                    f"• Giá BTC hiện tại: <b>{current_price:,.1f}</b>\n"
                    f"• Hướng canh: <b>Đảo chiều {z['side'].upper()}</b>\n"
                    f"• Chờ CHoCH 15m: {choch_info}\n"
                    f"• Tự hủy nếu đóng 15m {'trên' if z['side'] == 'short' else 'dưới'}: <b>{inv_lv:,.1f}</b>"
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
                    pois = find_nearby_pois(z, state["zones"])
                    poi_line = f"\n• 🎯 Hợp lưu gần POI: {', '.join(pois)}" if pois else ""
                    send_tg(
                        f"🚨 <b>XÁC NHẬN CHoCH 15M — TÍN HIỆU SHORT 📉</b>\n"
                        f"• Nguồn: <b>{label} #{z['id']}</b> [{badge}]{note_line}\n"
                        f"• Vùng canh: <b>{format_price_range(z)}</b>{poi_line}\n"
                        f"• Phá vỡ Swing Low 15m: <b>{z['choch_level']:,.1f}</b>\n"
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
                    pois = find_nearby_pois(z, state["zones"])
                    poi_line = f"\n• 🎯 Hợp lưu gần POI: {', '.join(pois)}" if pois else ""
                    send_tg(
                        f"🚨 <b>XÁC NHẬN CHoCH 15M — TÍN HIỆU LONG 📈</b>\n"
                        f"• Nguồn: <b>{label} #{z['id']}</b> [{badge}]{note_line}\n"
                        f"• Vùng canh: <b>{format_price_range(z)}</b>{poi_line}\n"
                        f"• Phá vỡ Swing High 15m: <b>{z['choch_level']:,.1f}</b>\n"
                        f"• Giá đóng nến 15m: <b>{last_closed['close']:,.1f}</b>\n"
                        f"👉 Mở chart kiểm tra cấu trúc và quản lý vốn trước khi vào lệnh."
                    )


if __name__ == "__main__":
    state = load_state()
    process_telegram_commands(state)
    check_market(state)
    save_state(state)
