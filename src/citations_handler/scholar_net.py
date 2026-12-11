"""Cached, rate-limited lookups in public scholarly APIs (merged from zot_fixer/zbib/net.py).

Sources:
- Crossref (journals, IEEE/ACM proceedings, DOIs, PIIs)
- DataCite (arXiv metadata; avoids arXiv API rate limits)
- arXiv abstract pages (Journal ref / Comments / Related DOI)
- bioRxiv API (published DOI links)
- OpenReview v2 search (ICLR/NeurIPS/ICML decisions and DBLP mirror)
- Semantic Scholar batch lookup (venues)
- Optional local Zotero translation-server for publisher webpages
"""

from __future__ import annotations

import html
import json
import os
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from citations_handler.config import load_config

_lock = threading.Lock()
_host_locks: dict[str, threading.Lock] = {}
_host_last: dict[str, float] = {}

_cache_loaded = False
_cache_path: Path | None = None
_CACHE: dict[str, Any] = {}
_refresh_mode = False


def configure(cache_path: Path | None = None, refresh: bool = False) -> None:
    """Point the scholarly cache to a specific file path and optionally bypass cached hits."""
    global _cache_loaded, _cache_path, _CACHE, _refresh_mode
    with _lock:
        if cache_path != _cache_path:
            _cache_path = cache_path
            _cache_loaded = False
            _CACHE = {}
        _refresh_mode = refresh


def _get_cache_path() -> Path:
    global _cache_path
    if _cache_path is None:
        _cache_path = load_config().scholar_cache_path
    return _cache_path


def _ensure_cache_loaded() -> dict[str, Any]:
    global _cache_loaded, _CACHE
    if not _cache_loaded:
        with _lock:
            if not _cache_loaded:
                path = _get_cache_path()
                if path.exists():
                    try:
                        _CACHE = json.loads(path.read_text(encoding="utf-8"))
                    except json.JSONDecodeError:
                        _CACHE = {}
                else:
                    _CACHE = {}
                _cache_loaded = True
    return _CACHE


def save_cache() -> None:
    """Atomically persist the in-memory scholarly API cache to disk."""
    with _lock:
        if not _cache_loaded:
            return
        path = _get_cache_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(dict(_CACHE)), encoding="utf-8")
        os.replace(tmp, path)


def _user_agent() -> str:
    mailto = os.environ.get("CROSSREF_MAILTO")
    return "citations-handler/0.2.0" + (f" (mailto:{mailto})" if mailto else "")


# ----------------------------------------------------------------------------- text helpers
def norm(s: str | None) -> str:
    """Lower-case space-separated alphanumerics with accents stripped (matches zotero/apply.js)."""
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(ch for ch in s if not ("\u0300" <= ch <= "\u036f"))
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def sim(a: str | None, b: str | None) -> float:
    return SequenceMatcher(None, norm(a), norm(b)).ratio()


def family(creator: dict[str, Any] | None) -> str:
    if not creator:
        return ""
    return norm(creator.get("lastName") or creator.get("name") or "").split(" ")[-1]


# ----------------------------------------------------------------------------- cache + http
def cached(ns: str, key: str, fn: Any) -> Any:
    cache = _ensure_cache_loaded()
    k = f"{ns}::{key}"
    if _refresh_mode or cache.get(k, "ERROR") == "ERROR":
        val = fn()
        with _lock:
            cache[k] = val
    return cache[k]


def throttle(host: str, seconds: float) -> None:
    """At most one request per `seconds` to `host`, across threads."""
    with _lock:
        lock = _host_locks.setdefault(host, threading.Lock())
    with lock:
        last = _host_last.get(host, 0.0)
        wait = last + seconds - time.time()
        if wait > 0:
            time.sleep(wait)
        _host_last[host] = time.time()


def http(
    url: str,
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    tries: int = 5,
    raw: bool = False,
) -> Any:
    host = urllib.parse.urlparse(url).netloc
    delays = {"export.arxiv.org": 3.0, "arxiv.org": 3.0, "api2.openreview.net": 0.7}
    for t in range(tries):
        throttle(host, delays.get(host, 0.25))
        try:
            req = urllib.request.Request(
                url, data=data, headers={"User-Agent": _user_agent(), **(headers or {})}
            )
            with urllib.request.urlopen(req, timeout=60) as r:
                body = r.read()
                return body.decode("utf-8", "replace") if raw else json.loads(body)
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504):
                time.sleep(min(60, 3 * (2**t)))
                continue
            return None  # 400/403/404: not found
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
            time.sleep(5)
    return "ERROR"


