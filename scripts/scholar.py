#!/usr/bin/env python3
"""Google Scholar candidate search with Semantic Scholar fallback + CDP mode.

Google Scholar has no public API. Paths, tried in order:

1. **Direct HTTP scraping** of the Scholar search page with a real browser
   User-Agent and consent cookie (the same technique SERP scrapers use).
   Each result carries a *cluster id* — the set of ALL known versions of the
   article (journal, preprint, working paper, author copy). We expand the
   top clusters so the human picks from every version, not just the first.

2. **Chrome CDP mode** (``--cdp``): drives a real Chrome via the DevTools
   Protocol — the reliable path when Scholar serves a block page to plain
   HTTP (datacenter IPs). Uses the user's own Chrome (logged-in state, real
   fingerprint). Yields the same candidates plus the [PDF] links Scholar
   shows, and can fetch BibTeX for any result via the cite popup.

3. **Semantic Scholar API** (free, open, no key) as the automatic fallback
   when both of the above fail. It also dedupes versions and provides
   open-access PDF links.

If everything fails, an agent can capture results through a browser session
and pipe them in as JSON via ``--from-json``.

Every request is a single lightweight GET with polite pacing. Scholar has no
API terms to violate beyond its own ToS; keep volume low and handle blocks
gracefully.

Usage:
    python scholar.py "Time series momentum"           # JSON to stdout
    python scholar.py --cluster 1234567890             # expand a cluster (all versions)
    python scholar.py "query" --cdp                    # drive Chrome via CDP
    python scholar.py "query" --cdp --bibtex 3         # + BibTeX for first 3 hits
    python scholar.py "query" --from-json /tmp/captured.json
"""
from __future__ import annotations

import argparse
import base64
import html
import http.client
import json
import os
import re
import socket
import struct
import sys
import time
import urllib.parse
import urllib.request

USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
SCHOLAR_BASE = "https://scholar.google.com/scholar"
SCHOLAR_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept-Language": "en-US,en;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    # Consent cookie: without it Scholar may serve a consent wall in the EU.
    "Cookie": "CONSENT=YES+cb.20220419-08-p0.en+FX+700",
}
S2_API = "https://api.semanticscholar.org/graph/v1/paper/search"

_BLOCKED_HINTS = ("unusual traffic", "captcha", "not a robot", "enable javascript",
                  "robot check", "sorry, you have been blocked", "access denied")

# Scholar result blocks: class is "gs_r gs_or" (+layout suffixes like gs_scl).
# The div nesting depth varies across Scholar's A/B layouts, so instead of a
# fixed closing sequence we split on the next result block / page footer.
_RESULT_RE = re.compile(
    r'<div class="gs_r gs_or[^"]*".*?(?=<div class="gs_r gs_or|<div class="gs_r gs_alrt|'
    r'<div id="gs_res_ccl_bot|<div id="gs_res_ccl_mid|</div>\s*</div>\s*</div>\s*</div>\s*</body>|$)',
    re.S)
