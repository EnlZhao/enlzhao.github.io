"""
Refresh pubs.bib and framework figures from Google Scholar and arXiv.

The monthly workflow uses Google Scholar only to discover publications and their
reported venue. Once an arXiv ID is found, arXiv is the source of truth for the
BibTeX metadata and source archive. The script updates pubs.bib and stores one
selected framework PDF under fig/pubs/<arxiv-id>.pdf and a lightweight PNG
thumbnail for the publication card.
"""

from __future__ import annotations

import io
import json
import os
import re
import sys
import tarfile
import time
import zipfile
from pathlib import Path
from pathlib import PurePosixPath
from typing import Optional

try:
    import bibtexparser  # type: ignore[import-unresolved]
except ImportError:  # pragma: no cover
    sys.stderr.write("bibtexparser is required. pip install -r .github/scripts/requirements.txt\n")
    raise

try:
    from serpapi import GoogleSearch  # type: ignore[import-unresolved]
except ImportError:  # pragma: no cover
    GoogleSearch = None  # type: ignore[assignment]

import requests

try:
    import pymupdf  # type: ignore[import-unresolved]
except ImportError:  # pragma: no cover
    pymupdf = None  # type: ignore[assignment]

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

SCHOLAR_USER = os.environ.get("SCHOLAR_USER", "rPclf40AAAAJ")
PUBS_BIB_PATH = Path(os.environ.get("PUBS_BIB_PATH", "pubs.bib"))
GITHUB_OUTPUT = os.environ.get("GITHUB_OUTPUT")
SERPAPI_API_KEY = os.environ.get("SERPAPI_API_KEY", "")

ARXIV_API = "http://export.arxiv.org/api/query"
ARXIV_BIBTEX = "https://arxiv.org/bibtex/{arxiv_id}"
ARXIV_SOURCE = "https://export.arxiv.org/src/{arxiv_id}"
FIGURE_DIR = Path(os.environ.get("FIGURE_DIR", "fig/pubs"))
THUMBNAIL_WIDTH = 640

NOTE_INDENT = "      "  # 6-space indent for entry fields

# SerpApi request config
SERPAPI_PAGE_SIZE = 100
SERPAPI_RETRY_ATTEMPTS = 3
SERPAPI_RETRY_BACKOFF = 15  # seconds, linear backoff
SERPAPI_PAGE_THROTTLE = 2  # seconds between pages

# arxiv fetch config
ARXIV_RETRY_ATTEMPTS = 3
ARXIV_RETRY_BACKOFF = 30
ARXIV_TIMEOUT = 20

# ---------------------------------------------------------------------------
# Logging helpers
# ---------------------------------------------------------------------------


def log(msg: str) -> None:
    print(msg, flush=True)


def gh_warning(msg: str) -> None:
    safe = msg.replace("\n", " ").replace("\r", " ")
    print(f"::warning::{safe}", flush=True)


def gh_error(msg: str) -> None:
    safe = msg.replace("\n", " ").replace("\r", " ")
    print(f"::error::{safe}", flush=True)


def set_output(name: str, value: str) -> None:
    if not GITHUB_OUTPUT:
        return
    with open(GITHUB_OUTPUT, "a", encoding="utf-8") as f:
        f.write(f"{name}={value}\n")


# ---------------------------------------------------------------------------
# SerpApi — Scholar fetch
# ---------------------------------------------------------------------------


