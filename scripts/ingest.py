#!/usr/bin/env python3
"""Create items in Zotero and attach PDFs, via the Zotero API.

Two backends:
  * Web API (default): https://api.zotero.org — needs an API key + user ID.
  * Local API: http://localhost:23119/api — Zotero desktop must be running;
    user ID is "0". Writes may need the API key shown in Zotero preferences.

Env vars: ZOTERO_API_KEY, ZOTERO_USER_ID (or pass --api-key / --user-id).
Per the user's convention, API keys may live in 1Password — look there first.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

USER_AGENT = "zotero-smart-ingest/0.1 (open research ingest; +https://github.com/linxichen/zotero-smart-ingest)"
ZOTERO_WEB = "https://api.zotero.org"
ZOTERO_LOCAL = "http://localhost:23119/api"


def _request(method: str, url: str, key: str | None = None, body: bytes | None = None,
             headers: dict | None = None, timeout: int = 90) -> tuple[int, dict]:
    h = {"User-Agent": USER_AGENT}
    if key:
        h["Zotero-API-Key"] = key
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=body, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")
        try:
            detail = json.dumps(json.loads(detail), ensure_ascii=False)
        except Exception:
            pass
        return e.code, {"error": detail[:600]}


def build_item(cand: dict, extra_tags: list[str] | None = None) -> dict:
    """Build a Zotero v3 item JSON from a candidate dict (see candidates.py).

    Tags: always "agent-ingested" plus any extra tags (e.g. ["quant"]).
    """
    tags = [{"tag": "agent-ingested"}] + [{"tag": t} for t in (extra_tags or [])]
    creators = []
    for a in cand.get("authors", [])[:25]:
        if ", " in a:
            fam, _, given = a.partition(", ")
        else:
            fam, given = a, ""
        creators.append({"creatorType": "author", "firstName": given.strip(), "lastName": fam.strip()})
    if cand.get("source") == "arxiv":
        return {
            "itemType": "preprint",
            "title": cand.get("title", "Untitled"),
            "creators": creators,
            "date": (cand.get("published") or "")[:4],
            "abstractNote": cand.get("abstract", ""),
            "repository": "arXiv",
            "archiveID": cand.get("arxiv_id", ""),
            "url": f"https://arxiv.org/abs/{cand.get('arxiv_id', '')}",
            "DOI": cand.get("doi", ""),
            "extra": f"arXiv:{cand.get('arxiv_id', '')}",
            "tags": tags,
        }
    return {
        "itemType": "journalArticle",
        "title": cand.get("title", "Untitled"),
        "creators": creators,
        "date": str(cand.get("year") or ""),
        "publicationTitle": cand.get("venue", ""),
        "DOI": cand.get("doi", ""),
        "abstractNote": cand.get("abstract", ""),
        "tags": tags,
    }


def create_item(item: dict, api_key: str, user_id: str, local: bool = False) -> str:
    base = ZOTERO_LOCAL if local else ZOTERO_WEB
    status, resp = _request("POST", f"{base}/users/{user_id}/items", key=api_key,
                            body=json.dumps([item]).encode(),
                            headers={"Content-Type": "application/json"})
    if status != 200 or not resp.get("successful"):
        raise RuntimeError(f"Zotero item creation failed (HTTP {status}): {resp}")
    return resp["successful"]["0"]["key"]


def attach_pdf(pdf_path: str, parent_key: str, api_key: str, user_id: str, local: bool = False) -> str:
    """Attach a PDF under a parent item.

    Web API (v3): three-step upload — (1) create the child attachment item,
    (2) request upload authorization (md5/filename/filesize/mtime), (3) POST
    prefix+file+suffix to the returned URL, (4) register the upload. See
    https://www.zotero.org/support/dev/web_api/v3/file_upload
    Local API: legacy multipart POST (older Zotero desktops).
    """
    import hashlib
    import uuid
    base = ZOTERO_LOCAL if local else ZOTERO_WEB
    with open(pdf_path, "rb") as f:
        file_bytes = f.read()
    md5 = hashlib.md5(file_bytes).hexdigest()
    fname = os.path.basename(pdf_path)
    mtime_ms = int(os.path.getmtime(pdf_path) * 1000)

    if local:
        # Legacy single-step multipart (older desktop API).
        params = json.dumps({"parentItem": parent_key, "contentType": "application/pdf",
                             "linkMode": "imported_file", "title": fname})
        boundary = "----zotero" + uuid.uuid4().hex
        body = (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
            f"filename=\"{fname}\"\r\nContent-Type: application/pdf\r\n\r\n".encode()
            + file_bytes + b"\r\n"
            + f"--{boundary}\r\nContent-Disposition: form-data; name=\"params\"\r\n\r\n{params}\r\n".encode()
            + f"--{boundary}--\r\n".encode()
        )
        status, resp = _request("POST", f"{base}/users/{user_id}/items", key=api_key, body=body,
                                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        if status not in (200, 201) or not resp.get("successful"):
            raise RuntimeError(f"Zotero PDF attachment failed (HTTP {status}): {resp}")
        return resp["successful"]["0"]["key"]

    # --- Web API v3: three-step upload ---
    # 1. Create the child attachment item.
    att = {"itemType": "attachment", "parentItem": parent_key, "linkMode": "imported_file",
           "title": fname, "contentType": "application/pdf", "filename": fname,
           "tags": [], "relations": {}}
    status, resp = _request("POST", f"{base}/users/{user_id}/items", key=api_key,
                            body=json.dumps([att]).encode(),
                            headers={"Content-Type": "application/json"})
    if status != 200 or not resp.get("successful"):
        raise RuntimeError(f"Zotero attachment item creation failed (HTTP {status}): {resp}")
    att_key = resp["successful"]["0"]["key"]

    # 2. Request upload authorization.
    auth_body = urllib.parse.urlencode({"md5": md5, "filename": fname,
                                        "filesize": len(file_bytes), "mtime": mtime_ms})
    status, resp = _request("POST", f"{base}/users/{user_id}/items/{att_key}/file",
                            key=api_key, body=auth_body.encode(),
                            headers={"Content-Type": "application/x-www-form-urlencoded",
                                     "If-None-Match": "*"})
    if status == 200 and resp.get("exists"):
        return att_key
    if status != 200:
        raise RuntimeError(f"Zotero upload authorization failed (HTTP {status}): {resp}")

    # 3. POST prefix + file + suffix to the given URL. The storage answers 201 with
    #    an XML <PostResponse> body, so read it raw instead of json-decoding it.
    body = resp["prefix"].encode() + file_bytes + resp["suffix"].encode()
    up_req = urllib.request.Request(resp["url"], data=body,
                                    headers={"Content-Type": resp["contentType"],
                                             "User-Agent": USER_AGENT}, method="POST")
    try:
        with urllib.request.urlopen(up_req, timeout=120) as up_resp:
            up_status = up_resp.status
            up_body = up_resp.read()
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Zotero file upload to storage failed (HTTP {e.code}): {e.read()[:300]}")
    if up_status != 201:
        raise RuntimeError(f"Zotero file upload to storage failed (HTTP {up_status}): {up_body[:300]}")

    # 4. Register the upload. uploadKey goes in the form body; a query string or
    #    empty body gets HTTP 400 "POST data not provided".
    status, resp3 = _request("POST", f"{base}/users/{user_id}/items/{att_key}/file",
                             key=api_key,
                             body=urllib.parse.urlencode({"upload": resp["uploadKey"]}).encode(),
                             headers={"Content-Type": "application/x-www-form-urlencoded",
                                      "If-None-Match": "*"})
    if status != 204:
        raise RuntimeError(f"Zotero upload registration failed (HTTP {status}): {resp3}")
    return att_key


def get_item(item_key: str, api_key: str, user_id: str, local: bool = False) -> dict:
    base = ZOTERO_LOCAL if local else ZOTERO_WEB
    status, resp = _request("GET", f"{base}/users/{user_id}/items/{item_key}", key=api_key)
    if status != 200:
        raise RuntimeError(f"Zotero read-back failed (HTTP {status}): {resp}")
    return resp


def fetch_library(api_key: str, user_id: str, local: bool = False) -> list[dict]:
    """Fetch all non-attachment items from the library (key, DOI, title).

    Paginated 100 at a time; used for ingest-time dedup.
    """
    base = ZOTERO_LOCAL if local else ZOTERO_WEB
    items: list[dict] = []
    start = 0
    limit = 100
    while True:
        url = f"{base}/users/{user_id}/items?limit={limit}&start={start}&itemType=-attachment&format=json"
        status, resp = _request("GET", url, key=api_key)
        if status != 200 or not isinstance(resp, list):
            break
        items.extend(resp)
        if len(resp) < limit:
            break
        start += limit
    return items


def _norm_title(t: str) -> str:
    import re
    return re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()


def _tokens(t: str) -> set[str]:
    return set(_norm_title(t).split())


def _titles_match(a: str, b: str) -> bool:
    """Title match: identical normalized, or token overlap >=80% of the shorter
    (handles leading 'The', subtitle differences, unicode dashes etc.)."""
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return False
    shorter = min(len(ta), len(tb))
    return len(ta & tb) >= max(1, int(shorter * 0.8))


def library_match(cand: dict, library_items: list[dict]) -> dict | None:
    """Return the matching library item for a candidate, by DOI (exact,
    case-insensitive) or fuzzy title match. Attachments are ignored."""
    cand_doi = (cand.get("doi") or "").lower()
    cand_title = cand.get("title") or ""
    for it in library_items:
        d = it.get("data", {})
        if d.get("itemType") == "attachment":
            continue
        if cand_doi and (d.get("DOI") or "").lower() == cand_doi:
            return it
        if cand_title and _titles_match(cand_title, d.get("title") or ""):
            return it
    return None


def add_tags(item_key: str, new_tags: list[str], api_key: str, user_id: str,
             local: bool = False) -> dict:
    """Add tags to an existing item (merges with current tags, then PATCH)."""
    base = ZOTERO_LOCAL if local else ZOTERO_WEB
    status, item = _request("GET", f"{base}/users/{user_id}/items/{item_key}", key=api_key)
    if status != 200:
        raise RuntimeError(f"Zotero read for tagging failed (HTTP {status}): {item}")
    version = item.get("version")
    cur = item.get("data", {}).get("tags", [])
    existing = {t.get("tag") if isinstance(t, dict) else str(t) for t in cur}
    merged = cur + [{"tag": t} for t in new_tags if t not in existing]
    body = json.dumps({"tags": merged}).encode()
    headers = {"Content-Type": "application/json"}
    if version is not None:
        headers["If-Unmodified-Since-Version"] = str(version)
    status, resp = _request("PATCH", f"{base}/users/{user_id}/items/{item_key}",
                            key=api_key, body=body, headers=headers)
    if status != 204:
        raise RuntimeError(f"Zotero tag update failed (HTTP {status}): {resp}")
    return item


def delete_item(item_key: str, api_key: str, user_id: str, local: bool = False) -> bool:
    """Used by tests to clean up — deletes an item (and its attachment children)."""
    base = ZOTERO_LOCAL if local else ZOTERO_WEB
    status, resp = _request("DELETE", f"{base}/users/{user_id}/items/{item_key}", key=api_key)
    return status == 204


def main() -> int:
    ap = argparse.ArgumentParser(description="Ingest a paper candidate into Zotero (item + PDF attachment).")
    ap.add_argument("--title", required=True)
    ap.add_argument("--authors", default="", help="comma-separated 'Family, Given'")
    ap.add_argument("--pdf", help="path to PDF to attach (optional)")
    ap.add_argument("--doi", default="")
    ap.add_argument("--arxiv-id", default="")
    ap.add_argument("--venue", default="")
    ap.add_argument("--year", default="")
    ap.add_argument("--abstract", default="")
    ap.add_argument("--api-key", default=os.environ.get("ZOTERO_API_KEY", ""))
    ap.add_argument("--user-id", default=os.environ.get("ZOTERO_USER_ID", ""))
    ap.add_argument("--local", action="store_true", help="use the local Zotero API (app must be running)")
    ap.add_argument("--tags", default="", help="comma-separated extra tags (e.g. 'quant')")
    ap.add_argument("--dry-run", action="store_true", help="print the payload and skip the API calls")
    args = ap.parse_args()

    cand = {"source": "arxiv" if args.arxiv_id else "crossref", "title": args.title,
            "authors": [a.strip() for a in args.authors.split(",") if a.strip()],
            "doi": args.doi, "arxiv_id": args.arxiv_id, "venue": args.venue,
            "year": args.year, "abstract": args.abstract}
    item = build_item(cand, [t.strip() for t in args.tags.split(",") if t.strip()])

    if args.dry_run:
        print(json.dumps({"item": item, "pdf": args.pdf}, ensure_ascii=False, indent=2))
        return 0

    if not args.api_key:
        print("No Zotero API key. Set ZOTERO_API_KEY, pass --api-key, or check 1Password.", file=sys.stderr)
        return 1
    user_id = args.user_id or ("0" if args.local else "")
    if not user_id:
        print("No Zotero user ID. Set ZOTERO_USER_ID or pass --user-id.", file=sys.stderr)
        return 1

    item_key = create_item(item, args.api_key, user_id, args.local)
    print(f"Created Zotero item {item_key}")
    if args.pdf:
        attach_key = attach_pdf(args.pdf, item_key, args.api_key, user_id, args.local)
        print(f"Attached PDF as {attach_key}")
    saved = get_item(item_key, args.api_key, user_id, args.local)
    print(f"Verified: {saved.get('data', {}).get('title', '?')} "
          f"-> https://www.zotero.org/users/{user_id}/items/{item_key}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