_TITLE_RE = re.compile(r'<h3 class="gs_rt".*?>(?:<span class="gs_ctu">.*?</span>)?'
                       r'<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.S)
_TITLE_NO_LINK_RE = re.compile(r'<h3 class="gs_rt".*?>(?:<span[^>]*>.*?</span>)?(.*?)</h3>', re.S)
_AUTHORS_RE = re.compile(r'<div class="gs_a">(.*?)</div>', re.S)
_SNIPPET_RE = re.compile(r'<div class="gs_rs">(.*?)</div>', re.S)
_PDF_RE = re.compile(r'<div class="gs_or_ggsm"[^>]*>.*?<a[^>]*href="([^"]+)"', re.S)
_CLUSTER_RE = re.compile(r"cluster=(\d+)")
# Cite button is JS-driven now; the per-article ID lives in the "Cited by" link.
_CITEDBY_RE = re.compile(r'href="/scholar\?cites=(\d+)')
_CITE_URL = "/scholar?cites={cid}&as_sdt=2005&sciodt=0,5&hl=en&output=citation"
_BIB_RE = re.compile(r'href="(/scholar\.bib\?[^"]+)"', re.S)


class WebSocket:
    """Minimal RFC 6455 client (stdlib only) for CDP's ws endpoint."""

    def __init__(self, ws_url: str, timeout: float = 30.0):
        parsed = urllib.parse.urlparse(ws_url)
        self.sock = socket.create_connection((parsed.hostname, parsed.port or 80), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        path = parsed.path or "/"
        req = (f"GET {path} HTTP/1.1\r\nHost: {parsed.hostname}:{parsed.port or 80}\r\n"
               f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(req.encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("WebSocket handshake failed: connection closed")
            resp += chunk
        if b" 101 " not in resp.split(b"\r\n", 1)[0]:
            raise RuntimeError(f"WebSocket handshake rejected: {resp[:200]!r}")

    def _send_frame(self, payload: bytes):
        mask = os.urandom(4)
        header = bytearray([0x81])  # FIN + text opcode
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", n)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + mask + masked)

    def _recv_frame(self) -> bytes:
        hdr = self._recv_exact(2)
        fin_opcode = hdr[0]
        opcode = fin_opcode & 0x0F
        b1 = hdr[1]
        masked = bool(b1 & 0x80)
        n = b1 & 0x7F
        if n == 126:
            n = struct.unpack(">H", self._recv_exact(2))[0]
        elif n == 127:
            n = struct.unpack(">Q", self._recv_exact(8))[0]
        mask = self._recv_exact(4) if masked else None
        payload = self._recv_exact(n)
        if mask:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        if opcode == 0x8:  # close
            raise RuntimeError("WebSocket closed by peer")
        return payload

    def _recv_exact(self, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise RuntimeError("WebSocket connection closed mid-frame")
            buf += chunk
        return buf

    def send(self, obj: dict):
        self._send_frame(json.dumps(obj).encode())

    def recv(self) -> dict:
        return json.loads(self._recv_frame().decode())

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


class CdpChrome:
    """Drive a local Chrome via the DevTools Protocol (HTTP + WS, stdlib only).

    Expects Chrome launched with --remote-debugging-port=9222 (see SKILL.md
    for the macOS launch recipe; Chrome 149+ needs a non-default profile dir).
    """

    def __init__(self, endpoint: str = ""):
        self.endpoint = (endpoint or os.environ.get("CDP_URL", "") or "http://127.0.0.1:9222").rstrip("/")

    def _http(self, method: str, path: str, timeout: float = 15.0) -> dict:
        parsed = urllib.parse.urlparse(self.endpoint)
        conn = http.client.HTTPConnection(parsed.hostname, parsed.port or 80, timeout=timeout)
        conn.request(method, parsed.path + path)
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", "replace")
        conn.close()
        if resp.status not in (200, 204):
            raise RuntimeError(f"CDP HTTP {resp.status} for {method} {path}: {body[:200]}")
        return json.loads(body) if body else {}

    def new_tab(self, url: str) -> tuple[str, str]:
        """Open a tab; returns (target_id, webSocketDebuggerUrl)."""
        target = self._http("PUT", f"/json/new?{urllib.parse.quote(url, safe='')}")
        return target["id"], target["webSocketDebuggerUrl"]

    def close_tab(self, target_id: str):
        try:
            self._http("GET", f"/json/close/{target_id}")
        except Exception:
            pass

    def eval(self, ws_url: str, expression: str) -> str:
        ws = WebSocket(ws_url)
        try:
            ws.send({"id": 1, "method": "Runtime.evaluate",
                     "params": {"expression": expression, "returnByValue": True}})
            while True:
                msg = ws.recv()
                if msg.get("id") == 1:
                    if "error" in msg:
                        raise RuntimeError(f"CDP eval error: {msg['error']}")
                    return (msg.get("result", {}).get("result", {}) or {}).get("value", "")
        finally:
            ws.close()

    def page_html(self, url: str, wait: float = 20.0) -> str:
        """Open a tab, wait for load, return document.documentElement.outerHTML."""
        tid, ws_url = self.new_tab(url)
        try:
            deadline = time.time() + wait
            while time.time() < deadline:
                state = self.eval(ws_url, "document.readyState")
                if state == "complete":
                    break
                time.sleep(0.5)
            return self.eval(ws_url, "document.documentElement.outerHTML")
        finally:
            self.close_tab(tid)

    def page_text(self, url: str, wait: float = 20.0) -> str:
        """Open a tab and return document.body.innerText (for BibTeX pages)."""
        tid, ws_url = self.new_tab(url)
        try:
            deadline = time.time() + wait
            while time.time() < deadline:
                state = self.eval(ws_url, "document.readyState")
                if state == "complete":
                    break
                time.sleep(0.5)
            return self.eval(ws_url, "document.body ? document.body.innerText : ''")
        finally:
            self.close_tab(tid)


def _parse_blocks(html_text: str) -> list[dict]:
    out = []
    for b in _RESULT_RE.findall(html_text or ""):
        c = _parse_result(b)
        if c:
            out.append(c)
    return out


def cdp_search(cdp: CdpChrome, query: str, max_results: int = 5) -> list[dict]:
    """Search Scholar through a real Chrome via CDP."""
    out: list[dict] = []
    start = 0
    while len(out) < max_results and start < 30:
        params = {"hl": "en", "q": query, "start": str(start)}
        page = cdp.page_html(f"{SCHOLAR_BASE}?{urllib.parse.urlencode(params)}")
        if _blocked(page) or not _RESULT_RE.search(page or ""):
            break
        for c in _parse_blocks(page):
            if c["title"] not in {x["title"] for x in out}:
                out.append(c)
        start += 10
    return out[:max_results]


def cdp_bibtex(cdp: CdpChrome, cite_url: str) -> str:
    """Fetch BibTeX for a Scholar result via its cite popup (needs CDP).

    cite_url is the per-result /scholar?cites=... href captured by _parse_result.
    """
    popup = cdp.page_html("https://scholar.google.com" + cite_url)
    m = _BIB_RE.search(popup or "")
    if not m:
        return ""
    return cdp.page_text("https://scholar.google.com" + m.group(1)).strip()


def _cdp_ready(cdp: CdpChrome) -> bool:
    try:
        return bool(cdp._http("GET", "/json/version"))
    except Exception:
        return False


def _fetch(url: str, headers: dict | None = None, timeout: int = 30) -> str | None:
    """GET a URL, returning None on any network error (never raises)."""
    req = urllib.request.Request(url, headers=headers or {"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", "replace")
    except Exception:
        return None


def _strip_tags(text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _blocked(page: str | None) -> bool:
    if not page:
        return True
    low = page.lower()
    return any(h in low for h in _BLOCKED_HINTS) and "gs_r" not in page


def _parse_result(block: str) -> dict | None:
    """Parse one gs_r block into a candidate dict (or None if it's junk)."""
    m = _TITLE_RE.search(block)
    url = ""
    title = ""
    if m:
        url, title = m.group(1), _strip_tags(m.group(2))
    else:
        m2 = _TITLE_NO_LINK_RE.search(block)
        if m2:
            title = _strip_tags(m2.group(1))
    if not title:
        return None
    # Sidebar buttons ("Save", "Cite", "Export") and author-profile cards
    # sometimes get matched as bare gs_r blocks.
    if (title.lower() in {"save", "cite", "export", "gmail"} or url.startswith("javascript:")
            or "citations?user=" in url):
        return None
    authors_line = _strip_tags((_AUTHORS_RE.search(block) or [None, ""])[1])
    # gs_a format: "Author1, Author2 - Venue, Year" (sometimes " - Year" only)
    parts = [p.strip() for p in authors_line.split("-", 1)]
    authors = [a.strip() for a in parts[0].split(",") if a.strip()] if parts[0] else []
    year = ""
    venue = ""
    if len(parts) > 1:
        yv = parts[1]
        ym = re.search(r"(\b19\d{2}\b|\b20\d{2}\b)", yv)
        if ym:
            year = ym.group(1)
            venue = yv[: ym.start()].strip(" ,")
        else:
            venue = yv
    cluster_m = _CLUSTER_RE.search(block)
    citedby_m = _CITEDBY_RE.search(block)
    pdf_url = ""
    pm = _PDF_RE.search(block)
    if pm:
        pdf_url = html.unescape(pm.group(1))
    return {
        "source": "scholar",
        "title": title,
        "authors": authors,
        "year": year,
        "venue": venue,
        "url": html.unescape(url),
        "pdf_url": pdf_url,
        "cluster_id": cluster_m.group(1) if cluster_m else "",
        "cite_url": _CITE_URL.format(cid=citedby_m.group(1)) if citedby_m else "",
        "abstract": _strip_tags((_SNIPPET_RE.search(block) or [None, ""])[1])[:500],
        "version_hint": f"Scholar ({venue or 'web'}"
                        + (f", {year})" if year else ")"),
    }


def scrape_search(query: str, max_results: int = 5) -> list[dict]:
    """Scrape Scholar search results. Returns [] if blocked."""
    out: list[dict] = []
    start = 0
    while len(out) < max_results and start < 30:  # Scholar pages ~10 results
        params = {"hl": "en", "q": query, "start": str(start)}
        page = _fetch(f"{SCHOLAR_BASE}?{urllib.parse.urlencode(params)}", SCHOLAR_HEADERS)
        if _blocked(page):
            break
        blocks = _RESULT_RE.findall(page or "")
        if not blocks:
            break
        for b in blocks:
            c = _parse_result(b)
            if c and c["title"] not in {x["title"] for x in out}:
                out.append(c)
        start += 10
        time.sleep(1.0)  # polite pacing
    return out[:max_results]


def scrape_cluster(cluster_id: str) -> list[dict]:
    """Fetch a Scholar cluster page: every known version of an article."""
    params = {"hl": "en", "cluster": cluster_id}
    page = _fetch(f"{SCHOLAR_BASE}?{urllib.parse.urlencode(params)}", SCHOLAR_HEADERS)
    if _blocked(page):
        return []
    return [c for c in (_parse_result(b) for b in _RESULT_RE.findall(page or "")) if c]


def search_semantic_scholar(query: str, max_results: int = 5) -> list[dict]:
    """Free open-API fallback (no key; ~100 req/5min unauthenticated)."""
    params = {
        "query": query,
        "limit": str(max_results),
        "fields": "title,authors,venue,year,externalIds,openAccessPdf,url,publicationVenue",
    }
    headers = {"User-Agent": USER_AGENT}
    key = os.environ.get("S2_API_KEY", "")
    if key:
        headers["x-api-key"] = key
    data = None
    for attempt in range(2):  # one retry on rate-limit, honoring Retry-After
        data = _fetch(f"{S2_API}?{urllib.parse.urlencode(params)}", headers)
        if data and "Too Many Requests" not in data:
            break
        time.sleep(5 + attempt * 5)
    if not data or "Too Many Requests" in data:
        return []
    try:
        items = json.loads(data).get("data", [])
    except Exception:
        return []
    out = []
    for it in items:
        title = (it.get("title") or "").strip()
        if not title:
            continue
        venue = it.get("venue") or (it.get("publicationVenue") or {}).get("name") or ""
        doi = (it.get("externalIds") or {}).get("DOI", "")
        oa = (it.get("openAccessPdf") or {}).get("url", "")
        out.append({
            "source": "semanticscholar",
            "title": title,
            "authors": [a.get("name", "") for a in (it.get("authors") or [])],
            "year": str(it.get("year") or ""),
            "venue": venue,
            "doi": doi,
            "url": it.get("url") or "",
            "pdf_url": oa,
            "cluster_id": "",
            "abstract": "",
            "version_hint": f"Semantic Scholar ({venue or 'paper'}"
                            + (f", {it.get('year')})" if it.get("year") else ")"),
        })
    return out


def search(query: str, max_results: int = 5, expand_clusters: int = 3,
           use_cdp: bool = False, cdp_url: str = "", bibtex_max: int = 0) -> dict:
    """Full pipeline: HTTP scrape -> (CDP mode) -> cluster expansion -> S2 fallback.

    Returns {"candidates": [...], "scholar_blocked": bool, "used_fallback": bool,
             "used_cdp": bool}.
    """
    result = {"candidates": [], "scholar_blocked": False, "used_fallback": False, "used_cdp": False}
    cdp = CdpChrome(cdp_url)
    cands: list[dict] = []

    if use_cdp:
        if not _cdp_ready(cdp):
            print(f"CDP mode requested but no Chrome on {cdp.endpoint}. Launch Chrome "
                  "with --remote-debugging-port=9222 (see SKILL.md).", file=sys.stderr)
            result["scholar_blocked"] = True
            result["candidates"] = search_semantic_scholar(query, max_results)
            result["used_fallback"] = True
            return result
        cands = cdp_search(cdp, query, max_results)
        result["used_cdp"] = True
    else:
        cands = scrape_search(query, max_results)
        # Auto-escalate to CDP when the scrape is blocked and Chrome is available.
        if not cands and _cdp_ready(cdp):
            print("HTTP scrape blocked - retrying through Chrome CDP.", file=sys.stderr)
            cands = cdp_search(cdp, query, max_results)
            result["used_cdp"] = True

    if not cands:
        result["scholar_blocked"] = True
        print("Scholar scrape blocked or empty - falling back to Semantic Scholar "
              "(open API). Use --cdp to force a browser, or --from-json to inject "
              "browser-captured results.", file=sys.stderr)
        result["candidates"] = search_semantic_scholar(query, max_results)
        result["used_fallback"] = True
        return result

    # Expand the first few clusters into full version lists (journal, preprint,
    # author copy...), then dedupe by title.
    expanded: list[dict] = []
    for c in cands[:expand_clusters]:
        if c.get("cluster_id"):
            if result["used_cdp"]:
                params = {"hl": "en", "cluster": c["cluster_id"]}
                page = cdp.page_html(f"{SCHOLAR_BASE}?{urllib.parse.urlencode(params)}")
                versions = _parse_blocks(page) if not _blocked(page) else []
            else:
                versions = scrape_cluster(c["cluster_id"])
            expanded.extend(versions or [c])
        else:
            expanded.append(c)
    seen: set[str] = set()
    for c in expanded:
        key = c["title"].lower()
        if key not in seen:
            seen.add(key)
            result["candidates"].append(c)

    # Optional BibTeX via the cite popup (CDP only).
    if bibtex_max > 0 and result["used_cdp"]:
        for c in result["candidates"][:bibtex_max]:
            if c.get("cite_url"):
                try:
                    c["bibtex"] = cdp_bibtex(cdp, c["cite_url"])
                except Exception as e:
                    print(f"bibtex fetch failed for {c['title'][:50]}: {e}", file=sys.stderr)
    return result


def _read_json(path: str) -> list[dict]:
    with open(path) as f:
        data = json.load(f)
    return data if isinstance(data, list) else data.get("candidates", [])


def main() -> int:
    ap = argparse.ArgumentParser(description="Google Scholar candidates + Semantic Scholar fallback")
    ap.add_argument("query", nargs="?", help="search query")
    ap.add_argument("--cluster", help="expand this cluster id instead of searching")
    ap.add_argument("--max", type=int, default=5)
    ap.add_argument("--expand-clusters", type=int, default=3,
                    help="how many clusters to expand into full version lists (default 3, 0=off)")
    ap.add_argument("--cdp", action="store_true",
                    help="drive Chrome via CDP (default endpoint http://127.0.0.1:9222)")
    ap.add_argument("--cdp-url", default="", help="CDP endpoint override (or $CDP_URL)")
    ap.add_argument("--bibtex", type=int, default=0, metavar="N",
                    help="fetch BibTeX for the first N results (CDP mode only)")
    ap.add_argument("--from-json", help="read candidates from a JSON file (browser-captured)")
    args = ap.parse_args()

    if args.from_json:
        cands = _read_json(args.from_json)
    elif args.cluster:
        cands = scrape_cluster(args.cluster)
    elif args.query:
        res = search(args.query, args.max, args.expand_clusters,
                     use_cdp=args.cdp, cdp_url=args.cdp_url, bibtex_max=args.bibtex)
        cands = res["candidates"]
    else:
        ap.error("need a query, --cluster, or --from-json")
    print(json.dumps({"candidates": cands}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
