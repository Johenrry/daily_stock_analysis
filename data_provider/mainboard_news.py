"""Stock-specific public feeds and the original multi-provider search service."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import re
from urllib.parse import urlparse

from bs4 import BeautifulSoup
import requests

from src.search_service import SearchResponse, SearchResult, SearchService

HEADERS = {"User-Agent": "Mozilla/5.0"}
DIMENSIONS = ("latest_news", "announcements", "market_analysis", "risk_check", "earnings", "industry")


def news(code, name, now):
    symbol = code[-2:].lower() + code[:6]
    url = f"https://vip.stock.finance.sina.com.cn/corp/go.php/vCB_AllNewsStock/symbol/{symbol}.phtml"
    response = requests.get(url, headers=HEADERS, timeout=9)
    response.raise_for_status()
    page = BeautifulSoup(response.content.decode("gb18030", "replace"), "html.parser")
    terms = [*SearchService._company_identity_terms(name), code[:6]]
    for link in page.select(".datelist a[href]"):
        title = link.get_text(strip=True)
        if re.search(r"招聘|社招|校招|名酒回收|广告推广", title):
            continue
        stamp = re.search(r"\d{4}-\d\d-\d\d\s+\d\d:\d\d", str(link.previous_sibling))
        if stamp and any(term in title for term in terms):
            yield SearchResult(title, "仅标题，未读全文", link["href"], "新浪财经",
                               " ".join(stamp[0].split()))


def _article(item):
    if not re.fullmatch(r"https://finance\.sina\.com\.cn/[\w./-]+\.shtml", item.url):
        return
    try:
        r = requests.get(item.url, headers=HEADERS, timeout=6, allow_redirects=False)
        if r.status_code == 200:
            page = BeautifulSoup(r.content, "html.parser")
            text = " ".join(p.get_text(strip=True) for p in page.select("#artibody p, #article p"))
            if len(text) > 40:
                item.snippet = text[:400]
    except (requests.RequestException, ValueError):
        return


def announcements(code, name, now):
    response = requests.get("https://np-anotice-stock.eastmoney.com/api/security/ann",
                            params=dict(sr=-1, page_size=20, page_index=1, ann_type="A", stock_list=code[:6]),
                            headers=HEADERS, timeout=9)
    response.raise_for_status()
    for row in response.json()["data"]["list"]:
        if not any(item["stock_code"] == code[:6] for item in row["codes"]):
            continue
        url = f"https://data.eastmoney.com/notices/detail/{code[:6]}/{row['art_code']}.html"
        stamp = (row.get("display_time") or row["notice_date"])[:19]
        yield SearchResult(row["title"], "公司公告标题，需查阅原文", url, "东方财富公告", stamp)


def research_reports(code, name, now):
    params = dict(pageSize=8, pageNo=1, code=code[:6], industryCode="*", industry="*", qType=0,
                  beginTime=(now - timedelta(days=30)).date().isoformat(), endTime=now.date().isoformat())
    response = requests.get("https://reportapi.eastmoney.com/report/list",
                            params=params, headers=HEADERS, timeout=9)
    response.raise_for_status()
    for row in response.json()["data"]:
        if row["stockCode"] == code[:6]:
            url = f"https://data.eastmoney.com/report/info/{row['infoCode']}.html"
            yield SearchResult(row["title"], "机构研报标题，仅代表机构观点", url,
                               row.get("orgSName") or "东方财富研报", row["publishDate"][:10])


def _read(source, code, name, now):
    try:
        return list(source(code, name, now))
    except (requests.RequestException, KeyError, TypeError, ValueError, AttributeError):
        return None


def collect(service, code, name, now):
    feeds = {"latest_news": news, "announcements": announcements, "market_analysis": research_reports}
    gathered = {dim: [] for dim in DIMENSIONS}
    failures = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = {k: pool.submit(_read, fn, code, name, now) for k, fn in feeds.items()}
        for dim, job in jobs.items():
            rows = job.result()
            if rows is None:
                failures.append(dim)
            else:
                gathered[dim].extend(rows)
    if service.is_available:
        try:
            for dim, resp in service.search_comprehensive_intel(code[:6], name, max_searches=6).items():
                if dim in gathered and resp.success:
                    gathered[dim].extend(resp.results)
        except Exception:
            failures.append("search")

    intel, sources, seen = {}, [], set()
    for dim, items in gathered.items():
        valid = []
        for item in items:
            stamp = str(item.published_date or "")
            published = SearchService._normalize_news_publish_date(stamp)
            window = 30 if dim == "market_analysis" else 7
            if not published or not 0 <= (now.date() - published).days <= window:
                continue
            if published == now.date():
                clock = re.search(r"(\d\d):(\d\d)", stamp)
                if not clock or clock[0] > now.strftime("%H:%M"):
                    continue
            if not item.title or not item.url or urlparse(item.url).scheme not in ("https", "http"):
                continue
            if item.url in seen or item.title in seen:
                continue
            seen.update((item.url, item.title))
            valid.append(item)
            sources.append(item)
            if len(valid) == 3:
                break
        if valid:
            if dim == "latest_news":
                for item in valid[:2]:
                    if item.source == "新浪财经":
                        _article(item)
            intel[dim] = SearchResponse(name, valid, "、".join(dict.fromkeys(x.source for x in valid)))
    if not sources:
        msg = "资讯渠道暂不可用" if len(failures) >= len(feeds) else "近期未检出带日期的相关资讯"
        return "", msg + "，舆情暂不判断。", 0
    # Give each available category space in the card before adding more headlines.
    ordered = [r.results[0] for r in intel.values()]
    ordered.extend(item for item in sources if item not in ordered)
    lines = [f"**新闻与公告**　检出 {len(sources)} 条" + ("（部分来源不可用）" if failures else "")]
    for item in ordered[:5]:
        day = SearchService._normalize_news_publish_date(item.published_date)
        title = re.sub(r"[\[\]\r\n]", "", item.title)[:62]
        lines.append(f"- {day:%m-%d} [{title}]({item.url}) · {item.source}")
    return service.format_intel_report(intel, name), "\n".join(lines), len(sources)
