import html
import re
import time
from datetime import datetime, timedelta, timezone

FF_FEED_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
TV_CALENDAR_URL = "https://economic-calendar.tradingview.com/events"
BIQUOTE_CALENDAR_URL = "https://biquote.io/api/calendar"

FF_HEADERS = {"User-Agent": "btc-liq-bot/1.0 (+https://github.com)"}
TV_HEADERS = {
    "Origin": "https://www.tradingview.com",
    "Referer": "https://www.tradingview.com/",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
}
VN_TZ = timezone(timedelta(hours=7))

# --- CẤU HÌNH BỘ LỌC TIN TỨC, NGHỈ LỄ & QUÉT SỐ LIỆU THỰC TẾ ---
TARGET_CURRENCIES = ("USD",)            # Chỉ lọc Mỹ / USD
ALLOWED_IMPACTS = ("High", "Holiday")   # Chỉ lấy tin đỏ (High) và lịch nghỉ lễ Mỹ (Holiday)
PRE_ALERT_MINUTES = 30                  # Nhắn cảnh báo trước giờ ra tin đỏ 30 phút
DANGER_WINDOW_MINUTES = 30              # Khung giờ nhạy cảm ±30 phút quanh tin đỏ
ACTUAL_LOOKBACK_MINUTES = 45            # Theo dõi lấy số thực tế trong 45 phút sau giờ ra tin
ACTUAL_BUNDLE_WAIT_SECONDS = 360        # Chờ tối đa 6 phút để gom đủ các tin cùng khung giờ
CACHE_TTL_SECONDS = 6 * 3600            # Tải lại lịch tuần Forex Factory mỗi 6 tiếng
MORNING_BRIEF_HOUR_VN = 7               # Gửi điểm tin ngày từ sau 07:00 sáng (giờ VN)
CACHE_VERSION = 2