def fetch_scholar_author(author_id: str) -> list[dict]:
    """Fetch all publications for an author via SerpApi.

    Paginates with `start` until a page returns fewer than `num` articles.
    Returns the raw `articles` list. Returns [] on any failure (with a warning).
    """
    fixture_path = os.environ.get("SCHOLAR_FIXTURE_PATH")
    if fixture_path:
        payload = json.loads(Path(fixture_path).read_text(encoding="utf-8"))
        return payload.get("articles", payload) if isinstance(payload, dict) else payload
    if not SERPAPI_API_KEY:
        gh_warning("SERPAPI_API_KEY not set; skipping this run.")
        return []
    if GoogleSearch is None:
        gh_warning("google-search-results not installed; skipping this run.")
        return []

    all_articles: list[dict] = []
    start = 0
    while True:
        params = {
            "engine": "google_scholar_author",
            "author_id": author_id,
            "hl": "en",
            "num": SERPAPI_PAGE_SIZE,
            "start": start,
            "api_key": SERPAPI_API_KEY,
        }

        resp = None
        last_exc: Optional[Exception] = None
        for attempt in range(1, SERPAPI_RETRY_ATTEMPTS + 1):
            try:
                resp = GoogleSearch(params).get_dict()
                break
            except Exception as e:  # network, parse, auth — anything
                last_exc = e
                log(f"[retry] SerpApi attempt {attempt}/{SERPAPI_RETRY_ATTEMPTS} failed: {e}")
                if attempt < SERPAPI_RETRY_ATTEMPTS:
                    time.sleep(SERPAPI_RETRY_BACKOFF * attempt)
        if resp is None:
            gh_warning(f"All SerpApi attempts failed: {last_exc}")
            return all_articles or []

        if "error" in resp:
            gh_warning(f"SerpApi returned error: {resp['error']}; skipping this run.")
            return all_articles or []

        articles = resp.get("articles") or []
        if not articles:
            break
        all_articles.extend(articles)
        if len(articles) < SERPAPI_PAGE_SIZE:
            break
        start += SERPAPI_PAGE_SIZE
        time.sleep(SERPAPI_PAGE_THROTTLE)

    log(f"SerpApi returned {len(all_articles)} articles for {author_id}")
    return all_articles


# ---------------------------------------------------------------------------
# Article normalization
# ---------------------------------------------------------------------------


ARXIV_URL_RE = re.compile(r"arxiv\.org/(?:abs|pdf|src)/?(\d{4}\.\d{4,5})(?:v\d+)?", re.IGNORECASE)
ARXIV_LABEL_RE = re.compile(r"arXiv\s*:\s*(\d{4}\.\d{4,5})(?:v\d+)?", re.IGNORECASE)
ARXIV_ID_BRACKET_RE = re.compile(r"\[(?:arXiv:)?(\d{4}\.\d{4,5})(?:v\d+)?\]", re.IGNORECASE)
ARXIV_ID_FROM_ATOM_RE = re.compile(r"<id>\s*http://arxiv\.org/abs/([\d.]+)(v\d+)?\s*</id>")


def _iter_strings(value: object):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _iter_strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _iter_strings(item)


def extract_arxiv_id(value: object) -> Optional[str]:
    """Extract a modern arXiv identifier from Scholar fields or free text."""
    for text in _iter_strings(value):
        for pattern in (ARXIV_URL_RE, ARXIV_LABEL_RE, ARXIV_ID_BRACKET_RE):
            match = pattern.search(text)
            if match:
                return match.group(1)
    return None


def normalize_serpapi_articles(articles: list[dict]) -> list[dict]:
    """Convert SerpApi `articles` items into the internal schema
    and sort reverse-chronologically (newest first).
    """
    out: list[dict] = []
    for a in articles:
        title = (a.get("title") or "").strip()
        if not title:
            continue
        year_raw = a.get("year") or ""
        try:
            year = str(int(year_raw))
        except (ValueError, TypeError):
            year = str(year_raw).strip()
        venue = (a.get("publication") or "").strip() or None
        arxiv_id = extract_arxiv_id([
            a.get("resources"), a.get("link"), a.get("title"), a.get("snippet"),
            a.get("publication"), a.get("citation"), a.get("inline_links"),
        ])
        out.append({
            "title": title,
            "year": year,
            "venue": venue,
            "arxiv_id": arxiv_id,
        })

    # Reverse chronological order (newest first); ties broken by input order
    def _year_key(e: dict) -> tuple[int, int]:
        try:
            return -int(e["year"]), 0
        except (ValueError, TypeError):
            return 0, 0

    out.sort(key=_year_key)
    return out


# ---------------------------------------------------------------------------
# Venue cleaning
# ---------------------------------------------------------------------------


