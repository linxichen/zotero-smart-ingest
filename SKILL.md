---
name: zotero-smart-ingest
description: Smartly ingest journal articles into Zotero with PDF attachments. Searches arXiv + Crossref + Unpaywall + Google Scholar (careful scraping with cluster-based version enumeration and a free Semantic Scholar fallback when blocked), groups duplicate versions of the same article (arXiv preprint vs published vs OA copy), makes a human pick the best version, then creates the Zotero item and attaches the PDF via the Zotero API. Use when the user wants to add a paper to Zotero, find the best version of an article, or save a paper found on Google Scholar/arXiv into their library with its PDF.
---

# Zotero Smart Ingest

Turn "I want this paper in Zotero" into a verified library entry with PDF,
while a human chooses the best version when the article exists in several
forms (arXiv preprint, published journal article, open-access copy).

## When to use

- User gives a paper title, DOI, or arXiv ID and wants it in Zotero.
- User asks to find the best/published version of a paper they have as a preprint.
- User wants a paper they saw on Google Scholar or arXiv saved with its PDF.

## Sources (all free, no API keys)

- **arXiv API** (export.arxiv.org) — preprints, by title or ID.
- **Crossref** (api.crossref.org) — published journal versions, DOI resolution.
- **Google Scholar** (scholar.py) — no public API, so: (1) scrape the search
  page with a real Chrome User-Agent + `CONSENT` cookie; (2) expand each
  result's *cluster id* to enumerate EVERY version (journal, preprint,
  working paper, author copy) — this is what makes "pick the best version"
  actually see all options; (3) if Scholar serves a block page, fall back to
  the free **Semantic Scholar API** (no key), which also merges versions and
  gives open-access PDFs. If both fail, capture Scholar in a real browser
  session and inject the results with `--from-json` (CDP path below).
- **Unpaywall** (api.unpaywall.org) — open-access PDF locations for DOIs. Requires an email (`UNPAYWALL_EMAIL`).

### Google Scholar browser/CDP path

When Scholar blocks the scripted scrape (datacenter IPs often are), use a
real browser session — ideally the user's Chrome via CDP (logged-in state,
less fingerprinting):

1. Open `https://scholar.google.com/scholar?q=<query>` in the browser.
2. Dump the rendered results as JSON with the same candidate shape
   (`source`, `title`, `authors`, `year`, `venue`, `url`, `pdf_url`,
   `cluster_id`, `version_hint`).
3. `uv run scripts/scholar.py --from-json /tmp/scholar_captured.json`
4. Continue with the normal menu / `--pick N` flow.

Google PSE (Programmable Search Engine) does NOT work for Scholar — its
index excludes scholar.google.com, so a CSE query returns nothing useful.

## Human selection is the core step

The same article often has several versions. The skill groups candidates by
DOI (fallback: normalized title) and prints a numbered menu — never auto-pick
a version and ingest silently. In agent mode, present the menu to the user
and pass their choice with `--pick N`.

## Setup

```bash
export ZOTERO_API_KEY=...        # web API: https://www.zotero.org/settings/keys
export ZOTERO_USER_ID=...        # numeric user ID (URL of your library)
export UNPAYWALL_EMAIL=you@example.com   # needed for OA PDF lookup
```

Per convention, check 1Password for stored keys before assuming they're
unavailable. Alternative backend: run with `--local` to use the Zotero
desktop app's local API (port 23119, app must be running, user ID `0`).

## Usage

```bash
# Interactive (human picks from the menu):
uv run scripts/smart_ingest.py "Attention is all you need"
uv run scripts/smart_ingest.py 10.1016/j.jfineco.2011.11.003
uv run scripts/smart_ingest.py 1706.03762

# Agent-driven (inspect JSON, show menu to user, then pick):
uv run scripts/candidates.py --json "Time series momentum"
uv run scripts/smart_ingest.py "Time series momentum" --pick 1

# Safe checks before touching Zotero:
uv run scripts/smart_ingest.py 1706.03762 --pick 1 --dry-run

# Standalone pieces:
uv run scripts/candidates.py "query"          # menu output
uv run scripts/candidates.py --json "query"   # machine-readable
uv run scripts/ingest.py --title "..." --pdf paper.pdf --doi 10.xxxx/...
```

Scripts are stdlib-only Python — no dependencies, `uv run` or `python3` both work.

## Pipeline

1. Search arXiv + Crossref + Scholar (with S2 fallback) for the query (title / DOI / arXiv ID).
2. Enrich each candidate with an Unpaywall OA PDF URL (when DOI + email set).
3. Group candidates into distinct articles (versions of the same paper together).
4. Print the numbered menu; human picks the best version.
5. Download the PDF, verify `%PDF-` magic bytes.
6. Create the Zotero item (journalArticle or arXiv preprint) via the API.
7. Upload the PDF via the v3 three-step flow: create child attachment item → request upload authorization (md5/filename/filesize/mtime) → POST prefix+file+suffix to the storage URL → register the upload. (Local API fallback: legacy multipart with `file` + `params`.)
8. Read the item back and report the title + zotero:// link.

## Verification checklist

- [ ] Menu shows grouped versions, not a flat pile of duplicates.
- [ ] Chosen candidate's PDF downloaded and passes the `%PDF-` check.
- [ ] Zotero API returned `successful` with an item key.
- [ ] Read-back confirms the title; attachment key returned.
- [ ] Report both web URL and `zotero://select/items/<key>`.

## Pitfalls

- **No email → no OA PDFs.** Unpaywall silently returns nothing without `UNPAYWALL_EMAIL`.
- **Scholar blocks scripted scrapes** from datacenter IPs. The pipeline detects block pages ("unusual traffic", captcha) and falls back to Semantic Scholar automatically — but version-cluster enumeration is then lost, so prefer the browser/CDP `--from-json` path for full version lists. Keep scrape volume low (polite 1s pacing, expand at most 3 clusters) and never retry in a tight loop.
- **Google PSE is not a Scholar workaround.** Programmable Search Engine's index excludes scholar.google.com; a CSE query returns nothing useful.
- **Crossref rate limits.** Always include `mailto=` in queries; keep `--max` modest.
- **arXiv DOIs are DataCite** (`10.48550/arXiv.xxxx`) — Unpaywall usually has no OA copy for those; the arXiv PDF is the attachment.
- **Zotero v3 write API wants a bare JSON array** (`[{...}]`), not `{"items": [...]}` — the wrapper is rejected with "Uploaded data must be a JSON array".
- **Web API PDF upload is three-step** (file_upload docs): attachment item → authorize (`md5&filename&filesize&mtime`, `If-None-Match: *`) → POST `prefix`+bytes+`suffix` to the returned URL (`201`) → register (`upload=<uploadKey>` → `204`). The old single multipart POST fails with "POST data not provided" on the web API; it still works on the local API.
- **Local API needs the app running** (port 23119). Connection refused → use the web API instead.
- **Never echo API keys**; keep them in env vars or 1Password.
- **Interactive prompt fails in non-tty** — agents must pass `--pick N` (menu already printed to stdout).
- **Zotero write token:** plain item creation needs no write token; file uploads to the web API use the multipart form (no separate token needed).

## Extending

- Add sources by writing a `search_<source>(query, max_results)` returning
  candidate dicts (`title`, `authors`, `doi`, `pdf_url`, `version_hint`, ...).
- Grouping key logic lives in `group_candidates()` — DOI first, title fallback.
