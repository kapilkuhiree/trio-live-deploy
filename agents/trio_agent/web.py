"""Read-only web access for the agent: one search, one fetch.

`fetch` needs no key at all.  `search` prefers Tavily when TAVILY_API_KEY is
present (free tier, 1000 credits/month, no card), then falls back to engines
that answer a plain GET.

Honest note on the fallbacks: Google, Bing, DuckDuckGo and Brave all serve
anti-bot walls or junk to a datacenter IP, and several finance sites
(Investopedia, nseindia.com) return 402/403 to this box.  The fallbacks are
therefore weaker on purpose rather than pretending to be a search API, and
`fetch` on a known URL stays the reliable path.
"""
from __future__ import annotations

import html
import ipaddress
import json
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Tuple

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122 Safari/537.36")
TIMEOUT = 25
MAX_BYTES = 3_000_000
MAX_TEXT = 6000


class WebError(RuntimeError):
    pass


# --------------------------------------------------------------------- safety
def _check_url(url: str) -> str:
    """Refuse anything that could reach the server itself or its metadata."""
    part = urllib.parse.urlsplit(url)
    if part.scheme not in ("http", "https"):
        raise WebError("only http and https URLs")
    host = part.hostname or ""
    if not host:
        raise WebError("that URL has no host")
    if part.port and part.port not in (80, 443):
        raise WebError("only ports 80 and 443")
    low = host.lower()
    if low == "localhost" or low.endswith(".local") or low.endswith(".internal"):
        raise WebError("refusing an internal host")
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise WebError(f"could not resolve {host}: {exc}")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
            raise WebError(f"refusing {host}: resolves to a private address")
    return url


def _get(url: str, *, max_bytes: int = MAX_BYTES) -> str:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-IN,en;q=0.9",
    })
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        raw = resp.read(max_bytes)
        charset = resp.headers.get_content_charset() or "utf-8"
    return raw.decode(charset, "replace")


def _post_json(url: str, payload: Dict[str, Any], headers: Dict[str, str]) -> Any:
    data = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, headers={
        "Content-Type": "application/json", "User-Agent": UA, **headers})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _plain(markup: str) -> str:
    text = re.sub(r"<(script|style|noscript|svg)\b[^>]*>.*?</\1>", " ", markup,
                  flags=re.S | re.I)
    text = re.sub(r"<!--.*?-->", " ", text, flags=re.S)
    text = re.sub(r"<br\s*/?>|</p>|</div>|</li>|</h[1-6]>|</tr>", "\n", text,
                  flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t\xa0]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip()


# ---------------------------------------------------------------------- fetch
def fetch(args: Dict[str, Any]) -> str:
    url = str(args.get("url") or "").strip()
    if not url:
        raise WebError('usage: {"url": "https://..."}')
    if "://" not in url:
        url = "https://" + url
    _check_url(url)
    try:
        raw = _get(url)
    except urllib.error.HTTPError as exc:
        raise WebError(f"HTTP {exc.code} from {urllib.parse.urlsplit(url).hostname}"
                       f" (many finance sites block datacenter IPs)")
    except urllib.error.URLError as exc:
        raise WebError(f"could not reach the host: {exc.reason}")
    title = ""
    match = re.search(r"<title[^>]*>(.*?)</title>", raw, re.S | re.I)
    if match:
        title = _plain(match.group(1))[:160]
    body = _plain(raw)
    clipped = body[:MAX_TEXT]
    tail = "" if len(body) <= MAX_TEXT else f"\n[... {len(body)-MAX_TEXT} more chars]"
    head = f"[fetch {len(body)} chars]\n{url}"
    if title:
        head += f"\n{title}"
    return f"{head}\n\n{clipped}{tail}"


# --------------------------------------------------------------------- search
def search(args: Dict[str, Any]) -> str:
    query = str(args.get("q") or args.get("query") or "").strip()
    if not query:
        raise WebError('usage: {"q": "what to look for"}')
    try:
        count = int(args.get("n", 6))
    except (TypeError, ValueError):
        count = 6
    count = max(1, min(10, count))

    key = (os.environ.get("TAVILY_API_KEY") or "").strip()
    serper = (os.environ.get("SERPER_API_KEY") or "").strip()
    note = ""
    if key:
        try:
            rows = _tavily(query, count, key)
            if rows:
                return _render("tavily", query, rows)
        except Exception as exc:                     # noqa: BLE001 - degrade
            note = f"(tavily failed: {type(exc).__name__} {exc})"
    if serper:
        try:
            rows = _serper(query, count, serper)
            if rows:
                return _render("serper/google", query, rows) + (f"\n\n{note}" if note else "")
        except Exception as exc:                     # noqa: BLE001 - degrade
            note = (note + " " if note else "") + f"(serper failed: {type(exc).__name__})"

    # No key: live finance homepages still render from this IP, which is far
    # more useful than a Wikipedia article for anything market-related.  Google,
    # Bing, DuckDuckGo, Brave, Ecosia and every SearXNG instance we tested
    # serve an anti-bot wall or 429 to a datacenter IP.
    marketish = any(w in query.lower() for w in _MARKET_TERMS)
    order = ("headlines", "wiki") if marketish else ("wiki", "headlines")
    for source in order:
        try:
            if source == "headlines":
                rows = _headlines(query, count)
                if rows:
                    return (_render("live headlines", query, rows)
                            + f"\n\n{note + ' ' if note else ''}"
                            "(keyless fallback: today's finance homepages, "
                            "fetched live. Add TAVILY_API_KEY for full search)")
            else:
                rows = _wikipedia(query, count)
                if rows:
                    return (_render("wikipedia", query, rows)
                            + f"\n\n{note + ' ' if note else ''}"
                            "(keyless fallback: general knowledge only. "
                            "Add TAVILY_API_KEY or SERPER_API_KEY for real search)")
        except Exception:                                # noqa: BLE001
            continue
    return (f"web search needs a key from this server. {note}".strip() + "\n"
            "Google/Bing/DuckDuckGo/Brave all block datacenter IPs, so keyless "
            "search is not reliable.\n"
            "Fix in one line: sudo trio-agent-key tavily   (free, 1000/month, "
            "no card) then retry.\n"
            "Meanwhile /fetch <url> works on any page that allows this IP: "
            "varsity.zerodha.com, blog.quantinsti.com, github.com, "
            "economictimes.indiatimes.com.")


