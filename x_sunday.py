import html
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

FX_API = "https://api.fxtwitter.com/2"
FX_HEADERS = {"User-Agent": "btc-liq-bot/1.0 (+https://github.com)"}
TARGET_HANDLE = "CrypNuevo"
SUNDAY_KEYWORDS = ("sunday update", "btc sunday", "sunday thread")


def extract_tweet_id(text_or_url):
    text_or_url = (text_or_url or "").strip()
    if text_or_url.isdigit():
        return text_or_url
    m = re.search(r"(?:status|statuses)/(\d+)", text_or_url)
    return m.group(1) if m else None


def _strip_html(raw):
    clean = re.sub(r"<br\s*/?>", "\n", raw or "", flags=re.IGNORECASE)
    clean = re.sub(r"<[^>]+>", " ", clean)
    return html.unescape(re.sub(r"[ \t]+", " ", clean)).strip()


def _parse_ts(item):
    for key in ("created_timestamp", "timestamp"):
        if item.get(key):
            try:
                return int(float(item[key]))
            except (ValueError, TypeError):
                pass
    for key in ("created_at", "pubDate"):
        if item.get(key):
            try:
                return int(parsedate_to_datetime(item[key]).timestamp())
            except Exception:
                pass
    return 0


def _normalize_tweet(raw):
    if not isinstance(raw, dict):
        return None
    tid = str(raw.get("id") or raw.get("status_id") or "")
    if not tid:
        tid = extract_tweet_id(raw.get("url") or "") or ""
    if not tid:
        return None

    text = raw.get("text") or ""
    if not text and isinstance(raw.get("raw_text"), dict):
        text = raw["raw_text"].get("text") or ""

    author_obj = raw.get("author") or {}
    author = (
        author_obj.get("screen_name")
        or author_obj.get("username")
        or raw.get("screen_name")
        or ""
    )

    return {
        "id": tid,
        "text": text.strip(),
        "author": author.lstrip("@"),
        "ts": _parse_ts(raw),
        "url": raw.get("url") or f"https://x.com/{TARGET_HANDLE}/status/{tid}",
    }


def _collect_tweet_list(payload):
    """Trích xuất danh sách tweet từ nhiều cấu trúc JSON khác nhau của FxTwitter."""
    found = []

    def walk(obj):
        if isinstance(obj, list):
            for el in obj:
                walk(el)
        elif isinstance(obj, dict):
            if ("text" in obj or "raw_text" in obj) and ("id" in obj or "url" in obj):
                norm = _normalize_tweet(obj)
                if norm and norm["text"]:
                    found.append(norm)
            for key in ("statuses", "tweets", "thread", "conversation", "replies", "results", "items", "tweet", "data"):
                if key in obj:
                    walk(obj[key])

    walk(payload)
    dedup = {}
    for t in found:
        if t["id"] not in dedup or len(t["text"]) > len(dedup[t["id"]]["text"]):
            dedup[t["id"]] = t
    return sorted(dedup.values(), key=lambda x: (x["ts"], int(x["id"]) if x["id"].isdigit() else 0))


def fetch_profile_statuses(session, handle=TARGET_HANDLE, count=30):
    """Lấy các bài gần nhất của @CrypNuevo (ưu tiên JSON API v2, dự phòng RSS)."""
    # 1. FxTwitter API v2
    try:
        r = session.get(
            f"{FX_API}/profile/{handle}/statuses",
            params={"count": count},
            headers=FX_HEADERS,
            timeout=20,
        )
        if r.status_code == 200:
            tweets = _collect_tweet_list(r.json())
            if tweets:
                return tweets
    except Exception as e:
        print(f"[X] FxTwitter API v2 fallback: {e}")

    # 2. Dự phòng FxTwitter RSS feed
    try:
        r = session.get(
            f"https://fxtwitter.com/{handle}/feed.xml",
            params={"with_replies": 1, "count": count},
            headers=FX_HEADERS,
            timeout=20,
        )
        if r.status_code == 200 and r.text.strip():
            root = ET.fromstring(r.text)
            tweets = []
            for item in root.findall(".//item"):
                link = (item.findtext("link") or "").strip()
                tid = extract_tweet_id(link)
                desc = _strip_html(item.findtext("description") or item.findtext("title") or "")
                pub = item.findtext("pubDate") or ""
                ts = _parse_ts({"pubDate": pub})
                if tid and desc:
                    tweets.append(
                        {
                            "id": tid,
                            "text": desc,
                            "author": handle,
                            "ts": ts,
                            "url": f"https://x.com/{handle}/status/{tid}",
                        }
                    )
            return sorted(tweets, key=lambda x: (x["ts"], int(x["id"]) if x["id"].isdigit() else 0))
    except Exception as e:
        print(f"[X] FxTwitter RSS lỗi: {e}")

    return []


