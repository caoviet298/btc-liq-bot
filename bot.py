import html
import json
import os
import socket
import time
from datetime import datetime, timedelta, timezone
import requests
import urllib3.util.connection as urllib3_cn
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import x_sunday
import ff_news

# Ép dùng IPv4 để tránh lỗi ngắt SSL trên GitHub Actions
urllib3_cn.allowed_gai_family = lambda: socket.AF_INET

TOKEN = os.environ["TELEGRAM_TOKEN"]
CHAT_ID = str(os.environ["TELEGRAM_CHAT_ID"])
STATE_FILE = "state.json"
TG_API = f"https://api.telegram.org/bot{TOKEN}"
VN_TZ = timezone(timedelta(hours=7))

# --- CẤU HÌNH NGƯỠNG TỰ HỦY VÙNG, POI & ĐIỀU KIỆN CHoCH ---
LIQ_INVALIDATION_PCT = 0.005   # 0.5% vượt mép ngoài (đóng nến 15m) -> Hủy Liquidation Zone
POI_INVALIDATION_PCT = 0.010   # 1.0% vượt mép ngoài (đóng nến 15m) -> Hủy 4H POI
POI_TOUCH_BUFFER_PCT = 0.002   # Biên chạm ±0.2% quanh mốc giá POI đơn
CONFLUENCE_PCT = 0.015         # Báo hợp lưu nếu vùng Liquidation nằm cách 4H POI <= 1.5%
CHOCH_REQUIRE_CLOSE = True     # True: cần nến 15m đóng cửa vượt mốc | False: chỉ cần giá/râu nến vượt mốc là báo ngay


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
        state = {}
    else:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)
    state.setdefault("last_update_id", 0)
    state.setdefault("next_id", 1)
    state.setdefault("zones", [])
    state.setdefault("pending_suggestions", [])
    state.setdefault("x_last_sunday_id", None)
    state.setdefault("x_last_check_ts", 0)
    ff_news.ensure_state(state)
    return state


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


