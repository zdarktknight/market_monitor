import csv
import json
import logging
import re
import time
import argparse
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

import requests

logger = logging.getLogger(__name__)

REQUEST_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Connection": "keep-alive",
    "Referer": "https://quote.eastmoney.com/",
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
}


DEFAULT_INDEX_SYMBOLS = {
    "沪深300": "1.000300",
    "科创50": "1.000688",
    "恒生科技": "124.HSTECH",
}

DEFAULT_INDEX_SOURCES = {
    "沪深300": {
        "tencent": "sh000300",
        "akshare": {"function": "stock_zh_index_daily", "symbol": "sh000300"},
        "eastmoney": "1.000300",
        "yahoo": "000300.SS",
    },
    "科创50": {
        "tencent": "sh000688",
        "akshare": {"function": "stock_zh_index_daily", "symbol": "sh000688"},
        "eastmoney": "1.000688",
        "yahoo": "000688.SS",
    },
    "恒生科技": {
        "tencent": "hkHSTECH",
        "akshare": {"function": "stock_hk_index_daily_sina", "symbol": "HSTECH"},
        "eastmoney": "124.HSTECH",
        "yahoo": "HSTECH.HK",
    },
}

DEFAULT_WEIGHTS = {
    "沪深300": 0.2,
    "科创50": 0.09,
    "恒生科技": 0.06,
}

EASTMONEY_SUGGEST_TOKEN = "D43BF722C8E33BDC906FB84D85E326E8"

UNDERLYING_ETF_RETURN_SOURCES = {
    "159545": {
        "label": "恒生红利低波ETF",
        "tencent": "sz159545",
        "eastmoney": "0.159545",
    },
    "159316": {
        "label": "港股通创新药ETF",
        "tencent": "sz159316",
        "eastmoney": "0.159316",
    },
}

DEFAULT_MONITOR_SOURCES = {
    **DEFAULT_INDEX_SOURCES,
    "华安黄金ETF": {
        "tencent": "sh518880",
        "eastmoney": "1.518880",
    },
    "恒生红利低波ETF": UNDERLYING_ETF_RETURN_SOURCES["159545"],
    "港股通创新药ETF": UNDERLYING_ETF_RETURN_SOURCES["159316"],
}

DEFAULT_MONITOR_WEIGHTS = {
    "沪深300": 0.1967,
    "科创50": 0.0832,
    "恒生科技": 0.0607,
    "华安黄金ETF": 0.0422,
    "恒生红利低波ETF": 0.1371,
    "港股通创新药ETF": 0.0443,
}

RECENT_CLOSE_LIMIT = 10
RECENT_CLOSE_CACHE_PATH = Path(__file__).resolve().with_name(
    "index_recent_closes_cache.json"
)
FUND_NAV_CACHE_PATH = Path(__file__).resolve().with_name("fund_nav_cache.json")

SKIPPED_FUND_RETURN_SOURCES = {
    "007339": {
        "label": "沪深300",
        "tencent": "sh000300",
        "eastmoney": "1.000300",
        "yahoo": "000300.SS",
    },
    "011608": {
        "label": "科创50",
        "tencent": "sh000688",
        "eastmoney": "1.000688",
        "yahoo": "000688.SS",
    },
    "013308": {
        "label": "恒生科技",
        "tencent": "hkHSTECH",
        "eastmoney": "124.HSTECH",
        "yahoo": "HSTECH.HK",
    },
    "022653": {
        "label": "华安黄金ETF",
        "tencent": "sh518880",
        "eastmoney": "1.518880",
    },
}


def configure_logging():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(filename)s:%(lineno)d - %(message)s",
    )


def display_width(text):
    return sum(2 if "\u4e00" <= char <= "\u9fff" else 1 for char in str(text))


def pad_display(text, width, align="left"):
    text = str(text)
    padding = max(width - display_width(text), 0)
    if align == "right":
        return " " * padding + text
    return text + " " * padding


def _parse_float(value):
    if value is None or value == "":
        return None
    return float(str(value).strip().rstrip("%")) / 100 if str(value).strip().endswith("%") else float(value)


def load_weights(path=None, normalize=False):
    if path:
        with open(path, "r", encoding="utf-8") as f:
            weights = json.load(f)
    else:
        weights = DEFAULT_WEIGHTS.copy()
    weights = {k: float(v) for k, v in weights.items()}
    if not normalize:
        return weights

    total = sum(float(v) for v in weights.values())
    if total == 0:
        raise ValueError("weights total must not be 0")
    return {k: float(v) / total for k, v in weights.items()}


