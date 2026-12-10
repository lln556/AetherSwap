import httpx
import json
import re
import time
from typing import Callable, Dict, Optional, Set, Tuple
from utils import http_client as http
from bs4 import BeautifulSoup
STEAM_REQUEST_TIMEOUT = 25
STEAM_REQUEST_RETRIES = 2
STEAM_REQUEST_RETRY_DELAY = 3
from utils.proxy_manager import get_proxy_manager, mask_proxy_url
from utils.money import (
    STEAM_FEE_FACTOR,
    buyer_total_minor,
    currency_code_from_price_text,
    parse_steam_listing_prices,
)
MYLISTINGS_URL = "https://steamcommunity.com/market/actions"
MARKET_ACTIONS_URL = "https://steamcommunity.com/market/actions"
MARKET_ACTION_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "application/json",
    "x-valve-request-type": "queryAction",
    "Referer": "https://steamcommunity.com/market/",
}
_STEAM_CURRENCY_CODES = {
    1: "USD", 2: "GBP", 3: "EUR", 5: "RUB", 7: "BRL", 8: "JPY",
    18: "UAH", 19: "HKD", 23: "CNY", 24: "INR", 37: "KZT",
}
RETRY_STATUS_CODES = (502, 503, 504)


def currency_code_from_id(raw_currency_id) -> str:
    cid = int(raw_currency_id) % 2000
    return _STEAM_CURRENCY_CODES.get(cid, f"STEAM_{cid}")
def _get_with_retry(url: str, params: dict, headers: dict, cookies: dict, debug_fn: Optional[Callable[[str], None]]) -> httpx.Response:
    last_err = None
    pm = get_proxy_manager()
    for attempt in range(STEAM_REQUEST_RETRIES + 1):
        try:
            proxies = pm.get_proxies_for_request(failed=(attempt > 0))
            if proxies:
                _debug(debug_fn, f"[Steam 请求] 正在使用代理池 {mask_proxy_url(proxies.get('http'))} 访问: {url}")
            r = http.get(url, params=params, headers=headers, cookies=cookies, proxies=proxies, timeout=STEAM_REQUEST_TIMEOUT)
            if r.status_code in RETRY_STATUS_CODES and attempt < STEAM_REQUEST_RETRIES:
                _debug(debug_fn, f"[Steam 请求] HTTP {r.status_code}，{STEAM_REQUEST_RETRY_DELAY}s 后重试 ({attempt + 1}/{STEAM_REQUEST_RETRIES})")
                time.sleep(STEAM_REQUEST_RETRY_DELAY)
                continue
            return r
        except (httpx.TimeoutException, httpx.ConnectError, httpx.ProxyError) as e:
            last_err = e
            if attempt < STEAM_REQUEST_RETRIES:
                _debug(debug_fn, f"[Steam 请求] {type(e).__name__}，{STEAM_REQUEST_RETRY_DELAY}s 后重试 ({attempt + 1}/{STEAM_REQUEST_RETRIES})")
                time.sleep(STEAM_REQUEST_RETRY_DELAY)
            else:
                raise
    if last_err:
        raise last_err
    return None
def _cookies_to_dict(cookies) -> dict:
    if isinstance(cookies, dict):
        return dict(cookies)
    out = {}
    for part in (cookies or "").split(";"):
        s = part.strip()
        if "=" in s:
            k, _, v = s.partition("=")
            out[k.strip()] = v.strip()
    return out
def _extract_js_var(html: str, var_name: str) -> str:
    prefix = f"var {var_name} = "
    i = html.find(prefix)
    if i < 0:
        return ""
    i += len(prefix)
    if i >= len(html) or html[i] != "{":
        return ""
    depth = 0
    start = i
    j = i
    while j < len(html):
        ch = html[j]
        if ch == "{":
            depth += 1
            j += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return html[start : j + 1]
            j += 1
        elif ch in ('"', "'"):
            q = ch
            k = j + 1
            while k < len(html):
                if html[k] == "\\":
                    k += 2
                    continue
                if html[k] == q:
                    k += 1
                    break
                k += 1
            j = k
        else:
            j += 1
    return ""
def _debug(debug_fn: Optional[Callable[[str], None]], msg: str) -> None:
    if debug_fn:
        debug_fn(msg)
def _parse_assets_730_2(market_data: dict, debug_fn: Optional[Callable[[str], None]] = None) -> Dict[str, dict]:
    assets_dict = (market_data.get("assets") or {}).get("730", {}).get("2", {})
    if not isinstance(assets_dict, dict):
        return {}
    out = {}
    for aid, info in assets_dict.items():
        if not isinstance(info, dict):
            continue
        canonical_id = str((info.get("id") or aid)).strip()
        if canonical_id:
            out[canonical_id] = info
    return out
