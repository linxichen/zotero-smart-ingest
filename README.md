# zotero-smart-ingest

Smartly ingest journal articles into Zotero **with PDFs**, letting a human
pick the best version when the same article exists in several forms
(arXiv preprint, published journal version, open-access copy).

- **Search:** arXiv API + Crossref + Unpaywall — free, open APIs, no keys
  (Unpaywall just wants an email). Plus a Google Scholar source with a
  Semantic Scholar fallback: Scholar has no public API, so it is scraped
  with browser headers + consent cookie, and each result's cluster is
  expanded to enumerate ALL versions (journal, preprint, working paper,
  author copy). When Scholar blocks the scrape, the free Semantic Scholar
  API takes over automatically. A `--from-json` hook lets you inject
  browser-captured Scholar results (CDP path — see SKILL.md).
- **Dedupe:** candidates are grouped by DOI (fallback: normalized title), so
  versions of the same article sit together in the menu.
- **Library dedup:** before ingesting, existing items in your Zotero library
  (matched by DOI or title) are detected and skipped — no duplicates, ever.
- **Human in the loop:** the numbered menu is shown; nobody auto-picks a
  version for you. Agents can pass `--pick N` after showing the menu.
- **Verified ingest:** PDF downloaded and magic-byte-checked, Zotero item
  created, PDF attached via the Zotero API, item read back to confirm.

## Install

```bash
npx skills add linxichen/zotero-smart-ingest
```

## Quick start

```bash
export ZOTERO_API_KEY=...            # https://www.zotero.org/settings/keys
export ZOTERO_USER_ID=...            # numeric ID from your library URL
export UNPAYWALL_EMAIL=you@example.com

# Interactive: search, pick the best version from the menu, ingest with PDF
uv run scripts/smart_ingest.py "Attention is all you need"

# Non-interactive / agent-driven
uv run scripts/smart_ingest.py 1706.03762 --pick 1

# Dry run: download + show payload, never touch Zotero
uv run scripts/smart_ingest.py 10.1016/j.jfineco.2011.11.003 --pick 1 --dry-run
```

Queries can be a title, a DOI (`10.xxxx/...`), or an arXiv ID (`1706.03762`).

## Scripts

| Script | Purpose |
| --- | --- |
| `scripts/candidates.py` | Search all sources, group versions, print menu or JSON |
| `scripts/ingest.py` | Create a Zotero item + attach a PDF (web or local API) |
| `scripts/smart_ingest.py` | Orchestrator: find → human picks → download → ingest → verify |

Stdlib-only Python — no dependencies.

## Zotero backends

- **Web API** (default): `https://api.zotero.org`, needs `ZOTERO_API_KEY` + `ZOTERO_USER_ID`.
- **Local API** (`--local`): Zotero desktop running on port 23119, user ID `0`.

## Examples

```
$ uv run scripts/smart_ingest.py "Time series momentum" --pick 1 --dry-run

3 distinct article(s), 5 candidate version(s):

Article 1: Time Series Momentum
  [1] Published (Journal of Financial Economics, 2012)  DOI:10.1016/j.jfineco.2011.12.005  PDF:yes
  [2] arXiv preprint (last updated 2013-01-11)  arXiv:1401.0534  DOI:10.1016/j.jfineco.2011.12.005  PDF:yes

Selected [1]: Published (Journal of Financial Economics, 2012)
PDF downloaded: /var/folders/.../10.1016_j.jfineco.2011.12.005.pdf

[DRY RUN] would create this Zotero item:
{
  "itemType": "journalArticle",
  ...
}
```

## License

MIT