def send_tg(text, reply_markup=None):
    payload = {
        "chat_id": CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup

    for attempt in range(1, 4):
        try:
            r = SESSION.post(f"{TG_API}/sendMessage", json=payload, timeout=20)
            if r.status_code == 200:
                time.sleep(0.3)
                return True
            print(f"[Telegram] HTTP {r.status_code}: {r.text}")
        except requests.RequestException as e:
            print(f"[Telegram] Lỗi gửi tin (lần {attempt}/3): {e}")
        time.sleep(1.5 * attempt)
    return False


def answer_callback(callback_query_id, text=""):
    try:
        SESSION.post(
            f"{TG_API}/answerCallbackQuery",
            json={"callback_query_id": callback_query_id, "text": text},
            timeout=10,
        )
    except Exception:
        pass


def fetch_candles_15m(limit=120):
    """Lấy nến BTC 15m, tự động fallback nếu server GitHub bị chặn IP Binance."""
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


def get_current_btc_price():
    candles = fetch_candles_15m(limit=5)
    return candles[-1]["close"]


def find_initial_structure_choch(closed_candles, sweep_candle, side):
    """
    Tìm mốc CHoCH ban đầu theo đúng cấu trúc SMC:
    - Canh LONG: Đỉnh hồi cao nhất đã tạo ra đáy mới gần nhất (có nến trắng hồi trước khi phá đáy).
    - Canh SHORT: Đáy hồi thấp nhất đã tạo ra đỉnh mới gần nhất (có nến đen hồi trước khi phá đỉnh).
    """
    window = list(closed_candles[-48:])
    if not window:
        return None
    if sweep_candle["time"] > window[-1]["time"]:
        window.append(sweep_candle)

    if len(window) < 2:
        return None

    search_from = 0
    last_choch = None

    while search_from < len(window) - 1:
        if side == "long":
            start_idx = max(range(search_from, len(window)), key=lambda idx: window[idx]["high"])
            ref_idx = start_idx
            ref_low = window[start_idx]["low"]
            choch = None

            for i in range(start_idx + 1, len(window)):
                c = window[i]
                if c["low"] < ref_low:
                    if i > ref_idx + 1:
                        pullback_slice = window[ref_idx + 1 : i]
                        if any(x["close"] > x["open"] for x in pullback_slice):
                            highs = [x["high"] for x in pullback_slice]
                            if c["close"] < c["open"]:
                                highs.append(c["high"])
                            choch = max(highs)
                    ref_low = c["low"]
                    ref_idx = i

            if choch is not None:
                last_choch = choch

            if ref_idx < len(window) - 4:
                search_from = ref_idx + 1
            else:
                break

        else:  # side == "short"
            start_idx = min(range(search_from, len(window)), key=lambda idx: window[idx]["low"])
            ref_idx = start_idx
            ref_high = window[start_idx]["high"]
            choch = None

            for i in range(start_idx + 1, len(window)):
                c = window[i]
                if c["high"] > ref_high:
                    if i > ref_idx + 1:
                        pullback_slice = window[ref_idx + 1 : i]
                        if any(x["close"] < x["open"] for x in pullback_slice):
                            lows = [x["low"] for x in pullback_slice]
                            if c["close"] > c["open"]:
                                lows.append(c["low"])
                            choch = min(lows)
                    ref_high = c["high"]
                    ref_idx = i

            if choch is not None:
                last_choch = choch

            if ref_idx < len(window) - 4:
                search_from = ref_idx + 1
            else:
                break

    if last_choch is not None:
        return last_choch

    for c in reversed(window[:-1]):
        if side == "long" and c["close"] > c["open"]:
            return c["high"]
        if side == "short" and c["close"] < c["open"]:
            return c["low"]
    return None


def update_smc_structure(z, closed_candles, live_candle):
    """
    Chỉ dời mốc CHoCH khi nến 15m đóng cửa phá tạo ĐỈNH/ĐÁY MỚI sau 1 nhịp hồi có nến ngược màu:
    - LONG: Giá có nhịp hồi (ít nhất 1 nến trắng) rồi phá tạo ĐÁY MỚI (< ref_extreme)
      -> dời CHoCH xuống đỉnh cao nhất của nhịp hồi đó.
    - SHORT: Giá có nhịp hồi (ít nhất 1 nến đen) rồi phá tạo ĐỈNH MỚI (> ref_extreme)
      -> dời CHoCH lên đáy thấp nhất của nhịp hồi đó.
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
            if ref_idx != -1 and i > ref_idx + 1:
                pullback_slice = closed_candles[ref_idx + 1 : i]
                if any(x["close"] < x["open"] for x in pullback_slice):
                    lows = [x["low"] for x in pullback_slice]
                    if c["close"] > c["open"]:
                        lows.append(c["low"])
                    z["choch_level"] = min(lows)
            z["ref_extreme"] = c["high"]
            z["ref_extreme_time"] = c["time"]
            ref_idx = i

        elif side == "long" and c["low"] < z["ref_extreme"]:
            if ref_idx != -1 and i > ref_idx + 1:
                pullback_slice = closed_candles[ref_idx + 1 : i]
                if any(x["close"] > x["open"] for x in pullback_slice):
                    highs = [x["high"] for x in pullback_slice]
                    if c["close"] < c["open"]:
                        highs.append(c["high"])
                    z["choch_level"] = max(highs)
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


def add_zone_from_suggestion(state, sug):
    """Chuyển 1 đề xuất từ CrypNuevo thành POI hoặc Liquidation Zone chính thức."""
    if sug["kind"] == "POI":
        poi_level = round((sug["low"] + sug["high"]) / 2, 1)
        low = round(poi_level * (1 - POI_TOUCH_BUFFER_PCT), 1)
        high = round(poi_level * (1 + POI_TOUCH_BUFFER_PCT), 1)
        zone = {
            "id": state["next_id"],
            "kind": "POI",
            "side": sug["side"],
            "poi_level": poi_level,
            "low": low,
            "high": high,
            "tf": "4H",
            "note": sug.get("note") or "CrypNuevo Sunday",
            "status": "WAITING",
            "swept_at": None,
            "choch_level": None,
            "ref_extreme": None,
            "ref_extreme_time": None,
        }
    else:
        zone = {
            "id": state["next_id"],
            "kind": "LIQ",
            "side": sug["side"],
            "low": sug["low"],
            "high": sug["high"],
            "tf": "4H",
            "note": sug.get("note") or "CrypNuevo Sunday",
            "status": "WAITING",
            "swept_at": None,
            "choch_level": None,
            "ref_extreme": None,
            "ref_extreme_time": None,
        }
    state["next_id"] += 1
    state["zones"].append(zone)
    return zone


def approve_suggestions(state, indices=None):
    """Xác nhận thêm toàn bộ hoặc các số thứ tự (1-based) trong pending_suggestions."""
    pending = state.get("pending_suggestions") or []
    if not pending:
        send_tg("📭 Hiện không có đề xuất nào từ CrypNuevo đang chờ xác nhận.")
        return

    if indices is None:
        selected = [i for i, item in enumerate(pending) if not item.get("added")]
    else:
        selected = [idx - 1 for idx in indices if 1 <= idx <= len(pending) and not pending[idx - 1].get("added")]

    if not selected:
        send_tg("⚠️ Các mục bạn chọn đã được thêm trước đó hoặc không hợp lệ.")
        return

    lines = ["✅ <b>ĐÃ XÁC NHẬN & THÊM TỪ CRYP NUEVO</b>\n"]
    for i in selected:
        item = pending[i]
        zone = add_zone_from_suggestion(state, item)
        item["added"] = True
        inv_lv = get_invalidation_level(zone)
        note_txt = f" — <i>{html.escape(zone['note'])}</i>" if zone.get("note") else ""
        lines.append(
            f"• <b>#{zone['id']}</b> [{format_badge(zone)}] {zone['side'].upper()}{note_txt}\n"
            f"   Giá: <b>{format_price_range(zone)}</b> (Hủy: {inv_lv:,.1f})"
        )

    if all(it.get("added") for it in pending):
        state["pending_suggestions"] = []

    send_tg("\n".join(lines))


def run_crypnuevo_scan(state, tweet_url_or_id=None, manual=False):
    """Đọc bài Sunday Update (hoặc link chỉ định), trích xuất POI và gửi gợi ý xác nhận."""
    if tweet_url_or_id:
        tid = x_sunday.extract_tweet_id(tweet_url_or_id)
        if not tid:
            send_tg("⚠️ Không đọc được Tweet ID từ link. Ví dụ: <code>/scanx https://x.com/CrypNuevo/status/123456...</code>")
            return
        root_tweet = {"id": tid, "url": f"https://x.com/{x_sunday.TARGET_HANDLE}/status/{tid}"}
        thread = x_sunday.fetch_full_thread(SESSION, tid)
        if not thread:
            send_tg("⚠️ Không tải được nội dung bài viết từ FxTwitter. Hãy thử lại sau vài phút.")
            return
    else:
        max_age = 168 if manual else 48
        root_tweet, thread = x_sunday.find_latest_sunday_update(SESSION, max_age_hours=max_age)
        if not root_tweet:
            if manual:
                send_tg("📭 Không tìm thấy bài <b>BTC Sunday Update</b> mới nào của @CrypNuevo trong 7 ngày qua.")
            return
        if not manual and state.get("x_last_sunday_id") == root_tweet["id"]:
            return

    current_price = get_current_btc_price()
    result = x_