def clean_venue(raw: Optional[str]) -> Optional[str]:
    """Convert a raw Scholar venue string into a usable Note value.

    Returns None if the venue is not informative (e.g. arXiv self-reference, blank,
    or just a year).
    """
    if not raw:
        return None
    s = raw.strip()
    if not s:
        return None

    # Filter arXiv self-reference (Scholar often says "arXiv preprint arXiv:XXX")
    if re.search(r"arxiv", s, re.IGNORECASE):
        return None

    # Strip "Proceedings of the " (with optional year and "the")
    s = re.sub(r"^Proceedings of (?:the )?(?:\d{4}\s+)?", "", s, flags=re.IGNORECASE)

    parts = [p.strip() for p in s.split(",")]
    name_parts: list[str] = []
    for p in parts:
        is_year = re.fullmatch(r"\d{4}", p) is not None
        is_page = re.fullmatch(r"\d+\s*[-–]\s*\d+", p) is not None
        is_vol_iss = re.fullmatch(r"\d+\s*\(\d+\)", p) is not None
        is_article = re.fullmatch(r"\d{5,}\s*[…]*", p) is not None
        is_just_ellipsis = p == "…"
        if is_year or is_page or is_vol_iss or is_article or is_just_ellipsis:
            break
        name_parts.append(p)

    if not name_parts:
        return None

    last = name_parts[-1]
    last = re.sub(r"\s+\d+\s*\(\d+\)\s*$", "", last)
    last = re.sub(r"\s+\d{1,3}\s*$", "", last)
    last = re.sub(r"\s+\d{5,}\s*$", "", last)
    last = re.sub(r"\s*…\s*$", "", last)
    name_parts[-1] = last

    name = " ".join(name_parts).strip()

    name = re.sub(
        r"\s*-\s*IEEE\s+Conference\s+on\s+Computer\s+Communications\s*$",
        "",
        name,
        flags=re.IGNORECASE,
    )
    name = re.sub(r"[\s,…]+$", "", name)
    name = name.strip().rstrip(",").strip()

    if not name or re.fullmatch(r"\d{1,4}", name):
        return None

    return name


# ---------------------------------------------------------------------------
# arxiv helpers
# ---------------------------------------------------------------------------


def http_get(url: str, params: Optional[dict] = None, attempts: int = ARXIV_RETRY_ATTEMPTS) -> Optional[requests.Response]:
    """GET with retries on 429 / 5xx / network errors. Returns None on final failure."""
    last_exc: Optional[Exception] = None
    headers = {"User-Agent": "refresh-pubs/1.0 (mailto:hengzhao02@zju.edu.cn)"}
    for attempt in range(1, attempts + 1):
        try:
            resp = requests.get(url, params=params, headers=headers, timeout=ARXIV_TIMEOUT)
            if resp.status_code == 429 or 500 <= resp.status_code < 600:
                last_exc = RuntimeError(f"HTTP {resp.status_code}")
                log(f"[retry] {url} -> {resp.status_code} (attempt {attempt}/{attempts})")
            elif resp.status_code == 200:
                return resp
            else:
                gh_warning(f"Non-retryable HTTP {resp.status_code} fetching {url}")
                return None
        except requests.RequestException as e:
            last_exc = e
            log(f"[retry] {url} -> {type(e).__name__}: {e} (attempt {attempt}/{attempts})")
        if attempt < attempts:
            time.sleep(ARXIV_RETRY_BACKOFF * attempt)
    gh_warning(f"All {attempts} attempts failed for {url}: {last_exc}")
    return None


def arxiv_search_by_title(title: str) -> Optional[str]:
    params = {"search_query": f'ti:"{title}"', "max_results": 1}
    resp = http_get(ARXIV_API, params=params)
    if resp is None:
        return None
    entries = re.findall(
        r"<entry>([\s\S]*?)</entry>", resp.text, flags=re.IGNORECASE
    )
    requested = normalize_title(title)
    for entry in entries:
        id_match = re.search(r"<id>\s*https?://arxiv\.org/abs/([\d.]+)(?:v\d+)?\s*</id>", entry)
        title_match = re.search(r"<title>\s*([\s\S]*?)\s*</title>", entry)
        if not id_match or not title_match:
            continue
        candidate_title = normalize_title(re.sub(r"\s+", " ", title_match.group(1)))
        if candidate_title == requested:
            return id_match.group(1)
    gh_warning(f"No exact arXiv title match for: {title}")
    return None


def fetch_arxiv_bibtex(arxiv_id: str) -> Optional[str]:
    url = ARXIV_BIBTEX.format(arxiv_id=arxiv_id)
    resp = http_get(url)
    if resp is None:
        return None
    text = resp.text.strip()
    if not text.startswith("@"):
        gh_warning(f"arxiv bibtex endpoint did not return BibTeX for {arxiv_id}")
        return None
    return text