def _parse_sell_listings_from_html(html: str, debug_fn: Optional[Callable[[str], None]] = None) -> Tuple[Set[str], Dict[str, str]]:
    assetids: Set[str] = set()
    name_by_assetid: Dict[str, str] = {}
    listing_js = _extract_js_var(html, "g_rgListingInfo")
    inventory_js = _extract_js_var(html, "g_rgInventory")
    if not listing_js or not inventory_js:
        return assetids, name_by_assetid
    try:
        listings = json.loads(listing_js)
    except (json.JSONDecodeError, TypeError):
        return assetids, name_by_assetid
    try:
        inventory = json.loads(inventory_js)
    except (json.JSONDecodeError, TypeError):
        inventory = {}
    item_db: Dict[str, dict] = {}
    for appid, ctx_dict in (inventory if isinstance(inventory, dict) else {}).items():
        if not isinstance(ctx_dict, dict):
            continue
        for ctx, asset_dict in ctx_dict.items():
            if not isinstance(asset_dict, dict):
                continue
            for aid, details in asset_dict.items():
                if isinstance(details, dict):
                    item_db[str(aid)] = details
    for list_id, info in (listings if isinstance(listings, dict) else {}).items():
        if not isinstance(info, dict):
            continue
        asset = info.get("asset")
        if not isinstance(asset, dict):
            continue
        aid = str(asset.get("id", "")).strip()
        if not aid:
            continue
        assetids.add(aid)
        details = item_db.get(aid, {})
        h = (details.get("market_hash_name") or "").strip()
        if h:
            name_by_assetid[aid] = h
    return assetids, name_by_assetid
def fetch_listing_snapshot(cookies, debug_fn=None):
    """Return actual market rows, including pending confirmations, by asset ID.

    Queries Steam's SSR market action endpoint per category (active and
    pendingconfirmation). An incomplete page must not be used to infer a sale
    or a successful delist.
    """
    c = _cookies_to_dict(cookies)
    if not c.get("steamLoginSecure"):
        return False, {}, "未登录 Steam"
    snapshot = {}
    try:
        for category, state in (("active", "active"), ("pendingconfirmation", "pending_confirmation")):
            seen_listings = set()
            start = 0
            total = None
            for _ in range(100):
                params = {
                    "q": "QueryMyListings",
                    "qp": json.dumps([start, 50, {"category": category, "bGetAllData": True}], separators=(",", ":")),
                }
                r = _get_with_retry(MARKET_ACTIONS_URL, params, MARKET_ACTION_HEADERS, c, debug_fn)
                if r.status_code != 200:
                    return False, {}, f"HTTP {r.status_code}"
                body = r.json()
                data = body.get("data") if isinstance(body, dict) else None
                if (not isinstance(data, dict) or data.get("eResult") != 1
                        or not isinstance(data.get("rgItems"), list)):
                    return False, {}, "Steam 未返回有效挂单列表"
                raw_total = data.get("cTotal")
                if type(raw_total) is not int or raw_total < 0:
                    return False, {}, "Steam 挂单总数无效，无法确认完整性"
                if total is None:
                    total = raw_total
                elif raw_total != total:
                    return False, {}, "Steam 挂单总数发生变化，请稍后重试"
                rows = data["rgItems"]
                for row in rows:
                    if not isinstance(row, dict) or not isinstance(row.get("listing"), dict):
                        return False, {}, "Steam 挂单缺少挂单信息"
                    listing = row["listing"]
                    asset = listing.get("asset")
                    if not isinstance(asset, dict):
                        return False, {}, "Steam 挂单缺少资产信息"
                    aid = str(asset.get("id") or "").strip()
                    lid = str(listing.get("listingid") or "").strip()
                    if not aid or not lid:
                        return False, {}, "Steam 挂单缺少唯一标识"
                    if lid in seen_listings:
                        return False, {}, "Steam 挂单分页重复或发生变化，请稍后重试"
                    seen_listings.add(lid)
                    if str(asset.get("appid", "730")) != "730" or str(asset.get("contextid", "2")) != "2":
                        continue
                    desc = row.get("description") if isinstance(row.get("description"), dict) else {}
                    entry = {
                        "listing_id": lid,
                        "status": state,
                        "name": (desc.get("market_hash_name") or desc.get("name") or asset.get("market_hash_name") or "").strip(),
                    }
                    if listing.get("price") is not None:
                        seller = int(listing["price"])
                        if listing.get("steam_fee") is not None or listing.get("publisher_fee") is not None:
                            fee = int(listing.get("steam_fee") or 0) + int(listing.get("publisher_fee") or 0)
                        elif listing.get("fee") is not None:
                            fee = int(listing["fee"])
                        else:
                            fee = None
                        if seller > 0 and fee is not None and fee >= 0:
                            entry.update(seller_minor=seller, buyer_minor=seller + fee)
                    if listing.get("currencyid") is not None:
                        entry["currency"] = currency_code_from_id(listing["currencyid"])
                    if listing.get("time_created"):
                        entry["created_at"] = float(listing["time_created"])
                    snapshot[aid] = entry
                start += len(rows)
                if start > total:
                    return False, {}, "Steam 挂单条数超出总数，请稍后重试"
                if start == total:
                    break
                if not rows:
                    return False, {}, "Steam 挂单分页不完整"
            else:
                return False, {}, "Steam 挂单分页超出限制"
        return True, snapshot, ""
    except Exception as exc:
        return False, {}, f"读取 Steam 挂单失败 ({type(exc).__name__})"


