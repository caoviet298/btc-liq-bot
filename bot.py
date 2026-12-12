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

# --- CẤU HÌNH NGƯỠNG TỰ HỦY VÙNG & POI ---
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


def cleanup_finished_liq_zones(state):
    """Tự động xóa các Liquidation Zone đã xác nhận CHoCH hoặc đã phá vỡ/hủy vùng."""
    state["zones"] = [
        z for z in state["zones"]
        if not (
            z.get("kind", "LIQ") == "LIQ"
            and z.get("status") in ("CONFIRMED", "INVALIDATED")
        )
    ]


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


def fetch_candles_15m(limit=120):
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
    """Xác định Swing High / Swing Low ban đầu trên khung 15m bằng Fractal (n=2)."""
    swing_highs, swing_lows = [], []
    for i in range(n, len(candles) - n):
        window_h = [candles[j]["high"] for j in range(i - n, i + n + 1)]
        window_l = [candles[j]["low"] for j in range(i - n, i + n + 1)]
        if candles[i]["high"] == max(window_h):
            swing_highs.append((i, candles[i]["time"], candles[i]["high"]))
        if candles[i]["low"] == min(window_l):
            swing_lows.append((i, candles[i]["time"], candles[i]["low"]))
    return swing_highs, swing_lows


def find_pullback_lows(candles, start_idx, end_idx):
    """Tìm đáy hồi 3 nến chặt nằm giữa đỉnh cũ và đỉnh mới."""
    lows = []
    for k in range(max(1, start_idx + 1), min(len(candles) - 1, end_idx)):
        l_prev = candles[k - 1]["low"]
        l_curr = candles[k]["low"]
        l_next = candles[k + 1]["low"]
        if l_curr <= l_prev and l_curr <= l_next and (l_curr < l_prev or l_curr < l_next):
            lows.append(l_curr)
    return lows


def find_pullback_highs(candles, start_idx, end_idx):
    """Tìm đỉnh hồi 3 nến chặt nằm giữa đáy cũ và đáy mới."""
    highs = []
    for k in range(max(1, start_idx + 1), min(len(candles) - 1, end_idx)):
        h_prev = candles[k - 1]["high"]
        h_curr = candles[k]["high"]
        h_next = candles[k + 1]["high"]
        if h_curr >= h_prev and h_curr >= h_next and (h_curr > h_prev or h_curr > h_next):
            highs.append(h_curr)
    return highs