def fetch_full_thread(session, tweet_id, handle=TARGET_HANDLE, profile_tweets=None):
    """Gom toàn bộ chuỗi bài (thread) từ một tweet ID."""
    collected = {}

    for endpoint in (
        f"{FX_API}/thread/{tweet_id}",
        f"{FX_API}/conversation/{tweet_id}",
        f"https://api.fxtwitter.com/{handle}/status/{tweet_id}",
    ):
        try:
            r = session.get(endpoint, headers=FX_HEADERS, timeout=20)
            if r.status_code != 200:
                continue
            for t in _collect_tweet_list(r.json()):
                if not t["author"] or t["author"].lower() == handle.lower():
                    collected[t["id"]] = t
        except Exception as e:
            print(f"[X] Lỗi đọc {endpoint}: {e}")

    # Bổ sung các bài cùng tác giả đăng trong vòng ±90 phút quanh bài gốc (nếu API cắt bớt reply)
    if profile_tweets and tweet_id in collected and collected[tweet_id]["ts"]:
        root_ts = collected[tweet_id]["ts"]
        for t in profile_tweets:
            if t["ts"] and abs(t["ts"] - root_ts) <= 5400:
                if not t["author"] or t["author"].lower() == handle.lower():
                    collected.setdefault(t["id"], t)

    return sorted(
        collected.values(),
        key=lambda x: (x["ts"], int(x["id"]) if x["id"].isdigit() else 0),
    )


def find_latest_sunday_update(session, handle=TARGET_HANDLE, max_age_hours=72):
    """Tìm bài BTC Sunday Update gần nhất của @CrypNuevo."""
    tweets = fetch_profile_statuses(session, handle=handle, count=35)
    if not tweets:
        return None, []

    now_ts = int(time.time())
    candidates = []
    for t in tweets:
        low_txt = t["text"].lower()
        if any(kw in low_txt for kw in SUNDAY_KEYWORDS):
            if not max_age_hours or not t["ts"] or (now_ts - t["ts"]) <= max_age_hours * 3600:
                candidates.append(t)

    if not candidates:
        return None, []

    # Ưu tiên bài đầu tiên của đợt Sunday Update gần nhất
    latest_ts = max(c["ts"] for c in candidates)
    same_batch = [c for c in candidates if abs(latest_ts - c["ts"]) <= 7200]
    root_tweet = same_batch[0]
    thread = fetch_full_thread(session, root_tweet["id"], handle=handle, profile_tweets=tweets)
    return root_tweet, (thread or [root_tweet])