FRAMEWORK_TERMS = (
    "framework", "overview", "architecture", "system", "method", "pipeline",
    "model", "workflow", "design", "teaser", "arch",
)
FIGURE_EXCLUDE_TERMS = (
    "logo", "icon", "ablation", "result", "latency", "dataset", "appendix",
    "case", "metric", "precision", "recall", "heatmap", "trajectory",
)


def _safe_archive_name(name: str) -> Optional[str]:
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts:
        return None
    return str(path)


def read_arxiv_source_files(arxiv_id: str) -> Optional[dict[str, bytes]]:
    """Download an arXiv source archive and return safe regular files in memory."""
    response = http_get(ARXIV_SOURCE.format(arxiv_id=arxiv_id), attempts=2)
    if response is None:
        return None
    data = response.content
    files: dict[str, bytes] = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as archive:
            for member in archive.getmembers():
                safe_name = _safe_archive_name(member.name)
                if not safe_name or not member.isfile():
                    continue
                handle = archive.extractfile(member)
                if handle is not None:
                    files[safe_name] = handle.read()
        return files
    except (tarfile.TarError, EOFError):
        pass
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for member in archive.infolist():
                safe_name = _safe_archive_name(member.filename)
                if not safe_name or member.is_dir():
                    continue
                files[safe_name] = archive.read(member)
        return files
    except zipfile.BadZipFile:
        gh_warning(f"Unsupported arXiv source archive for {arxiv_id}")
        return None


