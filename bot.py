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

# --- CẤU HÌNH NGƯỠNG TỰ HỦY VÙNG, POI, GỘP MỤC TRÙNG & ĐIỀU KIỆN CHoCH ---
LIQ_INVALIDATION_PCT = 0.005    # 0.5% vượt mép ngoài (đóng nến 15m) -> Hủy Liquidation Zone
POI_INVALIDATION_PCT = 0.010    # 1.0% vượt mép ngoài (đóng nến 15m) -> Hủy 4H POI
POI_TOUCH_BUFFER_PCT = 0.002    # Biên chạm ±0.2% quanh mốc giá POI đơn
MERGE_POI_TOLERANCE_PCT = 0.004 # Gộp 2 mốc POI cùng hướng nếu lệch <= 0.4% (hoặc chạm nhau)
CONFLUENCE_PCT = 0.015          # Báo hợp lưu nếu vùng Liquidation nằm cách 4H POI <= 1.5%
CHOCH_REQUIRE_CLOSE = True      # True: cần nến 15m đóng cửa vượt mốc | False: chỉ cần giá/râu nến vượt mốc là báo ngay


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


def cleanup_finished_zones(state):
    """Tự động xóa mọi mục (cả Liquidation Zone và 4H POI) đã xác nhận CHoCH hoặc đã phá vỡ/hủy vùng."""
    state["zones"] = [
        z for z in state["zones"]
        if z.get("status") not in ("CONFIRMED", "INVALIDATED")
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
    - Canh SHORT: Bắt buộc có nến ĐEN (close < open) tạo nhịp hồi trước khi phá đỉnh mới
      -> lấy đáy thấp nhất tính từ nến đen đó.
    - Canh LONG: Bắt buộc có nến TRẮNG (close > open) tạo nhịp hồi trước khi phá đáy mới
      -> lấy đỉnh cao nhất tính từ nến trắng đó.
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
                    pb_idx = next(
                        (k for k in range(ref_idx, i) if window[k]["close"] > window[k]["open"]),
                        None,
                    )
                    if pb_idx is not None:
                        highs = [window[k]["high"] for k in range(pb_idx, i)]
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
                    pb_idx = next(
                        (k for k in range(ref_idx, i) if window[k]["close"] < window[k]["open"]),
                        None,
                    )
                    if pb_idx is not None:
                        lows = [window[k]["low"] for k in range(pb_idx, i)]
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
    Chỉ dời mốc CHoCH khi phá tạo ĐỈNH/ĐÁY MỚI sau nhịp hồi có nến ngược màu:
    - SHORT: Phải có ít nhất 1 nến ĐEN (close < open) trong đoạn từ mốc đỉnh cũ trở đi
      (bao gồm cả trường hợp chính cây nến đen vừa quét đỉnh trước rồi rút xuống).
      Nếu chỉ có nến trắng -> KHÔNG dời CHoCH.
    - LONG: Phải có ít nhất 1 nến TRẮNG (close > open) trong đoạn từ mốc đáy cũ trở đi.
      Nếu chỉ có nến đen -> KHÔNG dời CHoCH.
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
            if ref_idx != -1:
                pb_idx = next(
                    (k for k in range(ref_idx, i) if closed_candles[k]["close"] < closed_candles[k]["open"]),
                    None,
                )
                if pb_idx is not None:
                    lows = [closed_candles[k]["low"] for k in range(pb_idx, i)]
                    if c["close"] > c["open"]:
                        lows.append(c["low"])
                    z["choch_level"] = min(lows)
            z["ref_extreme"] = c["high"]
            z["ref_extreme_time"] = c["time"]
            ref_idx = i

        elif side == "long" and c["low"] < z["ref_extreme"]:
            if ref_idx != -1:
                pb_idx = next(
                    (k for k in range(ref_idx, i) if closed_candles[k]["close"] > closed_candles[k]["open"]),
                    None,
                )
                if pb_idx is not None:
                    highs = [closed_candles[k]["high"] for k in range(pb_idx, i)]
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


def merge_note(old_note, new_note):
    """Nối ghi chú khi gộp 2 mục trùng mà không bị lặp chữ."""
    old_note = (old_note or "").strip()
    new_note = (new_note or "").strip()
    if not new_note:
        return old_note
    if not old_note:
        return new_note
    existing_parts = [p.strip().lower() for p in old_note.split("|")]
    if new_note.lower() in existing_parts or new_note.lower() in old_note.lower():
        return old_note
    return f"{old_note} | {new_note}"


def find_matching_zone(zones, sug):
    """Tìm mục đang canh sẵn trùng hoặc giao với đề xuất CrypNuevo (cùng loại & hướng) để gộp."""
    sug_kind = sug.get("kind", "POI")
    sug_side = sug.get("side")

    if sug_kind == "POI":
        sug_mid = round((sug["low"] + sug["high"]) / 2, 1)
        sug_low = round(sug_mid * (1 - POI_TOUCH_BUFFER_PCT), 1)
        sug_high = round(sug_mid * (1 + POI_TOUCH_BUFFER_PCT), 1)
    else:
        sug_mid = (sug["low"] + sug["high"]) / 2
        sug_low, sug_high = sug["low"], sug["high"]

    for z in zones:
        if z.get("status") not in ("WAITING", "SWEPT"):
            continue
        if z.get("kind", "LIQ") != sug_kind or z.get("side") != sug_side:
            continue

        if sug_kind == "POI":
            z_ref = z.get("poi_level") if z.get("poi_level") is not None else (z["low"] + z["high"]) / 2
            pct_diff = abs(z_ref - sug_mid) / max(z_ref, 1.0)
            overlaps = z["low"] <= sug_high and sug_low <= z["high"]
            if pct_diff <= MERGE_POI_TOLERANCE_PCT or overlaps:
                return z
        else:
            if z["low"] <= sug_high and sug_low <= z["high"]:
                return z
    return None


def add_or_merge_suggestion(state, sug):
    """
    Thêm đề xuất từ CrypNuevo vào danh sách.
    Nếu trùng hoặc giao với mục đang canh sẵn -> gộp vào mục đó thay vì tạo mới.
    Trả về (zone, merged: bool).
    """
    existing = find_matching_zone(state["zones"], sug)
    sug_note = (sug.get("note") or "CrypNuevo Sunday").strip()

    if existing:
        if sug["kind"] == "POI":
            sug_poi = round((sug["low"] + sug["high"]) / 2, 1)
            sug_low = round(sug_poi * (1 - POI_TOUCH_BUFFER_PCT), 1)
            sug_high = round(sug_poi * (1 + POI_TOUCH_BUFFER_PCT), 1)
            existing["low"] = min(existing["low"], sug_low)
            existing["high"] = max(existing["high"], sug_high)
            z_ref = existing.get("poi_level")
            if z_ref is not None and abs(z_ref - sug_poi) >= 1.0:
                sug_note = f"{sug_note} ({sug_poi:,.1f})"
        else:
            existing["low"] = min(existing["low"], sug["low"])
            existing["high"] = max(existing["high"], sug["high"])

        existing["note"] = merge_note(existing.get("note"), sug_note)
        return existing, True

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
            "note": sug_note,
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
            "note": sug_note,
            "status": "WAITING",
            "swept_at": None,
            "choch_level": None,
            "ref_extreme": None,
            "ref_extreme_time": None,
        }
    state["next_id"] += 1
    state["zones"].append(zone)
    return zone, False