_MARKET_TERMS = (
    "nifty", "bank nifty", "sensex", "market", "rbi", "repo", "sebi", "fii",
    "dii", "vix", "option", "stock", "share", "earnings", "ipo", "rupee",
    "inflation", "budget", "fed", "crude", "gold", "bond", "yield", "nse",
    "bse", "expiry", "derivative",
)

_MARKET_PAGES = (
    ("Economic Times", "https://economictimes.indiatimes.com/markets"),
    ("Moneycontrol", "https://www.moneycontrol.com/news/business/markets/"),
)


def _headlines(query: str, count: int) -> List[Dict[str, str]]:
    """Scrape headline-shaped lines from finance homepages, best match first.

    Crude on purpose: no parser, no dependency.  The model gets today's real
    headlines with a source URL, which is enough to answer "what happened
    today" without inventing anything.
    """
    terms = [t for t in re.split(r"\W+", query.lower()) if len(t) > 3]
    scored: Dict[str, Tuple[int, Dict[str, str]]] = {}
    for name, url in _MARKET_PAGES:
        try:
            raw = _get(url)
        except Exception:                            # noqa: BLE001 - degrade
            continue
        for line in _plain(raw).splitlines():
            text = " ".join(line.split())
            if not 35 <= len(text) <= 180:
                continue
            if text.count(" ") < 4:
                continue
            score = sum(1 for t in terms if t in text.lower())
            prev = scored.get(text)
            if prev is None or score > prev[0]:
                scored[text] = (score, {"title": text, "url": url,
                                        "snippet": f"source: {name}"})
    rows = [row for _score, row in
            sorted(scored.values(), key=lambda s: -s[0])][:count]
    return rows



def _render(engine: str, query: str, rows: List[Dict[str, str]]) -> str:
    lines = [f"[{engine}] {len(rows)} results for: {query}"]
    for i, row in enumerate(rows, 1):
        lines.append(f"\n{i}. {row['title']}\n   {row['url']}")
        if row.get("snippet"):
            lines.append(f"   {row['snippet'][:240]}")
    return "\n".join(lines)


def _tavily(query: str, count: int, key: str) -> List[Dict[str, str]]:
    body = _post_json("https://api.tavily.com/search",
                      {"query": query, "max_results": count,
                       "search_depth": "basic", "include_answer": True},
                      {"Authorization": f"Bearer {key}"})
    rows = [{"title": r.get("title") or r.get("url", ""),
             "url": r.get("url", ""),
             "snippet": (r.get("content") or "").replace("\n", " ")[:300]}
            for r in body.get("results", [])]
    answer = (body.get("answer") or "").strip()
    if answer:
        rows.insert(0, {"title": "tavily answer", "url": "", "snippet": answer})
    return rows


def _serper(query: str, count: int, key: str) -> List[Dict[str, str]]:
    body = _post_json("https://google.serper.dev/search",
                      {"q": query, "num": count},
                      {"X-API-KEY": key})
    rows = []
    answer = (body.get("answerBox") or {}).get("answer") or \
             (body.get("answerBox") or {}).get("snippet")
    if answer:
        rows.append({"title": "answer box", "url": "", "snippet": str(answer)[:300]})
    for item in body.get("organic", [])[:count]:
        rows.append({"title": item.get("title", ""),
                     "url": item.get("link", ""),
                     "snippet": (item.get("snippet") or "")[:300]})
    return rows


def _wikipedia(query: str, count: int) -> List[Dict[str, str]]:
    url = ("https://en.wikipedia.org/w/api.php?action=query&list=search"
           f"&srsearch={urllib.parse.quote_plus(query)}&srlimit={count}&format=json")
    body = json.loads(_get(url))
    rows = []
    for item in body.get("query", {}).get("search", []):
        title = item.get("title", "")
        rows.append({
            "title": title,
            "url": "https://en.wikipedia.org/wiki/" + urllib.parse.quote(title.replace(" ", "_")),
            "snippet": _plain(item.get("snippet", "")),
        })
    return rows