def update_smc_structure(z, closed_candles, live_candle):
    """
    Cập nhật mốc CHoCH theo chuẩn SMC với điều kiện đảo chiều 3 nến chặt:
    - SHORT: Chỉ dời CHoCH lên đáy hồi 3 nến chặt sau khi có đỉnh 15m mới.
    - LONG: Chỉ dời CHoCH xuống đỉnh hồi 3 nến chặt sau khi có đáy 15m mới.
    """
    old_choch = z.get("choch_level")
    side = z["side"]

    if z.get("ref_extreme") is None or z.get("ref_extreme_time") is None:
        swept_at = z.get("swept_at") or 0
        start_candles = [c for c in closed_candles if c["time"] >= swept_at]
        if start_candles:
            first_c = start_candles[0]
            z["ref_extreme"] = first_c["high"] if side == "short" else first_c["low"]
            z["ref_extreme_time"] = first_c["time"]
        else:
            z["ref_extreme"] = live_candle["high"] if side == "short" else live_candle["low"]
            z["ref_extreme_time"] = live_candle["time"]
            return False, old_choch

    if z["ref_extreme_time"] > closed_candles[-1]["time"]:
        return False, old_choch

    time_to_idx = {c["time"]: i for i, c in enumerate(closed_candles)}
    ref_idx = time_to_idx.get(z["ref_extreme_time"], -1)
    start_scan = 0 if ref_idx == -1 else ref_idx

    for i in range(start_scan, len(closed_candles)):
        c = closed_candles[i]

        if c["time"] == z["ref_extreme_time"]:
            if side == "short" and c["high"] > z["ref_extreme"]:
                z["ref_extreme"] = c["high"]
            elif side == "long" and c["low"] < z["ref_extreme"]:
                z["ref_extreme"] = c["low"]
            ref_idx = i
            continue

        if c["time"] < z["ref_extreme_time"]:
            continue

        if side == "short" and c["high"] > z["ref_extreme"]:
            pullbacks = find_pullback_lows(closed_candles, ref_idx, i)
            if pullbacks:
                new_pb = min(pullbacks)
                if z.get("choch_level") is None or new_pb > z["choch_level"]:
                    z["choch_level"] = new_pb
            z["ref_extreme"] = c["high"]
            z["ref_extreme_time"] = c["time"]
            ref_idx = i

        elif side == "long" and c["low"] < z["ref_extreme"]:
            pullbacks = find_pullback_highs(closed_candles, ref_idx, i)
            if pullbacks:
                new_pb = max(pullbacks)
                if z.get("choch_level") is None or new_pb < z["choch_level"]:
                    z["choch_level"] = new_pb
            z["ref_extreme"] = c["low"]
            z["ref_extreme_time"] = c["time"]
            ref_idx = i

    changed = z.get("choch_level") != old_choch and z.get("choch_level") is not None
    return changed, old_choch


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
                    "<code>/add short 48800 50000 4h+15m</code>\n"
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
                "ref_extreme": None,
                "ref_extreme_time": None,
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
                    "<code>/poi high 55029.4</code>\n"
                    "<code>/poi low 41689.5</code>"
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
                "ref_extreme": None,
                "ref_extreme_time": None,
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

        elif cmd == "/choch":
            if len(parts) < 3:
                send_tg("⚠️ Sai cú pháp. Ví dụ: <code>/choch 6 49460.9</code>")
                continue
            try:
                zid = int(parts[1])
                new_lv = float(parts[2].replace(",", ""))
                target = next((z for z in state["zones"] if z["id"] == zid), None)
                if not target:
                    send_tg(f"⚠️ Không tìm thấy mục #{zid}.")
                else:
                    old_lv = target.get("choch_level")
                    target["choch_level"] = new_lv
                    old_txt = f"{old_lv:,.1f}" if old_lv is not None else "Chưa có"
                    send_tg(f"✏️ Đã chỉnh tay mốc CHoCH mục <b>#{zid}</b>: <b>{old_txt} ➔ {new_lv:,.1f}</b>")
            except ValueError:
                send_tg("⚠️ Nhập ID và mức giá hợp lệ, ví dụ: <code>/choch 6 49460.9</code>")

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

            def format_extra(z):
                parts_txt = []
                if z["status"] == "SWEPT" and z.get("ref_extreme") is not None:
                    ext_label = "Đỉnh 15m" if z["side"] == "short" else "Đáy 15m"
                    parts_txt.append(f"{ext_label}: {z['ref_extreme']:,.1f}")
                if z.get("choch_level") is not None:
                    parts_txt.append(f"CHoCH: {z['choch_level']:,.1f}")
                return (" | " + " | ".join(parts_txt)) if parts_txt else ""

            lines = []
            if liq_zones:
                lines.append("📋 <b>LIQUIDATION ZONES</b>")
                for z in liq_zones:
                    inv_lv = get_invalidation_level(z)
                    lines.append(
                        f"<b>#{z['id']}</b> [{format_badge(z)}] {z['side'].upper()}\n"
                        f"   Vùng: {z['low']:,.1f} – {z['high']:,.1f} (Hủy: {inv_lv:,.1f})\n"
                        f"   {status_map.get(z['status'], z['status'])}{format_extra(z)}"
                    )

            if poi_zones:
                if lines:
                    lines.append("")
                lines.append("📍 <b>4H POI (SWING HIGH / LOW)</b>")
                for z in poi_zones:
                    inv_lv = get_invalidation_level(z)
                    note_txt = f" — <i>{html.escape(z['note'])}</i>" if z.get("note") else ""
                    lines.append(
                        f"<b>#{z['id']}</b> [{format_badge(z)}]{note_txt}\n"
                        f"   Mốc: {format_price_range(z)} (Hủy: {inv_lv:,.1f})\n"
                        f"   {status_map.get(z['status'], z['status'])}{format_extra(z)}"
                    )

            send_tg("\n".join(lines))

        elif cmd == "/del":
            raw_args = text[len(parts[0]):].replace(",", " ").replace("#", " ").strip()
            if not raw_args:
                send_tg("⚠️ Nhập ID hợp lệ, ví dụ: <code>/del 1</code> hoặc <code>/del 6, 8</code>")
                continue

            target_ids = []
            invalid_tokens = []
            for tok in raw_args.split():
                try:
                    zid = int(tok)
                    if zid not in target_ids:
                        target_ids.append(zid)
                except ValueError:
                    invalid_tokens.append(tok)

            if not target_ids:
                send_tg("⚠️ Nhập ID hợp lệ, ví dụ: <code>/del 1</code> hoặc <code>/del 6, 8</code>")
                continue

            existing_ids = {z["id"] for z in state["zones"]}
            deleted = [zid for zid in target_ids if zid in existing_ids]
            not_found = [zid for zid in target_ids if zid not in existing_ids]

            if deleted:
                deleted_set = set(deleted)
                state["zones"] = [z for z in state["zones"] if z["id"] not in deleted_set]

            reply_lines = []
            if deleted:
                del_str = ", ".join(f"<b>#{zid}</b>" for zid in deleted)
                reply_lines.append(f"🗑 Đã xóa mục: {del_str}.")
            if not_found:
                nf_str = ", ".join(f"#{zid}" for zid in not_found)
                reply_lines.append(f"⚠️ Không tìm thấy mục: {nf_str}.")
            if invalid_tokens:
                inv_str = ", ".join(html.escape(t) for t in invalid_tokens)
                reply_lines.append(f"⚠️ Bỏ qua giá trị không hợp lệ: {inv_str}.")

            send_tg("\n".join(reply_lines))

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
                "🤖 <b>BTC Liquidation + 4H POI + 15m CHoCH (SMC) Bot</b>\n\n"
                "• Thêm Liq Zone: <code>/add short 48800 50000 4h+15m</code>\n"
                "• Lưu 4H Swing High: <code>/poi high 55029.4</code>\n"
                "• Lưu 4H Swing Low: <code>/poi low 41689.5</code>\n"
                "• Sửa mốc CHoCH: <code>/choch 6 49460.9</code>\n"
                "• Xem danh sách: <code>/list</code>\n"
                "• Xóa 1 hoặc nhiều mục: <code>/del 1</code> hoặc <code>/del 6, 8</code>\n"
                "• Xóa nhanh: <code>/clear liq</code> | <code>/clear poi</code> | <code>/clear</code>"
            )