def approve_suggestions(state, indices=None):
    """Xác nhận thêm mới hoặc gộp toàn bộ / các số thứ tự (1-based) trong pending_suggestions."""
    pending = state.get("pending_suggestions") or []
    if not pending:
        send_tg("📭 Hiện không có đề xuất nào từ CrypNuevo đang chờ xác nhận.")
        return

    if indices is None:
        selected = [i for i, item in enumerate(pending) if not item.get("added")]
    else:
        selected = [idx - 1 for idx in indices if 1 <= idx <= len(pending) and not pending[idx - 1].get("added")]

    if not selected:
        send_tg("⚠️ Các mục bạn chọn đã được xử lý trước đó hoặc không hợp lệ.")
        return

    lines = ["✅ <b>ĐÃ XÁC NHẬN ĐỀ XUẤT TỪ CRYP NUEVO</b>\n"]
    for i in selected:
        item = pending[i]
        zone, merged = add_or_merge_suggestion(state, item)
        item["added"] = True
        inv_lv = get_invalidation_level(zone)
        note_txt = f" — <i>{html.escape(zone['note'])}</i>" if zone.get("note") else ""
        action_prefix = "🔗 Đã gộp vào" if merged else "➕ Thêm mới"
        lines.append(
            f"• {action_prefix} <b>#{zone['id']}</b> [{format_badge(zone)}] {zone['side'].upper()}{note_txt}\n"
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
    result = x_sunday.extract_pois_with_gemini(SESSION, thread, current_price)

    if result.get("error"):
        if manual:
            send_tg(f"⚠️ Đã đọc {len(thread)} bài nhưng lỗi AI trích xuất: <code>{html.escape(result['error'])}</code>")
        return

    items = result.get("items") or []
    state["x_last_sunday_id"] = root_tweet["id"]

    if not items:
        if manual:
            send_tg(
                f"📰 Đã đọc chuỗi {len(thread)} bài của <b>@CrypNuevo</b> nhưng không thấy mốc POI/Thanh lý rõ ràng.\n"
                f"🔗 {root_tweet['url']}"
            )
        return

    state["pending_suggestions"] = items

    lines = [
        "📰 <b>CRYP NUEVO — BTC SUNDAY UPDATE</b>",
        f"🔗 {root_tweet['url']} ({len(thread)} bài trong chuỗi)",
        f"💰 Giá BTC hiện tại: <b>{current_price:,.1f}</b>",
    ]
    if result.get("summary"):
        lines.append(f"\n📝 <i>{html.escape(result['summary'])}</i>")

    lines.append("\n📌 <b>ĐỀ XUẤT POI / VÙNG THANH LÝ:</b>")
    keyboard = [
        [
            {"text": "✅ Thêm / Gộp tất cả", "callback_data": "sug_all"},
            {"text": "❌ Bỏ qua", "callback_data": "sug_clear"},
        ]
    ]

    for idx, it in enumerate(items, start=1):
        icon = "📍 POI" if it["kind"] == "POI" else "🔥 LIQ"
        side_txt = "SHORT 📉" if it["side"] == "short" else "LONG 📈"
        price_txt = f"{it['low']:,.1f}" if it["kind"] == "POI" else f"{it['low']:,.1f} – {it['high']:,.1f}"
        match = find_matching_zone(state["zones"], it)
        dup_txt = f" 🔗 <i>(Trùng #{match['id']} — duyệt sẽ gộp)</i>" if match else ""
        lines.append(
            f"<b>{idx}.</b> [{icon}] <b>{price_txt}</b> ({side_txt}){dup_txt}\n"
            f"    <i>{html.escape(it['note'])}</i>"
        )
        btn_prefix = f"🔗 Gộp #{idx}" if match else f"➕ #{idx}"
        btn_label = f"{btn_prefix}: {price_txt} ({it['side'].upper()})"
        keyboard.append([{"text": btn_label, "callback_data": f"sug_{idx}"}])

    lines.append(
        "\n👉 <b>Xác nhận</b> bằng nút bấm bên dưới hoặc nhắn:\n"
        "• <code>/ok all</code> (thêm/gộp hết) | <code>/ok 1, 2</code> (chọn lẻ) | <code>/no</code> (bỏ qua)"
    )

    send_tg("\n".join(lines), reply_markup={"inline_keyboard": keyboard})


def check_crypnuevo_sunday(state):
    """Tự động kiểm tra bài Sunday Update vào Chủ Nhật 18:00 -> Thứ Hai 14:00 (giờ VN)."""
    now_vn = datetime.now(VN_TZ)
    in_window = (now_vn.weekday() == 6 and now_vn.hour >= 18) or (
        now_vn.weekday() == 0 and now_vn.hour <= 14
    )
    if not in_window:
        return

    now_ts = int(time.time())
    if now_ts - int(state.get("x_last_check_ts") or 0) < 1800:
        return

    state["x_last_check_ts"] = now_ts
    run_crypnuevo_scan(state, manual=False)


def process_telegram_commands(state):
    """Đọc tin nhắn lệnh và nút bấm xác nhận (callback_query) từ Telegram."""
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
    print(f"[Telegram] Nhận {len(updates)} sự kiện mới.")

    for upd in updates:
        state["last_update_id"] = upd["update_id"]

        cb = upd.get("callback_query")
        if cb:
            cb_chat_id = str(cb.get("message", {}).get("chat", {}).get("id", ""))
            if cb_chat_id != CHAT_ID:
                continue
            data = (cb.get("data") or "").strip()
            answer_callback(cb["id"], "Đang xử lý...")

            if data == "sug_all":
                approve_suggestions(state, indices=None)
            elif data == "sug_clear":
                state["pending_suggestions"] = []
                send_tg("🗑 Đã bỏ qua toàn bộ đề xuất từ CrypNuevo.")
            elif data.startswith("sug_"):
                try:
                    idx = int(data.split("_", 1)[1])
                    approve_suggestions(state, indices=[idx])
                except ValueError:
                    pass
            continue

        msg = upd.get("message") or {}
        if str(msg.get("chat", {}).get("id", "")) != CHAT_ID:
            continue

        text = (msg.get("text") or "").strip()
        if not text.startswith("/"):
            continue

        parts = text.split()
        cmd = parts[0].lower()

        if cmd == "/scanx":
            target_arg = parts[1] if len(parts) >= 2 else None
            run_crypnuevo_scan(state, tweet_url_or_id=target_arg, manual=True)

        elif cmd == "/news":
            ff_news.handle_news_command(SESSION, state, send_tg)

        elif cmd == "/ok":
            raw_args = text[len(parts[0]):].replace(",", " ").replace("#", " ").strip().lower()
            if not raw_args or raw_args == "all":
                approve_suggestions(state, indices=None)
            else:
                idxs = []
                for tok in raw_args.split():
                    if tok.isdigit():
                        idxs.append(int(tok))
                if idxs:
                    approve_suggestions(state, indices=idxs)
                else:
                    send_tg("⚠️ Cú pháp đúng: <code>/ok all</code> hoặc <code>/ok 1, 2</code>")

        elif cmd in ("/no", "/drop"):
            state["pending_suggestions"] = []
            send_tg("🗑 Đã bỏ qua danh sách đề xuất từ CrypNuevo.")

        elif cmd == "/add":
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
                send_tg("⚠️ Sai cú pháp. Ví dụ: <code>/choch 11 44571.6</code>")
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
                send_tg("⚠️ Nhập ID và mức giá hợp lệ, ví dụ: <code>/choch 11 44571.6</code>")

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
            liq_zones = sorted(
                [z for z in state["zones"] if z.get("kind", "LIQ") == "LIQ"],
                key=lambda z: (z["low"], z["high"], z["id"]),
            )
            poi_zones = sorted(
                [z for z in state["zones"] if z.get("kind") == "POI"],
                key=lambda z: (
                    z["poi_level"] if z.get("poi_level") is not None else z["low"],
                    z["id"],
                ),
            )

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
                    note_txt = f" — <i>{html.escape(z['note'])}</i>" if z.get("note") else ""
                    lines.append(
                        f"<b>#{z['id']}</b> [{format_badge(z)}] {z['side'].upper()}{note_txt}\n"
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
                "• Lưu 4H POI: <code>/poi high 55029.4</code> | <code>/poi low 41689.5</code>\n"
                "• Lịch tin đỏ & nghỉ lễ Mỹ: <code>/news</code>\n"
                "• Quét CrypNuevo X: <code>/scanx</code> hoặc <code>/scanx [link]</code>\n"
                "• Duyệt đề xuất X: <code>/ok all</code> | <code>/ok 1, 2</code> | <code>/no</code>\n"
                "• Sửa mốc CHoCH: <code>/choch 11 44571.6</code>\n"
                "• Xem danh sách: <code>/list</code>\n"
                "• Xóa mục: <code>/del 6, 8</code> | <code>/clear liq</code> | <code>/clear poi</code>"
            )


def check_market(state):
    active_zones = [z for z in state["zones"] if z["status"] in ("WAITING", "SWEPT")]
    if not active_zones:
        return

    candles = fetch_candles_15m(limit=120)
    closed_candles = candles[:-1]
    live_candle = candles[-1]
    last_closed = closed_candles[-1]
    current_price = live_candle["close"]

    news_warn = ff_news.get_active_news_warning(state)
    news_line = f"\n{news_warn}" if news_warn else ""

    for z in active_zones:
        kind = z.get("kind", "LIQ")
        badge = format_badge(z)
        inv_lv = get_invalidation_level(z)
        label = "4H POI" if kind == "POI" else "LIQUIDATION ZONE"
        note_line = f"\n• Ghi chú: <i>{html.escape(z['note'])}</i>" if z.get("note") else ""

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
                f"👉 Bot đã ngừng canh và tự xóa mục này khỏi danh sách."
            )
            continue

        # TẦNG 1: Giá chạm vùng -> ghim CHoCH theo đỉnh tạo đáy mới (LONG) / đáy tạo đỉnh mới (SHORT)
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
                z["choch_level"] = find_initial_structure_choch(
                    closed_candles, sweep_candle, z["side"]
                )

                mode_txt = "Nến 15m đóng" if CHOCH_REQUIRE_CLOSE else "Giá vượt"
                choch_info = (
                    f"{mode_txt} {'dưới' if z['side'] == 'short' else 'trên'} <b>{z['choch_level']:,.1f}</b>"
                    if z.get("choch_level") is not None
                    else "Đang chờ hình thành cấu trúc 15m"
                )
                pois = find_nearby_pois(z, state["zones"])
                poi_line = f"\n• 🎯 Hợp lưu gần POI: {', '.join(pois)}" if pois else ""

                send_tg(
                    f"⚡ <b>GIÁ ĐÃ CHẠM {label} #{z['id']}</b>\n"
                    f"• Phân loại: <b>{badge}</b>{note_line}\n"
                    f"• Vùng canh: <b>{format_price_range(z)}</b>{poi_line}{news_line}\n"
                    f"• Giá BTC hiện tại: <b>{current_price:,.1f}</b>\n"
                    f"• Hướng canh: <b>Đảo chiều {z['side'].upper()}</b>\n"
                    f"• Chờ CHoCH 15m: {choch_info}\n"
                    f"• Tự hủy nếu đóng 15m {'trên' if z['side'] == 'short' else 'dưới'}: <b>{inv_lv:,.1f}</b>"
                )

        # TẦNG 2: Chỉ dời CHoCH khi giá phá tạo đỉnh/đáy 15m mới sau nến ngược màu và kiểm tra đảo chiều
        if z["status"] == "SWEPT":
            choch_changed, old_choch = update_smc_structure(z, closed_candles, live_candle)

            confirmed = False
            swept_at = z.get("swept_at") or 0

            if z["side"] == "short" and z.get("choch_level") is not None:
                if CHOCH_REQUIRE_CLOSE:
                    hit = last_closed["time"] >= swept_at and last_closed["close"] < z["choch_level"]
                    price_line = f"• Giá đóng nến 15m: <b>{last_closed['close']:,.1f}</b>"
                else:
                    hit = (
                        (last_closed["time"] >= swept_at and last_closed["low"] < z["choch_level"])
                        or (live_candle["time"] >= swept_at and live_candle["low"] < z["choch_level"])
                    )
                    price_line = f"• Giá BTC hiện tại: <b>{current_price:,.1f}</b>"

                if hit:
                    confirmed = True
                    z["status"] = "CONFIRMED"
                    pois = find_nearby_pois(z, state["zones"])
                    poi_line = f"\n• 🎯 Hợp lưu gần POI: {', '.join(pois)}" if pois else ""
                    send_tg(
                        f"🚨 <b>XÁC NHẬN CHoCH 15M — TÍN HIỆU SHORT 📉</b>\n"
                        f"• Nguồn: <b>{label} #{z['id']}</b> [{badge}]{note_line}\n"
                        f"• Vùng canh: <b>{format_price_range(z)}</b>{poi_line}{news_line}\n"
                        f"• Đỉnh 15m gần nhất: <b>{z['ref_extreme']:,.1f}</b>\n"
                        f"• Phá vỡ đáy tạo đỉnh mới: <b>{z['choch_level']:,.1f}</b>\n"
                        f"{price_line}\n"
                        f"👉 Mở chart kiểm tra cấu trúc và quản lý vốn trước khi vào lệnh. (Mục đã tự xóa khỏi danh sách)"
                    )

            elif z["side"] == "long" and z.get("choch_level") is not None:
                if CHOCH_REQUIRE_CLOSE:
                    hit = last_closed["time"] >= swept_at and last_closed["close"] > z["choch_level"]
                    price_line = f"• Giá đóng nến 15m: <b>{last_closed['close']:,.1f}</b>"
                else:
                    hit = (
                        (last_closed["time"] >= swept_at and last_closed["high"] > z["choch_level"])
                        or (live_candle["time"] >= swept_at and live_candle["high"] > z["choch_level"])
                    )
                    price_line = f"• Giá BTC hiện tại: <b>{current_price:,.1f}</b>"

                if hit:
                    confirmed = True
                    z["status"] = "CONFIRMED"
                    pois = find_nearby_pois(z, state["zones"])
                    poi_line = f"\n• 🎯 Hợp lưu gần POI: {', '.join(pois)}" if pois else ""
                    send_tg(
                        f"🚨 <b>XÁC NHẬN CHoCH 15M — TÍN HIỆU LONG 📈</b>\n"
                        f"• Nguồn: <b>{label} #{z['id']}</b> [{badge}]{note_line}\n"
                        f"• Vùng canh: <b>{format_price_range(z)}</b>{poi_line}{news_line}\n"
                        f"• Đáy 15m gần nhất: <b>{z['ref_extreme']:,.1f}</b>\n"
                        f"• Phá vỡ đỉnh tạo đáy mới: <b>{z['choch_level']:,.1f}</b>\n"
                        f"{price_line}\n"
                        f"👉 Mở chart kiểm tra cấu trúc và quản lý vốn trước khi vào lệnh. (Mục đã tự xóa khỏi danh sách)"
                    )

            if choch_changed and not confirmed:
                ext_label = "Đỉnh 15m mới" if z["side"] == "short" else "Đáy 15m mới"
                old_txt = f"{old_choch:,.1f}" if old_choch is not None else "Chưa có"
                mode_txt = "nến 15m đóng" if CHOCH_REQUIRE_CLOSE else "giá vượt"
                cond_txt = "dưới" if z["side"] == "short" else "trên"
                dir_txt = "SHORT 📉" if z["side"] == "short" else "LONG 📈"
                send_tg(
                    f"🔄 <b>CẬP NHẬT MỐC CHoCH 15M — {label} #{z['id']}</b>\n"
                    f"• Phân loại: <b>{badge}</b>{note_line}\n"
                    f"• {ext_label}: <b>{z['ref_extreme']:,.1f}</b>\n"
                    f"• Mốc CHoCH: <b>{old_txt} ➔ {z['choch_level']:,.1f}</b>\n"
                    f"• Chờ {mode_txt} {cond_txt} <b>{z['choch_level']:,.1f}</b> để xác nhận {dir_txt}"
                )


if __name__ == "__main__":
    state = load_state()
    cleanup_finished_zones(state)
    process_telegram_commands(state)
    check_crypnuevo_sunday(state)
    ff_news.check_forex_factory_news(SESSION, state, send_tg)
    check_market(state)
    cleanup_finished_zones(state)
    save_state(state)