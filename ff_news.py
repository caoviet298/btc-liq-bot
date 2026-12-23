import html
import time
from datetime import datetime, timedelta, timezone

FF_FEED_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
FF_HEADERS = {"User-Agent": "btc-liq-bot/1.0 (+https://github.com)"}
VN_TZ = timezone(timedelta(hours=7))

# --- CẤU HÌNH BỘ LỌC TIN TỨC & NGHỈ LỄ ---
TARGET_CURRENCIES = ("USD",)            # Chỉ lọc Mỹ / USD
ALLOWED_IMPACTS = ("High", "Holiday")   # Chỉ lấy tin đỏ (High) và lịch nghỉ lễ Mỹ (Holiday)
PRE_ALERT_MINUTES = 30                  # Nhắn cảnh báo trước giờ ra tin đỏ 30 phút
DANGER_WINDOW_MINUTES = 30              # Khung giờ nhạy cảm ±30 phút quanh tin đỏ
CACHE_TTL_SECONDS = 6 * 3600            # Tải lại lịch tuần mỗi 6 tiếng
MORNING_BRIEF_HOUR_VN = 7               # Gửi điểm tin ngày từ sau 07:00 sáng (giờ VN)
CACHE_VERSION = 2                       # Đổi số này nếu thay đổi bộ lọc để ép tải lại lịch


def ensure_state(state):
    state.setdefault("ff_events", [])
    state.setdefault("ff_cache_ts", 0)
    state.setdefault("ff_cache_v", 0)
    state.setdefault("ff_notified", {})
    state.setdefault("ff_last_brief_date", None)


def _fetch_from_feed(session):
    r = session.get(FF_FEED_URL, headers=FF_HEADERS, timeout=20)
    if r.status_code != 200:
        print(f"[FF] HTTP {r.status_code}: {r.text[:160]}")
        return None

    events = []
    for item in r.json():
        country = str(item.get("country") or "").upper()
        impact = str(item.get("impact") or "").strip()
        if country not in TARGET_CURRENCIES or impact not in ALLOWED_IMPACTS:
            continue

        raw_date = str(item.get("date") or "").strip()
        if not raw_date:
            continue
        try:
            dt = datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            ts = int(dt.timestamp())
        except ValueError:
            continue

        events.append(
            {
                "title": str(item.get("title") or "").strip(),
                "country": country,
                "impact": impact,
                "ts": ts,
                "forecast": str(item.get("forecast") or "").strip(),
                "previous": str(item.get("previous") or "").strip(),
            }
        )

    events.sort(key=lambda e: (e["ts"], 0 if e["impact"] == "Holiday" else 1))
    return events


def get_weekly_events(session, state, force=False):
    ensure_state(state)
    now_ts = int(time.time())
    age = now_ts - int(state.get("ff_cache_ts") or 0)
    need_upgrade = state.get("ff_cache_v") != CACHE_VERSION

    ttl = 1800 if force else CACHE_TTL_SECONDS
    if not need_upgrade and state["ff_events"] and age < ttl:
        return state["ff_events"]

    try:
        fresh = _fetch_from_feed(session)
        if fresh is not None:
            state["ff_events"] = fresh
            state["ff_cache_ts"] = now_ts
            state["ff_cache_v"] = CACHE_VERSION
            return fresh
    except Exception as e:
        print(f"[FF] Lỗi tải lịch Forex Factory: {e}")

    return state["ff_events"]


def _get_btc_impact_hint(title, has_forecast=True):
    """Suy ra chiều biến động lý thuyết của BTC theo từng nhóm tin đỏ USD (dùng HTML entities chuẩn Telegram)."""
    t = (title or "").lower()

    # 1. Phát biểu / Biên bản / Tuyên bố (định tính)
    qualitative_kw = (
        "speaks",
        "speech",
        "statement",
        "press conference",
        "minutes",
        "testifies",
        "projections",
        "symposium",
        "remarks",
    )
    if any(k in t for k in qualitative_kw):
        return "BTC: Diều hâu ➔ Giảm 📉 | Bồ câu ➔ Tăng 📈"

    # 2. Thất nghiệp (Thực tế > Dự báo = kinh tế hạ nhiệt / USD giảm = BTC thường tăng)
    inverse_usd_kw = ("unemployment", "jobless")
    if any(k in t for k in inverse_usd_kw):
        return "BTC: &gt; Dự báo ➔ Tăng 📈 | &lt; Dự báo ➔ Giảm 📉"

    # 3. Lạm phát & Lãi suất (Thực tế > Dự báo = Fed cứng rắn / USD mạnh = BTC thường giảm)
    inflation_rate_kw = (
        "cpi",
        "pce",
        "ppi",
        "inflation",
        "federal funds rate",
        "interest rate",
        "hourly earnings",
        "employment cost",
    )
    if any(k in t for k in inflation_rate_kw):
        return "BTC: &gt; Dự báo ➔ Giảm 📉 | &lt; Dự báo ➔ Tăng 📈"

    # 4. Tăng trưởng & Việc làm (nghịch USD theo lý thuyết nhưng dễ giật 2 đầu)
    growth_jobs_kw = (
        "gdp",
        "non-farm",
        "adp",
        "jolts",
        "retail sales",
        "pmi",
        "consumer confidence",
        "consumer sentiment",
        "durable goods",
        "home sales",
        "empire state",
        "philly fed",
    )
    if any(k in t for k in growth_jobs_kw):
        return "BTC: &gt; Dự báo ➔ Giảm 📉 | &lt; Dự báo ➔ Tăng 📈 (dễ giật 2 đầu)"

    if not has_forecast:
        return "BTC: Biến động mạnh theo nội dung / số liệu công bố"

    # Mặc định theo chuẩn Forex Factory (> Dự báo = tốt cho USD = áp lực giảm lên BTC)
    return "BTC: &gt; Dự báo ➔ Giảm 📉 | &lt; Dự báo ➔ Tăng 📈"