# ----------------------------------------------------------------------------- Crossref
CR_FIELDS = "DOI,title,type,container-title,issued,published-print,volume,issue,page,author,relation,event"


def crossref_search(title: str, author: str = "") -> list[dict[str, Any]]:
    params: dict[str, Any] = {"query.bibliographic": title, "rows": 6, "select": CR_FIELDS}
    if author:
        params["query.author"] = author
    q = urllib.parse.urlencode(params)
    cache_ns = "crossref_v2" if not author else "crossref"
    r = cached(
        cache_ns,
        norm(title) + "|" + author,
        lambda: http("https://api.crossref.org/works?" + q),
    )
    return r["message"]["items"] if isinstance(r, dict) else []


def crossref_doi(doi: str) -> dict[str, Any] | None:
    r = cached(
        "crossref_doi",
        doi.lower(),
        lambda: http("https://api.crossref.org/works/" + urllib.parse.quote(doi)),
    )
    return r["message"] if isinstance(r, dict) else None


def crossref_by_pii(pii: str) -> str | None:
    r = cached(
        "pii",
        pii,
        lambda: http(
            "https://api.crossref.org/works?"
            + urllib.parse.urlencode({"filter": f"alternative-id:{pii}", "rows": 1})
        ),
    )
    items = r["message"]["items"] if isinstance(r, dict) else []
    return items[0]["DOI"] if items else None


# ----------------------------------------------------------------------------- arXiv (DataCite + abstract page)
def datacite_arxiv(arxiv_id: str | None = None, title: str | None = None) -> dict[str, Any] | None:
    """arXiv records registered at DataCite (10.48550/arXiv.<id>): by id or best title match."""
    if arxiv_id:
        r = cached(
            "datacite",
            arxiv_id,
            lambda: http(f"https://api.datacite.org/dois/10.48550/arXiv.{arxiv_id}"),
        )
        recs = [r["data"]] if isinstance(r, dict) and r.get("data") else []
    elif title:
        q = urllib.parse.urlencode(
            {
                "query": "titles.title:(" + " ".join(norm(title).split()[:14]) + ")",
                "client-id": "arxiv.content",
                "page[size]": 8,
            }
        )
        r = cached("datacite_title", norm(title), lambda: http("https://api.datacite.org/dois?" + q))
        recs = [
            x
            for x in (r.get("data", []) if isinstance(r, dict) else [])
            if sim(x["attributes"]["titles"][0]["title"], title) > 0.93
        ]
    else:
        return None
    if not recs:
        return None
    a = recs[0]["attributes"]
    sub = sorted(d["date"] for d in a.get("dates", []) if d.get("dateType") == "Submitted")
    creators = []
    for c in a.get("creators", []):
        if c.get("familyName"):
            creators.append(
                {"creatorType": "author", "lastName": c["familyName"], "firstName": c.get("givenName", "")}
            )
        elif c.get("name"):
            creators.append({"creatorType": "author", "name": c["name"]})
    aid = re.sub(r"^10\.48550/arxiv\.", "", recs[0]["id"], flags=re.I)
    abstract = (
        next(
            (d.get("description") for d in a.get("descriptions", []) if d.get("descriptionType") == "Abstract"),
            "",
        )
        or ""
    )
    first_date = (sub[0] if sub else str(a.get("publicationYear")))[:10]
    latest_date = (sub[-1] if sub else str(a.get("publicationYear")))[:10]
    return {
        "id": aid,
        "first": first_date,
        "latest": latest_date,
        "item": {
            "itemType": "preprint",
            "title": re.sub(r"\s+", " ", a["titles"][0]["title"]).strip(),
            "creators": creators,
            "date": first_date,
            "repository": "arXiv",
            "archiveID": f"arXiv:{aid}",
            "url": f"https://arxiv.org/abs/{aid}",
            "abstractNote": abstract.strip(),
        },
    }


