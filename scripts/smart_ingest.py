#!/usr/bin/env python3
"""Smart paper ingestion into Zotero: find all versions of an article,
let a human pick the best one, then ingest it with its PDF.

Workflow:
  1. Query -> candidates from arXiv + Crossref (+ Unpaywall OA PDFs)
  2. Candidates grouped by article (dedupe versions)
  3. Human picks the best version (interactive, or --pick N for agents)
  4. PDF downloaded and verified
  5. Zotero item created + PDF attached (web or local API)

Agents: run with --json via candidates.py to inspect, show the menu to the
user, then call this with --pick <N>.
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from candidates import search_arxiv, search_crossref, unpaywall_enrich, group_candidates, print_menu  # noqa: E402
from ingest import build_item, create_item, attach_pdf, get_item, fetch_library, library_match  # noqa: E402
import scholar  # noqa: E402

USER_AGENT = "zotero-smart-ingest/0.1 (open research ingest; +https://github.com/linxichen/zotero-smart-ingest)"


def download_pdf(url: str, dest: str | None = None) -> str:
    """Download a PDF, verify magic bytes, return local path."""
    path = dest or os.path.join(tempfile.mkdtemp(prefix="zotero-ingest-"), os.path.basename(url.split("?")[0]) or "paper.pdf")
    if not path.lower().endswith(".pdf"):
        path += ".pdf"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=90) as resp, open(path, "wb") as f:
        f.write(resp.read())
    with open(path, "rb") as f:
        magic = f.read(5)
    if magic != b"%PDF-":
        raise RuntimeError(f"Downloaded file is not a PDF (magic bytes {magic!r}) from {url}")
    return path


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Find a paper, pick the best version, ingest into Zotero with its PDF.",
        epilog="Examples:\n"
               "  smart_ingest.py \"Attention is all you need\"\n"
               "  smart_ingest.py 10.1016/j.jfineco.2011.11.003 --pick 1\n"
               "  smart_ingest.py 1706.03762 --pick 1 --dry-run")
    ap.add_argument("query", help="Title, DOI (10.xxxx/...), or arXiv ID (e.g. 1706.03762)")
    ap.add_argument("--no-scholar", action="store_true",
                    help="skip Google Scholar / Semantic Scholar search (arXiv + Crossref only)")
    ap.add_argument("--cdp", action="store_true",
                    help="force Scholar search through Chrome CDP (auto-used if HTTP scrape is blocked)")
    ap.add_argument("--cdp-url", default="", help="CDP endpoint (default http://127.0.0.1:9222, or $CDP_URL)")
    ap.add_argument("--no-dedup", action="store_true",
                    help="skip checking the Zotero library for existing copies")
    ap.add_argument("--tags", default="", help="comma-separated extra tags (e.g. 'quant')")
    ap.add_argument("--pick", type=int, help="skip the prompt and pick candidate N from the menu")
    ap.add_argument("--max", type=int, default=5)
    ap.add_argument("--email", default=os.environ.get("UNPAYWALL_EMAIL", ""), help="email for Unpaywall OA lookup")
    ap.add_argument("--api-key", default=os.environ.get("ZOTERO_API_KEY", ""))
    ap.add_argument("--user-id", default=os.environ.get("ZOTERO_USER_ID", ""))
    ap.add_argument("--local", action="store_true", help="use local Zotero API (app running on port 23119)")
    ap.add_argument("--keep-pdf", help="save the PDF to this path instead of a temp dir")
    ap.add_argument("--dry-run", action="store_true", help="download PDF + print payload, but don't touch Zotero")
    args = ap.parse_args()

    os.environ["UNPAYWALL_EMAIL"] = args.email or os.environ.get("UNPAYWALL_EMAIL", "")

    # 1+2. Find candidates and group versions of the same article
    cands = []
    for fn, label in ((search_arxiv, "arxiv"), (search_crossref, "crossref")):
        try:
            cands += fn(args.query, args.max)
        except Exception as e:
            print(f"{label} search failed: {e}", file=sys.stderr)
    if not args.no_scholar:
        try:
            res = scholar.search(args.query, args.max, expand_clusters=3,
                                 use_cdp=args.cdp, cdp_url=args.cdp_url)
            cands += res["candidates"]
            if res["scholar_blocked"]:
                print("Note: Google Scholar blocked; used Semantic Scholar. "
                      "Use --cdp for a browser path, or --from-json (see SKILL.md).",
                      file=sys.stderr)
        except Exception as e:
            print(f"scholar search failed: {e}", file=sys.stderr)
    cands = [unpaywall_enrich(c) for c in cands]
    groups = group_candidates(cands)
    if not groups:
        print("No candidates found. Try a different query, DOI, or arXiv ID.", file=sys.stderr)
        return 1

    # 2b. Dedup against the Zotero library (by DOI or normalized title).
    if not args.no_dedup and args.api_key:
        user_id_eff = args.user_id or ("0" if args.local else "")
        if user_id_eff:
            try:
                library_items = fetch_library(args.api_key, user_id_eff, args.local)
                existing: list[tuple[dict, dict]] = []  # (candidate, library item)
                new_groups: list[list[dict]] = []
                for g in groups:
                    kept = []
                    for c in g:
                        hit = library_match(c, library_items)
                        if hit:
                            existing.append((c, hit))
                        else:
                            kept.append(c)
                    if kept:
                        new_groups.append(kept)
                for c, hit in existing:
                    key = hit.get("key", "?")
                    print(f"Already in library: {c['title'][:80]} "
                          f"(https://www.zotero.org/users/{user_id_eff}/items/{key})")
                if not new_groups:
                    print(f"\nAll {len(existing)} found version(s) already in your Zotero "
                          "library — nothing to ingest.")
                    return 0
                groups = new_groups
            except Exception as e:
                print(f"library dedup failed (continuing without it): {e}", file=sys.stderr)
    elif not args.no_dedup:
        print("Note: no Zotero API key — skipping library dedup.", file=sys.stderr)

    flat = print_menu(groups)

    # 3. Human selection
    pick = args.pick
    if pick is None:
        if not sys.stdin.isatty():
            print("\nNon-interactive session: pass --pick <N> (shown above) to choose the version.", file=sys.stderr)
            return 2
        raw = input(f"\nPick the best version [1-{len(flat)}], or q to quit: ").strip().lower()
        if raw in ("q", "quit", ""):
            print("Aborted.")
            return 0
        if not raw.isdigit() or not (1 <= int(raw) <= len(flat)):
            print(f"Invalid choice: {raw!r}", file=sys.stderr)
            return 2
        pick = int(raw)
    if not (1 <= pick <= len(flat)):
        print(f"--pick must be between 1 and {len(flat)}", file=sys.stderr)
        return 2
    chosen = flat[pick - 1]
    print(f"\nSelected [{pick}]: {chosen['version_hint']}")

    # 4. Download + verify PDF
    pdf_path = None
    if chosen.get("pdf_url"):
        try:
            pdf_path = download_pdf(chosen["pdf_url"], args.keep_pdf)
            print(f"PDF downloaded: {pdf_path}")
        except Exception as e:
            print(f"PDF download failed: {e}", file=sys.stderr)
    elif args.keep_pdf and os.path.exists(args.keep_pdf):
        pdf_path = args.keep_pdf

    # 5. Ingest into Zotero
    extra_tags = [t.strip() for t in args.tags.split(",") if t.strip()]
    item = build_item(chosen, extra_tags)
    if args.dry_run:
        print("\n[DRY RUN] would create this Zotero item:")
        import json
        print(json.dumps(item, ensure_ascii=False, indent=2))
        if pdf_path:
            print(f"[DRY RUN] would attach PDF: {pdf_path}")
        return 0

    if not args.api_key:
        print("\nNo Zotero API key. Set ZOTERO_API_KEY, pass --api-key, or check 1Password (per convention).", file=sys.stderr)
        return 1
    user_id = args.user_id or ("0" if args.local else "")
    if not user_id:
        print("No Zotero user ID. Set ZOTERO_USER_ID or pass --user-id.", file=sys.stderr)
        return 1

    item_key = create_item(item, args.api_key, user_id, args.local)
    print(f"Created Zotero item {item_key}")
    if pdf_path:
        try:
            attach_key = attach_pdf(pdf_path, item_key, args.api_key, user_id, args.local)
            print(f"Attached PDF ({attach_key})")
        except Exception as e:
            print(f"PDF attachment failed (item {item_key} still exists): {e}", file=sys.stderr)
            return 1
    saved = get_item(item_key, args.api_key, user_id, args.local)
    title = saved.get("data", {}).get("title", "?")
    print(f"Verified in Zotero: {title}")
    print(f"  Web:  https://www.zotero.org/users/{user_id}/items/{item_key}")
    print(f"  App:  zotero://select/items/{item_key}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
