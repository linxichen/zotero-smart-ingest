#!/usr/bin/env python3
"""Find candidate versions of a paper across arXiv, Crossref, Unpaywall, and
Google Scholar (with a Semantic Scholar fallback).

The same article often exists in several versions: arXiv preprint, published
journal article, open-access copy. This module finds all of them and groups
them so a human can pick the best one.

Output: grouped candidates as JSON (--json) or a numbered human menu (default).
arXiv, Crossref, and Unpaywall are free open APIs. Scholar has no public API,
so it is scraped carefully (browser headers + consent cookie) with cluster
expansion to enumerate every version; if Scholar blocks us, the search falls
back to the free Semantic Scholar API. See scripts/scholar.py for details.

Usage:
    python candidates.py "Attention is all you need"
    python candidates.py 10.1016/j.jfineco.2011.11.003
    python candidates.py 1706.03762
    python candidates.py --json "Time series momentum"
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

import scholar

USER_AGENT = "zotero-smart-ingest/0.1 (open research ingest; +https://github.com/linxichen/zotero-smart-ingest)"
ARXIV_API = "https://export.arxiv.org/api/query"
CROSSREF_API = "https://api.crossref.org/works"
UNPAYWALL_API = "https://api.unpaywall.org/v2"
ATOM = "{http://www.w3.org/2005/Atom}"
ARXIV_ATOM = "{http://arxiv.org/schemas/atom}"

DOI_RE = re.compile(r"^10\.\d{4,9}/\S+$")
ARXIV_ID_RE = re.compile(r"^\d{4}\.\d{4,5}(v\d+)?$")


def _fetch(url: str, timeout: int = 30) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _norm_title(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()


_STOP = {"the", "a", "an", "of", "for", "and", "to", "in", "on", "with", "by",
         "from", "or", "vs", "at", "is", "are", "be", "was", "were", "this", "that"}


def _significant_tokens(text: str) -> set[str]:
    return {w for w in _norm_title(text).split() if w not in _STOP and len(w) > 1}


def _title_relevant(query: str, title: str) -> bool:
    """Heuristic guard: does the result title plausibly match the query?

    Protects against garbage from flaky/rate-limited APIs (arXiv has been
    seen returning arbitrary recent submissions). Requires >=2 shared
    significant tokens, or >=1 when the query is a very short title.
    """
    qtokens = _significant_tokens(query)
    if not qtokens:
        return True
    overlap = qtokens & _significant_tokens(title)
    return len(overlap) >= (2 if len(qtokens) > 2 else 1)


def search_arxiv(query: str, max_results: int = 5) -> list[dict]:
    """Search arXiv by title/keywords, or fetch a specific paper by arXiv ID."""
    params = {"max_results": str(max_results), "sortBy": "relevance"}
    by_id = False
    if ARXIV_ID_RE.match(query.strip()):
        params = {"id_list": query.strip().lower(), "max_results": "1"}
        by_id = True
    else:
        params["search_query"] = f'all:"{query.strip()}"'
    xml_text = _fetch(f"{ARXIV_API}?{urllib.parse.urlencode(params)}")
    root = ET.fromstring(xml_text)
    out = []
    for entry in root.findall(f"{ATOM}entry"):
        entry_id = entry.findtext(f"{ATOM}id", "") or ""
        arxiv_id = entry_id.rsplit("/abs/", 1)[-1]
        published = (entry.findtext(f"{ATOM}published", "") or "")[:10]
        updated = (entry.findtext(f"{ATOM}updated", "") or "")[:10]
        doi = _clean(entry.findtext(f"{ARXIV_ATOM}doi", "") or "").rstrip(".")
        title = _clean(entry.findtext(f"{ATOM}title", ""))
        # Relevance guard: drop API garbage that shares no words with the query.
        if not by_id and not _title_relevant(query, title):
            continue
        out.append({
            "source": "arxiv",
            "arxiv_id": arxiv_id,
            "title": title,
            "authors": [_clean(a.findtext(f"{ATOM}name", "")) for a in entry.findall(f"{ATOM}author")],
            "published": published,
            "updated": updated,
            "doi": doi,
            "pdf_url": f"https://arxiv.org/pdf/{arxiv_id}",
            "abstract": _clean(entry.findtext(f"{ATOM}summary", ""))[:500],
            "version_hint": f"arXiv preprint (last updated {updated})",
        })
    return out


def search_crossref(query: str, max_results: int = 5) -> list[dict]:
    """Search Crossref by title/keywords, or resolve a single DOI."""
    email = os.environ.get("UNPAYWALL_EMAIL", "")
    items: list[dict] = []
    if DOI_RE.match(query.strip()):
        try:
            data = json.loads(_fetch(f"{CROSSREF_API}/{urllib.parse.quote(query.strip(), safe='')}?mailto={urllib.parse.quote(email)}"))
            items = [data.get("message", {})]
        except Exception:
            items = []
    else:
        params = {"query.bibliographic": query, "rows": str(max_results), "mailto": email}
        try:
            data = json.loads(_fetch(f"{CROSSREF_API}?{urllib.parse.urlencode(params)}"))
            items = data.get("message", {}).get("items", [])
        except Exception:
            items = []
    out = []
    seen = set()
    for it in items:
        doi = (it.get("DOI") or "").lower()
        if not doi or doi in seen:
            continue
        seen.add(doi)
        year = None
        dp = it.get("issued", {}).get("date-parts")
        if dp and dp[0] and dp[0][0]:
            year = dp[0][0]
        venue = _clean((it.get("container-title") or [""])[0])
        out.append({
            "source": "crossref",
            "doi": doi,
            "title": _clean((it.get("title") or [""])[0]),
            "authors": [_clean(f"{a.get('family','')}, {a.get('given','')}") for a in it.get("author", [])][:25],
            "year": year,
            "venue": venue,
            "type": it.get("type", ""),
            "abstract": _clean((it.get("abstract") or "")[:500]),
            "version_hint": f"Published ({venue or it.get('type', '')}, {year})",
        })
    return out


def unpaywall_enrich(cand: dict) -> dict:
    """Attach an open-access PDF URL to a candidate via Unpaywall (needs email)."""
    email = os.environ.get("UNPAYWALL_EMAIL", "")
    doi = cand.get("doi") or ""
    if not doi or not email or cand.get("pdf_url"):
        return cand
    try:
        data = json.loads(_fetch(
            f"{UNPAYWALL_API}/{urllib.parse.quote(doi, safe='')}?email={urllib.parse.quote(email)}"))
    except Exception:
        return cand
    loc = data.get("best_oa_location") or {}
    vmap = {"submittedVersion": "submitted preprint", "acceptedVersion": "accepted manuscript",
            "publishedVersion": "published version"}
    if loc.get("url_for_pdf"):
        cand["pdf_url"] = loc["url_for_pdf"]
        cand["version_hint"] = f"{cand['version_hint']} | OA PDF ({vmap.get(loc.get('version'), loc.get('version') or 'unknown')}, {data.get('oa_status', '')})"
    return cand


def group_candidates(cands: list[dict]) -> list[list[dict]]:
    """Group candidates that are versions of the same article (by DOI, else normalized title)."""
    groups: dict[str, list[dict]] = {}
    order: list[str] = []
    for c in cands:
        key = c.get("doi") or f"t:{_norm_title(c.get('title', ''))}"
        if not c.get("doi") and not c.get("title"):
            key = f"u:{len(order)}"
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(c)
    return [groups[k] for k in order]


def print_menu(groups: list[list[dict]]) -> list[dict]:
    """Print a numbered human menu. Returns the flat candidate list (index = menu number - 1)."""
    flat: list[dict] = []
    print(f"\n{len(groups)} distinct article(s), {sum(len(g) for g in groups)} candidate version(s):\n")
    for gi, g in enumerate(groups, 1):
        title = next((c["title"] for c in g if c.get("title")), "Untitled")
        print(f"Article {gi}: {title[:140]}")
        for c in g:
            flat.append(c)
            n = len(flat)
            extra = ""
            if c.get("arxiv_id"):
                extra += f"  arXiv:{c['arxiv_id']}"
            if c.get("doi"):
                extra += f"  DOI:{c['doi']}"
            pdf = "PDF:yes" if c.get("pdf_url") else "PDF:none"
            print(f"  [{n}] {c['version_hint']}{extra}  {pdf}")
    return flat


def main() -> int:
    ap = argparse.ArgumentParser(description="Find candidate versions of a paper (arXiv + Crossref + Unpaywall).")
    ap.add_argument("query", help="Title, DOI (10.xxxx/...), or arXiv ID (e.g. 1706.03762)")
    ap.add_argument("--max", type=int, default=5, help="max results per source (default 5)")
    ap.add_argument("--email", default=os.environ.get("UNPAYWALL_EMAIL", ""),
                    help="email for Unpaywall OA lookup (default: $UNPAYWALL_EMAIL)")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--no-unpaywall", action="store_true", help="skip Unpaywall enrichment")
    ap.add_argument("--no-scholar", action="store_true",
                    help="skip Google Scholar / Semantic Scholar search (arXiv + Crossref only)")
    ap.add_argument("--cdp", action="store_true",
                    help="force Scholar search through Chrome CDP (auto-used if HTTP scrape is blocked)")
    ap.add_argument("--cdp-url", default="", help="CDP endpoint (default http://127.0.0.1:9222, or $CDP_URL)")
    args = ap.parse_args()

    os.environ["UNPAYWALL_EMAIL"] = args.email or os.environ.get("UNPAYWALL_EMAIL", "")

    cands: list[dict] = []
    try:
        cands += search_arxiv(args.query, args.max)
    except Exception as e:
        print(f"arxiv search failed: {e}", file=sys.stderr)
    try:
        cands += search_crossref(args.query, args.max)
    except Exception as e:
        print(f"crossref search failed: {e}", file=sys.stderr)

    if not args.no_scholar:
        try:
            res = scholar.search(args.query, args.max, expand_clusters=3,
                                 use_cdp=args.cdp, cdp_url=args.cdp_url)
            cands += res["candidates"]
            if res["scholar_blocked"]:
                print("Note: Google Scholar blocked the scrape; used Semantic "
                      "Scholar instead. Use --cdp for a browser path, or "
                      "--from-json (see SKILL.md).", file=sys.stderr)
        except Exception as e:
            print(f"scholar search failed: {e}", file=sys.stderr)

    if not args.no_unpaywall:
        cands = [unpaywall_enrich(c) for c in cands]

    groups = group_candidates(cands)
    if not groups:
        print("No candidates found. Try a different query, DOI, or arXiv ID.", file=sys.stderr)
        return 1

    if args.json:
        flat = [c for g in groups for c in g]
        for i, c in enumerate(flat, 1):
            c["index"] = i
        print(json.dumps({"query": args.query, "groups": groups}, ensure_ascii=False, indent=2))
    else:
        print_menu(groups)
    return 0


if __name__ == "__main__":
    sys.exit(main())