QUALITATIVE_KW = (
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
INVERSE_USD_KW = ("unemployment", "jobless")
INFLATION_RATE_KW = (
    "cpi",
    "pce",
    "ppi",
    "inflation",
    "federal funds rate",
    "interest rate",
    "hourly earnings",
    "employment cost",
)
GROWTH_JOBS_KW = (
    "gdp",
    "non-farm",
    "nonfarm",
    "payrolls",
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

STOP_WORDS = {
    "us",
    "usa",
    "united",
    "states",
    "index",
    "rate",
    "change",
    "growth",
    "price",
    "prices",
    "number",
    "total",
    "of",
    "the",
    "for",
    "and",
    "in",
}

SYNONYM_GROUPS = [
    ("unemployment claims", "initial jobless claims", "jobless claims"),
    ("non-farm employment change", "nonfarm payrolls", "non farm payrolls"),
    ("adp non-farm employment change", "adp employment change"),
    ("federal funds rate", "fed interest rate decision", "interest rate decision"),
    ("uom consumer sentiment", "michigan consumer sentiment"),
    ("final gdp", "gdp growth rate", "gdp"),
    ("advance gdp", "gdp growth rate", "gdp"),
    ("prelim gdp", "gdp growth rate", "gdp"),
    ("ism manufacturing pmi", "ism manufacturing"),
    ("ism services pmi", "ism services", "ism non-manufacturing"),
    ("core pce price index", "core pce"),
    ("core cpi", "core inflation"),
    ("core ppi", "core producer prices"),
    ("core retail sales", "retail sales ex autos"),
]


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


def _is_qualitative_event(title):
    t = (title or "").lower()
    return any(k in t for k in QUALITATIVE_KW)


def _get_indicator_category(title):
    t = (title or "").lower()
    if _is_qualitative_event(t):
        return "qualitative"
    if any(k in t for k in INVERSE_USD_KW):
        return "inverse_usd"
    if any(k in t for k in INFLATION_RATE_KW):
        return "inflation_rate"
    if any(k in t for k in GROWTH_JOBS_KW):
        return "growth_jobs"
    return "default_usd"


def _get_btc_impact_hint(title, has_forecast=True):
    """Chiều biến động lý thuyết của BTC (trước giờ ra tin)."""
    cat = _get_indicator_category(title)
    if cat == "qualitative":
        return "BTC: Diều hâu ➔ Giảm 📉 | Bồ câu ➔ Tăng 📈"
    if cat == "inverse_usd":
        return "BTC: &gt; Dự báo ➔ Tăng 📈 | &lt; Dự báo ➔ Giảm 📉"
    if cat == "inflation_rate":
        return "BTC: &gt; Dự báo ➔ Giảm 📉 | &lt; Dự báo ➔ Tăng 📈"
    if cat == "growth_jobs":
        return "BTC: &gt; Dự báo ➔ Giảm 📉 | &lt; Dự báo ➔ Tăng 📈 (dễ giật 2 đầu)"
    if not has_forecast:
        return "BTC: Biến động mạnh theo nội dung / số liệu công bố"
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


# --- LẤY SỐ LIỆU THỰC TẾ (ACTUAL) TỪ TRADINGVIEW & BIQUOTE ---

def _parse_iso_ts(raw_date):
    if not raw_date:
        return None
    try:
        dt = datetime.fromisoformat(str(raw_date).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return None


def _to_float(val):
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (ValueError, TypeError):
        return None


def _parse_ff_number(raw):
    """Đọc số từ chuỗi Forex Factory (vd '0.2%', '215K', '-1.5B') trả về (số, hậu tố)."""
    if not raw:
        return None, ""
    s = str(raw).strip().replace(",", "")
    m = re.match(r"^([+-]?\d+(?:\.\d+)?)\s*(%|K|M|B|T)?$", s, flags=re.IGNORECASE)
    if not m:
        return None, ""
    return float(m.group(1)), (m.group(2) or "").upper()


def _format_metric(val, unit="", scale=""):
    if val is None:
        return "N/A"
    num_str = f"{val:.2f}".rstrip("0").rstrip(".")
    if num_str == "-0":
        num_str = "0"
    u = (unit or "").strip()
    sc = (scale or "").strip().upper()
    if u == "%":
        return f"{num_str}%"
    if sc in ("K", "M", "B", "T"):
        return f"{num_str}{sc}"
    if u and u.lower() not in ("currency", "usd", "none", "points", "index"):
        return f"{num_str}{u}"
    return num_str


def _fetch_actuals_tradingview(session, start_ts, end_ts):
    from_str = datetime.fromtimestamp(start_ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    to_str = datetime.fromtimestamp(end_ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    try:
        r = session.get(
            TV_CALENDAR_URL,
            params={"from": from_str, "to": to_str, "countries": "US"},
            headers=TV_HEADERS,
            timeout=20,
        )
        if r.status_code != 200:
            print(f"[TV-Cal] HTTP {r.status_code}: {r.text[:160]}")
            return []
        payload = r.json()
        rows = payload.get("result") if isinstance(payload, dict) else payload
        if not isinstance(rows, list):
            return []

        parsed = []
        for item in rows:
            actual = _to_float(item.get("actual"))
            ts = _parse_iso_ts(item.get("date"))
            title = str(item.get("title") or item.get("indicator") or "").strip()
            if actual is None or ts is None or not title:
                continue
            parsed.append(
                {
                    "title": title,
                    "ts": ts,
                    "actual": actual,
                    "forecast": _to_float(item.get("forecast")),
                    "previous": _to_float(item.get("previous")),
                    "unit": str(item.get("unit") or "").strip(),
                    "scale": str(item.get("scale") or "").strip(),
                    "source": "TradingView",
                }
            )
        return parsed
    except Exception as e:
        print(f"[TV-Cal] Lỗi tải số liệu thực tế: {e}")
        return []


def _fetch_actuals_biquote(session, start_ts, end_ts):
    from_str = datetime.fromtimestamp(start_ts - 86400, timezone.utc).strftime("%Y-%m-%d")
    to_str = datetime.fromtimestamp(end_ts + 86400, timezone.utc).strftime("%Y-%m-%d")
    mult_map = {"thousands": "K", "millions": "M", "billions": "B", "trillions": "T"}
    try:
        r = session.get(
            BIQUOTE_CALENDAR_URL,
            params={"from": from_str, "to": to_str, "countries": "US"},
            headers=FF_HEADERS,
            timeout=20,
        )
        if r.status_code != 200:
            print(f"[BiQuote] HTTP {r.status_code}: {r.text[:160]}")
            return []
        payload = r.json()
        rows = payload.get("data") if isinstance(payload, dict) else payload
        if not isinstance(rows, list):
            return []

        parsed = []
        for item in rows:
            actual = _to_float(item.get("actual"))
            ts = _parse_iso_ts(item.get("time") or item.get("date"))
            title = str(item.get("name") or item.get("title") or "").strip()
            if actual is None or ts is None or not title:
                continue
            if not (start_ts <= ts <= end_ts):
                continue
            raw_unit = str(item.get("unit") or "").strip().lower()
            unit = "%" if raw_unit in ("%", "percent", "percentage") else raw_unit
            scale = mult_map.get(str(item.get("multiplier") or "").strip().lower(), "")
            parsed.append(
                {
                    "title": title,
                    "ts": ts,
                    "actual": actual,
                    "forecast": _to_float(item.get("forecast")),
                    "previous": _to_float(item.get("previous")),
                    "unit": unit,
                    "scale": scale,
                    "source": "biquote",
                }
            )
        return parsed
    except Exception as e:
        print(f"[BiQuote] Lỗi tải số liệu thực tế: {e}")
        return []


def _fetch_released_us_actuals(session, start_ts, end_ts):
    rows = _fetch_actuals_tradingview(session, start_ts, end_ts)
    if rows:
        return rows
    return _fetch_actuals_biquote(session, start_ts, end_ts)


def _normalize_title(title):
    s = (title or "").lower()
    s = s.replace("m/m", " mom ").replace("q/q", " qoq ").replace("y/y", " yoy ")
    s = s.replace("non-farm", "nonfarm").replace("non farm", "nonfarm")
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _extract_period(norm_text):
    for p in ("mom", "qoq", "yoy"):
        if re.search(rf"\b{p}\b", norm_text):
            return p
    return None


def _title_match_score(ff_title, ext_title):
    n_ff = _normalize_title(ff_title)
    n_ext = _normalize_title(ext_title)

    # Không ghép nhầm Core với không-Core
    if ("core" in n_ff.split()) != ("core" in n_ext.split()):
        return 0.0

    # Không ghép nhầm kỳ MoM / QoQ / YoY nếu cả hai đều có ghi rõ kỳ
    p_ff = _extract_period(n_ff)
    p_ext = _extract_period(n_ext)
    if p_ff and p_ext and p_ff != p_ext:
        return 0.0

    # Kiểm tra cụm từ đồng nghĩa trực tiếp
    for grp in SYNONYM_GROUPS:
        norm_grp = [_normalize_title(g) for g in grp]
        if any(g in n_ff for g in norm_grp) and any(g in n_ext for g in norm_grp):
            bonus = 0.15 if (p_ff and p_ff == p_ext) else 0.0
            return 0.85 + bonus

    tok_ff = {t for t in n_ff.split() if t not in STOP_WORDS and len(t) >= 2}
    tok_ext = {t for t in n_ext.split() if t not in STOP_WORDS and len(t) >= 2}
    if not tok_ff or not tok_ext:
        return 0.0

    inter = tok_ff & tok_ext
    if not inter:
        return 0.0
    return len(inter) / max(len(tok_ff), len(tok_ext))


def _match_actual_event(ff_event, ext_events):
    best = None
    best_score = 0.0
    for ext in ext_events:
        if abs(ext["ts"] - ff_event["ts"]) > 300:
            continue
        score = _title_match_score(ff_event["title"], ext["title"])
        if score > best_score:
            best_score = score
            best = ext
    return best if best_score >= 0.35 else None


def _evaluate_btc_reaction(ff_event, ext_match):
    """So sánh Actual vs Forecast và trả về chiều biến động lý thuyết cho BTC."""
    actual = ext_match["actual"]
    unit = ext_match.get("unit", "")
    scale = ext_match.get("scale", "")

    # Ưu tiên so sánh với Forecast cùng nguồn (đảm bảo tuyệt đối cùng đơn vị)
    ref_val = ext_match.get("forecast")
    ref_label = "dự báo"

    if ref_val is None and ff_event.get("forecast"):
        ff_num, ff_suf = _parse_ff_number(ff_event["forecast"])
        if ff_num is not None:
            ref_val = ff_num
            if not unit and ff_suf == "%":
                unit = "%"
            if not scale and ff_suf in ("K", "M", "B", "T"):
                scale = ff_suf

    if ref_val is None:
        ref_val = ext_match.get("previous")
        ref_label = "kỳ trước"

    actual_str = _format_metric(actual, unit, scale)
    forecast_str = (
        ff_event["forecast"]
        if ff_event.get("forecast")
        else (_format_metric(ext_match.get("forecast"), unit, scale) if ext_match.get("forecast") is not None else "N/A")
    )
    prev_str = (
        ff_event["previous"]
        if ff_event.get("previous")
        else (_format_metric(ext_match.get("previous"), unit, scale) if ext_match.get("previous") is not None else "N/A")
    )

    if ref_val is None:
        return {
            "actual_str": actual_str,
            "forecast_str": forecast_str,
            "prev_str": prev_str,
            "cmp_str": "Không có mốc dự báo để so sánh",
            "btc_dir": 0,
            "btc_text": "Theo dõi phản ứng giá thực tế",
        }

    diff = actual - ref_val
    cat = _get_indicator_category(ff_event["title"])

    if abs(diff) <= 1e-6:
        return {
            "actual_str": actual_str,
            "forecast_str": forecast_str,
            "prev_str": prev_str,
            "cmp_str": f"Bằng {ref_label}",
            "btc_dir": 0,
            "btc_text": "Trung tính ⚖️",
        }

    diff_sign = "+" if diff > 0 else "-"
    diff_str = f"{diff_sign}{_format_metric(abs(diff), unit, scale)}"
    higher = diff > 0
    cmp_word = "Cao hơn" if higher else "Thấp hơn"
    cmp_str = f"{cmp_word} {ref_label} ({diff_str})"

    if cat == "inverse_usd":
        # Thất nghiệp tăng -> USD yếu -> BTC thiên hướng tăng
        btc_dir = 1 if higher else -1
        btc_text = "Thiên hướng TĂNG 📈" if btc_dir == 1 else "Thiên hướng GIẢM 📉"
    elif cat == "growth_jobs":
        # Tăng trưởng/Việc làm mạnh -> USD mạnh -> BTC thiên hướng giảm (dễ giật 2 đầu)
        btc_dir = -1 if higher else 1
        btc_text = (
            "Thiên hướng GIẢM 📉 (dễ giật 2 đầu)"
            if btc_dir == -1
            else "Thiên hướng TĂNG 📈 (dễ giật 2 đầu)"
        )
    else:
        # Lạm phát / Lãi suất / mặc định USD: Thực tế > Dự báo -> BTC thiên hướng giảm
        btc_dir = -1 if higher else 1
        btc_text = "Thiên hướng GIẢM 📉" if btc_dir == -1 else "Thiên hướng TĂNG 📈"

    return {
        "actual_str": actual_str,
        "forecast_str": forecast_str,
        "prev_str": prev_str,
        "cmp_str": cmp_str,
        "btc_dir": btc_dir,
        "btc_text": btc_text,
    }


def _check_released_actuals(session, state, high_events, send_tg, now_ts):
    """Kiểm tra và gửi báo cáo ngay khi tin đỏ USD vừa có số liệu thực tế (Actual)."""
    pending_slots = []
    for ts, group in _group_by_ts(high_events):
        key = f"actual_{ts}"
        if key in state["ff_notified"]:
            continue
        elapsed = now_ts - ts
        if 0 <= elapsed <= ACTUAL_LOOKBACK_MINUTES * 60:
            numeric_group = [e for e in group if not _is_qualitative_event(e["title"])]
            if numeric_group:
                pending_slots.append((ts, numeric_group))

    if not pending_slots:
        return

    min_ts = min(ts for ts, _ in pending_slots) - 1800
    max_ts = max(ts for ts, _ in pending_slots) + 1800
    ext_events = _fetch_released_us_actuals(session, min_ts, max_ts)
    if not ext_events:
        return

    for ts, numeric_group in pending_slots:
        matched_pairs = []
        missing_titles = []
        for ff_e in numeric_group:
            m = _match_actual_event(ff_e, ext_events)
            if m:
                matched_pairs.append((ff_e, m))
            else:
                missing_titles.append(ff_e["title"])

        if not matched_pairs:
            continue

        # Nếu khung giờ có nhiều tin và còn tin chưa lên số, chờ thêm trong 6 phút đầu để gom chung 1 tin
        if missing_titles and (now_ts - ts) < ACTUAL_BUNDLE_WAIT_SECONDS:
            continue

        dt_vn = datetime.fromtimestamp(ts, VN_TZ)
        lines = [
            f"📊 <b>KẾT QUẢ TIN ĐỎ USD — {dt_vn.strftime('%H:%M')} ({dt_vn.strftime('%d/%m')})</b>"
        ]

        dirs = []
        for ff_e, ext_m in matched_pairs:
            ev = _evaluate_btc_reaction(ff_e, ext_m)
            dirs.append(ev["btc_dir"])
            lines.append(
                f"\n• 🔴 <b>{html.escape(ff_e['title'])}</b>\n"
                f"   • Thực tế: <b>{html.escape(ev['actual_str'])}</b> | "
                f"Dự báo: {html.escape(ev['forecast_str'])} | Kỳ trước: {html.escape(ev['prev_str'])}\n"
                f"   • So sánh: <b>{html.escape(ev['cmp_str'])}</b> ➔ <b>{ev['btc_text']}</b>"
            )

        if missing_titles:
            miss_txt = ", ".join(html.escape(t) for t in missing_titles)
            lines.append(f"\n• ⏳ <i>Chưa có số liệu tự động cho: {miss_txt}</i>")

        has_bull = any(d > 0 for d in dirs)
        has_bear = any(d < 0 for d in dirs)
        if has_bull and has_bear:
            summary = "⚠️ <b>TỔNG HỢP: XUNG ĐỘT TIN (TRÁI CHIỀU)</b> — Dễ quét 2 đầu mạnh, đứng ngoài chờ cấu trúc 15m ổn định!"
        elif has_bull:
            summary = "📈 <b>TỔNG HỢP LÝ THUYẾT: THIÊN HƯỚNG TĂNG CHO BTC</b>"
        elif has_bear:
            summary = "📉 <b>TỔNG HỢP LÝ THUYẾT: THIÊN HƯỚNG GIẢM CHO BTC</b>"
        else:
            summary = "⚖️ <b>TỔNG HỢP LÝ THUYẾT: TRUNG TÍNH (ĐÚNG DỰ BÁO)</b> — Chạy tiếp theo cấu trúc kỹ thuật."

        lines.append(f"\n{summary}")
        lines.append("<i>Lưu ý: Chiều dự báo theo tương quan vĩ mô cơ bản; nên chờ nến 15m xác nhận cấu trúc trước khi vào lệnh.</i>")

        send_tg("\n".join(lines))
        state["ff_notified"][f"actual_{ts}"] = now_ts


def check_forex_factory_news(session, state, send_tg):
    """Chạy định kỳ: điểm tin sáng, cảnh báo trước 30 phút và báo kết quả thực tế sau giờ ra tin."""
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

    # 3. Tự động báo kết quả thực tế (Actual) + dự báo chiều BTC sau giờ công bố
    _check_released_actuals(session, state, high_events, send_tg, now_ts)


def get_active_news_warning(state):
    """Trả về dòng cảnh báo nếu đang gần tin đỏ USD (±30p) hoặc đang trong ngày nghỉ lễ Mỹ."""
    events = state.get("ff_events") or []
    if not events:
        return ""

    now_ts = int(time.time())
    warnings = []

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