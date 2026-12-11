"""Google Doc reading-list parser, diff, URL/title resolver, and sync planner (merged from zot_fixer).

Document format: headings (Heading 1..6) organize the papers; an entry is a title line,
optional comment lines ("ls"/"toto" are placeholders), then its link(s); entries are
separated by blank lines or headings.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
import urllib.parse
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from citations_handler import rules, scholar_net as net
from citations_handler.scholar_net import family, norm, sim

GDOC_URL_RE = re.compile(r"docs\.google\.com/document/d/([a-zA-Z0-9_-]{20,})")
GDOC_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{25,}$")


def extract_google_doc_id(source: str) -> str | None:
    """Extract a Google Doc ID from a URL or bare ID string, or return None if it's a local path."""
    s = source.strip()
    m = GDOC_URL_RE.search(s)
    if m:
        return m.group(1)
    if "/" not in s and "\\" not in s and not s.lower().endswith(".docx") and GDOC_ID_RE.match(s):
        return s
    return None


def fetch_google_doc_docx(doc_id: str, dest_path: Path) -> tuple[Path, str]:
    """Download a Google Doc as `.docx` using `gdrive` CLI first, falling back to direct export URL.

    Returns `(dest_path, method)` where `method` is `'gdrive'` or `'https'`.
    """
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_suffix(".docx.tmp")

    # 1. Try `gdrive readonly export` if available on PATH
    if shutil.which("gdrive"):
        proc = subprocess.run(
            ["gdrive", "readonly", "export", doc_id, str(tmp_path), "--format", "docx"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if proc.returncode == 0 and tmp_path.exists() and zipfile.is_zipfile(tmp_path):
            tmp_path.replace(dest_path)
            return dest_path, "gdrive"
        tmp_path.unlink(missing_ok=True)

    # 2. Fallback: direct Google Docs export URL (works for anyone-with-link docs)
    url = f"https://docs.google.com/document/d/{doc_id}/export?format=docx"
    with httpx.Client(follow_redirects=True, timeout=60.0) as client:
        resp = client.get(url)
        if resp.status_code == 200 and resp.content[:2] == b"PK":
            tmp_path.write_bytes(resp.content)
            if zipfile.is_zipfile(tmp_path):
                tmp_path.replace(dest_path)
                return dest_path, "https"
            tmp_path.unlink(missing_ok=True)

    raise RuntimeError(
        f"Could not export Google Doc '{doc_id}' as .docx via `gdrive` or direct export URL. "
        "Ensure you are signed into `gdrive`, or share the doc as link-readable, or pass a local .docx file."
    )


def resolve_readinglist_source(
    source: str | None,
    default_doc_id: str | None,
    cache_dir: Path,
) -> tuple[Path, str]:
    """Resolve an optional CLI source (local `.docx`, Google Doc URL/ID, or default from `.env`)."""
    target = (source or default_doc_id or "").strip()
    if not target:
        raise RuntimeError(
            "No reading-list source provided. Pass a .docx path or Google Doc URL/ID, "
            "or set READING_LIST_DOC_ID in `.env`."
        )
    local = Path(target).expanduser()
    if local.exists() and local.is_file():
        return local, "local"
    doc_id = extract_google_doc_id(target)
    if doc_id:
        dest = cache_dir / "Bibliographie.docx"
        return fetch_google_doc_docx(doc_id, dest)
    raise RuntimeError(f"Reading-list source not found and not a valid Google Doc URL/ID: {target}")

PLACEHOLDERS = {"ls", "toto", "?", ""}
URL_RE = re.compile(r"^(?:https?://|www\.|arxiv\.org/|doi\.org/)\S+$", re.I)
NOT_PAPERS = (
    r"github\.com|huggingface\.co|notion\.site|youtube|twitter\.com|x\.com/|"
    r"medium\.com|substack|blog|readthedocs|valencelabs|/wiki"
)

LANDING = [
    (r"(proceedings\.mlr\.press/v\d+/[\w\-]+?)(?:/[\w\-]+)?\.pdf$", r"https://\1.html"),
    (
        r"((?:papers\.nips\.cc|proceedings\.neurips\.cc)/paper(?:_files/paper)?/\d{4})/file/(\w+)-Paper[\w\-]*\.pdf$",
        r"https://\1/hash/\2-Abstract.html",
    ),
    (r"(openaccess\.thecvf\.com/.*?)/papers/([\w\-]+)_paper\.pdf$", r"https://\1/html/\2_paper.html"),
]


# ----------------------------------------------------------------------------- parsing
def paragraphs(docx_path: Path | str) -> list[tuple[int | None, str, list[str]]]:
    """Return `[(heading_level | None, text, [link_targets])]` in document order, excluding TOC."""
    with zipfile.ZipFile(docx_path) as z:
        doc = z.read("word/document.xml").decode("utf-8", "replace")
        styles = z.read("word/styles.xml").decode("utf-8", "replace")
        rels_xml = z.read("word/_rels/document.xml.rels").decode("utf-8", "replace")

    rels = dict(re.findall(r'Id="(rId\d+)"[^>]*Target="([^"]+)"', rels_xml))
    levels: dict[str, int] = {}
    for m in re.finditer(r'<w:style [^>]*w:styleId="([^"]+)".*?</w:style>', styles, re.S):
        lvl = re.search(r'<w:outlineLvl w:val="(\d)"', m.group(0))
        name = re.search(r'<w:name w:val="([^"]+)"', m.group(0))
        if lvl:
            levels[m.group(1)] = int(lvl.group(1))
        elif name and re.match(r"(?i)(heading|titre) ?(\d)$", name.group(1)):
            levels[m.group(1)] = int(name.group(1)[-1]) - 1

    out: list[tuple[int | None, str, list[str]]] = []
    for p in re.findall(r"<w:p[ >].*?</w:p>", doc, re.S):
        sid = re.search(r'<w:pStyle w:val="([^"]+)"', p)
        if sid and re.match(r"(?i)toc|contents|sommaire", sid.group(1)):
            continue
        olvl = re.search(r'<w:outlineLvl w:val="(\d)"', p)
        lvl = int(olvl.group(1)) if olvl else (levels.get(sid.group(1)) if sid else None)
        text = re.sub(
            r"\s+", " ", "".join(re.findall(r"<w:t[^>]*>([^<]*)</w:t>", p)).replace("\u200b", "")
        ).strip()
        links = [rels[r] for r in re.findall(r'<w:hyperlink [^>]*r:id="(rId\d+)"', p) if r in rels]
        out.append((lvl if lvl is not None and lvl <= 5 else None, text, links))
    return out


def parse_docx(docx_path: Path | str) -> list[dict[str, Any]]:
    """Parse a Google Doc `.docx` export into entries: `{path, title, clean_title, comments, urls, id}`."""
    entries: list[dict[str, Any]] = []
    stack: list[tuple[int, str]] = []
    cur: dict[str, Any] | None = None

    def flush() -> None:
        nonlocal cur
        if cur and (cur["title"] or cur["urls"]):
            cur["comments"] = [c for c in cur["comments"] if c.lower() not in PLACEHOLDERS]
            cur.pop("pending", None)
            entries.append(cur)
        cur = None

    for lvl, text, links in paragraphs(docx_path):
        if lvl is not None:
            flush()
            if text and re.sub(r"\W", "", text.lower()) != "index":
                stack = [(l, t) for l, t in stack if l < lvl] + [(lvl, re.sub(r"[\s:]+$", "", text))]
            continue
        is_link = bool(URL_RE.match(text)) or (bool(links) and text in links)
        if not text and not links:
            if cur and cur["urls"]:
                flush()
            elif cur:
                cur["pending"] = True
            continue
        if is_link:
            if cur is None:
                cur = {"path": [t for _, t in stack], "title": "", "comments": [], "urls": []}
            cur["urls"] += links or [text if text.lower().startswith("http") else "https://" + text]
            continue
        if cur and cur["urls"]:
            flush()
        elif cur and cur.get("pending") and len(text) <= 200 and (text.endswith(":") or not re.search(r"[.!?]$", text)):
            flush()
        if cur is None:
            cur = {"path": [t for _, t in stack], "title": text, "comments": [], "urls": []}
        else:
            cur["comments"].append(text)
    flush()

    for e in entries:
        t = re.sub(r"\s*:\s*$", "", e["title"])
        m = re.search(r"\(([^()]*?(19|20)\d\d[^()]*)\)\s*$", t)
        e["clean_title"] = t[: m.start()].strip() if m else t
        e["id"] = norm(e["clean_title"])[:80] + "|" + (e["urls"][0] if e["urls"] else "")
    return entries


def diff_reading_lists(old: list[dict[str, Any]], new: list[dict[str, Any]]) -> dict[str, list[Any]]:
    """Compute entries added, removed, moved (heading changed), or with edited comments."""
    o = {e["id"]: e for e in old}
    n = {e["id"]: e for e in new}
    return {
        "added": [n[k] for k in n if k not in o],
        "removed": [o[k] for k in o if k not in n],
        "moved": [(o[k], n[k]) for k in n if k in o and o[k]["path"] != n[k]["path"]],
        "comments": [n[k] for k in n if k in o and o[k]["comments"] != n[k]["comments"]],
    }


# ----------------------------------------------------------------------------- resolution
def identify(url: str) -> tuple[str, str]:
    u = urllib.parse.unquote(url.strip())
    for pat, kind, fmt in (
        (r"arxiv\.org/(?:abs|pdf|html)/(\d{4}\.\d{4,5}|[a-z\-]+(?:\.[A-Z]{2})?/\d{7})", "arxiv", "{}"),
        (r"openreview\.net/(?:forum|pdf)\?id=([\w\-]+)", "openreview", "{}"),
        (r"(PMC\d+)", "pmcid", "{}"),
        (r"(?:pubmed\.ncbi\.nlm\.nih\.gov/|ncbi\.nlm\.nih\.gov/pubmed/)(\d+)", "pmid", "{}"),
        (r"/pii/(S?[\dX]{15,17})", "pii", "{}"),
        (r"biorxiv\.org/content/early/\d{4}/\d\d/\d\d/(\d+)", "doi", "10.1101/{}"),
        (r"elifesciences\.org/articles/(\d+)", "doi", "10.7554/eLife.{}"),
        (r"nature\.com/articles/([\w\-.]+?)(?:\.pdf)?(?:[?#].*)?$", "doi", "10.1038/{}"),
    ):
        m = re.search(pat, u, re.I)
        if m:
            return kind, fmt.format(re.sub(r"v\d+$|\.pdf$", "", m.group(1)))
    m = re.search(r"(10\.\d{4,9}/[^\s?#&]+)", u)
    if m:
        doi = (
            re.sub(
                r"(v\d+)?(\.(full|abstract|supplementary-material|full-text|article-info|article-metrics)(\.pdf)?|\.pdf)?/?$",
                "",
                m.group(1),
            )
            if re.match(r"10\.(1101|64898)/", m.group(1))
            else m.group(1)
        )
        return "doi", re.sub(r"(/(abstract|full|pdf|epdf|meta|fulltext|html))+$|\.pdf$", "", doi, flags=re.I).rstrip("/.")
    return "web", url


def item_from_doi(doi: str) -> dict[str, Any] | None:
    cr = net.crossref_doi(doi)
    if not cr:
        return None
    if cr.get("type") == "posted-content":
        item = rules.item_from_crossref(cr)
        repo = "bioRxiv" if re.match(r"10\.(1101|64898)/", doi) else ("ChemRxiv" if doi.startswith("10.26434") else "")
        item = {k: v for k, v in item.items() if k not in ("publicationTitle", "volume", "issue", "pages")}
        return {**item, "itemType": "preprint", "repository": repo}
    return rules.item_from_crossref(cr)


def resolve_url(url: str, doc_title: str) -> tuple[dict[str, Any] | None, str | None]:
    for pat, rep in LANDING:
        url = re.sub(r"^https?://" + pat, rep, url)
    kind, ident = identify(url)
    if kind in ("pmcid", "pmid"):
        r = net.cached(
            "ncbi",
            ident,
            lambda: net.http(
                f"https://www.ncbi.nlm.nih.gov/pmc/utils/idconv/v1.0/?ids={ident}&format=json&tool=citations-handler"
            ),
        )
        doi = ((r or {}).get("records") or [{}])[0].get("doi") if isinstance(r, dict) else None
        kind, ident = ("doi", doi) if doi else (kind, ident)
    if kind == "pii":
        doi = net.crossref_by_pii(ident)
        kind, ident = ("doi", doi) if doi else ("web", url)
    if kind == "arxiv":
        ar = net.datacite_arxiv(ident)
        if ar:
            return ar["item"], f"arXiv {ident}"
    if kind == "doi":
        item = item_from_doi(ident)
        if item:
            return item, f"DOI {ident}"
    if kind == "openreview":
        for h in net.openreview_search(doc_title):
            if h["forum"] == ident or sim(h["title"], doc_title) > 0.93:
                v = h.get("venue") or ""
                yr = rules.year_in(v)
                return {
                    "itemType": "preprint",
                    "title": h["title"],
                    "repository": "OpenReview",
                    "url": f'https://openreview.net/forum?id={h["forum"]}',
                    "date": str(yr) if yr else "",
                    "creators": [
                        {"creatorType": "author", "firstName": " ".join(a.split()[:-1]), "lastName": a.split()[-1]}
                        if len(a.split()) >= 2
                        else {"creatorType": "author", "name": a}
                        for a in h["authors"]
                    ],
                }, f'OpenReview {h["forum"]}'
    if re.search(NOT_PAPERS, url, re.I):
        return None, "not a paper"
    if kind == "pmid":
        items = net.translation_server("search", f"PMID: {ident}")
        if items:
            return items[0], f"PubMed {ident}"
    items = net.translation_server("web", url)
    if items:
        return items[0], "web page (translation-server)"
    if url.lower().split("?", 1)[0].endswith(".pdf"):
        pdf_item, pdf_how = _resolve_pdf_url(url, doc_title)
        if pdf_item:
            return pdf_item, pdf_how
    return None, None


def _parse_pdf_authors(raw: str) -> list[dict[str, str]]:
    creators: list[dict[str, str]] = []
    for part in re.split(r"\s*,\s*|\s+and\s+", raw.strip()):
        name = part.strip()
        if not name:
            continue
        tokens = name.split()
        if len(tokens) >= 2:
            creators.append({"creatorType": "author", "firstName": " ".join(tokens[:-1]), "lastName": tokens[-1]})
        else:
            creators.append({"creatorType": "author", "name": name})
    return creators


def _resolve_pdf_url(url: str, doc_title: str) -> tuple[dict[str, Any] | None, str | None]:
    """Fallback for standalone preprint PDFs (e.g. company/lab tech reports) using `pdfinfo` metadata."""
    if not shutil.which("pdfinfo"):
        return None, None

    def _fetch_meta() -> dict[str, str] | None:
        import tempfile

        try:
            with httpx.Client(follow_redirects=True, timeout=30.0) as client:
                resp = client.get(url)
            if resp.status_code != 200 or not resp.content.startswith(b"%PDF"):
                return None
            with tempfile.NamedTemporaryFile(suffix=".pdf", delete=True) as tf:
                tf.write(resp.content)
                tf.flush()
                proc = subprocess.run(["pdfinfo", tf.name], capture_output=True, text=True, timeout=15)
            if proc.returncode != 0:
                return None
            meta: dict[str, str] = {}
            for line in proc.stdout.splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    meta[k.strip().lower()] = v.strip()
            return meta
        except Exception:
            return None

    meta = net.cached("pdfinfo", url, _fetch_meta)
    if not isinstance(meta, dict):
        return None, None

    pdf_title = (meta.get("title") or "").strip()
    if pdf_title and len(pdf_title) > 10 and norm(pdf_title) != norm(doc_title):
        # Try resolving the PDF's actual title on Crossref/arXiv first
        found, how = title_search(pdf_title)
        if found:
            return found, f"PDF title -> {how}"

    title = pdf_title if len(pdf_title) > 10 else doc_title
    if not title:
        return None, None

    creators = _parse_pdf_authors(meta.get("author", ""))
    year = rules.year_in(meta.get("creationdate") or meta.get("moddate") or doc_title)
    host = urllib.parse.urlparse(url).netloc.replace("www.", "")
    return {
        "itemType": "preprint",
        "title": title,
        "creators": creators,
        "repository": host,
        "date": str(year) if year else "",
        "url": url,
    }, f"PDF metadata ({host})"


def title_search(title: str) -> tuple[dict[str, Any] | None, str | None]:
    probe = {"title": title, "creators": []}
    cr = rules.crossref_match(probe, published_only=False)
    if cr and sim((cr.get("title") or [""])[0], title) > 0.92:
        return rules.item_from_crossref(cr), f"title -> Crossref {cr['DOI']}"
    ar = net.datacite_arxiv(title=title)
    if ar:
        return ar["item"], f"title -> arXiv {ar['id']}"
    return None, None


def looks_like_title(text: str) -> bool:
    """Distinguish paper titles from reading notes / TODOs."""
    return (
        15 < len(text) < 200
        and not re.search(r"[.!?:]$", text)
        and not re.match(r"(?i)todo|careful|other |see |voir ", text)
        and not text[:1].islower()
    )


def resolve_entry(entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """Resolve a reading-list entry to a Zotero item dict (upgrading preprints when published)."""
    item = how = None
    for url in entry["urls"]:
        item, how = resolve_url(url, entry["clean_title"])
        if item or how == "not a paper":
            break
    if not item and how != "not a paper" and looks_like_title(entry["clean_title"]):
        item, how = title_search(entry["clean_title"])
    if not item:
        return None, how or "not found"

    for k in ("key", "version", "accessDate", "attachments", "notes", "tags", "seeAlso", "collections", "relations"):
        item.pop(k, None)
    item["title"] = rules.tidy(item.get("title"))
    if not item.get("date"):
        yr = rules.year_in(entry.get("title"))
        if yr:
            item["date"] = str(yr)

    if item.get("itemType") == "preprint" or "workshop" in (item.get("proceedingsTitle") or "").lower():
        pub = rules.find_published(item)
        if pub["update"]:
            item = {**{k: v for k, v in item.items() if k not in ("repository", "archiveID")}, **pub["update"]}
            item.update(rules.arxiv_trace_cleanup(item))
            how = f"{how or ''}; {pub['status']}: {pub['evidence']}"
    return item, how or "resolved"


# ----------------------------------------------------------------------------- sync planner
@dataclass
class ReadingListPlan:
    docx_path: Path
    entries_count: int
    already_in_zotero: int
    ops: list[dict[str, Any]] = field(default_factory=list)
    unresolved: list[dict[str, Any]] = field(default_factory=list)
    doc_changes: dict[str, list[Any]] | None = None
    previous_docx: Path | None = None
    report_lines: list[str] = field(default_factory=list)
    updated_mapping: dict[str, str] = field(default_factory=dict)


def get_latest_baseline(state_dir: Path) -> Path | None:
    if not state_dir.exists():
        return None
    snapshots = sorted(state_dir.glob("*.docx"))
    return snapshots[-1] if snapshots else None


def plan_readinglist_sync(
    docx_path: Path,
    lib_view: Any,
    state_dir: Path,
    root_collection: str = "references",
    reading_list_collection: str = "Reading list",
    max_workers: int = 4,
    save_state: bool = True,
) -> ReadingListPlan:
    """Diff a reading-list `.docx`, resolve missing papers, and compute Zotero sync ops."""
    entries = parse_docx(docx_path)
    prev_docx = get_latest_baseline(state_dir)
    doc_changes = diff_reading_lists(parse_docx(prev_docx), entries) if prev_docx else None

    mapping_path = state_dir / "mapping.json"
    mapping: dict[str, str] = json.loads(mapping_path.read_text(encoding="utf-8")) if mapping_path.exists() else {}

    # 1. Match entries already in Zotero (saved mapping -> exact title -> full resolution)
    todo: list[dict[str, Any]] = []
    for e in entries:
        key = mapping.get(e["id"])
        if key not in lib_view.by_key:
            keys = lib_view.by_title.get(norm(e["clean_title"]), [])
            key = keys[0] if len(keys) == 1 else None
        if key:
            e["key"] = key
        else:
            todo.append(e)

    already_in_zotero = len(entries) - len(todo)
    path2key = {tuple(lib_view.collection_path(k)): k for k in lib_view.collections}

    def in_heading(e: dict[str, Any], item: dict[str, Any]) -> str | None:
        ck = path2key.get(tuple([root_collection, reading_list_collection] + e["path"]))
        if not ck:
            return None
        fam = family((item.get("creators") or [None])[0])
        cands = [
            i
            for i in lib_view.items
            if ck in (i.get("collections") or []) and fam and family((i.get("creators") or [None])[0]) == fam
        ]

        def score(i: dict[str, Any]) -> float:
            t = i.get("title") or ""
            others = [item.get("title") or "", e["clean_title"]]
            words = lambda x: {w for w in norm(x).split() if len(w) > 3}
            first = lambda x: (norm(x).split() or [""])[0]
            return max(
                max(sim(t, o) for o in others),
                max(len(words(t) & words(o)) / max(1, len(words(t) | words(o))) + 0.25 for o in others),
                max(0.6 if len(first(t)) >= 4 and first(t) == first(o) else 0.0 for o in others),
            )

        best = max(cands, key=score, default=None)
        return best["key"] if best and score(best) >= 0.6 else None

    if todo:
        with ThreadPoolExecutor(max_workers=max_workers) as ex:
            for e, (item, how) in zip(todo, ex.map(resolve_entry, todo)):
                e["item"], e["how"] = item, how
                if item:
                    key = lib_view.find(item) or in_heading(e, item)
                    if key:
                        e["key"] = key
        net.save_cache()

    # 2. Build operations (`create`, `collect`, `uncollect`)
    ops: list[dict[str, Any]] = []
    created: dict[str, dict[str, Any]] = {}
    unresolved: list[dict[str, Any]] = []
    wanted: dict[str, set[tuple[str, ...]]] = {}

    for e in entries:
        path = [root_collection, reading_list_collection] + e["path"]
        if e.get("key"):
            mapping[e["id"]] = e["key"]
            wanted.setdefault(e["key"], set()).add(tuple(path))
        elif e.get("item"):
            sig = (e["item"].get("DOI") or "").lower() or norm(e["item"].get("title"))
            if sig in created:
                if path not in created[sig]["collections"]:
                    created[sig]["collections"].append(path)
                continue
            op = {
                "op": "create",
                "item": e["item"],
                "collections": [[root_collection], path],
                "why": f"reading list: {e['clean_title'][:80]} ({e['how']})",
                "_entry_id": e["id"],
            }
            created[sig] = op
            ops.append(op)
        elif e.get("how") != "not a paper" and (e["urls"] or looks_like_title(e["clean_title"])):
            unresolved.append(e)

    rl_root = [root_collection, reading_list_collection]
    for key, paths in wanted.items():
        current = {tuple(lib_view.collection_path(c)) for c in lib_view.by_key[key].get("collections", [])}
        for p in sorted(paths - current):
            ops.append({"op": "collect", "key": key, "path": list(p), "why": "reading-list heading"})
        for p in sorted(current - paths):
            if list(p[:2]) == rl_root and len(p) > 2:
                ops.append({"op": "uncollect", "key": key, "path": list(p), "why": "heading changed in the doc"})

    # 3. Markdown report
    report: list[str] = [
        f"# Reading list update — {docx_path.name}",
        "",
        f"{len(entries)} entries; {sum(o['op'] == 'create' for o in ops)} papers to add, "
        f"{sum(o['op'] == 'collect' for o in ops)} to file in heading collections, "
        f"{sum(o['op'] == 'uncollect' for o in ops)} to un-file; "
        f"{len(unresolved)} unresolved.",
        "",
    ]
    if doc_changes and prev_docx:
        report += [
            f"## Changes since {prev_docx.name}",
            "",
            f"- added: {len(doc_changes['added'])}, removed: {len(doc_changes['removed'])}, "
            f"moved: {len(doc_changes['moved'])}, comments edited: {len(doc_changes['comments'])}",
            "",
        ]
        report += [f"- removed from the doc (still in Zotero): {e['clean_title'][:90]}" for e in doc_changes["removed"]]
    report += ["", "## Papers to add", ""] + [
        f"- {o['item'].get('title', '')[:90]} — {o['why'].split('(', 1)[-1].rstrip(')')}"
        for o in ops
        if o["op"] == "create"
    ]
    report += ["", "## Unresolved (check by hand)", ""] + [
        f"- {' › '.join(e['path'][-2:])}: {e['title'][:100]} {e['urls'][:1]}" for e in unresolved
    ]

    if save_state:
        state_dir.mkdir(parents=True, exist_ok=True)
        mapping_path.write_text(json.dumps(mapping, indent=1, ensure_ascii=False), encoding="utf-8")
        if docx_path.resolve().parent != state_dir.resolve():
            dest = state_dir / (time.strftime("%Y-%m-%d_") + docx_path.name)
            shutil.copy(docx_path, dest)

    return ReadingListPlan(
        docx_path=docx_path,
        entries_count=len(entries),
        already_in_zotero=already_in_zotero,
        ops=ops,
        unresolved=unresolved,
        doc_changes=doc_changes,
        previous_docx=prev_docx,
        report_lines=report,
        updated_mapping=mapping,
    )