def arxiv_page(aid: str) -> dict[str, Any] | str | None:
    """Journal ref, Comments, and Related DOI from the arXiv abstract page."""
    def go() -> Any:
        page = http(
            f"https://arxiv.org/abs/{aid}",
            headers={"User-Agent": "Mozilla/5.0 (citations-handler)"},
            raw=True,
        )
        if not isinstance(page, str):
            return page

        def cell(cls: str) -> str:
            m = re.search(rf'class="tablecell {cls}[^"]*">(.*?)</td>', page, re.S)
            return html.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip() if m else ""

        doi = re.search(r'Related DOI:.*?(10\.\d{4,9}/[^\s"<]+)', page, re.S)
        return {"jref": cell("jref"), "comments": cell("comments"), "related_doi": doi.group(1) if doi else None}

    return cached("arxivpage", aid, go)


# ----------------------------------------------------------------------------- bioRxiv / OpenReview / S2 / TS
def biorxiv_published(doi: str) -> str | None:
    def go() -> Any:
        r = http(f"https://api.biorxiv.org/details/biorxiv/{doi}")
        pubs = (
            [c.get("published") for c in (r or {}).get("collection", []) if c.get("published") not in (None, "NA")]
            if isinstance(r, dict)
            else []
        )
        return pubs[-1] if pubs else None

    return cached("biorxiv", doi.lower(), go)


def openreview_search(title: str) -> list[dict[str, Any]]:
    """OpenReview notes (incl. its DBLP mirror) with a title close to `title`."""
    def go() -> Any:
        r = http(
            "https://api2.openreview.net/notes/search?"
            + urllib.parse.urlencode({"term": title, "type": "terms", "content": "title", "limit": 10})
        )
        if not isinstance(r, dict):
            return r
        out = []
        for n in r.get("notes", []):
            c = n.get("content", {})
            g = lambda x: x.get("value") if isinstance(x, dict) else x
            out.append(
                {
                    "forum": n.get("forum"),
                    "title": g(c.get("title")),
                    "venue": g(c.get("venue")),
                    "venueid": g(c.get("venueid")),
                    "authors": [a["fullname"] if isinstance(a, dict) else a for a in (g(c.get("authors")) or [])],
                    "date": n.get("pdate") or n.get("cdate"),
                }
            )
        return out

    hits = cached("openreview", norm(title), go)
    return [h for h in hits if h.get("title") and sim(h["title"], title) > 0.93] if isinstance(hits, list) else []


def semantic_scholar(ids: list[str]) -> dict[str, Any]:
    """Batch lookup ('ARXIV:<id>' / 'DOI:<doi>') -> {id: record}."""
    cache = _ensure_cache_loaded()
    todo = [i for i in ids if cache.get(f"s2::{i}", "ERROR") == "ERROR"]
    hdr = {
        "Content-Type": "application/json",
        **({"x-api-key": os.environ["S2_API_KEY"]} if os.environ.get("S2_API_KEY") else {}),
    }
    for k in range(0, len(todo), 400):
        chunk = todo[k : k + 400]
        r = http(
            "https://api.semanticscholar.org/graph/v1/paper/batch?fields=title,venue,year,journal,externalIds",
            data=json.dumps({"ids": chunk}).encode(),
            headers=hdr,
            tries=6,
        )
        with _lock:
            for i, x in zip(chunk, r if isinstance(r, list) else ["ERROR"] * len(chunk)):
                cache[f"s2::{i}"] = x
    return {i: cache.get(f"s2::{i}") for i in ids}


def translation_server(endpoint: str, body: str) -> list[dict[str, Any]]:
    """Optional local Zotero translation-server ('search' or 'web'). Returns [] if not running."""
    ts_url = os.environ.get("TRANSLATION_SERVER", "http://127.0.0.1:1969")

    def go() -> Any:
        try:
            req = urllib.request.Request(
                f"{ts_url}/{endpoint}", data=body.encode(), headers={"Content-Type": "text/plain"}
            )
            with urllib.request.urlopen(req, timeout=30) as r:
                items = json.load(r)
        except urllib.error.HTTPError:
            return None
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            return "ERROR"
        bad = r"verifying your browser|just a moment|access denied|page not found|sign in|log in"
        return (
            [
                i
                for i in items
                if isinstance(i, dict)
                and i.get("title")
                and i.get("itemType") != "webpage"
                and not re.search(bad, i["title"], re.I)
            ]
            if isinstance(items, list)
            else None
        )

    r = cached("ts_" + endpoint, body, go)
    return r if isinstance(r, list) else []
