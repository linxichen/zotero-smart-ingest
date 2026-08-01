#!/usr/bin/env python3
"""Google Scholar candidate search with Semantic Scholar fallback.

Google Scholar has no public API. Two open paths, tried in order:

1. **Direct HTTP scraping** of the Scholar search page with a real browser
   User-Agent and consent cookie (the same technique SERP scrapers use).
   Each result carries a *cluster id* — the set of ALL known versions of the
   article (journal, preprint, working paper, author copy). We expand the
   top clusters so the human picks from every version, not just the first.

2. **Semantic Scholar API** (free, open, no key) as the automatic fallback
   when Scholar blocks us (403 / captcha / "unusual traffic"). It also
   dedupes versions and provides open-access PDF links.

If both fail, an agent can capture results through a real browser session
(CDP, logged-in Chrome) and pipe them in as JSON via ``--from-json`` —
see the SKILL.md "Browser/CDP path" section.

Every request is a single lightweight GET with polite pacing. Scholar has no
API terms to violate beyond its own ToS; keep volume low and handle blocks
gracefully.

Usage:
    python scholar.py "Time series momentum"          # JSON to stdout
    python scholar.py --cluster 1234567890            # expand a cluster (all versions)
    python scholar.py "query" --from-json /tmp/captured.json
"""
from __future__ import annotations

import argparse
import html
import json
import re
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

# One result block; DOTALL so nested divs don't break the match.
_RESULT_RE = re.compile(
    r'<div class="gs_r gs_or[^"]*".*?</div>\s*</div>\s*</div>\s*</div>', re.S)
_TITLE_RE = re.compile(r'<h3 class="gs_rt".*?>(?:<span class="gs_ctu">.*?</span>)?'
                       r'<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.S)
_TITLE_NO_LINK_RE = re.compile(r'<h3 class="gs_rt".*?>(?:<span[^>]*>.*?</span>)?(.*?)</h3>', re.S)
_AUTHORS_RE = re.compile(r'<div class="gs_a">(.*?)</div>', re.S)
_SNIPPET_RE = re.compile(r'<div class="gs_rs">(.*?)</div>', re.S)
_PDF_RE = re.compile(r'<div class="gs_or_ggsm">.*?<a[^>]*href="([^"]+)"', re.S)
_CLUSTER_RE = re.compile(r"cluster=(\d+)")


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
    # Sidebar buttons ("Save", "Cite", "Export") sometimes get matched as
    # bare gs_r blocks — they have no real link and no cluster id.
    if title.lower() in {"save", "cite", "export", "gmail"} or url.startswith("javascript:"):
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
    data = _fetch(f"{S2_API}?{urllib.parse.urlencode(params)}")
    if not data:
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


def search(query: str, max_results: int = 5, expand_clusters: int = 3) -> dict:
    """Full pipeline: Scholar scrape -> cluster expansion -> S2 fallback.

    Returns {"candidates": [...], "scholar_blocked": bool, "used_fallback": bool}.
    """
    result = {"candidates": [], "scholar_blocked": False, "used_fallback": False}
    cands = scrape_search(query, max_results)
    if not cands:
        result["scholar_blocked"] = True
        print("Scholar scrape blocked or empty - falling back to Semantic Scholar "
              "(open API). Use --from-json to inject a browser-captured Scholar page.",
              file=sys.stderr)
        result["candidates"] = search_semantic_scholar(query, max_results)
        result["used_fallback"] = True
        return result
    # Expand the first few clusters into full version lists (journal, preprint,
    # author copy...), then dedupe by title.
    expanded: list[dict] = []
    for c in cands[:expand_clusters]:
        if c.get("cluster_id"):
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
    ap.add_argument("--from-json", help="read candidates from a JSON file (browser-captured)")
    args = ap.parse_args()

    if args.from_json:
        cands = _read_json(args.from_json)
    elif args.cluster:
        cands = scrape_cluster(args.cluster)
    elif args.query:
        cands = search(args.query, args.max, args.expand_clusters)["candidates"]
    else:
        ap.error("need a query, --cluster, or --from-json")
    print(json.dumps({"candidates": cands}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
