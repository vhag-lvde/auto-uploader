"""
1TamilMV Homepage "Recently Added" & Topic Magnet Scraper
==========================================================
Extracts recent movie/series topics from `1TamilMV`'s Recently Added widget / homepage
feed and scrapes all magnet / .torrent entries from each topic page.
"""

import logging
import os
import re
import time
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
import requests

try:
    import cloudscraper
except ImportError:
    cloudscraper = None

try:
    from curl_cffi import CurlOpt
    from curl_cffi import requests as _cffi_requests
except ImportError:
    CurlOpt = None
    _cffi_requests = None

logger = logging.getLogger("tamilmv.scraper")

DEFAULT_BASE_URL = "https://www.1tamilmv.fr"
TOPIC_ID_RE = re.compile(r"/topic/(\d+)(?:-[^/?#]+)?", re.IGNORECASE)

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,hi;q=0.8",
}


def _clean(text: str | None) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def _get_proxies() -> dict[str, str] | None:
    p = (os.getenv("PROXY_URL") or os.getenv("HTTP_PROXY") or os.getenv("HTTPS_PROXY") or "").strip()
    return {"http": p, "https": p} if p else None


def fetch_html(url: str, referer: str | None = None, timeout: int = 20, retries: int = 2) -> tuple[str, str]:
    headers = dict(DEFAULT_HEADERS)
    if referer:
        headers["Referer"] = referer
    proxies = _get_proxies()
    last_err: Exception | None = None

    for attempt in range(retries + 1):
        if _cffi_requests is not None:
            for custom_dns in (False, True):
                sess = _cffi_requests.Session(impersonate="chrome")
                try:
                    if proxies:
                        sess.proxies = proxies
                    if custom_dns and CurlOpt is not None:
                        try:
                            sess.curl.setopt(CurlOpt.IPRESOLVE, 1)
                            sess.curl.setopt(CurlOpt.DNS_SERVERS, "1.1.1.1,8.8.8.8")
                        except Exception:
                            pass
                    r = sess.get(url, headers=headers, allow_redirects=True, timeout=timeout)
                    if r.status_code < 400:
                        return str(r.url), r.text
                    last_err = RuntimeError(f"HTTP {r.status_code} at {url}")
                except Exception as exc:
                    last_err = exc
                finally:
                    sess.close()

        if cloudscraper is not None:
            try:
                scraper = cloudscraper.create_scraper()
                if proxies:
                    scraper.proxies.update(proxies)
                r = scraper.get(url, headers=headers, allow_redirects=True, timeout=timeout)
                if r.status_code < 400:
                    return str(r.url), r.text
                last_err = RuntimeError(f"Cloudscraper HTTP {r.status_code} at {url}")
            except Exception as exc:
                last_err = exc

        try:
            r = requests.get(url, headers=headers, proxies=proxies, allow_redirects=True, timeout=timeout)
            if r.status_code < 400:
                return str(r.url), r.text
            last_err = RuntimeError(f"Requests HTTP {r.status_code} at {url}")
        except Exception as exc:
            last_err = exc

        if attempt < retries:
            time.sleep(0.8 * (attempt + 1))

    raise last_err or RuntimeError(f"Failed to fetch {url}")


def extract_topic_id(url: str) -> str | None:
    m = TOPIC_ID_RE.search(url or "")
    return m.group(1) if m else None