def select_framework_pdf(files: dict[str, bytes]) -> Optional[tuple[str, bytes]]:
    """Pick a likely framework PDF using TeX references and filename clues."""
    pdfs = [name for name in files if name.lower().endswith(".pdf")]
    if not pdfs:
        return None
    tex_files = [name for name in files if name.lower().endswith((".tex", ".ltx"))]
    references: list[tuple[int, str]] = []
    for tex_name in tex_files:
        text = files[tex_name].decode("utf-8", "ignore")
        for match in re.finditer(r"\\includegraphics(?:\[[^]]*\])?\{([^}]+)\}", text):
            references.append((match.start(), Path(match.group(1)).stem.lower()))

    scored: list[tuple[int, int, str]] = []
    for position, name in enumerate(pdfs):
        lower = name.lower()
        stem = Path(name).stem.lower()
        score = 0
        for term in FRAMEWORK_TERMS:
            if term in lower:
                score += 3
        for term in FIGURE_EXCLUDE_TERMS:
            if term in lower:
                score -= 4
        matched_reference = False
        for ref_position, reference in references:
            if reference == stem or reference in lower or stem in reference:
                if not matched_reference:
                    score += 12
                    score += max(0, 2 - ref_position // 5000)
                    matched_reference = True
        scored.append((score, -position, name))

    best = max(scored)
    if best[0] <= 0:
        return None
    return best[2], files[best[2]]


def fetch_framework_pdf(arxiv_id: str) -> Optional[str]:
    """Download and store the selected framework PDF, returning its repo path."""
    files = read_arxiv_source_files(arxiv_id)
    if not files:
        return None
    selected = select_framework_pdf(files)
    if not selected:
        gh_warning(f"No framework PDF identified in arXiv source for {arxiv_id}")
        return None
    source_name, content = selected
    output = FIGURE_DIR / f"{arxiv_id}.pdf"
    FIGURE_DIR.mkdir(parents=True, exist_ok=True)
    if not output.exists() or output.read_bytes() != content:
        output.write_bytes(content)
        log(f"Framework figure: {arxiv_id} <- {source_name}")
    return output.as_posix()


def ensure_framework_thumbnail(pdf_path: str) -> Optional[str]:
    """Render the first PDF page to a small local PNG for fast card previews."""
    if pymupdf is None:
        gh_warning("PyMuPDF is not installed; skipping framework thumbnail generation.")
        return None
    source = Path(pdf_path)
    if not source.exists() or source.suffix.lower() != ".pdf":
        return None
    output = source.with_suffix(".png")
    if output.exists() and output.stat().st_mtime >= source.stat().st_mtime:
        return output.as_posix()

    try:
        with pymupdf.open(source) as document:
            if not document.page_count:
                return None
            page = document.load_page(0)
            scale = THUMBNAIL_WIDTH / max(page.rect.width, 1)
            pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
            pixmap.save(output)
    except Exception as exc:  # pragma: no cover - depends on PDF renderer
        gh_warning(f"Could not render framework thumbnail for {pdf_path}: {exc}")
        return None
    log(f"Framework thumbnail: {output.as_posix()}")
    return output.as_posix()


# ---------------------------------------------------------------------------
# pubs.bib — parsing & string-level editing
# ---------------------------------------------------------------------------


def normalize_title(s: str) -> str:
    if not s:
        return ""
    s = s.lower()
    s = re.sub(r"[^a-z0-9]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def parse_bibtex_entries(text: str) -> list[dict]:
    """Return BibTeX entries across bibtexparser 1.x and 2.x APIs."""
    loads = getattr(bibtexparser, "loads", None)
    if loads is not None:
        database = loads(text)
        return list(database.entries)

    parse_string = getattr(bibtexparser, "parse_string", None)
    if parse_string is None:
        raise RuntimeError("Unsupported bibtexparser API: expected loads or parse_string")

    library = parse_string(text)
    entries = []
    for parsed in library.entries:
        entry = {
            "ENTRYTYPE": parsed.entry_type,
            "ID": parsed.key,
        }
        entry.update({field.key: field.value for field in parsed.fields})
        entries.append(entry)
    return entries


def parse_pubs_bib(text: str) -> list[dict]:
    return parse_bibtex_entries(text)


def clean_arxiv_bibtex(
    raw: str,
    note: str = "Preprint",
    journal: Optional[str] = None,
    image: Optional[str] = None,
) -> Optional[str]:
    """Keep arXiv BibTeX metadata and append venue/status/figure fields."""
    try:
        entries = parse_bibtex_entries(raw)
    except Exception as e:
        gh_warning(f"arxiv bibtex parse failed: {e}")
        return None
    if not entries:
        return None
    entry = entries[0]

    entry_type = entry.get("ENTRYTYPE", "misc")
    entry_id = entry.get("ID", "")
    if not entry_id:
        return None

    field_order = [
        "author", "title", "year", "eprint", "archivePrefix", "primaryClass",
        "journal", "booktitle", "url", "note", "image",
    ]
    source_names = {"archivePrefix": "archiveprefix", "primaryClass": "primaryclass"}
    lines = []
    for f in field_order:
        if f == "note":
            v = note
        elif f == "journal":
            v = journal or ""
        elif f == "image":
            v = image or ""
        else:
            v = entry.get(source_names.get(f, f.lower()), "")
        if not v:
            continue
        v = v.strip()
        lines.append(f"{NOTE_INDENT}{f}={{{v}}},")

    if not lines:
        return None

    return f"@{entry_type}{{{entry_id},\n" + "\n".join(lines) + "\n}\n"


def normalize_arxiv_id(value: str) -> str:
    match = re.search(r"(\d{4}\.\d{4,5})(?:v\d+)?", value or "")
    return match.group(1) if match else ""


def arxiv_fields(raw: str) -> dict[str, str]:
    try:
        entries = parse_bibtex_entries(raw)
    except Exception:
        return {}
    if not entries:
        return {}
    return {
        key: str(value).strip()
        for key, value in entries[0].items()
        if key not in {"ENTRYTYPE", "ID"} and value
    }


def _find_entry_span(text: str, entry_id: str) -> Optional[tuple[int, int, str, str, str]]:
    pattern = re.compile(
        r"(@\w+\s*\{\s*" + re.escape(entry_id) + r"\s*,)(.*?)(\n[ \t]*\}\s*(?:\n|$))",
        re.DOTALL,
    )
    m = pattern.search(text)
    if not m:
        return None
    return m.start(), m.end(), m.group(1), m.group(2), m.group(3)


def _replace_field(body: str, field_name: str, value: str) -> str:
    pattern = re.compile(r"(\n[ \t]*" + field_name + r"\s*=\s*\{)([^}]*)(\})", re.IGNORECASE)
    if pattern.search(body):
        return pattern.sub(
            lambda m: m.group(1) + value + m.group(3),
            body,
            count=1,
        )
    stripped = body.rstrip()
    if stripped.endswith(","):
        new_body = stripped + f"\n{NOTE_INDENT}{field_name}={{{value}}},"
    else:
        new_body = stripped + f",\n{NOTE_INDENT}{field_name}={{{value}}},"
    tail_ws = body[len(stripped):]
    return new_body + tail_ws


def update_note_for_entry(text: str, entry_id: str, new_note: str) -> tuple[str, bool]:
    span = _find_entry_span(text, entry_id)
    if not span:
        return text, False
    start, end, head, body, tail = span
    new_body = _replace_field(body, "note", new_note)
    return text[:start] + head + new_body + tail + text[end:], True


def inject_journal_for_entry(text: str, entry_id: str, journal: str) -> tuple[str, bool]:
    span = _find_entry_span(text, entry_id)
    if not span:
        return text, False
    start, end, head, body, tail = span
    new_body = _replace_field(body, "journal", journal)
    return text[:start] + head + new_body + tail + text[end:], True


def update_fields_for_entry(text: str, entry_id: str, fields: dict[str, str]) -> tuple[str, bool]:
    """Update or append fields while keeping the existing BibTeX entry key."""
    if not _find_entry_span(text, entry_id):
        return text, False
    updated = text
    for field_name, value in fields.items():
        if value:
            updated, ok = update_note_for_entry(updated, entry_id, value) if field_name == "note" else (
                inject_journal_for_entry(updated, entry_id, value) if field_name == "journal" else _update_generic_field(updated, entry_id, field_name, value)
            )
            if not ok:
                return updated, False
    return updated, True


def _update_generic_field(text: str, entry_id: str, field_name: str, value: str) -> tuple[str, bool]:
    span = _find_entry_span(text, entry_id)
    if not span:
        return text, False
    start, end, head, body, tail = span
    new_body = _replace_field(body, field_name, value)
    return text[:start] + head + new_body + tail + text[end:], True


def append_entry(text: str, raw_new_entry: str) -> str:
    if not text.endswith("\n"):
        text += "\n"
    if not text.endswith("\n\n"):
        text += "\n"
    return text + raw_new_entry.rstrip() + "\n"


def reorder_pubs_bib(text: str) -> str:
    """Reorder pubs.bib so entries are sorted by year descending (newest first).

    Existing entries are split at the top-level `@...` markers, parsed for their
    `year` field, and re-emitted in the original order of entries with the
    highest year first. Ties broken by original order.
    """
    # Find all entry spans (no support for nested @) — keep preamble/comment lines
    pattern = re.compile(
        r"(@\w+\s*\{[^@]*?\n[ \t]*\}\s*)",
        re.DOTALL,
    )
    matches = list(pattern.finditer(text))
    if not matches:
        return text

    preamble = text[: matches[0].start()]
    entries_text = [m.group(1) for m in matches]

    def _year_of(entry_text: str) -> int:
        m = re.search(r"^\s*year\s*=\s*\{?(\d{4})", entry_text, re.MULTILINE | re.IGNORECASE)
        if m:
            try:
                return int(m.group(1))
            except ValueError:
                return 0
        return 0

    # Sort by (-year, original_index)
    indexed = sorted(
        enumerate(entries_text),
        key=lambda t: (-_year_of(t[1]), t[0]),
    )
    sorted_entries = [text for _, text in indexed]

    # Recombine with the same separator the original used (look at gap between matches)
    if len(matches) >= 2:
        gap = text[matches[0].end(): matches[1].start()]
    else:
        gap = "\n"
    return preamble + gap.join(sorted_entries)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> int:
    log(f"Refresh pubs.bib and framework figures (user={SCHOLAR_USER})")
    log(f"Reading {PUBS_BIB_PATH}")

    if not PUBS_BIB_PATH.exists():
        gh_error(f"{PUBS_BIB_PATH} does not exist")
        return 1

    original_text = PUBS_BIB_PATH.read_text(encoding="utf-8")
    existing_entries = parse_pubs_bib(original_text)
    existing_by_title: dict[str, dict] = {}
    existing_by_arxiv: dict[str, dict] = {}
    for entry in existing_entries:
        title = entry.get("title", "")
        if title:
            existing_by_title[normalize_title(title)] = entry
        arxiv_id = normalize_arxiv_id(entry.get("eprint", "") or entry.get("url", ""))
        if arxiv_id:
            existing_by_arxiv[arxiv_id] = entry
    log(f"Found {len(existing_entries)} existing entries")

    raw_articles = fetch_scholar_author(SCHOLAR_USER)
    if not raw_articles:
        set_output("changed", "false")
        return 0

    scholar_entries = normalize_serpapi_articles(raw_articles)
    log(f"Normalized {len(scholar_entries)} entries (reverse chronological)")
    if not scholar_entries:
        gh_warning("No usable publications from SerpApi; skipping this run.")
        set_output("changed", "false")
        return 0

    new_entries_raw: list[str] = []
    updated_entries = 0
    fetched_figures: set[str] = set()
    updated_assets = False
    skipped_no_arxiv: list[str] = []
    bib_cache: dict[str, str] = {}
    new_text = original_text

    for scholar_entry in scholar_entries:
        arxiv_id = normalize_arxiv_id(scholar_entry.get("arxiv_id", ""))
        if not arxiv_id:
            arxiv_id = arxiv_search_by_title(scholar_entry["title"]) or ""
        if not arxiv_id:
            gh_warning(f"Skip (no arxiv ID): {scholar_entry['title']}")
            skipped_no_arxiv.append(scholar_entry["title"])
            continue

        if arxiv_id not in bib_cache:
            bib_cache[arxiv_id] = fetch_arxiv_bibtex(arxiv_id) or ""
        bib = bib_cache[arxiv_id]
        if not bib:
            gh_warning(f"Skip (arxiv bibtex failed): {scholar_entry['title']} ({arxiv_id})")
            continue

        existing = existing_by_arxiv.get(arxiv_id) or existing_by_title.get(normalize_title(scholar_entry["title"]))
        figure_path = existing.get("image", "") if existing else ""
        if not figure_path or not Path(figure_path).exists():
            figure_path = fetch_framework_pdf(arxiv_id) or figure_path
            if figure_path:
                fetched_figures.add(figure_path)
                updated_assets = True
        if figure_path:
            thumbnail = Path(figure_path).with_suffix(".png")
            thumbnail_before = thumbnail.stat().st_mtime_ns if thumbnail.exists() else None
            ensure_framework_thumbnail(figure_path)
            thumbnail_after = thumbnail.stat().st_mtime_ns if thumbnail.exists() else None
            if thumbnail_after is not None and thumbnail_after != thumbnail_before:
                updated_assets = True

        venue = clean_venue(scholar_entry.get("venue"))
        status = "Published" if venue else "Preprint"
        if existing:
            entry_id = existing.get("ID", "")
            source_fields = arxiv_fields(bib)
            fields = {
                field: source_fields[field]
                for field in ("author", "title", "year", "eprint", "archiveprefix", "primaryclass", "url")
                if source_fields.get(field)
            }
            if venue:
                fields["journal"] = venue
            if figure_path:
                fields["image"] = figure_path
            current_note = (existing.get("note") or "").strip().lower()
            if current_note in {"", "preprint", "published"}:
                fields["note"] = status
            new_text, ok = update_fields_for_entry(new_text, entry_id, fields)
            if ok:
                updated_entries += 1
            else:
                gh_warning(f"Could not update entry_id={entry_id!r} (title: {scholar_entry['title']})")
            continue

        log(f"New: {scholar_entry['title']} (arxiv {arxiv_id})")
        cleaned = clean_arxiv_bibtex(bib, note=status, journal=venue, image=figure_path or None)
        if cleaned:
            new_entries_raw.append(cleaned)

    if skipped_no_arxiv:
        log(f"Skipped {len(skipped_no_arxiv)} entries without arxiv ID")
    for raw in new_entries_raw:
        new_text = append_entry(new_text, raw)

    new_text = reorder_pubs_bib(new_text)
    if new_text == original_text and not updated_assets:
        log("No effective changes (content identical).")
        set_output("changed", "false")
        return 0

    PUBS_BIB_PATH.write_text(new_text, encoding="utf-8")
    log(f"Wrote {PUBS_BIB_PATH} (+{len(new_entries_raw)} new, ~{updated_entries} updated, {len(fetched_figures)} figures)")
    set_output("changed", "true")
    return 0


if __name__ == "__main__":
    sys.exit(main())