def check_market(state):
    """Quét nến 15m kiểm tra Auto-Invalidation, Sweep và tín hiệu CHoCH chuẩn SMC."""
    active_zones = [z for z in state["zones"] if z["status"] in ("WAITING", "SWEPT")]
    if not active_zones:
        return

    candles = fetch_candles_15m(limit=120)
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
            cleanup_note = (
                "Bot đã ngừng canh và tự xóa vùng này khỏi danh sách."
                if kind == "LIQ"
                else "Bot đã ngừng canh kèo này."
            )
            send_tg(
                f"❌ <b>ĐÃ PHÁ VỠ & TỰ HỦY {label} #{z['id']}</b>\n"
                f"• Phân loại: <b>{badge}</b>{note_line}\n"
                f"• Vùng đã đặt: <b>{format_price_range(z)}</b>\n"
                f"• Ngưỡng hủy: <b>{inv_lv:,.1f}</b> | Nến 15m đóng: <b>{last_closed['close']:,.1f}</b>\n"
                f"👉 {cleanup_note}"
            )
            continue

        # TẦNG 1: Kiểm tra giá quét vào vùng Liquidation Zone hoặc 4H POI
        if z["status"] == "WAITING":
            swept = False
            sweep_candle = live_candle

            if z["side"] == "short":
                if last_closed["high"] >= z["low"]:
                    swept, sweep_candle = True, last_closed
                elif live_candle["high"] >= z["low"]:
                    swept, sweep_candle = True, live_candle
            else:
                if last_closed["low"] <= z["high"]:
                    swept, sweep_candle = True, last_closed
                elif live_candle["low"] <= z["high"]:
                    swept, sweep_candle = True, live_candle

            if swept:
                z["status"] = "SWEPT"
                z["swept_at"] = sweep_candle["time"]
                z["ref_extreme"] = sweep_candle["high"] if z["side"] == "short" else sweep_candle["low"]
                z["ref_extreme_time"] = sweep_candle["time"]

                if z["side"] == "short" and swing_lows:
                    z["choch_level"] = swing_lows[-1][2]
                elif z["side"] == "long" and swing_highs:
                    z["choch_level"] = swing_highs[-1][2]

                choch_info = (
                    f"Nến 15m đóng {'dưới' if z['side'] == 'short' else 'trên'} <b>{z['choch_level']:,.1f}</b>"
                    if z.get("choch_level") is not None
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

        # TẦNG 2: Đã quét vùng -> Cập nhật CHoCH theo đỉnh/đáy mới và kiểm tra xác nhận CHoCH 15m
        if z["status"] == "SWEPT":
            choch_changed, old_choch = update_smc_structure(z, closed_candles, live_candle)

            confirmed = False
            removed_hint = " (Vùng đã tự xóa khỏi danh sách)" if kind == "LIQ" else ""

            if z["side"] == "short":
                if (
                    z.get("choch_level") is not None
                    and last_closed["time"] >= (z.get("swept_at") or 0)
                    and last_closed["close"] < z["choch_level"]
                ):
                    confirmed = True
                    z["status"] = "CONFIRMED"
                    pois = find_nearby_pois(z, state["zones"])
                    poi_line = f"\n• 🎯 Hợp lưu gần POI: {', '.join(pois)}" if pois else ""
                    send_tg(
                        f"🚨 <b>XÁC NHẬN CHoCH 15M — TÍN HIỆU SHORT 📉</b>\n"
                        f"• Nguồn: <b>{label} #{z['id']}</b> [{badge}]{note_line}\n"
                        f"• Vùng canh: <b>{format_price_range(z)}</b>{poi_line}\n"
                        f"• Đỉnh 15m gần nhất: <b>{z['ref_extreme']:,.1f}</b>\n"
                        f"• Phá vỡ Swing Low 15m: <b>{z['choch_level']:,.1f}</b>\n"
                        f"• Giá đóng nến 15m: <b>{last_closed['close']:,.1f}</b>\n"
                        f"👉 Mở chart kiểm tra cấu trúc và quản lý vốn trước khi vào lệnh.{removed_hint}"
                    )

            elif z["side"] == "long":
                if (
                    z.get("choch_level") is not None
                    and last_closed["time"] >= (z.get("swept_at") or 0)
                    and last_closed["close"] > z["choch_level"]
                ):
                    confirmed = True
                    z["status"] = "CONFIRMED"
                    pois = find_nearby_pois(z, state["zones"])
                    poi_line = f"\n• 🎯 Hợp lưu gần POI: {', '.join(pois)}" if pois else ""
                    send_tg(
                        f"🚨 <b>XÁC NHẬN CHoCH 15M — TÍN HIỆU LONG 📈</b>\n"
                        f"• Nguồn: <b>{label} #{z['id']}</b> [{badge}]{note_line}\n"
                        f"• Vùng canh: <b>{format_price_range(z)}</b>{poi_line}\n"
                        f"• Đáy 15m gần nhất: <b>{z['ref_extreme']:,.1f}</b>\n"
                        f"• Phá vỡ Swing High 15m: <b>{z['choch_level']:,.1f}</b>\n"
                        f"• Giá đóng nến 15m: <b>{last_closed['close']:,.1f}</b>\n"
                        f"👉 Mở chart kiểm tra cấu trúc và quản lý vốn trước khi vào lệnh.{removed_hint}"
                    )

            if choch_changed and not confirmed:
                ext_label = "Đỉnh 15m mới" if z["side"] == "short" else "Đáy 15m mới"
                old_txt = f"{old_choch:,.1f}" if old_choch is not None else "Chưa có"
                cond_txt = "dưới" if z["side"] == "short" else "trên"
                dir_txt = "SHORT 📉" if z["side"] == "short" else "LONG 📈"
                send_tg(
                    f"🔄 <b>CẬP NHẬT MỐC CHoCH 15M — {label} #{z['id']}</b>\n"
                    f"• Phân loại: <b>{badge}</b>{note_line}\n"
                    f"• {ext_label}: <b>{z['ref_extreme']:,.1f}</b>\n"
                    f"• Mốc CHoCH: <b>{old_txt} ➔ {z['choch_level']:,.1f}</b>\n"
                    f"• Chờ nến 15m đóng {cond_txt} <b>{z['choch_level']:,.1f}</b> để xác nhận {dir_txt}"
                )


if __name__ == "__main__":
    state = load_state()
    cleanup_finished_liq_zones(state)
    process_telegram_commands(state)
    check_market(state)
    cleanup_finished_liq_zones(state)
    save_state(state)