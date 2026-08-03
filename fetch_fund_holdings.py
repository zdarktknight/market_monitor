import argparse
import ast
import html
import json
import logging
import re
import time
from datetime import date
from difflib import SequenceMatcher

import requests

logger = logging.getLogger(__name__)

REQUEST_HEADERS = {
    "Accept": "*/*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Connection": "keep-alive",
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
}

FUND_CODE_URL = "https://fund.eastmoney.com/js/fundcode_search.js"
FUND_HOLDINGS_URL = "https://fundf10.eastmoney.com/FundArchivesDatas.aspx"

SKIP_QUERY_KEYWORDS = (
    "沪深300",
    "科创50",
    "科创版50",
    "恒生科技",
    "华安黄金ETF联接I",
    "华安黄金ETF连接I",
)

PREFERRED_SHARE_CLASSES = ("A", "人民币", "I", "C", "D", "美元", "后端")

FUND_COMPANIES = (
    "易方达",
    "富国",
    "华夏",
    "华安",
    "创金合信",
    "天弘",
)

FUND_CODE_OVERRIDES = {
    "易方达恒生港股通创新药ETF": "159316",
}

SKIP_FUND_CODES = {
    "007339",  # 易方达沪深300ETF联接
    "011608",  # 易方达上证科创50联接
    "013308",  # 易方达恒生科技ETF联接(QDII)A
    "022653",  # 华安黄金ETF联接I
}

HOLDINGS_SOURCE_CODE_OVERRIDES = {
    "021458": "159545",  # 易方达恒生红利低波ETF联接C -> 恒生红利低波ETF易方达
    "024329": "159316",  # 易方达恒生港股通创新药ETF联接C -> 港股通创新药ETF易方达
}


def configure_logging():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(filename)s:%(lineno)d - %(message)s",
    )


def normalize_name(value):
    value = str(value).upper()
    replacements = {
        "（": "(",
        "）": ")",
        " ": "",
        "-": "",
        "_": "",
        "连接": "联接",
        "科创版": "科创板",
        "QDII": "",
        "基金": "",
        "发起式": "",
    }
    for old, new in replacements.items():
        value = value.replace(old, new)
    return value


def read_candidates(path):
    candidates = []
    with open(path, "r", encoding="utf-8-sig") as f:
        for line_number, line in enumerate(f, start=1):
            line = line.strip()
            if not line:
                continue
            parts = [part.strip() for part in line.split(",", 2)]
            if len(parts) >= 3:
                candidates.append(
                    {
                        "line_number": line_number,
                        "fund_code": parts[0],
                        "portfolio_weight": parse_percent_text(parts[1]),
                        "query": parts[2],
                    }
                )
            else:
                candidates.append(
                    {
                        "line_number": line_number,
                        "fund_code": None,
                        "portfolio_weight": None,
                        "query": line,
                    }
                )
    return candidates


def request_text(url, params=None, headers=None):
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
            logger.warning("request failed attempt=%s url=%s error=%s", attempt, url, e)
            time.sleep(0.5 * attempt)
    raise last_error


def fetch_fund_catalog():
    text = request_text(FUND_CODE_URL)
    match = re.search(r"var\s+r\s*=\s*(\[.*\]);?", text, flags=re.S)
    if not match:
        raise ValueError("unexpected fund code catalog format")

    records = ast.literal_eval(match.group(1))
    catalog = []
    for code, pinyin, name, fund_type, full_pinyin in records:
        catalog.append(
            {
                "code": code,
                "pinyin": pinyin,
                "name": name,
                "fund_type": fund_type,
                "full_pinyin": full_pinyin,
                "normalized_name": normalize_name(name),
            }
        )
    return catalog


def catalog_by_code(catalog):
    return {item["code"]: item for item in catalog}


def class_preference_score(name):
    upper_name = name.upper()
    for index, token in enumerate(PREFERRED_SHARE_CLASSES):
        if token.upper() in upper_name:
            return index
    return len(PREFERRED_SHARE_CLASSES)


def query_company(query):
    for company in FUND_COMPANIES:
        if query.startswith(company):
            return company
    return None