def _format_high_event_line(e, sub_indent="     "):
    meta = []
    if e.get("forecast"):
        meta.append(f"Dự báo: {html.escape(e['forecast'])}")
    if e.get("previous"):
        meta.append(f"Kỳ trước: {html.escape(e['previous'])}")
    meta_txt = f" <i>({' | '.join(meta)})</i>" if meta else ""
    hint = _get_btc_impact_hint(e.get("title"), has_forecast=bool(e.get("forecast")))
    return f"🔴 <b>{html.escape(e['title'])}</b>{meta_txt}\n{sub_indent}↳ <i>{hint}</i>"


def _group_by_ts(events):
    grouped = {}
    for e in events:
        grouped.setdefault(e["ts"], []).append(e)
    return sorted(grouped.items(), key=lambda x: x[0])


def check_forex_factory_news(session, state, send_tg):
    """Chạy định kỳ: gửi điểm tin sáng (tin đỏ + nghỉ lễ) và cảnh báo trước tin đỏ 30 phút."""
    ensure_state(state)
    events = get_weekly_events(session, state, force=False)
    if not events:
        return

    now_ts = int(time.time())
    now_vn = datetime.now(VN_TZ)
    today_str = now_vn.strftime("%Y-%m-%d")

    state["ff_notified"] = {
        k: v for k, v in state["ff_notified"].items() if now_ts - int(v) <= 7 * 86400
    }

    # 1. Điểm tin sáng (1 lần/ngày sau 07:00 VN nếu có tin đỏ USD hoặc nghỉ lễ Mỹ)
    if now_vn.hour >= MORNING_BRIEF_HOUR_VN and state.get("ff_last_brief_date") != today_str:
        today_holidays = [
            e
            for e in events
            if e["impact"] == "Holiday"
            and datetime.fromtimestamp(e["ts"], VN_TZ).strftime("%Y-%m-%d") == today_str
        ]
        today_highs = [
            e
            for e in events
            if e["impact"] == "High"
            and datetime.fromtimestamp(e["ts"], VN_TZ).strftime("%Y-%m-%d") == today_str
            and e["ts"] >= now_ts - 600
        ]
        state["ff_last_brief_date"] = today_str

        if today_holidays or today_highs:
            lines = [f"📅 <b>LỊCH USD HÔM NAY ({now_vn.strftime('%d/%m')})</b>"]

            if today_holidays:
                lines.append("\n🏖️ <b>NGHỈ LỄ MỸ (Cả ngày):</b>")
                for e in today_holidays:
                    lines.append(f"   • <b>{html.escape(e['title'])}</b>")
                lines.append("   <i>⚠️ Thanh khoản mỏng, ít lực đẩy và dễ quét râu khó đoán — cân nhắc hạn chế trade.</i>")

            if today_highs:
                lines.append("\n🔴 <b>TIN ĐỎ USD (giờ VN):</b>")
                for ts, group in _group_by_ts(today_highs):
                    dt_vn = datetime.fromtimestamp(ts, VN_TZ)
                    start_avoid = (dt_vn - timedelta(minutes=DANGER_WINDOW_MINUTES)).strftime("%H:%M")
                    end_avoid = (dt_vn + timedelta(minutes=DANGER_WINDOW_MINUTES)).strftime("%H:%M")
                    lines.append(f"⏰ <b>{dt_vn.strftime('%H:%M')}</b> (Né trade: {start_avoid} – {end_avoid})")
                    for e in group:
                        lines.append(f"   • {_format_high_event_line(e, sub_indent='     ')}")

            send_tg("\n".join(lines))

    # 2. Cảnh báo trước giờ ra tin đỏ 30 phút (không chạy cho Holiday)
    high_events = [e for e in events if e["impact"] == "High"]
    for ts, group in _group_by_ts(high_events):
        mins_left = (ts - now_ts) / 60.0
        key = f"pre_{ts}"
        if 0 < mins_left <= (PRE_ALERT_MINUTES + 5) and key not in state["ff_notified"]:
            dt_vn = datetime.fromtimestamp(ts, VN_TZ)
            resume_vn = (dt_vn + timedelta(minutes=DANGER_WINDOW_MINUTES)).strftime("%H:%M")
            lines = [
                "🚨 <b>SẮP CÓ TIN ĐỎ USD — TẠM NGỪNG TRADE</b>",
                f"⏰ Thời gian công bố: <b>{dt_vn.strftime('%H:%M')}</b> (còn khoảng <b>{max(1, round(mins_left))} phút</b>)\n",
            ]
            for e in group:
                lines.append(f"• {_format_high_event_line(e, sub_indent='  ')}")
            lines.append(
                f"\n⛔ <b>Khuyến nghị:</b> Hạn chế mở lệnh mới, cân nhắc quản lý SL/đòn bẩy cho tới sau <b>{resume_vn}</b>."
            )
            send_tg("\n".join(lines))
            state["ff_notified"][key] = now_ts


