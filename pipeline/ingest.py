"""
pipeline/ingest.py

Gutenberg ingestion: download plain-text files, strip boilerplate,
extract metadata, and update data/gutenberg-catalog.json.

Usage:
    python pipeline/ingest.py [--limit N] [--ids 1 2 3 ...] [--time-budget MINUTES]

The top-500 most-downloaded English works are fetched by default. When the
Gutendex popularity listing is unreachable, the committed catalog supplies
the title list in its stored order.
"""

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from tqdm import tqdm
from urllib3.util.retry import Retry

import built
from built import get_map_version, is_built

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
RAW_DIR = DATA_DIR / "raw"
CATALOG_PATH = DATA_DIR / "gutenberg-catalog.json"

RAW_DIR.mkdir(parents=True, exist_ok=True)

# Gutenberg mirrors (tried in order).
# gutenberg.org blocks CI/cloud IPs, so PGLAF mirror goes first.
MIRRORS = [
    "https://gutenberg.pglaf.org/cache/epub/{id}/pg{id}.txt",
    "https://aleph.gutenberg.org/cache/epub/{id}/pg{id}.txt",
    "https://www.gutenberg.org/files/{id}/{id}-0.txt",
    "https://www.gutenberg.org/files/{id}/{id}.txt",
]

# Gutendex: open REST API for Gutenberg (gutendex.com), 32 results per page
GUTENDEX_URL = "https://gutendex.com/books/?languages=en&sort=popular"
RDF_URLS = [
    "https://gutenberg.pglaf.org/cache/epub/{id}/pg{id}.rdf",
    "https://www.gutenberg.org/ebooks/{id}.rdf",
]

USER_AGENT = "antibook-pipeline (+https://github.com/sean-reid/antibook)"


def _make_session() -> requests.Session:
    retry = Retry(
        total=2,
        backoff_factor=2,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET",),
        respect_retry_after_header=True,
        raise_on_status=False,
    )
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    session.mount("https://", HTTPAdapter(max_retries=retry))
    return session


SESSION = _make_session()

# The well-known Gutenberg boilerplate delimiters
START_MARKERS = [
    r"\*\*\* ?START OF (THE|THIS) PROJECT GUTENBERG EBOOK",
    r"\*\*\* ?START: FULL LICENSE",
]
END_MARKERS = [
    r"\*\*\* ?END OF (THE|THIS) PROJECT GUTENBERG EBOOK",
    r"End of (the )?Project Gutenberg",
]


def fetch_top_ids(limit: int, catalog: dict) -> list[int]:
    """
    Most popular English Gutenberg book IDs, from Gutendex (32 per page,
    sorted by download count). A short or empty listing is topped up from
    the catalog's stored order.
    """
    print(f"Fetching top {limit} Gutenberg IDs via Gutendex …")
    ids: list[int] = []
    url: str | None = GUTENDEX_URL
    page = 0

    while url and len(ids) < limit:
        try:
            resp = SESSION.get(url, timeout=30)
            resp.raise_for_status()
            data = resp.json()
        except (requests.RequestException, ValueError) as e:
            print(f"  Warning: Gutendex request failed ({e}); stopping at {len(ids)} IDs.")
            break

        page += 1
        results = data.get("results", [])
        for book in results:
            book_id = book.get("id")
            if book_id and book_id not in ids:
                ids.append(book_id)
        url = data.get("next")  # None when last page

        print(f"  Page {page}: {len(results)} books (total so far: {len(ids)})")
        time.sleep(0.2)  # polite pacing between API pages

    if len(ids) < limit:
        listed = len(ids)
        seen = set(ids)
        ids += [int(book_id) for book_id in catalog.get("books", {}) if int(book_id) not in seen]
        if not ids:
            sys.exit("Gutendex returned no results and the catalog is empty; no titles to ingest.")
        print(f"  Gutendex listed {listed} of {limit}; topped up from the catalog.")

    print(f"  {len(ids[:limit])} IDs collected.")
    return ids[:limit]


def fetch_metadata_rdf(book_id: int) -> dict:
    """Fetch book metadata from Gutenberg's RDF catalog; {} when no mirror answers."""
    text = None
    for template in RDF_URLS:
        try:
            resp = SESSION.get(template.format(id=book_id), timeout=(10, 20))
            resp.raise_for_status()
            text = resp.text
            break
        except requests.RequestException:
            continue
    if text is None:
        return {}

    meta = {"id": book_id}
    title_m = re.search(r"<dcterms:title>(.*?)</dcterms:title>", text, re.S)
    author_m = re.search(r"<pgterms:name>(.*?)</pgterms:name>", text, re.S)
    lang_m = re.search(r"<dcterms:language>.*?<rdf:value[^>]*>(.*?)</rdf:value>", text, re.S)
    subject_ms = re.findall(r"<dcterms:subject>.*?<rdf:value[^>]*>(.*?)</rdf:value>", text, re.S)

    if title_m:
        meta["title"] = _clean_xml(title_m.group(1))
    if author_m:
        meta["author"] = _clean_xml(author_m.group(1))
    if lang_m:
        meta["language"] = lang_m.group(1).strip()
    if subject_ms:
        meta["subjects"] = [_clean_xml(s) for s in subject_ms]

    return meta


def _clean_xml(s: str) -> str:
    s = re.sub(r"<[^>]+>", "", s)
    return s.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">").strip()