def fetch_my_listings(cookies, debug_fn: Optional[Callable[[str], None]] = None) -> Tuple[bool, Set[str], str, Dict[str, str]]:
    ok, snapshot, error = fetch_listing_snapshot(cookies, debug_fn)
    if ok:
        names = {aid: row["name"] for aid, row in snapshot.items() if row["name"]}
        return True, set(snapshot), "", names
    return False, set(), error, {}
_HOVER_PATTERN = re.compile(
    r"CreateItemHoverFromContainer\s*\(\s*g_rgAssets\s*,\s*'(history_row_\d+_\d+)_name'\s*,\s*(\d+)\s*,\s*'(\d+)'\s*,\s*'(\d+)'"
)
def fetch_my_history_sold(cookies, debug_fn: Optional[Callable[[str], None]] = None) -> Tuple[bool, Dict[str, float], str]:
    try:
        c = _cookies_to_dict(cookies)
        if not c.get("steamLoginSecure"):
            _debug(debug_fn, "[myhistory] 无 steamLoginSecure，未登录")
            return False, {}, "未登录 Steam"
        params = {"q": "QueryMyHistory", "qp": json.dumps([0, 100], separators=(",", ":"))}
        r = _get_with_retry(MARKET_ACTIONS_URL, params, MARKET_ACTION_HEADERS, c, debug_fn)
        _debug(debug_fn, f"[myhistory] 请求 status={r.status_code}")
        if r.status_code != 200:
            return False, {}, f"HTTP {r.status_code}"
        body = r.json() if r.text else {}
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, dict) or data.get("eResult") != 1:
            _debug(debug_fn, f"[myhistory] eResult={data.get('eResult') if isinstance(data, dict) else None}")
            return False, {}, "成交历史请求失败"
        items = data.get("rgItems") or []
        if not isinstance(items, list):
            return False, {}, "成交历史格式异常"
        rate_map: Dict[str, float] = {}
        try:
            from pathlib import Path
            base_dir = Path(__file__).resolve().parent.parent / "config"
            fx_file = base_dir / "exchange_rate.json"
            if fx_file.exists():
                with open(fx_file, "r", encoding="utf-8") as f:
                    fx = json.load(f)
                if isinstance(fx, dict) and isinstance(fx.get("rates"), dict):
                    rate_map = {k: float(v) for k, v in fx["rates"].items() if isinstance(v, (int, float))}
            if rate_map:
                _debug(debug_fn, f"[myhistory] 汇率读取完成, 可用币种: {list(rate_map.keys())[:5]}")
        except Exception:
            rate_map = {}
            _debug(debug_fn, "[myhistory] 汇率读取失败，使用原币金额")
        sold = {}
        sold_rows = 0
        for item in items:
            if not isinstance(item, dict) or item.get("event_type") != 3:
                continue
            listing = item.get("listing")
            asset = listing.get("asset") if isinstance(listing, dict) else None
            purchase = item.get("purchase")
            if not isinstance(asset, dict) or not isinstance(purchase, dict):
                continue
            if str(asset.get("appid", "730")) != "730" or str(asset.get("contextid", "2")) != "2":
                continue
            assetid = str(asset.get("id") or "").strip()
            if not assetid:
                continue
            try:
                proceeds_minor = int(purchase.get("received_amount") or 0)
            except (TypeError, ValueError):
                continue
            if proceeds_minor <= 0:
                continue
            sold_rows += 1
            cur_code = currency_code_from_id(purchase.get("received_currencyid", 2023))
            if cur_code == "CNY":
                buyer_price = buyer_total_minor(proceeds_minor) / 100
            else:
                source_amt = proceeds_minor / 100.0
                rate = rate_map.get(cur_code)
                cny_raw = source_amt * rate if rate else source_amt
                buyer_price = round(cny_raw * STEAM_FEE_FACTOR, 2)
            sold[assetid] = round(buyer_price, 2)
        _debug(debug_fn, f"[myhistory] Sold 行 {sold_rows}, sold_map 条数 {len(sold)}, 示例: {list(sold.items())[:5]}")
        return True, sold, ""
    except Exception as e:
        _debug(debug_fn, f"[myhistory] 异常: {type(e).__name__}: {e}")
        return False, {}, str(e)[:120]