def match_fund(query, catalog):
    normalized_query = normalize_name(query)
    company = query_company(query)
    override_code = FUND_CODE_OVERRIDES.get(query)
    if override_code:
        for item in catalog:
            if item["code"] == override_code:
                return item, [item]
        return None, []

    matches = []
    for item in catalog:
        if company and company not in item["name"]:
            continue

        name = item["normalized_name"]
        if normalized_query in name or name in normalized_query:
            base_score = 1.0
        else:
            base_score = SequenceMatcher(None, normalized_query, name).ratio()

        if base_score < 0.48:
            continue

        score = base_score
        if "后端" in item["name"]:
            score -= 0.08
        if "美元" in item["name"] and "美元" not in query:
            score -= 0.05
        if "人民币" in item["name"] and "人民币" not in query:
            score += 0.03
        if item["name"].endswith("A") or item["name"].endswith("(人民币)"):
            score += 0.03

        matches.append((score, class_preference_score(item["name"]), item))

    if not matches:
        return None, []

    matches.sort(key=lambda row: (-row[0], row[1], row[2]["code"]))
    return matches[0][2], [row[2] for row in matches[:5]]


def find_fund(candidate, catalog, by_code):
    fund_code = candidate.get("fund_code")
    if fund_code:
        fund = by_code.get(fund_code)
        return fund, [fund] if fund else []
    return match_fund(candidate["query"], catalog)


def should_skip_index_fund(fund):
    return False, ""


def should_skip_candidate(candidate):
    fund_code = candidate.get("fund_code")
    if fund_code in SKIP_FUND_CODES:
        return True, f"fund_code in skip list: {fund_code}"

    query = candidate["query"]
    for keyword in SKIP_QUERY_KEYWORDS:
        if keyword in query:
            return True, f"query contains {keyword}"
    return False, ""


def strip_tags(value):
    value = re.sub(r"<[^>]+>", "", value)
    return html.unescape(value).strip()


def parse_percent(value):
    value = strip_tags(value).replace(",", "")
    if not value or value == "--":
        return None
    return float(value.rstrip("%")) / 100 if value.endswith("%") else float(value)


def parse_percent_text(value):
    value = str(value).strip().replace(",", "")
    if not value:
        return None
    return float(value.rstrip("%")) / 100 if value.endswith("%") else float(value)


def parse_number(value):
    value = strip_tags(value).replace(",", "")
    if not value or value == "--":
        return None
    return float(value)


def extract_apidata_content(text):
    match = re.search(r'content:"(.*)",arryear:', text, flags=re.S)
    if not match:
        match = re.search(r'content:"(.*)"\s*}', text, flags=re.S)
    if not match:
        raise ValueError("unexpected holdings response format")
    return html.unescape(match.group(1).replace('\\"', '"'))


def parse_holdings(text):
    content = extract_apidata_content(text)
    report_date_match = re.search(r"截止至：<font[^>]*>([^<]+)</font>", content)
    title_match = re.search(r"<h4[^>]*>.*?<label[^>]*>(.*?)</label>", content, flags=re.S)
    tbody_match = re.search(r"<tbody>(.*?)</tbody>", content, flags=re.S)
    if not tbody_match:
        return {
            "report_date": strip_tags(report_date_match.group(1)) if report_date_match else None,
            "report_title": strip_tags(title_match.group(1)) if title_match else None,
            "holdings": [],
        }

    holdings = []
    for row_html in re.findall(r"<tr>(.*?)</tr>", tbody_match.group(1), flags=re.S):
        cells = re.findall(r"<td[^>]*>(.*?)</td>", row_html, flags=re.S)
        if len(cells) < 9:
            continue

        secid_match = re.search(r"unify/r/([^'\" >]+)", cells[1])
        secid = secid_match.group(1) if secid_match else None
        holdings.append(
            {
                "rank": int(strip_tags(cells[0])),
                "stock_code": strip_tags(cells[1]),
                "stock_name": strip_tags(cells[2]),
                "eastmoney_secid": secid,
                "weight": parse_percent(cells[6]),
                "shares_10k": parse_number(cells[7]),
                "market_value_10k": parse_number(cells[8]),
            }
        )

    return {
        "report_date": strip_tags(report_date_match.group(1)) if report_date_match else None,
        "report_title": strip_tags(title_match.group(1)) if title_match else None,
        "holdings": holdings,
    }


def fetch_top_holdings(fund_code):
    text = request_text(
        FUND_HOLDINGS_URL,
        params={
            "type": "jjcc",
            "code": fund_code,
            "topline": "10",
            "year": "",
            "month": "",
            "rt": str(time.time()),
        },
        headers={"Referer": f"https://fundf10.eastmoney.com/ccmx_{fund_code}.html"},
    )
    return parse_holdings(text)