def download_text(book_id: int) -> str | None:
    """Try each mirror in order; return the raw text or None on failure."""
    for template in MIRRORS:
        url = template.format(id=book_id)
        try:
            # connect_timeout=10 so blocked mirrors fail fast; read timeout=60
            resp = SESSION.get(url, timeout=(10, 60))
            if resp.status_code == 200:
                # Gutenberg serves Latin-1 or UTF-8; try both
                for enc in ("utf-8", "latin-1"):
                    try:
                        return resp.content.decode(enc)
                    except UnicodeDecodeError:
                        continue
        except requests.RequestException:
            continue
    return None


def strip_boilerplate(text: str) -> str:
    """Remove Gutenberg header/footer boilerplate."""
    # Find start
    start_pos = 0
    for pattern in START_MARKERS:
        m = re.search(pattern, text, re.IGNORECASE)
        if m:
            # skip to the end of the start-marker line
            line_end = text.find("\n", m.end())
            if line_end != -1:
                start_pos = line_end + 1
            break

    # Find end
    end_pos = len(text)
    for pattern in END_MARKERS:
        m = re.search(pattern, text, re.IGNORECASE)
        if m:
            end_pos = m.start()
            break

    body = text[start_pos:end_pos].strip()
    return body


def is_english(meta: dict) -> bool:
    lang = meta.get("language", "").lower()
    return lang in ("en", "english", "") or lang.startswith("en")


class DownloadError(Exception):
    pass


def ingest_book(book_id: int, catalog: dict, map_version: str, force: bool = False) -> bool:
    """
    Download, strip, and save a single book. Returns True if the catalog changed.
    Skips the download for books dist/ already holds unless force=True.
    """
    books = catalog.setdefault("books", {})
    key = str(book_id)
    known = key in books
    meta = dict(books.get(key, {"id": book_id}))
    changed = False

    if force or not meta.get("title"):
        fetched = fetch_metadata_rdf(book_id)
        if any(meta.get(k) != v for k, v in fetched.items()):
            meta.update(fetched)
            changed = True

    if changed and known:
        books[key] = meta

    if not is_english(meta):
        return changed and known

    stripped_path = RAW_DIR / f"{book_id}_stripped.txt"
    if not force and (is_built(book_id, map_version) or (known and stripped_path.exists())):
        return changed and known

    raw_path = RAW_DIR / f"{book_id}.txt"
    if raw_path.exists():
        raw_text = raw_path.read_text(encoding="utf-8", errors="replace")
    else:
        raw_text = download_text(book_id)
        if raw_text is None:
            raise DownloadError("no mirror returned the text")
        raw_path.write_text(raw_text, encoding="utf-8")

    body = strip_boilerplate(raw_text)
    if len(body) < 1000:
        print(f"  [{book_id}] Body too short after stripping — skipping.")
        return changed

    meta["word_count"] = len(body.split())
    meta["raw_path"] = str(raw_path.relative_to(ROOT))
    meta["ingested_at"] = datetime.now(timezone.utc).isoformat()

    stripped_path.write_text(body, encoding="utf-8")
    meta["stripped_path"] = str(stripped_path.relative_to(ROOT))

    books[key] = meta
    return True


def untitled_built_ids(catalog: dict) -> list[int]:
    """Catalog books dist/ holds whose title is still missing."""
    return [
        int(book_id)
        for book_id, meta in catalog.get("books", {}).items()
        if not meta.get("title") and (built.DIST_BOOKS / book_id / "meta.json").exists()
    ]


def load_catalog() -> dict:
    if CATALOG_PATH.exists():
        return json.loads(CATALOG_PATH.read_text())
    return {"_meta": {}, "books": {}}


def save_catalog(catalog: dict):
    catalog.setdefault("_meta", {})["last_updated"] = datetime.now(timezone.utc).isoformat()
    catalog["_meta"]["total_titles"] = len(catalog.get("books", {}))
    CATALOG_PATH.write_text(json.dumps(catalog, indent=2, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description="Ingest Project Gutenberg books.")
    parser.add_argument("--limit", type=int, default=500, help="Number of top books to ingest")
    parser.add_argument("--ids", type=int, nargs="*", help="Specific book IDs to ingest")
    parser.add_argument("--force", action="store_true", help="Re-ingest books already in catalog")
    parser.add_argument("--time-budget", type=float, default=None, metavar="MINUTES",
                        help="Stop starting new books after this long; the rest wait for the next run")
    args = parser.parse_args()

    catalog = load_catalog()

    if args.ids:
        book_ids = args.ids
    else:
        book_ids = fetch_top_ids(args.limit, catalog)
        untitled = untitled_built_ids(catalog)
        book_ids = untitled + [i for i in book_ids if i not in set(untitled)]

    map_version = get_map_version()
    deadline = time.monotonic() + args.time_budget * 60 if args.time_budget else None
    changed = skipped = failed = deferred = 0

    for i, book_id in enumerate(tqdm(book_ids, desc="Ingesting books")):
        if deadline and time.monotonic() > deadline:
            deferred = len(book_ids) - i
            break
        try:
            if ingest_book(book_id, catalog, map_version, force=args.force):
                changed += 1
                save_catalog(catalog)  # save incrementally
            else:
                skipped += 1
        except Exception as e:
            print(f"  [{book_id}] Error: {e}")
            failed += 1
        time.sleep(0.1)  # polite rate limiting

    print(f"\nDone. Changed: {changed}  Skipped: {skipped}  Failed: {failed}  Deferred: {deferred}")
    print(f"Total in catalog: {len(catalog.get('books', {}))}")


if __name__ == "__main__":
    main()