def get_active_news_warning(state):
    """Trả về dòng cảnh báo nếu đang gần tin đỏ USD (±30p) hoặc đang trong ngày nghỉ lễ Mỹ."""
    events = state.get("ff_events") or []
    if not events:
        return ""

    now_ts = int(time.time())
    warnings = []

    # 1. Kiểm tra tin đỏ trong vòng ±30 phút
    window_sec = DANGER_WINDOW_MINUTES * 60
    active_high = [
        e for e in events if e["impact"] == "High" and abs(e["ts"] - now_ts) <= window_sec
    ]
    if active_high:
        nearest_ts = min(active_high, key=lambda e: abs(e["ts"] - now_ts))["ts"]
        same_slot = [e for e in active_high if e["ts"] == nearest_ts]
        titles = ", ".join(html.escape(e["title"]) for e in same_slot)
        dt_vn = datetime.fromtimestamp(nearest_ts, VN_TZ).strftime("%H:%M")
        diff_min = max(1, round(abs(nearest_ts - now_ts) / 60))
        if nearest_ts >= now_ts:
            warnings.append(
                f"• ⚠️ <b>CẢNH BÁO TIN MỸ:</b> {titles} lúc <b>{dt_vn}</b> (còn ~{diff_min}p) — Cẩn thận quét 2 đầu!"
            )
        else:
            warnings.append(
                f"• ⚠️ <b>VỪA RA TIN MỸ:</b> {titles} lúc <b>{dt_vn}</b> (cách đây ~{diff_min}p) — Chờ giá ổn định!"
            )

    # 2. Kiểm tra ngày nghỉ lễ Mỹ (từ ~07:00 VN ngày lễ đến hết phiên Mỹ rạng sáng hôm sau)
    active_holidays = [
        e
        for e in events
        if e["impact"] == "Holiday" and (e["ts"] - 5 * 3600) <= now_ts <= (e["ts"] + 20 * 3600)
    ]
    if active_holidays:
        h_titles = ", ".join(html.escape(e["title"]) for e in active_holidays)
        warnings.append(
            f"• 🏖️ <b>NGHỈ LỄ MỸ:</b> {h_titles} — Thanh khoản thấp, giá khó đoán, cân nhắc giảm vol hoặc đứng ngoài!"
        )

    return "\n".join(warnings)


def handle_news_command(session, state, send_tg):
    """Xử lý lệnh /news: hiển thị tin đỏ USD và ngày nghỉ lễ Mỹ còn lại trong tuần."""
    events = get_weekly_events(session, state, force=True)
    now_ts = int(time.time())
    upcoming = [
        e
        for e in events
        if (e["impact"] == "Holiday" and e["ts"] + 20 * 3600 >= now_ts)
        or (e["impact"] == "High" and e["ts"] >= now_ts - 1800)
    ]

    if not upcoming:
        send_tg("✅ Không còn tin đỏ USD hay ngày nghỉ lễ Mỹ nào trong phần còn lại của tuần này.")
        return

    day_names = ["T2", "T3", "T4", "T5", "T6", "T7", "CN"]
    by_day = {}
    for e in upcoming:
        dt_vn = datetime.fromtimestamp(e["ts"], VN_TZ)
        day_key = dt_vn.strftime("%Y-%m-%d")
        day_label = f"{day_names[dt_vn.weekday()]} {dt_vn.strftime('%d/%m')}"
        by_day.setdefault(day_key, {"label": day_label, "holidays": [], "highs": []})
        if e["impact"] == "Holiday":
            by_day[day_key]["holidays"].append(e)
        else:
            by_day[day_key]["highs"].append(e)

    lines = ["📅 <b>TIN ĐỎ USD & NGHỈ LỄ MỸ TRONG TUẦN (GIỜ VN)</b>"]
    for day_key in sorted(by_day.keys()):
        info = by_day[day_key]
        lines.append(f"\n📌 <b>{info['label']}</b>")
        for e in info["holidays"]:
            lines.append(f"🏖️ <b>Cả ngày (Nghỉ lễ Mỹ):</b> {html.escape(e['title'])}")
        for ts, group in _group_by_ts(info["highs"]):
            dt_vn = datetime.fromtimestamp(ts, VN_TZ)
            lines.append(f"⏰ <b>{dt_vn.strftime('%H:%M')}</b>")
            for e in group:
                lines.append(f"   • {_format_high_event_line(e, sub_indent='     ')}")

    send_tg("\n".join(lines))