def parse_recently_added_topics(html_text: str, base_url: str, max_topics: int = 30) -> list[dict]:
    """
    Parse 1TamilMV homepage HTML cleanly:
    1. Prefer dedicated 'Recently Added' widgets / topic lists first
    2. Include remaining distinct `/topic/<tid>-...` links on the homepage as fallback
    Preserves top-to-bottom newest order, deduplicated by `tid`.
    """
    soup = BeautifulSoup(html_text, "html.parser")
    origin = base_url.rstrip("/")

    topics: list[dict] = []
    seen_tids: set[str] = set()

    def _collect_from_container(container, section_name: str) -> None:
        if container is None:
            return
        for a in container.find_all("a", href=True):
            href = (a.get("href") or "").strip()
            if "/topic/" not in href.lower():
                continue
            full_url = urljoin(f"{origin}/", href)
            tid = extract_topic_id(full_url)
            if not tid or tid in seen_tids:
                continue
            # Keep IPS ?/forums/topic/... or ?/topic/... route while stripping ?do=getNewComment etc.
            parsed = urlparse(full_url)
            if parsed.query and "/topic/" in parsed.query.lower():
                first_q = parsed.query.split("&", 1)[0]
                clean_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}?{first_q}"
            else:
                clean_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"

            title = _clean(a.get("title") or a.get_text(" ", strip=True))
            if not title or len(title) < 4:
                continue
            if title.lower() in {"view all", "unread content", "go to topic", "reply"}:
                continue

            seen_tids.add(tid)
            topics.append(
                {
                    "tid": tid,
                    "title": title,
                    "url": clean_url,
                    "section": section_name,
                }
            )
            if len(topics) >= max_topics:
                return

    # Priority 1: explicit "Recently Added" / "Recent Topics" containers or IPS blocks
    for heading in soup.find_all(["h1", "h2", "h3", "h4", "strong", "div", "span"]):
        txt = _clean(heading.get_text(" ", strip=True)).lower()
        if any(tag in txt for tag in ("recently added", "recent topics", "latest releases", "recent releases")):
            if len(txt) <= 45:
                parent_block = heading.find_parent(["div", "section", "aside", "li"]) or heading.parent
                _collect_from_container(parent_block, "recently_added")
                if len(topics) >= max_topics:
                    return topics

    # Priority 2: IPS widget blocks / homepage topic blocks (often contain Recently Added items)
    for widget in soup.select(".ipsWidget, .cWidgetContainer, .ipsBox, .ipsDataList"):
        _collect_from_container(widget, "recently_added")
        if len(topics) >= max_topics:
            return topics

    # Priority 3: Any topic link on homepage
    _collect_from_container(soup, "homepage")
    return topics[:max_topics]


def fetch_recently_added_topics(base_url: str = DEFAULT_BASE_URL, max_topics: int = 30) -> list[dict]:
    """Fetch `1TamilMV` homepage (and discover redirect origin if domain moved) and parse recent topics."""
    origin = (base_url or DEFAULT_BASE_URL).strip().rstrip("/")
    final_url, html_text = fetch_html(f"{origin}/", timeout=20)
    parsed = urlparse(final_url)
    if parsed.scheme and parsed.netloc:
        origin = f"{parsed.scheme}://{parsed.netloc}"
    return parse_recently_added_topics(html_text, base_url=origin, max_topics=max_topics)


def extract_quality_magnets_from_html(html_text: str, final_url: str, base_url: str = DEFAULT_BASE_URL) -> dict:
    """Extract all `a.skyblue-button` / `magnet:` / `.torrent` links grouped by quality from a 1TamilMV topic."""
    soup = BeautifulSoup(html_text, "html.parser")
    h1 = soup.find("h1")
    page_title = _clean(h1.get_text(" ", strip=True)) if h1 else "1TamilMV Topic"

    post_body = (
        soup.select_one("div[data-role='commentContent'], article.ipsComment, .ipsType_richText, .cPost_contentWrap")
        or soup
    )

    entries: list[dict] = []
    current_quality = "General"

    for el in post_body.find_all(["strong", "a"]):
        if el.name == "strong":
            txt = _clean(el.get_text(" ", strip=True))
            if len(txt) > 10 and (
                txt.endswith(":")
                or ":" in txt
                or re.search(r"(4k|2160p|1080p|720p|480p|360p|web-?dl|hdrip|bluray|hevc|x264|x265|gb|mb)", txt, re.I)
            ):
                current_quality = txt.rstrip(":").strip()

        elif el.name == "a":
            href = (el.get("href") or "").strip()
            classes = el.get("class") or []
            fileext = (el.get("data-fileext") or "").lower()

            if "skyblue-button" in classes or href.startswith("magnet:"):
                if entries and entries[-1]["quality"] == current_quality and not entries[-1]["magnet"]:
                    target = entries[-1]
                else:
                    target = {
                        "quality": current_quality,
                        "magnet": None,
                        "torrent_url": None,
                    }
                    entries.append(target)

                if href.startswith("magnet:") and not target["magnet"]:
                    target["magnet"] = href

            elif fileext == "torrent" or ".torrent" in href.lower():
                if entries and entries[-1]["quality"] == current_quality and not entries[-1]["torrent_url"]:
                    entries[-1]["torrent_url"] = urljoin(base_url, href)

    qualities = [e for e in entries if e["magnet"] or e["torrent_url"]]
    return {
        "page_title": page_title,
        "final_url": final_url,
        "qualities": qualities,
    }


def extract_topic_magnets(topic_url: str, base_url: str = DEFAULT_BASE_URL) -> dict:
    final_url, html_text = fetch_html(topic_url, referer=f"{base_url.rstrip('/')}/", timeout=20)
    return extract_quality_magnets_from_html(html_text, final_url=final_url, base_url=base_url)
