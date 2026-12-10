"""Read actual seller proceeds and date precision from Steam's paged market history."""
import calendar
import json
import re
from datetime import datetime, date
from zoneinfo import ZoneInfo
from bs4 import BeautifulSoup
from app.steam_listings import (
    _get_with_retry,
    _cookies_to_dict,
    _HOVER_PATTERN,
    MARKET_ACTIONS_URL,
    MARKET_ACTION_HEADERS,
    currency_code_from_id,
)
from app.trading_ledger import minor
from app.services.lifecycle import is_shutting_down
from utils.money import parse_steam_listing_prices, currency_code_from_price_text

_PACIFIC_TZ = ZoneInfo("America/Los_Angeles")
_LOCAL_TZ = ZoneInfo("Asia/Shanghai")


def history_day(label, *, now=None, purchased_at=None):
    """Only infer an omitted year if the known ownership interval admits one date."""
    now = now or datetime.now(ZoneInfo("Asia/Shanghai"))
    full = re.search(r"(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})", label)
    if full:
        try:
            return date(*map(int, full.groups())).isoformat()
        except ValueError:
            return None
    md = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})", label)
    month, day = (map(int, md.groups()) if md else (None, None))
    if not md:
        for m in range(1, 13):
            found = re.search(rf"(?:\b{calendar.month_abbr[m]}\w*\.?\s+(\d{{1,2}})|(\d{{1,2}})\s+{calendar.month_abbr[m]}\w*\.?)", label, re.I)
            if found:
                month, day = m, int(found.group(1) or found.group(2))
                break
    if not month or not purchased_at:
        return None
    earliest = datetime.fromtimestamp(purchased_at, now.tzinfo).date()
    year_match = re.search(r"\b(20\d{2})\b", label)
    years = [int(year_match.group(1))] if year_match else range(earliest.year, now.year + 1)
    candidates = []
    for year in years:
        try:
            d = date(year, month, day)
            if earliest <= d <= now.date():
                candidates.append(d)
        except ValueError:
            continue
    return candidates[0].isoformat() if len(candidates) == 1 else None


def parse_history(data, owned):
    row_ids = {m.group(1): m.group(4) for m in _HOVER_PATTERN.finditer(data.get("hovers") or "")}
    soup = BeautifulSoup(data.get("results_html") or "", "html.parser")
    results, row_ids_seen = [], []
    for row in soup.select('.market_listing_row[id^="history_row_"]'):
        rid = row.get("id")
        row_ids_seen.append(rid)
        aid = row_ids.get(rid)
        if aid not in owned:
            continue
        status, price = row.select_one(".market_listing_listed_date_combined"), row.select_one(".market_listing_price")
        label = status.get_text(" ", strip=True) if status else ""
        if not re.search(r"\bSold\b|已售出|出售", label, re.I) or not price:
            continue
        text = price.get_text(" ", strip=True)
        _, amount = parse_steam_listing_prices(text)
        if amount is None or amount <= 0:
            continue
        results.append({"external_id": rid, "assetid": aid, "proceeds_minor": minor(amount),
                        "currency": currency_code_from_price_text(text), "date_label": label,
                        "sold_day": history_day(label, purchased_at=owned.get(aid))})
    return results, row_ids_seen


def parse_action_history(items, owned):
    results, row_ids_seen = [], []
    for item in items:
        if not isinstance(item, dict):
            continue
        listing = item.get("listing") if isinstance(item.get("listing"), dict) else {}
        asset = listing.get("asset") if isinstance(listing.get("asset"), dict) else {}
        lid = str(listing.get("listingid") or "").strip()
        event_type = item.get("event_type")
        time_event = item.get("time_event")
        rid = f"{lid}:{event_type}:{time_event}"
        row_ids_seen.append(rid)
        if event_type != 3:
            continue
        if str(asset.get("appid", "730")) != "730" or str(asset.get("contextid", "2")) != "2":
            continue
        aid = str(asset.get("id") or "").strip()
        if aid not in owned:
            continue
        purchase = item.get("purchase") if isinstance(item.get("purchase"), dict) else {}
        try:
            proceeds_minor = int(purchase.get("received_amount") or 0)
        except (TypeError, ValueError):
            continue
        if proceeds_minor <= 0:
            continue
        currency = currency_code_from_id(purchase.get("received_currencyid", 2023))
        sold_at = float(time_event) / 1000.0 if isinstance(time_event, (int, float)) and time_event > 0 else None
        sold_day = datetime.fromtimestamp(sold_at, _PACIFIC_TZ).date().isoformat() if sold_at else None
        date_label = datetime.fromtimestamp(sold_at, _LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S") if sold_at else ""
        results.append({
            "external_id": lid or rid,
            "assetid": aid,
            "proceeds_minor": proceeds_minor,
            "currency": currency,
            "date_label": date_label,
            "sold_day": sold_day,
            "sold_at": sold_at,
        })
    return results, row_ids_seen


def fetch_sale_history(cookies, owned):
    if not owned:
        return True, [], ""
    found, seen, start = [], set(), 0
    total = None
    try:
        # Pin the advertised size. Unique, nonempty pages must advance towards
        # that finite boundary; a fixed page cap permanently blocks old accounts.
        while total is None or start < total:
            if is_shutting_down():
                return False, [], "成交历史读取已停止，等待下次完整核实"
            params = {"q": "QueryMyHistory", "qp": json.dumps([start, 100], separators=(",", ":"))}
            r = _get_with_retry(MARKET_ACTIONS_URL, params, MARKET_ACTION_HEADERS, _cookies_to_dict(cookies), None)
            if r.status_code != 200:
                return False, [], f"成交历史 HTTP {r.status_code}"
            body = r.json()
            data = body.get("data") if isinstance(body, dict) else None
            if not isinstance(data, dict) or data.get("eResult") != 1 or not isinstance(data.get("rgItems"), list):
                return False, [], "成交历史响应不完整"
            raw_total = data.get("cTotal")
            if isinstance(raw_total, str) and re.fullmatch(r"[0-9]+", raw_total):
                raw_total = int(raw_total)
            if type(raw_total) is not int or raw_total < 0:
                return False, [], "成交历史总数无效，无法确认分页完整性"
            if total is None:
                total = raw_total
            elif raw_total != total:
                return False, [], "成交历史总数发生变化，稍后重新核实"
            records, ids = parse_action_history(data["rgItems"], owned)
            if len(ids) != len(set(ids)) or any(i in seen for i in ids):
                return False, [], "成交历史分页重复，稍后重试"
            if start + len(ids) > total:
                return False, [], "成交历史条数超出总数，稍后重新核实"
            if not ids and start < total:
                return False, [], "成交历史分页缺失"
            seen.update(ids)
            found.extend(records)
            start += len(ids)
        return True, found, ""
    except Exception as exc:
        return False, [], f"成交历史暂时无法读取（{type(exc).__name__}）"