def holdings_source_for_fund(fund, by_code):
    source_code = HOLDINGS_SOURCE_CODE_OVERRIDES.get(fund["code"], fund["code"])
    source_fund = by_code.get(source_code)
    return source_code, source_fund


def build_holdings(candidates, catalog):
    by_code = catalog_by_code(catalog)
    result = {
        "generated_at": date.today().isoformat(),
        "source": "eastmoney",
        "funds": [],
        "skipped": [],
        "unmatched": [],
    }

    for candidate in candidates:
        query = candidate["query"]
        query_skip, query_skip_reason = should_skip_candidate(candidate)
        if query_skip:
            fund = by_code.get(candidate.get("fund_code"))
            logger.info("skip candidate query=%s code=%s", query, candidate.get("fund_code"))
            result["skipped"].append(
                {
                    "query": query,
                    "candidate_code": candidate.get("fund_code"),
                    "portfolio_weight": candidate.get("portfolio_weight"),
                    "matched_code": fund["code"] if fund else candidate.get("fund_code"),
                    "matched_name": fund["name"] if fund else None,
                    "fund_type": fund["fund_type"] if fund else None,
                    "reason": query_skip_reason,
                    "alternatives": [
                        {
                            "code": fund["code"],
                            "name": fund["name"],
                            "fund_type": fund["fund_type"],
                        }
                    ] if fund else [],
                }
            )
            continue

        fund, alternatives = find_fund(candidate, catalog, by_code)
        if not fund:
            logger.warning("unmatched fund query=%s code=%s", query, candidate.get("fund_code"))
            result["unmatched"].append(
                {
                    "query": query,
                    "candidate_code": candidate.get("fund_code"),
                    "portfolio_weight": candidate.get("portfolio_weight"),
                }
            )
            continue

        alternatives_summary = [
            {
                "code": item["code"],
                "name": item["name"],
                "fund_type": item["fund_type"],
            }
            for item in alternatives
        ]
        skip, reason = should_skip_index_fund(fund)
        if skip:
            logger.info("skip index fund query=%s code=%s name=%s", query, fund["code"], fund["name"])
            result["skipped"].append(
                {
                    "query": query,
                    "candidate_code": candidate.get("fund_code"),
                    "portfolio_weight": candidate.get("portfolio_weight"),
                    "matched_code": fund["code"],
                    "matched_name": fund["name"],
                    "fund_type": fund["fund_type"],
                    "reason": reason,
                    "alternatives": alternatives_summary,
                }
            )
            continue

        holdings_source_code, holdings_source_fund = holdings_source_for_fund(fund, by_code)
        logger.info(
            "fetch holdings query=%s code=%s name=%s holdings_source_code=%s",
            query,
            fund["code"],
            fund["name"],
            holdings_source_code,
        )
        holdings_info = fetch_top_holdings(holdings_source_code)
        result["funds"].append(
            {
                "query": query,
                "candidate_code": candidate.get("fund_code"),
                "portfolio_weight": candidate.get("portfolio_weight"),
                "fund_code": fund["code"],
                "fund_name": fund["name"],
                "fund_type": fund["fund_type"],
                "holdings_source_code": holdings_source_code,
                "holdings_source_name": (
                    holdings_source_fund["name"] if holdings_source_fund else fund["name"]
                ),
                "holdings_source_reason": (
                    "mapped_to_underlying_etf"
                    if holdings_source_code != fund["code"]
                    else "fund_itself"
                ),
                "report_date": holdings_info["report_date"],
                "report_title": holdings_info["report_title"],
                "top_holdings": holdings_info["holdings"],
                "alternatives": alternatives_summary,
            }
        )
        time.sleep(0.2)

    return result


def main():
    configure_logging()
    parser = argparse.ArgumentParser()
    parser.add_argument("--candidates", default="candidate.txt")
    parser.add_argument("--output", default="fund_holdings.json")
    args = parser.parse_args()

    candidates = read_candidates(args.candidates)
    catalog = fetch_fund_catalog()
    result = build_holdings(candidates, catalog)
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
        f.write("\n")

    logger.info(
        "wrote %s funds=%s skipped=%s unmatched=%s",
        args.output,
        len(result["funds"]),
        len(result["skipped"]),
        len(result["unmatched"]),
    )


if __name__ == "__main__":
    try:
        main()
    except Exception:
        logger.exception("fetch fund holdings failed")
        raise SystemExit(1)