def extract_pois_with_gemini(session, thread_tweets, current_price):
    """Dùng Gemini API trích xuất POI & Liquidation Zone từ nội dung chuỗi bài X."""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return {
            "summary": "Chưa cấu hình GEMINI_API_KEY trong GitHub Secrets nên chưa thể đọc tự động bằng AI.",
            "items": [],
            "error": "MISSING_API_KEY",
        }

    joined_text = "\n\n---\n\n".join(
        f"[Bài {idx + 1}]\n{t['text']}" for idx, t in enumerate(thread_tweets)
    )

    prompt = f"""Bạn là trợ lý phân tích giao dịch BTC (Bitcoin).
Hãy đọc chuỗi bài phân tích BTC Sunday Update dưới đây của @CrypNuevo và trích xuất các mốc giá đáng chú ý để giao dịch trong tuần.

Giá BTC hiện tại: {current_price:,.1f} USDT.

Quy tắc trích xuất:
1. Chuyển đổi tất cả ký hiệu viết tắt sang số chính xác (ví dụ: "$52k" -> 52000, "$44k" -> 44000, "$48.5k" -> 48500).
2. Chỉ lấy các mốc giá hành động được (POI - Point of Interest như vùng Open Interest lớn, hỗ trợ/kháng cự mạnh, 4H/1W EMA, vùng range; hoặc Liquidation Zone / cụm thanh lý). Bỏ qua các mốc giá lịch sử đã cũ hoặc không còn là vùng canh lệnh.
3. Phân loại `kind`:
   - `"POI"`: mốc giá đơn (ví dụ 52000, 44000) -> đặt `low` = `high` = mức giá đó.
   - `"LIQ"`: vùng thanh lý / dải giá (ví dụ 48800 đến 50000) -> đặt `low` và `high` tương ứng.
4. Phân loại `side` dựa trên giá BTC hiện tại ({current_price:,.1f}):
   - Nếu mốc giá > {current_price:,.1f} (kháng cự / thanh lý Short phía trên) -> `"short"`.
   - Nếu mốc giá < {current_price:,.1f} (hỗ trợ / thanh lý Long phía dưới) -> `"long"`.
5. `note`: ghi chú ngắn gọn bằng tiếng Việt (tối đa 45 ký tự), nêu rõ lý do từ bài (ví dụ: "CrypNuevo OI kháng cự", "CrypNuevo OI hỗ trợ", "CrypNuevo cụm thanh lý").
6. `summary`: tóm tắt ngắn gọn 2–3 dòng bằng tiếng Việt về góc nhìn chính của CrypNuevo trong tuần.

Trả về đúng JSON hợp lệ theo schema:
{{
  "summary": "chuỗi tóm tắt ngắn",
  "items": [
    {{
      "kind": "POI hoặc LIQ",
      "side": "short hoặc long",
      "low": 52000,
      "high": 52000,
      "note": "CrypNuevo OI kháng cự"
    }}
  ]
}}

Nội dung chuỗi bài của @CrypNuevo:
{joined_text}
"""

    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
        },
    }

    last_err = None
    for model in ("gemini-3.5-flash-lite", "gemini-3.5-flash"):
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            r = session.post(url, params={"key": api_key}, json=payload, timeout=45)
            if r.status_code != 200:
                last_err = f"HTTP {r.status_code}: {r.text[:200]}"
                continue
            data = r.json()
            raw_text = data["candidates"][0]["content"]["parts"][0]["text"]
            parsed = json.loads(raw_text)

            cleaned_items = []
            seen = set()
            for it in parsed.get("items", []):
                try:
                    low = round(float(it["low"]), 1)
                    high = round(float(it.get("high", low)), 1)
                    if low > high:
                        low, high = high, low
                    if low <= 1000 or high >= 500000:
                        continue
                    kind = "LIQ" if str(it.get("kind", "")).upper() == "LIQ" and high > low else "POI"
                    mid = (low + high) / 2
                    side = str(it.get("side", "")).lower()
                    if side not in ("short", "long"):
                        side = "short" if mid >= current_price else "long"
                    key = (kind, side, low, high)
                    if key in seen:
                        continue
                    seen.add(key)
                    cleaned_items.append(
                        {
                            "kind": kind,
                            "side": side,
                            "low": low,
                            "high": high,
                            "note": str(it.get("note") or "CrypNuevo Sunday").strip()[:60],
                            "added": False,
                        }
                    )
                except (KeyError, ValueError, TypeError):
                    continue

            return {
                "summary": str(parsed.get("summary") or "").strip(),
                "items": cleaned_items,
                "error": None,
            }
        except Exception as e:
            last_err = str(e)

    return {"summary": "", "items": [], "error": last_err or "GEMINI_ERROR"}