def load_rows(path):
    with open(path, "r", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def load_close_map(path):
    """
    CSV fields:
    - index: index code/name
    - close: index close price
    """
    rows = load_rows(path)
    close_map = {}
    for row in rows:
        index = row["index"]
        close = _parse_float(row.get("close"))
        if close is None:
            raise ValueError(f"{path}: {index} close is empty")
        close_map[index] = close
    return close_map


def _request_json(url, params):
    last_error = None
    for attempt in range(1, 4):
        try:
            response = requests.get(
                url,
                params=params,
                headers=REQUEST_HEADERS,
                timeout=10,
            )
            response.raise_for_status()
            return response.json()
        except requests.RequestException as e:
            last_error = e
            logger.warning(
                "request failed attempt=%s url=%s error=%s",
                attempt,
                url,
                e,
            )
            time.sleep(0.5 * attempt)
    raise last_error


def _request_text(url, params=None, headers=None):
    merged_headers = REQUEST_HEADERS.copy()
    if headers:
        merged_headers.update(headers)

    last_error = None
    for attempt in range(1, 4):
        try:
            response = requests.get(
                url,
                params=params,
                headers=merged_headers,
                timeout=15,
            )
            response.raise_for_status()
            response.encoding = response.apparent_encoding or response.encoding
            return response.text
        except requests.RequestException as e:
            last_error = e
            logger.warning(
                "request failed attempt=%s url=%s error=%s",
                attempt,
                url,
                e,
            )
            time.sleep(0.5 * attempt)
    raise last_error


def _last_two_rows(rows, source_id):
    rows = [row for row in rows if row.get("close") is not None]
    rows.sort(key=lambda row: row["date"])
    if len(rows) < 2:
        raise ValueError(f"{source_id} needs at least two trading closes, got {rows}")
    return rows[-2], rows[-1]


def fetch_akshare_recent_closes(config):
    try:
        import akshare as ak  # pylint: disable=import-outside-toplevel
    except ImportError as e:
        raise RuntimeError("akshare is not installed") from e

    func_name = config["function"]
    symbol = config["symbol"]
    func = getattr(ak, func_name)
    df = func(symbol=symbol)
    if df is None or df.empty:
        raise ValueError(f"akshare {func_name}({symbol}) returned empty data")

    date_col = "date" if "date" in df.columns else "日期"
    close_col = "close" if "close" in df.columns else "收盘"
    rows = []
    for _, item in df.iterrows():
        close = _parse_float(item.get(close_col))
        if close is None:
            continue
        rows.append(
            {
                "date": str(item.get(date_col))[:10],
                "close": close,
            }
        )
    return _last_two_rows(rows, f"akshare:{func_name}:{symbol}")


def fetch_tencent_current_and_previous_close(symbol):
    url = "https://qt.gtimg.cn/q=" + symbol
    response = requests.get(url, headers=REQUEST_HEADERS, timeout=10)
    response.raise_for_status()
    text = response.text.strip()
    if '="' not in text:
        raise ValueError(f"unexpected tencent response for {symbol}: {text[:100]}")

    payload = text.split('="', 1)[1].rstrip('";\n')
    fields = payload.split("~")
    if len(fields) < 5:
        raise ValueError(f"unexpected tencent fields for {symbol}: {fields}")

    current_close = _parse_float(fields[3])
    previous_close = _parse_float(fields[4])
    if current_close is None or previous_close is None:
        raise ValueError(
            f"tencent {symbol} current/previous close is invalid: {fields[:6]}"
        )

    timestamp = fields[30] if len(fields) > 30 else ""
    today = date.today().isoformat()
    if len(timestamp) >= 8 and timestamp[:8].isdigit():
        today = f"{timestamp[:4]}-{timestamp[4:6]}-{timestamp[6:8]}"
    elif len(timestamp) >= 10:
        today = timestamp[:10].replace("/", "-")

    return (
        {"date": "previous_close", "close": previous_close},
        {"date": today, "close": current_close},
    )


def fetch_tencent_realtime_quote(symbol):
    url = "https://qt.gtimg.cn/q=" + symbol
    response = requests.get(url, headers=REQUEST_HEADERS, timeout=10)
    response.raise_for_status()
    text = response.text.strip()
    if '="' not in text:
        raise ValueError(f"unexpected tencent response for {symbol}: {text[:100]}")

    payload = text.split('="', 1)[1].rstrip('";\n')
    fields = payload.split("~")
    if len(fields) < 33:
        raise ValueError(f"unexpected tencent fields for {symbol}: {fields}")

    current_close = _parse_float(fields[3])
    previous_close = _parse_float(fields[4])
    change = _parse_float(fields[31])
    change_pct = _parse_float(fields[32])
    if current_close is None or previous_close is None or change_pct is None:
        raise ValueError(f"tencent {symbol} realtime quote is invalid: {fields[:33]}")

    timestamp = fields[30] if len(fields) > 30 else ""
    today = date.today().isoformat()
    if len(timestamp) >= 8 and timestamp[:8].isdigit():
        today = f"{timestamp[:4]}-{timestamp[4:6]}-{timestamp[6:8]}"
    elif len(timestamp) >= 10:
        today = timestamp[:10].replace("/", "-")

    return {
        "date": today,
        "previous_close": previous_close,
        "current_close": current_close,
        "change": change,
        "return": change_pct / 100,
    }


def fetch_tencent_recent_klines(symbol, limit=5):
    url = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
    payload = _request_json(
        url,
        {
            "param": f"{symbol},day,,,{limit},qfq",
        },
    )
    data = payload.get("data", {}).get(symbol, {})
    rows = data.get("day") or data.get("qfqday") or []
    result = []
    for row in rows:
        if len(row) < 5:
            continue
        result.append(
            {
                "date": row[0],
                "open": float(row[1]),
                "close": float(row[2]),
                "high": float(row[3]),
                "low": float(row[4]),
            }
        )
    result.sort(key=lambda item: item["date"])
    return result[-limit:]


def fetch_yahoo_recent_closes(symbol, range_days="1mo"):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
    payload = _request_json(url, {"range": range_days, "interval": "1d"})
    result = payload.get("chart", {}).get("result") or []
    if not result:
        error = payload.get("chart", {}).get("error")
        raise ValueError(f"Yahoo returned no data for {symbol}: {error}")

    data = result[0]
    timestamps = data.get("timestamp") or []
    closes = (
        data.get("indicators", {})
        .get("quote", [{}])[0]
        .get("close", [])
    )
    rows = []
    for ts, close in zip(timestamps, closes):
        if close is None:
            continue
        rows.append(
            {
                "date": datetime.fromtimestamp(ts).date().isoformat(),
                "close": float(close),
            }
        )
    return _last_two_rows(rows, f"yahoo:{symbol}")


def fetch_eastmoney_recent_closes(secid):
    url = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
    begin_date = (date.today() - timedelta(days=60)).strftime("%Y%m%d")
    payload = _request_json(
        url,
        {
            "secid": secid,
            "fields1": "f1,f2,f3,f4,f5,f6",
            "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
            "klt": "101",
            "fqt": "1",
            "beg": begin_date,
            "end": "20500101",
        },
    )
    data = payload.get("data") or {}
    klines = data.get("klines") or []
    rows = []
    for line in klines:
        parts = line.split(",")
        if len(parts) < 3:
            continue
        rows.append({"date": parts[0], "close": float(parts[2])})
    return _last_two_rows(rows, f"eastmoney:{secid}")


def fetch_eastmoney_recent_klines(secid, limit=5):
    url = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
    begin_date = (date.today() - timedelta(days=90)).strftime("%Y%m%d")
    payload = _request_json(
        url,
        {
            "secid": secid,
            "fields1": "f1,f2,f3,f4,f5,f6",
            "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
            "klt": "101",
            "fqt": "1",
            "beg": begin_date,
            "end": "20500101",
        },
    )
    data = payload.get("data") or {}
    klines = data.get("klines") or []
    rows = []
    for line in klines:
        parts = line.split(",")
        if len(parts) < 5:
            continue
        rows.append(
            {
                "date": parts[0],
                "open": float(parts[1]),
                "close": float(parts[2]),
                "high": float(parts[3]),
                "low": float(parts[4]),
            }
        )
    rows.sort(key=lambda row: row["date"])
    return rows[-limit:]


def _parse_date_value(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return datetime.strptime(str(value), "%Y-%m-%d").date()


def _extract_js_json_assignment(text, variable_name):
    match = re.search(
        rf"var\s+{re.escape(variable_name)}\s*=\s*(\[.*?\]);",
        text,
        flags=re.S,
    )
    if not match:
        raise ValueError(f"missing {variable_name} in fund net value response")
    return json.loads(match.group(1))


def fetch_fund_net_value_rows(fund_code):
    text = _request_text(
        f"https://fund.eastmoney.com/pingzhongdata/{fund_code}.js",
        params={"v": str(int(time.time() * 1000))},
        headers={"Referer": f"https://fund.eastmoney.com/{fund_code}.html"},
    )
    points = _extract_js_json_assignment(text, "Data_netWorthTrend")
    rows = []
    for point in points:
        net_value = _parse_float(point.get("y"))
        timestamp = point.get("x")
        if net_value is None or timestamp is None:
            continue
        rows.append(
            {
                "date": datetime.fromtimestamp(int(timestamp) / 1000).date().isoformat(),
                "close": net_value,
            }
        )
    rows.sort(key=lambda row: row["date"])
    if not rows:
        raise ValueError(f"fund {fund_code} returned no net value rows")
    return rows


def select_fund_net_values(nav_rows, target_date):
    target = _parse_date_value(target_date)
    previous_cutoff = target - timedelta(days=1)
    previous_row = None
    today_row = None

    for row in nav_rows:
        row_date = _parse_date_value(row["date"])
        if row_date <= previous_cutoff:
            previous_row = row
        if row_date == target:
            today_row = row

    if today_row:
        previous_row = None
        today = _parse_date_value(today_row["date"])
        for row in nav_rows:
            row_date = _parse_date_value(row["date"])
            if row_date < today:
                previous_row = row
            elif row_date >= today:
                break

    return previous_row, today_row


def get_fund_net_values(fund_code, target_date, nav_cache):
    if not fund_code:
        raise ValueError("missing fund_code")
    if fund_code not in nav_cache:
        nav_cache[fund_code] = fetch_fund_net_value_rows(fund_code)
    return select_fund_net_values(nav_cache[fund_code], target_date)


def _eastmoney_quote_price(value):
    if value in (None, "", "-"):
        return None
    return float(value) / 100


def _eastmoney_quote_percent(value):
    if value in (None, "", "-"):
        return None
    return float(value) / 10000


def fetch_eastmoney_current_and_previous_close(secid):
    url = "https://push2.eastmoney.com/api/qt/stock/get"
    params = {
        "secid": secid,
        "fields": "f43,f57,f58,f60,f86,f107,f169,f170",
    }
    headers = REQUEST_HEADERS.copy()
    headers["Connection"] = "close"
    last_error = None
    for attempt in range(1, 5):
        try:
            response = requests.get(
                url,
                params=params,
                headers=headers,
                timeout=15,
            )
            response.raise_for_status()
            payload = response.json()
            break
        except requests.RequestException as e:
            last_error = e
            time.sleep(0.8 * attempt)
    else:
        raise last_error

    data = payload.get("data") or {}
    current_close = _eastmoney_quote_price(data.get("f43"))
    previous_close = _eastmoney_quote_price(data.get("f60"))
    if current_close is None or previous_close is None:
        raise ValueError(f"eastmoney quote {secid} current/previous close is invalid: {data}")

    timestamp = data.get("f86")
    today = date.today().isoformat()
    if timestamp:
        today = datetime.fromtimestamp(int(timestamp)).date().isoformat()

    return (
        {"date": "previous_close", "close": previous_close},
        {"date": today, "close": current_close},
    )


def fetch_eastmoney_realtime_quote(secid):
    url = "https://push2.eastmoney.com/api/qt/stock/get"
    params = {
        "secid": secid,
        "fields": "f43,f57,f58,f60,f86,f107,f169,f170",
    }
    headers = REQUEST_HEADERS.copy()
    headers["Connection"] = "close"
    last_error = None
    for attempt in range(1, 5):
        try:
            response = requests.get(
                url,
                params=params,
                headers=headers,
                timeout=15,
            )
            response.raise_for_status()
            payload = response.json()
            break
        except requests.RequestException as e:
            last_error = e
            time.sleep(0.8 * attempt)
    else:
        raise last_error

    data = payload.get("data") or {}
    current_close = _eastmoney_quote_price(data.get("f43"))
    previous_close = _eastmoney_quote_price(data.get("f60"))
    change = _eastmoney_quote_price(data.get("f169"))
    change_pct = _eastmoney_quote_percent(data.get("f170"))
    if current_close is None or previous_close is None or change_pct is None:
        raise ValueError(f"eastmoney quote {secid} realtime quote is invalid: {data}")

    timestamp = data.get("f86")
    today = date.today().isoformat()
    if timestamp:
        today = datetime.fromtimestamp(int(timestamp)).date().isoformat()

    return {
        "date": today,
        "previous_close": previous_close,
        "current_close": current_close,
        "change": change,
        "return": change_pct,
    }


def lookup_eastmoney_secid(holding, secid_cache):
    cache_key = holding.get("stock_code") or holding.get("stock_name")
    if cache_key in secid_cache:
        return secid_cache[cache_key]

    stock_code = str(holding.get("stock_code") or "").strip()
    stock_name = str(holding.get("stock_name") or "").strip()
    if not (stock_name or stock_code):
        return None

    queries = [stock_name]
    simplified_name = re.sub(r"^[A-Za-z]+", "", stock_name).strip()
    if simplified_name and simplified_name != stock_name:
        queries.append(simplified_name)
    queries.append(stock_code)

    rows = []
    seen = set()
    for query in [item for item in queries if item]:
        payload = _request_json(
            "https://searchapi.eastmoney.com/api/suggest/get",
            {
                "input": query,
                "type": "14",
                "token": EASTMONEY_SUGGEST_TOKEN,
            },
        )
        for row in payload.get("QuotationCodeTable", {}).get("Data") or []:
            quote_id = row.get("QuoteID")
            if quote_id and quote_id not in seen:
                seen.add(quote_id)
                rows.append(row)

    for row in rows:
        row_code = str(row.get("Code") or "")
        row_name = str(row.get("Name") or "")
        if stock_code and row_code == stock_code and (
            row_name in stock_name or stock_name in row_name
        ):
            quote_id = row.get("QuoteID")
            secid_cache[cache_key] = quote_id
            return quote_id

    for row in rows:
        row_name = str(row.get("Name") or "")
        if stock_name and (row_name == stock_name or row_name in stock_name):
            quote_id = row.get("QuoteID")
            secid_cache[cache_key] = quote_id
            return quote_id

    secid_cache[cache_key] = None
    return None


def fetch_recent_closes(index, source_config, sources):
    errors = []
    for source in sources:
        try:
            if source == "akshare":
                prev_row, latest_row = fetch_akshare_recent_closes(
                    source_config[source]
                )
                return source, source_config[source]["symbol"], prev_row, latest_row
            if source == "tencent":
                symbol = source_config[source]
                prev_row, latest_row = fetch_tencent_current_and_previous_close(symbol)
                return source, symbol, prev_row, latest_row
            if source == "eastmoney":
                symbol = source_config[source]
                prev_row, latest_row = fetch_eastmoney_recent_closes(symbol)
                return source, symbol, prev_row, latest_row
            if source == "yahoo":
                symbol = source_config[source]
                prev_row, latest_row = fetch_yahoo_recent_closes(symbol)
                return source, symbol, prev_row, latest_row
        except Exception as e:  # pylint: disable=broad-exception-caught
            errors.append(f"{source}: {e}")
            logger.warning("%s source=%s failed: %s", index, source, e)
    raise RuntimeError(f"all data sources failed for {index}: {'; '.join(errors)}")


def fetch_realtime_quote(index, source_config, sources):
    errors = []
    for source in sources:
        try:
            if source == "tencent":
                symbol = source_config[source]
                quote = fetch_tencent_realtime_quote(symbol)
                return source, symbol, quote
            if source == "eastmoney":
                symbol = source_config[source]
                quote = fetch_eastmoney_realtime_quote(symbol)
                return source, symbol, quote
            errors.append(f"{source}: realtime return is not supported")
        except Exception as e:  # pylint: disable=broad-exception-caught
            errors.append(f"{source}: {e}")
            logger.warning("%s realtime source=%s failed: %s", index, source, e)
    raise RuntimeError(f"all realtime data sources failed for {index}: {'; '.join(errors)}")


def fetch_recent_klines(index, source_config, sources, limit=5):
    errors = []
    for source in sources:
        try:
            if source == "tencent" and source_config.get("tencent"):
                return fetch_tencent_recent_klines(source_config["tencent"], limit=limit)
            if source == "eastmoney" and source_config.get("eastmoney"):
                return fetch_eastmoney_recent_klines(source_config["eastmoney"], limit=limit)
        except Exception as e:  # pylint: disable=broad-exception-caught
            errors.append(f"{source}: {e}")
            logger.warning("%s kline source=%s failed: %s", index, source, e)
    raise RuntimeError(f"all kline data sources failed for {index}: {'; '.join(errors)}")


def normalize_recent_close_rows(rows, limit=RECENT_CLOSE_LIMIT):
    by_date = {}
    for row in rows or []:
        try:
            row_date = _parse_date_value(row["date"]).isoformat()
            close = float(row["close"])
        except (KeyError, TypeError, ValueError):
            continue
        by_date[row_date] = {"date": row_date, "close": close}
    return [by_date[row_date] for row_date in sorted(by_date)][-limit:]


def merge_recent_close_rows(*row_groups, limit=RECENT_CLOSE_LIMIT):
    rows = []
    for group in row_groups:
        rows.extend(group or [])
    return normalize_recent_close_rows(rows, limit=limit)


def fetch_recent_close_history(index, source_config, sources, limit=RECENT_CLOSE_LIMIT):
    errors = []
    for source in sources:
        try:
            if source == "tencent" and source_config.get("tencent"):
                symbol = source_config["tencent"]
                klines = fetch_tencent_recent_klines(symbol, limit=limit)
                rows = [{"date": row["date"], "close": row["close"]} for row in klines]
                return source, symbol, normalize_recent_close_rows(rows, limit=limit)
            if source == "eastmoney" and source_config.get("eastmoney"):
                symbol = source_config["eastmoney"]
                klines = fetch_eastmoney_recent_klines(symbol, limit=limit)
                rows = [{"date": row["date"], "close": row["close"]} for row in klines]
                return source, symbol, normalize_recent_close_rows(rows, limit=limit)
        except Exception as e:  # pylint: disable=broad-exception-caught
            errors.append(f"{source}: {e}")
            logger.warning("%s close-history source=%s failed: %s", index, source, e)
    raise RuntimeError(f"all close-history data sources failed for {index}: {'; '.join(errors)}")


def load_recent_close_cache(path=RECENT_CLOSE_CACHE_PATH):
    if not path.exists():
        return {"version": 1, "items": {}}
    try:
        with path.open(encoding="utf-8") as f:
            cache = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        logger.warning("recent close cache load failed path=%s error=%s", path, e)
        return {"version": 1, "items": {}}
    if not isinstance(cache, dict):
        return {"version": 1, "items": {}}
    cache.setdefault("version", 1)
    if not isinstance(cache.get("items"), dict):
        cache["items"] = {}
    return cache


def save_recent_close_cache(cache, path=RECENT_CLOSE_CACHE_PATH):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp")
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")
    tmp_path.replace(path)


def should_refresh_recent_close_history(cache_item, quote_date, limit=RECENT_CLOSE_LIMIT):
    rows = normalize_recent_close_rows(cache_item.get("rows") or [], limit=limit)
    if len(rows) < limit:
        return True
    try:
        quote_day = _parse_date_value(quote_date)
        latest_day = _parse_date_value(rows[-1]["date"])
    except (TypeError, ValueError, KeyError):
        return False
    if latest_day >= quote_day:
        return False
    try:
        updated_day = _parse_date_value(cache_item.get("updated_at"))
    except (TypeError, ValueError):
        updated_day = None
    if updated_day and updated_day >= quote_day:
        return False
    return True


def load_fund_nav_cache(path=FUND_NAV_CACHE_PATH):
    if not path.exists():
        return {"version": 1, "items": {}}
    try:
        with path.open(encoding="utf-8") as f:
            cache = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        logger.warning("fund nav cache load failed path=%s error=%s", path, e)
        return {"version": 1, "items": {}}
    if not isinstance(cache, dict):
        return {"version": 1, "items": {}}
    cache.setdefault("version", 1)
    if not isinstance(cache.get("items"), dict):
        cache["items"] = {}
    return cache


def save_fund_nav_cache(cache, path=FUND_NAV_CACHE_PATH):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp")
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")
    tmp_path.replace(path)


def should_refresh_fund_nav_history(cache_item, today=None, limit=RECENT_CLOSE_LIMIT, force=False):
    if force:
        return True
    rows = normalize_recent_close_rows(cache_item.get("rows") or [], limit=limit)
    if len(rows) < limit:
        return True
    today = today or date.today()
    try:
        latest_day = _parse_date_value(rows[-1]["date"])
    except (TypeError, ValueError, KeyError):
        return True
    try:
        updated_day = _parse_date_value(cache_item.get("updated_at"))
    except (TypeError, ValueError):
        updated_day = None
    return latest_day < today and (updated_day is None or updated_day < today)


def fetch_fund_nav_history(fund_code, limit=RECENT_CLOSE_LIMIT):
    rows = fetch_fund_net_value_rows(fund_code)
    return normalize_recent_close_rows(rows, limit=limit)


def get_cached_fund_nav_history(
    fund_code,
    fund_nav_cache_items,
    update_history=False,
    limit=RECENT_CLOSE_LIMIT,
):
    cache_item = fund_nav_cache_items.get(fund_code) or {}
    history = normalize_recent_close_rows(cache_item.get("rows") or [], limit=limit)
    if not should_refresh_fund_nav_history(
        cache_item,
        limit=limit,
        force=update_history,
    ):
        return history, None

    fetched_history = fetch_fund_nav_history(fund_code, limit=limit)
    history = merge_recent_close_rows(history, fetched_history, limit=limit)
    cache_changed = (
        cache_item.get("source") != "eastmoney_fund_nav"
        or cache_item.get("symbol") != fund_code
        or normalize_recent_close_rows(cache_item.get("rows") or [], limit=limit)
        != history
    )
    if not cache_changed:
        return history, None
    return history, {
        "source": "eastmoney_fund_nav",
        "symbol": fund_code,
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "rows": history,
    }


def fetch_auto_close_maps(index_sources, sources):
    yesterday_close = {}
    today_close = {}
    dates = {}
    for index, source_config in index_sources.items():
        source, symbol, prev_row, latest_row = fetch_recent_closes(
            index,
            source_config,
            sources,
        )
        yesterday_close[index] = prev_row["close"]
        today_close[index] = latest_row["close"]
        dates[index] = {
            "yesterday": prev_row["date"],
            "today": latest_row["date"],
            "symbol": symbol,
            "source": source,
        }
    return yesterday_close, today_close, dates


def calc_returns_from_two_days(yesterday_close, today_close, weights):
    missing_yesterday = [index for index in weights if index not in yesterday_close]
    missing_today = [index for index in weights if index not in today_close]
    if missing_yesterday or missing_today:
        raise ValueError(
            f"missing close data: yesterday={missing_yesterday}, today={missing_today}"
        )

    contributions = {}
    total_return = 0.0
    for index, weight in weights.items():
        prev_close = yesterday_close[index]
        close = today_close[index]
        if prev_close == 0:
            raise ValueError(f"{index} yesterday close must not be 0")
        daily_return = close / prev_close - 1
        contribution = weight * daily_return
        contributions[index] = {
            "yesterday_close": prev_close,
            "today_close": close,
            "weight": weight,
            "return": daily_return,
            "contribution": contribution,
        }
        total_return += contribution
    return total_return, contributions


def calc_index_returns(rows, target_date=None):
    """
    CSV fields:
    - date: YYYY-MM-DD
    - index: index code/name
    - close: close price, used with previous close to calculate return
    - return: optional daily return, e.g. 0.0123 or 1.23%

    If return exists, use it directly. Otherwise use close / previous_close - 1.
    """
    by_index = defaultdict(list)
    for row in rows:
        by_index[row["index"]].append(row)

    result = {}
    for index, index_rows in by_index.items():
        index_rows.sort(key=lambda r: r["date"])
        if target_date:
            index_rows = [r for r in index_rows if r["date"] <= target_date]
        if not index_rows:
            continue

        latest = index_rows[-1]
        daily_return = _parse_float(latest.get("return"))
        close = _parse_float(latest.get("close"))
        prev_close = None
        if daily_return is None:
            if len(index_rows) < 2:
                raise ValueError(f"{index} needs previous close to calculate return")
            prev = index_rows[-2]
            prev_close = _parse_float(prev.get("close"))
            if close is None or prev_close in (None, 0):
                raise ValueError(f"{index} close/previous close is invalid")
            daily_return = close / prev_close - 1
        elif len(index_rows) >= 2:
            prev_close = _parse_float(index_rows[-2].get("close"))

        result[index] = {
            "date": latest["date"],
            "return": daily_return,
            "yesterday_close": prev_close,
            "today_close": close,
        }
    return result


def calc_portfolio_return(index_returns, weights):
    missing = [index for index in weights if index not in index_returns]
    if missing:
        raise ValueError(f"missing index data: {missing}")

    contributions = {}
    total_return = 0.0
    for index, weight in weights.items():
        daily_return = index_returns[index]["return"]
        contribution = weight * daily_return
        contributions[index] = {
            "date": index_returns[index]["date"],
            "yesterday_close": index_returns[index].get("yesterday_close"),
            "today_close": index_returns[index].get("today_close"),
            "weight": weight,
            "return": daily_return,
            "contribution": contribution,
        }
        total_return += contribution
    return total_return, contributions


def load_fund_holdings(path):
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    funds = data.get("funds") or []
    skipped = data.get("skipped") or []
    if not funds and not skipped:
        raise ValueError(f"{path} has no funds or skipped funds")
    return funds, skipped


def tencent_symbol_from_holding(holding):
    stock_code = str(holding.get("stock_code") or "").strip()
    secid = str(holding.get("eastmoney_secid") or "").strip()
    if secid and "." in secid:
        market, code = secid.split(".", 1)
        if market == "116":
            return "hk" + code.zfill(5)
        if market == "1":
            return "sh" + code
        if market == "0":
            return "sz" + code
        if market in {"105", "106"}:
            return "us" + code

    if stock_code.isdigit() and secid:
        if len(stock_code) == 5:
            return "hk" + stock_code
        if len(stock_code) == 6 and stock_code.startswith("6"):
            return "sh" + stock_code
        if len(stock_code) == 6 and stock_code.startswith(("0", "3")):
            return "sz" + stock_code
    if stock_code.isalpha():
        return "us" + stock_code
    return None


def fetch_holding_recent_closes(holding, sources, quote_cache, secid_cache):
    stock_name = holding.get("stock_name") or holding.get("stock_code") or "unknown"
    cache_key = holding.get("eastmoney_secid") or holding.get("stock_code") or stock_name
    if cache_key in quote_cache:
        return quote_cache[cache_key]

    errors = []
    for source in sources:
        try:
            if source == "tencent":
                symbol = tencent_symbol_from_holding(holding)
                if not symbol:
                    raise ValueError("can not derive tencent symbol")
                prev_row, latest_row = fetch_tencent_current_and_previous_close(symbol)
                result = (source, symbol, prev_row, latest_row)
                quote_cache[cache_key] = result
                return result
            if source == "eastmoney":
                secid = holding.get("eastmoney_secid") or lookup_eastmoney_secid(
                    holding,
                    secid_cache,
                )
                if not secid:
                    raise ValueError("missing eastmoney_secid")
                if str(secid).startswith("177."):
                    prev_row, latest_row = fetch_eastmoney_current_and_previous_close(secid)
                else:
                    try:
                        prev_row, latest_row = fetch_eastmoney_recent_closes(secid)
                    except Exception:
                        prev_row, latest_row = fetch_eastmoney_current_and_previous_close(secid)
                result = (source, secid, prev_row, latest_row)
                quote_cache[cache_key] = result
                return result
        except Exception as e:  # pylint: disable=broad-exception-caught
            errors.append(f"{source}: {e}")
    raise RuntimeError(f"all data sources failed for holding {stock_name}: {'; '.join(errors)}")


def calc_holdings_estimated_return(fund, sources, quote_cache, secid_cache):
    fund_return = 0.0
    holding_results = []
    for holding in fund.get("top_holdings") or []:
        holding_weight = float(holding.get("weight") or 0.0)
        result = {
            "rank": holding.get("rank"),
            "stock_name": holding.get("stock_name") or holding.get("stock_code") or "unknown",
            "stock_code": holding.get("stock_code") or "",
            "weight": holding_weight,
            "return": 0.0,
            "contribution": 0.0,
            "yesterday_close": 0.0,
            "today_close": 0.0,
            "source": "",
            "symbol": "",
            "error": "",
        }
        try:
            source, symbol, prev_row, latest_row = fetch_holding_recent_closes(
                holding,
                sources,
                quote_cache,
                secid_cache,
            )
            prev_close = prev_row["close"]
            today_close = latest_row["close"]
            if prev_close == 0:
                raise ValueError("previous close must not be 0")
            holding_return = today_close / prev_close - 1
            contribution = holding_weight * holding_return
            result.update(
                {
                    "return": holding_return,
                    "contribution": contribution,
                    "yesterday_close": prev_close,
                    "today_close": today_close,
                    "source": source,
                    "symbol": symbol,
                }
            )
            fund_return += contribution
        except Exception as e:  # pylint: disable=broad-exception-caught
            result["error"] = str(e)
            logger.warning(
                "skip holding quote fund=%s holding=%s error=%s",
                fund.get("fund_name"),
                result["stock_name"],
                e,
            )
        holding_results.append(result)

    return fund_return, holding_results


def get_underlying_etf_source(fund):
    source_code = str(fund.get("holdings_source_code") or "").strip()
    if fund.get("holdings_source_reason") != "mapped_to_underlying_etf":
        return None
    return UNDERLYING_ETF_RETURN_SOURCES.get(source_code)


def calc_underlying_etf_estimated_return(fund, sources):
    source_config = get_underlying_etf_source(fund)
    if not source_config:
        raise ValueError(
            f"missing underlying ETF source for {fund.get('holdings_source_code')}"
        )

    label = source_config["label"]
    source, symbol, prev_row, latest_row = fetch_recent_closes(
        label,
        source_config,
        sources,
    )
    prev_close = prev_row["close"]
    today_close = latest_row["close"]
    if prev_close == 0:
        raise ValueError(f"{label} previous close must not be 0")
    return {
        "return": today_close / prev_close - 1,
        "reference_name": label,
        "reference_source": source,
        "reference_symbol": symbol,
        "reference_yesterday_close": prev_close,
        "reference_today_close": today_close,
        "reference_yesterday_date": prev_row["date"],
        "reference_today_date": latest_row["date"],
    }


def calc_skipped_fund_return(skipped_fund, sources, target_date, nav_cache):
    fund_code = skipped_fund.get("candidate_code") or skipped_fund.get("matched_code")
    source_config = SKIPPED_FUND_RETURN_SOURCES.get(fund_code)
    if not source_config:
        raise ValueError(f"missing return source mapping for skipped fund {fund_code}")

    previous_nav = None
    today_nav = None
    try:
        previous_nav, today_nav = get_fund_net_values(fund_code, target_date, nav_cache)
    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.warning(
            "fund net value failed fund=%s code=%s error=%s",
            skipped_fund.get("matched_name") or skipped_fund.get("query"),
            fund_code,
            e,
        )

    fund_weight = float(skipped_fund.get("portfolio_weight") or 0.0)
    fund_name = (
        skipped_fund.get("matched_name")
        or skipped_fund.get("query")
        or fund_code
    )
    if previous_nav and today_nav:
        prev_close = previous_nav["close"]
        today_close = today_nav["close"]
        if prev_close == 0:
            raise ValueError(f"{fund_code} previous net value must not be 0")
        daily_return = today_close / prev_close - 1
        return {
            "fund_name": fund_name,
            "fund_code": fund_code or "",
            "weight": fund_weight,
            "return": daily_return,
            "contribution": fund_weight * daily_return,
            "holdings": [],
            "return_method": "fund_nav",
            "yesterday_close": prev_close,
            "today_close": today_close,
            "yesterday_date": previous_nav["date"],
            "today_date": today_nav["date"],
        }

    label = source_config["label"]
    source, symbol, prev_row, latest_row = fetch_recent_closes(
        label,
        source_config,
        sources,
    )
    prev_close = prev_row["close"]
    today_close = latest_row["close"]
    if prev_close == 0:
        raise ValueError(f"{label} previous close must not be 0")
    daily_return = today_close / prev_close - 1
    if previous_nav:
        prev_close = previous_nav["close"]
        today_close = prev_close * (1 + daily_return)
        return_method = "reference_symbol_estimate"
    else:
        return_method = "reference_symbol"

    return {
        "fund_name": fund_name,
        "fund_code": fund_code or "",
        "weight": fund_weight,
        "return": daily_return,
        "contribution": fund_weight * daily_return,
        "holdings": [],
        "return_method": return_method,
        "reference_name": label,
        "reference_source": source,
        "reference_symbol": symbol,
        "yesterday_close": prev_close,
        "today_close": today_close,
        "yesterday_date": previous_nav["date"] if previous_nav else prev_row["date"],
        "today_date": today_nav["date"] if today_nav else latest_row["date"],
    }


def calc_fund_returns(funds, sources, skipped_funds=None, target_date=None, holding_details=0):
    quote_cache = {}
    secid_cache = {}
    nav_cache = {}
    fund_results = []
    portfolio_return = 0.0
    target_date = target_date or date.today().isoformat()

    for fund in funds:
        fund_name = fund.get("fund_name") or fund.get("query") or fund.get("fund_code")
        fund_code = fund.get("fund_code") or ""
        previous_nav = None
        today_nav = None
        try:
            previous_nav, today_nav = get_fund_net_values(fund_code, target_date, nav_cache)
        except Exception as e:  # pylint: disable=broad-exception-caught
            logger.warning(
                "fund net value failed fund=%s code=%s error=%s",
                fund_name,
                fund_code,
                e,
            )

        underlying_etf_source = get_underlying_etf_source(fund)
        need_etf_estimate = today_nav is None and underlying_etf_source is not None
        need_holdings_estimate = today_nav is None and underlying_etf_source is None
        need_holding_details = holding_details > 0 and underlying_etf_source is None
        holding_results = []
        holdings_return = 0.0
        etf_estimate = None
        etf_error = ""
        if need_etf_estimate:
            try:
                etf_estimate = calc_underlying_etf_estimated_return(fund, sources)
            except Exception as e:  # pylint: disable=broad-exception-caught
                etf_error = str(e)
                logger.warning(
                    "underlying ETF quote failed fund=%s code=%s source_code=%s error=%s",
                    fund_name,
                    fund_code,
                    fund.get("holdings_source_code"),
                    e,
                )

        if need_holdings_estimate or need_holding_details:
            holdings_return, holding_results = calc_holdings_estimated_return(
                fund,
                sources,
                quote_cache,
                secid_cache,
            )

        return_method = "top_holdings"
        yesterday_close = None
        today_close = None
        yesterday_date = None
        today_date = None
        if previous_nav and today_nav:
            yesterday_close = previous_nav["close"]
            today_close = today_nav["close"]
            if yesterday_close == 0:
                raise ValueError(f"{fund_code} previous net value must not be 0")
            fund_return = today_close / yesterday_close - 1
            return_method = "fund_nav"
            yesterday_date = previous_nav["date"]
            today_date = today_nav["date"]
        else:
            fund_return = etf_estimate["return"] if etf_estimate else holdings_return
            if previous_nav:
                yesterday_close = previous_nav["close"]
                today_close = None if etf_error else yesterday_close * (1 + fund_return)
                return_method = (
                    "underlying_etf_estimate"
                    if etf_estimate
                    else (
                        "underlying_etf_error"
                        if etf_error
                        else "top_holdings_estimate"
                    )
                )
                yesterday_date = previous_nav["date"]
                today_date = str(target_date)
            elif etf_error:
                return_method = "underlying_etf_error"

        fund_weight = float(fund.get("portfolio_weight") or 0.0)
        fund_contribution = fund_weight * fund_return
        portfolio_return += fund_contribution
        fund_results.append(
            {
                "fund_name": fund_name,
                "fund_code": fund_code,
                "weight": fund_weight,
                "return": fund_return,
                "contribution": fund_contribution,
                "yesterday_close": yesterday_close,
                "today_close": today_close,
                "yesterday_date": yesterday_date,
                "today_date": today_date,
                "holdings": holding_results,
                "return_method": return_method,
                "reference_name": etf_estimate.get("reference_name") if etf_estimate else "",
                "reference_source": etf_estimate.get("reference_source") if etf_estimate else "",
                "reference_symbol": etf_estimate.get("reference_symbol") if etf_estimate else "",
                "error": etf_error,
            }
        )

    for skipped_fund in skipped_funds or []:
        try:
            result = calc_skipped_fund_return(
                skipped_fund,
                sources,
                target_date,
                nav_cache,
            )
            portfolio_return += result["contribution"]
            fund_results.append(result)
        except Exception as e:  # pylint: disable=broad-exception-caught
            fund_weight = float(skipped_fund.get("portfolio_weight") or 0.0)
            logger.warning(
                "skip skipped-fund return fund=%s code=%s error=%s",
                skipped_fund.get("matched_name") or skipped_fund.get("query"),
                skipped_fund.get("candidate_code"),
                e,
            )
            fund_results.append(
                {
                    "fund_name": skipped_fund.get("matched_name") or skipped_fund.get("query"),
                    "fund_code": skipped_fund.get("candidate_code") or "",
                    "weight": fund_weight,
                    "return": 0.0,
                    "contribution": 0.0,
                    "yesterday_close": None,
                    "today_close": None,
                    "holdings": [],
                    "return_method": "reference_symbol_error",
                    "error": str(e),
                }
            )

    fund_results.sort(key=lambda item: item["weight"], reverse=True)
    return portfolio_return, fund_results


def log_index_results(args, total_return, contributions):
    def format_close(value):
        if value is None:
            return "N/A"
        return f"{value:.2f}"

    logger.info("date: %s", args.date)
    logger.info("portfolio_return: %.4f%%", total_return * 100)
    logger.info(
        "%s %s %s %s %s %s",
        pad_display("index", 12),
        pad_display("yesterday", 14, "right"),
        pad_display("today", 14, "right"),
        pad_display("weight", 10, "right"),
        pad_display("return", 12, "right"),
        pad_display("contribution", 14, "right"),
    )
    for index, info in contributions.items():
        logger.info(
            "%s %s %s %s %s %s",
            pad_display(index, 12),
            pad_display(format_close(info.get("yesterday_close")), 14, "right"),
            pad_display(format_close(info.get("today_close")), 14, "right"),
            pad_display(f"{info['weight'] * 100:.2f}%", 10, "right"),
            pad_display(f"{info['return'] * 100:.4f}%", 12, "right"),
            pad_display(f"{info['contribution'] * 100:.4f}%", 14, "right"),
        )


def direct_monitor_source_config(source_config):
    return {
        key: value
        for key, value in source_config.items()
        if key != "fallback"
    }


def find_fund_for_top_holdings_fallback(fallback_config):
    fund_code = str(fallback_config.get("fund_code") or "").strip()
    holdings_path = fallback_config.get("fund_holdings") or RECENT_CLOSE_CACHE_PATH.with_name(
        "fund_holdings.json"
    )
    funds, _ = load_fund_holdings(holdings_path)
    for fund in funds:
        fund_codes = {
            str(fund.get("fund_code") or "").strip(),
            str(fund.get("candidate_code") or "").strip(),
            str(fund.get("holdings_source_code") or "").strip(),
        }
        if fund_code in fund_codes:
            return fund
    raise ValueError(f"can not find top holdings fund_code: {fund_code}")


def build_top_holdings_monitor_row(
    name,
    weight,
    fallback_config,
    sources,
    quote_cache,
    secid_cache,
    fund_nav_cache_items,
    update_history=False,
):
    fund = find_fund_for_top_holdings_fallback(fallback_config)
    estimated_return, holding_results = calc_holdings_estimated_return(
        fund,
        sources,
        quote_cache,
        secid_cache,
    )
    fund_code = str(fallback_config.get("fund_code") or fund.get("fund_code") or "")
    nav_history = []
    nav_cache_item = None
    nav_error = ""
    if fund_code:
        try:
            nav_history, nav_cache_item = get_cached_fund_nav_history(
                fund_code,
                fund_nav_cache_items,
                update_history=update_history,
            )
        except Exception as e:  # pylint: disable=broad-exception-caught
            nav_error = str(e)
            logger.warning(
                "%s fund nav history failed fund_code=%s error=%s",
                name,
                fund_code,
                e,
            )

    latest_nav = nav_history[-1] if nav_history else None
    synthetic_previous_close = latest_nav["close"] if latest_nav else 1.0
    synthetic_current_close = synthetic_previous_close * (1 + estimated_return)
    contribution = weight * estimated_return
    holding_errors = [
        f"{holding['stock_name']}: {holding['error']}"
        for holding in holding_results
        if holding.get("error")
    ]
    errors = holding_errors + ([f"fund_nav: {nav_error}"] if nav_error else [])
    return {
        "name": name,
        "yesterday_close": synthetic_previous_close,
        "today_close": synthetic_current_close,
        "weight": weight,
        "return": estimated_return,
        "realtime_return": estimated_return,
        "contribution": contribution,
        "source": "top_holdings_estimate",
        "symbol": fund_code,
        "yesterday_date": latest_nav["date"] if latest_nav else "synthetic",
        "today_date": date.today().isoformat(),
        "change": synthetic_current_close - synthetic_previous_close,
        "history": nav_history,
        "history_source": "eastmoney_fund_nav" if nav_history else "",
        "category": "estimated",
        "return_method": "top_holdings_estimate",
        "holdings": holding_results,
        "error": "; ".join(errors),
    }, fund_code, nav_cache_item


def build_direct_monitor_row(
    name,
    weight,
    source_config,
    sources,
    close_cache_items,
    update_history=False,
):
    source, symbol, quote = fetch_realtime_quote(
        name,
        source_config,
        sources,
    )
    previous_close = quote["previous_close"]
    current_close = quote["current_close"]
    cache_item = close_cache_items.get(name) or {}
    history_source = cache_item.get("source") or source
    history_symbol = cache_item.get("symbol") or symbol
    close_history = normalize_recent_close_rows(
        cache_item.get("rows") or [],
        limit=RECENT_CLOSE_LIMIT,
    )
    if should_refresh_recent_close_history(
        cache_item,
        quote["date"],
        limit=RECENT_CLOSE_LIMIT,
    ):
        try:
            history_source, history_symbol, fetched_history = fetch_recent_close_history(
                name,
                source_config,
                sources,
                limit=RECENT_CLOSE_LIMIT + (0 if update_history else 1),
            )
            if not update_history:
                fetched_history = [
                    row for row in fetched_history
                    if row["date"] != quote["date"]
                ]
            close_history = merge_recent_close_rows(
                close_history,
                fetched_history,
                limit=RECENT_CLOSE_LIMIT,
            )
        except Exception as e:  # pylint: disable=broad-exception-caught
            logger.warning("%s close history failed: %s", name, e)
    if update_history:
        close_history = merge_recent_close_rows(
            close_history,
            [{"date": quote["date"], "close": current_close}],
            limit=RECENT_CLOSE_LIMIT,
        )
    cache_changed = (
        cache_item.get("source") != history_source
        or cache_item.get("symbol") != history_symbol
        or normalize_recent_close_rows(
            cache_item.get("rows") or [],
            limit=RECENT_CLOSE_LIMIT,
        )
        != close_history
    )

    if previous_close == 0:
        raise ValueError(f"{name} previous close must not be 0")
    daily_return = current_close / previous_close - 1
    realtime_return = quote["return"]
    contribution = weight * daily_return
    row = {
        "name": name,
        "yesterday_close": previous_close,
        "today_close": current_close,
        "weight": weight,
        "return": daily_return,
        "realtime_return": realtime_return,
        "contribution": contribution,
        "source": source,
        "symbol": symbol,
        "yesterday_date": "previous_close",
        "today_date": quote["date"],
        "change": quote.get("change"),
        "history": close_history,
        "category": "direct",
    }
    cache_item = None
    if cache_changed:
        cache_item = {
            "source": history_source,
            "symbol": history_symbol,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "rows": close_history,
        }
    return row, cache_item


def build_index_monitor_snapshot(
    weights,
    sources,
    index_sources=None,
    update_history=False,
):
    index_sources = index_sources or DEFAULT_INDEX_SOURCES
    missing = [name for name in weights if name not in index_sources]
    if missing:
        raise ValueError(f"missing monitor source config: {missing}")

    close_cache = load_recent_close_cache()
    close_cache_items = close_cache.setdefault("items", {})
    close_cache_dirty = False
    fund_nav_cache = load_fund_nav_cache()
    fund_nav_cache_items = fund_nav_cache.setdefault("items", {})
    fund_nav_cache_dirty = False
    quote_cache = {}
    secid_cache = {}
    direct_weight = 0.0
    direct_contribution = 0.0
    estimated_weight = 0.0
    estimated_contribution = 0.0
    rows = []
    for name, weight in weights.items():
        source_config = index_sources[name]
        fallback_config = source_config.get("fallback") if isinstance(source_config, dict) else None
        direct_source_config = direct_monitor_source_config(source_config)
        row = None
        cache_item = None
        if direct_source_config:
            try:
                row, cache_item = build_direct_monitor_row(
                    name,
                    weight,
                    direct_source_config,
                    sources,
                    close_cache_items,
                    update_history=update_history,
                )
            except Exception as e:
                if not fallback_config:
                    raise
                logger.warning(
                    "%s direct quote failed; use top holdings fallback: %s",
                    name,
                    e,
                )
        if row is None:
            if not fallback_config:
                raise ValueError(f"missing direct monitor source config: {name}")
            row, fund_code, nav_cache_item = build_top_holdings_monitor_row(
                name,
                weight,
                fallback_config,
                sources,
                quote_cache,
                secid_cache,
                fund_nav_cache_items,
                update_history=update_history,
            )
            if fund_code and nav_cache_item:
                fund_nav_cache_items[fund_code] = nav_cache_item
                fund_nav_cache_dirty = True

        if cache_item:
            close_cache_items[name] = cache_item
            close_cache_dirty = True
        if row.get("category") == "estimated":
            estimated_weight += weight
            estimated_contribution += row["contribution"]
        else:
            direct_weight += weight
            direct_contribution += row["contribution"]
        rows.append(row)
    if close_cache_dirty:
        save_recent_close_cache(close_cache)
    if fund_nav_cache_dirty:
        save_fund_nav_cache(fund_nav_cache)
    rows.sort(key=lambda row: row["weight"], reverse=True)
    total_weight = direct_weight + estimated_weight
    direct_return = direct_contribution / direct_weight if direct_weight else 0.0
    estimated_return = (
        estimated_contribution / estimated_weight
        if estimated_weight
        else 0.0
    )
    total_return = direct_contribution + estimated_contribution
    return {
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "total_return": total_return,
        "summary": {
            "direct_weight": direct_weight,
            "direct_return": direct_return,
            "direct_contribution": direct_contribution,
            "estimated_weight": estimated_weight,
            "estimated_return": estimated_return,
            "estimated_contribution": estimated_contribution,
            "total_weight": total_weight,
            "total_return": total_return,
        },
        "rows": rows,
    }


def log_fund_results(portfolio_return, fund_results, holding_details=0):
    name_width = 42
    yesterday_width = 14
    today_width = 14
    weight_width = 10
    return_width = 12
    contribution_width = 14

    def format_close(value, error, digits=2):
        if error or value is None:
            return "N/A"
        return f"{value:.{digits}f}"

    def format_percent(value, error):
        if error:
            return "N/A"
        return f"{value * 100:.4f}%"

    logger.info("portfolio_return: %.4f%%", portfolio_return * 100)
    logger.info(
        "%s %s %s %s %s %s",
        pad_display("name", name_width),
        pad_display("yesterday", yesterday_width, "right"),
        pad_display("today", today_width, "right"),
        pad_display("weight", weight_width, "right"),
        pad_display("return", return_width, "right"),
        pad_display("contribution", contribution_width, "right"),
    )

    for fund in fund_results:
        logger.info(
            "%s %s %s %s %s %s",
            pad_display(fund["fund_name"][:24], name_width),
            pad_display(format_close(fund.get("yesterday_close"), fund.get("error"), 4), yesterday_width, "right"),
            pad_display(format_close(fund.get("today_close"), fund.get("error"), 4), today_width, "right"),
            pad_display(f"{fund['weight'] * 100:.2f}%", weight_width, "right"),
            pad_display(format_percent(fund["return"], fund.get("error")), return_width, "right"),
            pad_display(format_percent(fund["contribution"], fund.get("error")), contribution_width, "right"),
        )
        if fund.get("error"):
            logger.info("    fund_error %s %s", fund.get("fund_code"), fund["error"])
        if holding_details > 0 and fund.get("reference_name"):
            logger.info(
                "    reference %s %s source=%s symbol=%s",
                fund.get("fund_code"),
                fund["reference_name"],
                fund.get("reference_source"),
                fund.get("reference_symbol"),
            )
        if holding_details <= 0:
            continue

        for holding in fund["holdings"][:holding_details]:
            logger.info(
                "%s %s %s %s %s %s",
                pad_display("  " + holding["stock_name"][:10], name_width),
                pad_display(format_close(holding["yesterday_close"], holding["error"]), yesterday_width, "right"),
                pad_display(format_close(holding["today_close"], holding["error"]), today_width, "right"),
                pad_display(f"{holding['weight'] * 100:.2f}%", weight_width, "right"),
                pad_display(format_percent(holding["return"], holding["error"]), return_width, "right"),
                pad_display(format_percent(holding["contribution"], holding["error"]), contribution_width, "right"),
            )
            if holding["error"]:
                logger.info(
                    "    quote_error %s %s: %s",
                    holding["stock_code"],
                    holding["stock_name"],
                    holding["error"],
                )


def parse_sources(value):
    return [source.strip() for source in value.split(",") if source.strip()]


def run_fund_mode(args, sources):
    funds, skipped_funds = load_fund_holdings(args.fund_holdings)
    total_return, fund_results = calc_fund_returns(
        funds,
        sources,
        skipped_funds,
        target_date=args.date,
        holding_details=args.holding_details,
    )
    log_fund_results(total_return, fund_results, args.holding_details)


def run_index_mode(args, sources):
    weights = load_weights(args.weights, normalize=args.normalize_weights)
    if args.yesterday_data and args.today_data:
        yesterday_close = load_close_map(args.yesterday_data)
        today_close = load_close_map(args.today_data)
        total_return, contributions = calc_returns_from_two_days(
            yesterday_close,
            today_close,
            weights,
        )
    elif args.data:
        rows = load_rows(args.data)
        index_returns = calc_index_returns(rows, args.date)
        total_return, contributions = calc_portfolio_return(index_returns, weights)
    else:
        yesterday_close, today_close, _ = fetch_auto_close_maps(
            DEFAULT_INDEX_SOURCES,
            sources,
        )
        total_return, contributions = calc_returns_from_two_days(
            yesterday_close,
            today_close,
            weights,
        )

    log_index_results(args, total_return, contributions)


def build_parser():
    script_dir = Path(__file__).resolve().parent
    default_fund_holdings = script_dir / "fund_holdings.json"

    parser = argparse.ArgumentParser(
        description="Calculate portfolio returns from offline files or live quotes.",
    )
    parser.add_argument("--data", help="CSV file with date,index,close or return")
    parser.add_argument("--yesterday-data", help="CSV file with index,close for yesterday")
    parser.add_argument("--today-data", help="CSV file with index,close for today")
    parser.add_argument("--weights", help="JSON file like {'沪深300': 0.2, '科创50': 0.09}")
    parser.add_argument(
        "--fund-holdings",
        default=str(default_fund_holdings),
        help="fund holdings JSON file",
    )
    parser.add_argument(
        "--holding-details",
        type=int,
        default=0,
        choices=[0, 3, 5],
        help="number of holdings to print per fund in fund mode: 0, 3, or 5. Default 0.",
    )
    parser.add_argument(
        "--index-mode",
        action="store_true",
        help="run index return mode instead of fund holdings mode",
    )
    parser.add_argument(
        "--normalize-weights",
        action="store_true",
        help="normalize weights to sum to 1. Default uses weights as total-asset exposure.",
    )
    parser.add_argument(
        "--sources",
        default="tencent,akshare,eastmoney,yahoo",
        help="comma-separated data sources in fallback order",
    )
    parser.add_argument("--date", default=date.today().isoformat(), help="target date")
    return parser


def main():
    configure_logging()
    parser = build_parser()
    args = parser.parse_args()
    sources = parse_sources(args.sources)

    fund_holdings_path = Path(args.fund_holdings)
    use_fund_mode = (
        not args.index_mode
        and not args.data
        and not (args.yesterday_data and args.today_data)
        and fund_holdings_path.exists()
    )

    if use_fund_mode:
        run_fund_mode(args, sources)
    else:
        run_index_mode(args, sources)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        logger.exception("calculate index return failed")
        raise SystemExit(1)
