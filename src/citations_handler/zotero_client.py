"""Zotero Web API v3 client with incremental caching, collection trees, op execution, and undo."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from pyzotero import zotero

from citations_handler.config import AppConfig
from citations_handler.models import (
    BibEntry,
    extract_pinned_citekey,
    normalize_doi,
    set_pinned_citekey,
)
from citations_handler.rules import arxiv_ids
from citations_handler.scholar_net import family, norm

# Map Zotero itemType <-> BibTeX entry_type
ZOTERO_TO_BIB_TYPE = {
    "journalArticle": "article",
    "conferencePaper": "inproceedings",
    "book": "book",
    "bookSection": "incollection",
    "thesis": "phdthesis",
    "preprint": "article",
    "report": "techreport",
    "webpage": "misc",
    "manuscript": "unpublished",
}

BIB_TO_ZOTERO_TYPE = {
    "article": "journalArticle",
    "inproceedings": "conferencePaper",
    "proceedings": "conferencePaper",
    "book": "book",
    "incollection": "bookSection",
    "inbook": "bookSection",
    "phdthesis": "thesis",
    "mastersthesis": "thesis",
    "techreport": "report",
    "unpublished": "manuscript",
    "misc": "journalArticle",
}

SKIP_ZOTERO_TYPES = frozenset({"attachment", "note", "annotation"})


def _zotero_creators_to_bibtex(creators: list[dict[str, Any]]) -> str:
    authors: list[str] = []
    for c in creators:
        if c.get("creatorType") not in ("author", None):
            continue
        last = (c.get("lastName") or "").strip()
        first = (c.get("firstName") or "").strip()
        name = (c.get("name") or "").strip()
        if last and first:
            authors.append(f"{last}, {first}")
        elif last:
            authors.append(f"{{{last}}}" if last.lower() == "others" else last)
        elif name:
            authors.append(f"{{{name}}}")
    return " and ".join(authors)


def _bibtex_authors_to_zotero_creators(author_str: str) -> list[dict[str, str]]:
    creators: list[dict[str, str]] = []
    if not author_str:
        return creators
    for raw in re.split(r"\s+and\s+", author_str, flags=re.IGNORECASE):
        token = raw.strip()
        if not token:
            continue
        if token.startswith("{") and token.endswith("}") and "," not in token:
            creators.append({"creatorType": "author", "name": token[1:-1].strip()})
            continue
        clean = token.replace("{", "").replace("}", "").strip()
        if "," in clean:
            last, first = [p.strip() for p in clean.split(",", 1)]
            creators.append({"creatorType": "author", "firstName": first, "lastName": last})
        else:
            parts = clean.split()
            if len(parts) >= 2:
                creators.append(
                    {"creatorType": "author", "firstName": " ".join(parts[:-1]), "lastName": parts[-1]}
                )
            else:
                creators.append({"creatorType": "author", "name": clean})
    return creators


def default_citekey_from_zotero(data: dict[str, Any]) -> str:
    """Return pinned Better BibTeX key if present, else generate `surname_word_year`."""
    pinned = extract_pinned_citekey(data.get("extra"))
    if pinned:
        return pinned

    creators = data.get("creators") or []
    surname = "unknown"
    for c in creators:
        if c.get("creatorType") == "author":
            surname = (c.get("lastName") or c.get("name") or "unknown").lower()
            break
    surname = re.sub(r"[^a-z0-9]", "", surname) or "unknown"

    year_m = re.search(r"\b(19|20)\d{2}\b", data.get("date") or "")
    year = year_m.group(0) if year_m else "nd"

    title_words = re.findall(r"[a-zA-Z0-9]+", (data.get("title") or "").lower())
    stop = {"a", "an", "the", "of", "in", "on", "for", "to", "with", "and", "by", "from"}
    first_word = next((w for w in title_words if w not in stop), "ref")
    return f"{surname}_{first_word}_{year}"


def zotero_item_to_bib_entry(item: dict[str, Any]) -> BibEntry | None:
    """Convert a raw Zotero Web API item JSON dict (or raw `data` dict) to a `BibEntry`."""
    data = item.get("data", item)
    item_type = data.get("itemType", "")
    if item_type in SKIP_ZOTERO_TYPES or not item_type or data.get("deleted"):
        return None

    bib_type = ZOTERO_TO_BIB_TYPE.get(item_type, "misc")
    fields: dict[str, str] = {}

    if data.get("title"):
        fields["title"] = data["title"].strip()

    author = _zotero_creators_to_bibtex(data.get("creators") or [])
    if author:
        fields["author"] = author

    if item_type == "conferencePaper":
        venue = data.get("proceedingsTitle") or data.get("conferenceName") or data.get("publicationTitle")
        if venue:
            fields["booktitle"] = venue.strip()
    elif item_type == "bookSection":
        if data.get("bookTitle"):
            fields["booktitle"] = data["bookTitle"].strip()
    elif item_type == "preprint":
        venue = data.get("repository") or data.get("publicationTitle")
        if venue:
            fields["journal"] = venue.strip()
    else:
        if data.get("publicationTitle"):
            fields["journal"] = data["publicationTitle"].strip()

    for zf, bf in (
        ("volume", "volume"),
        ("issue", "number"),
        ("pages", "pages"),
        ("publisher", "publisher"),
        ("url", "url"),
    ):
        val = (data.get(zf) or "").strip()
        if val:
            if bf == "pages":
                val = re.sub(r"(?<!-)-(?!-)", "--", val)
            fields[bf] = val

    doi = normalize_doi(data.get("DOI"))
    if doi:
        fields["doi"] = doi

    date_str = (data.get("date") or "").strip()
    year_m = re.search(r"\b(19|20)\d{2}\b", date_str)
    if year_m:
        fields["year"] = year_m.group(0)

    archive_id = (data.get("archiveID") or "").strip()
    if archive_id and "arxiv" in archive_id.lower():
        fields["eprint"] = re.sub(r"^arxiv:\s*", "", archive_id, flags=re.IGNORECASE)
        fields["archiveprefix"] = "arXiv"

    tags = [t["tag"] for t in (data.get("tags") or []) if t.get("tag")]

    return BibEntry(
        key=default_citekey_from_zotero(data),
        entry_type=bib_type,
        fields=fields,
        zotero_key=item.get("key") or data.get("key"),
        zotero_version=item.get("version") or data.get("version"),
        zotero_extra=data.get("extra") or "",
        collections=list(data.get("collections") or []),
        tags=tags,
    )


def bib_entry_to_zotero_payload(
    entry: BibEntry,
    template: dict[str, Any],
    collection_keys: list[str] | None = None,
    tags: list[str] | None = None,
    pin_citekey: bool = True,
) -> dict[str, Any]:
    """Populate a Zotero item template dict from a `BibEntry`."""
    payload = dict(template)
    payload["title"] = entry.title.replace("{", "").replace("}", "")
    payload["creators"] = _bibtex_authors_to_zotero_creators(entry.author)

    if "publicationTitle" in payload and entry.fields.get("journal"):
        payload["publicationTitle"] = entry.fields["journal"].replace("{", "").replace("}", "")
    elif "proceedingsTitle" in payload and entry.fields.get("booktitle"):
        payload["proceedingsTitle"] = entry.fields["booktitle"].replace("{", "").replace("}", "")
    elif "bookTitle" in payload and entry.fields.get("booktitle"):
        payload["bookTitle"] = entry.fields["booktitle"].replace("{", "").replace("}", "")

    for bf, zf in (
        ("volume", "volume"),
        ("number", "issue"),
        ("pages", "pages"),
        ("year", "date"),
        ("publisher", "publisher"),
        ("url", "url"),
    ):
        if zf in payload and entry.fields.get(bf):
            val = entry.fields[bf]
            if bf == "pages":
                val = val.replace("--", "-")
            payload[zf] = val

    if "DOI" in payload and entry.doi:
        payload["DOI"] = entry.doi

    extra = entry.zotero_extra or ""
    if pin_citekey and entry.key:
        extra = set_pinned_citekey(extra, entry.key)
    if "extra" in payload:
        payload["extra"] = extra

    if collection_keys:
        payload["collections"] = list(collection_keys)
    if tags:
        payload["tags"] = [{"tag": t} for t in tags]

    return payload


class ZoteroLibraryView:
    """Indexed view over Zotero item `data` dicts and collection hierarchy (compatible with readinglist & rules)."""

    def __init__(self, raw_items: dict[str, Any], raw_collections: dict[str, Any]) -> None:
        self.items: list[dict[str, Any]] = []
        for it in raw_items.values():
            data = it.get("data", it)
            if data.get("itemType") in SKIP_ZOTERO_TYPES or not data.get("itemType") or data.get("deleted"):
                continue
            self.items.append(data)

        self.by_key: dict[str, dict[str, Any]] = {i["key"]: i for i in self.items if i.get("key")}
        self.collections: dict[str, dict[str, Any]] = {}
        for ck, col in raw_collections.items():
            if isinstance(col, dict):
                cdata = col.get("data", col)
                self.collections[ck] = {
                    "key": cdata.get("key", ck),
                    "name": cdata.get("name", ""),
                    "parentCollection": cdata.get("parentCollection") or False,
                }
            else:
                self.collections[ck] = {"key": ck, "name": str(col), "parentCollection": False}

        self.by_doi: dict[str, str] = {}
        self.by_arxiv: dict[str, str] = {}
        self.by_title: dict[str, list[str]] = {}
        for i in self.items:
            if i.get("DOI"):
                self.by_doi[i["DOI"].strip().lower()] = i["key"]
            for a in arxiv_ids(i):
                self.by_arxiv[a] = i["key"]
            self.by_title.setdefault(norm(i.get("title")), []).append(i["key"])

    def collection_path(self, col_key: str) -> list[str]:
        path: list[str] = []
        seen: set[str] = set()
        c = self.collections.get(col_key)
        while c and c["key"] not in seen:
            seen.add(c["key"])
            path.insert(0, c["name"])
            parent = c.get("parentCollection")
            c = self.collections.get(parent) if isinstance(parent, str) and parent else None
        return path

    def find_collection_keys(self, query: str) -> set[str]:
        """Find collection key(s) matching a key, exact name, or `'a > b'` / `'a / b'` path (including descendants)."""
        q_clean = query.strip()
        if q_clean in self.collections:
            root_keys = {q_clean}
        else:
            q_parts = [p.strip().lower() for p in re.split(r"[›>/]", q_clean) if p.strip()]
            root_keys = set()
            for ck, col in self.collections.items():
                path_lower = [p.lower() for p in self.collection_path(ck)]
                if len(q_parts) == 1 and col["name"].lower() == q_parts[0]:
                    root_keys.add(ck)
                elif len(q_parts) > 1 and path_lower[-len(q_parts) :] == q_parts:
                    root_keys.add(ck)

        # Include descendant collections
        all_keys = set(root_keys)
        changed = True
        while changed:
            changed = False
            for ck, col in self.collections.items():
                if ck not in all_keys and col.get("parentCollection") in all_keys:
                    all_keys.add(ck)
                    changed = True
        return all_keys

    def items_in_collection(self, query: str) -> list[BibEntry]:
        col_keys = self.find_collection_keys(query)
        if not col_keys:
            return []
        out: list[BibEntry] = []
        for data in self.items:
            if set(data.get("collections") or []) & col_keys:
                entry = zotero_item_to_bib_entry(data)
                if entry is not None:
                    out.append(entry)
        return out

    def find(self, item: dict[str, Any]) -> str | None:
        """Return Zotero key of the library item matching `item` (DOI, arXiv ID, or title + author)."""
        doi = (item.get("DOI") or "").strip().lower()
        if doi and doi in self.by_doi:
            return self.by_doi[doi]
        for a in arxiv_ids(item):
            if a in self.by_arxiv:
                return self.by_arxiv[a]
        t = norm(item.get("title"))
        fam = family((item.get("creators") or [None])[0])
        if t in self.by_title and len(self.by_title[t]) == 1:
            return self.by_title[t][0]
        best: tuple[float, str] | None = None
        for other in self.items:
            ot = norm(other.get("title"))
            if abs(len(ot) - len(t)) > 40:
                continue
            s = SequenceMatcher(None, t, ot).ratio()
            if s >= 0.9 and (not fam or fam == family((other.get("creators") or [None])[0])):
                if not best or s > best[0]:
                    best = (s, other["key"])
        return best[1] if best else None


def write_change_plan(
    out_dir: Path, name: str, ops: list[dict[str, Any]], report_lines: list[str]
) -> tuple[Path, Path]:
    """Write `out/<name>_<stamp>.json` (compatible with Web API & `apply.js`) and `.md` report."""
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y-%m-%d_%H%M")
    json_path = out_dir / f"{name}_{stamp}.json"
    md_path = out_dir / f"{name}_{stamp}.md"
    serializable_ops = [{k: v for k, v in op.items() if not k.startswith("_")} for op in ops]
    json_path.write_text(json.dumps(serializable_ops, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    md_path.write_text("\n".join(report_lines) + "\n", encoding="utf-8")
    return json_path, md_path


@dataclass
class SyncSummary:
    total_items: int
    reference_items: int
    library_version: int
    updated_count: int
    deleted_count: int
    from_cache: bool


class ZoteroClient:
    """High-level wrapper around Zotero Web API v3 with local incremental caching, op apply, and undo."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        if not config.has_zotero_credentials:
            raise RuntimeError(
                "Zotero Web API credentials not configured. "
                "Set ZOTERO_USER_ID and ZOTERO_API_KEY in `.env` (see `.env.example`)."
            )
        self.zot = zotero.Zotero(
            config.zotero_user_id,
            config.zotero_library_type,
            config.zotero_api_key,
        )
        self._templates: dict[str, dict[str, Any]] = {}

    def _template(self, item_type: str) -> dict[str, Any]:
        if item_type not in self._templates:
            self._templates[item_type] = self.zot.item_template(item_type)
        return dict(self._templates[item_type])

    def _load_cache(self) -> dict[str, Any]:
        if not self.config.zotero_cache_path.exists():
            return {"version": 0, "items": {}, "collections": {}}
        try:
            return json.loads(self.config.zotero_cache_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {"version": 0, "items": {}, "collections": {}}

    def _save_cache(self, cache: dict[str, Any]) -> None:
        self.config.ensure_dirs()
        self.config.zotero_cache_path.write_text(
            json.dumps(cache, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    @staticmethod
    def _normalize_collections_map(raw_cols: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for c in raw_cols:
            if not c.get("key"):
                continue
            d = c.get("data", {})
            out[c["key"]] = {
                "key": c["key"],
                "name": d.get("name", ""),
                "parentCollection": d.get("parentCollection") or False,
            }
        return out

    @staticmethod
    def _collections_need_upgrade(cols: dict[str, Any]) -> bool:
        return bool(cols) and any(not isinstance(v, dict) for v in cols.values())

    def pull(self, force_full: bool = False) -> tuple[list[BibEntry], SyncSummary]:
        """Pull Zotero library (incrementally using cached library version unless `force_full`)."""
        cache = {"version": 0, "items": {}, "collections": {}} if force_full else self._load_cache()
        local_version = int(cache.get("version", 0))
        remote_version = int(self.zot.last_modified_version())

        updated_count = 0
        deleted_count = 0

        if local_version == 0 or force_full:
            raw_items = self.zot.everything(self.zot.top())
            items_map = {it["key"]: it for it in raw_items if it.get("key")}
            raw_cols = self.zot.everything(self.zot.collections())
            updated_count = len(items_map)
            cache = {
                "version": remote_version,
                "items": items_map,
                "collections": self._normalize_collections_map(raw_cols),
            }
            self._save_cache(cache)
            from_cache = False
        elif remote_version > local_version or self._collections_need_upgrade(cache.get("collections", {})):
            if remote_version > local_version:
                changed_items = self.zot.everything(self.zot.top(since=local_version))
                for it in changed_items:
                    if it.get("key"):
                        cache["items"][it["key"]] = it
                        updated_count += 1
                deleted = self.zot.deleted(since=local_version)
                for key in deleted.get("items", []):
                    if key in cache["items"]:
                        del cache["items"][key]
                        deleted_count += 1
                cache["version"] = remote_version
            raw_cols = self.zot.everything(self.zot.collections())
            cache["collections"] = self._normalize_collections_map(raw_cols)
            self._save_cache(cache)
            from_cache = False
        else:
            from_cache = True

        entries = self._entries_from_cache_dict(cache)
        summary = SyncSummary(
            total_items=len(cache["items"]),
            reference_items=len(entries),
            library_version=int(cache["version"]),
            updated_count=updated_count,
            deleted_count=deleted_count,
            from_cache=from_cache,
        )
        return entries, summary

    def load_cached_entries(self) -> list[BibEntry]:
        cache = self._load_cache()
        return self._entries_from_cache_dict(cache)

    def load_library_view(self) -> ZoteroLibraryView:
        """Return a `ZoteroLibraryView` over the cached library."""
        cache = self._load_cache()
        return ZoteroLibraryView(cache.get("items", {}), cache.get("collections", {}))

    def resolve_collection_key(self, name_or_key: str) -> str | None:
        view = self.load_library_view()
        if name_or_key in view.collections:
            return name_or_key
        for ck, col in view.collections.items():
            if col["name"].lower() == name_or_key.lower():
                return ck
        return None

    def ensure_collection_path(
        self,
        path: list[str],
        collections_state: dict[str, dict[str, Any]],
        undo: list[dict[str, Any]],
    ) -> str:
        """Find or create a nested collection path (`['references', 'Reading list', ...]`) via Web API."""
        parent_key: str | bool = False
        for seg in path:
            match_key = None
            for ck, col in collections_state.items():
                col_parent = col.get("parentCollection") or False
                if col["name"] == seg and col_parent == parent_key:
                    match_key = ck
                    break
            if match_key is None:
                payload: dict[str, Any] = {"name": seg}
                if isinstance(parent_key, str):
                    payload["parentCollection"] = parent_key
                resp = self.zot.create_collection([payload])
                created = next(iter((resp.get("successful") or {}).values()), None)
                if not created:
                    raise RuntimeError(f"Failed to create Zotero collection '{seg}': {resp}")
                match_key = created["key"]
                collections_state[match_key] = {
                    "key": match_key,
                    "name": seg,
                    "parentCollection": parent_key,
                }
                undo.append({"op": "createdCollection", "key": match_key, "name": seg})
            parent_key = match_key
        assert isinstance(parent_key, str)
        return parent_key

    def _build_valid_item_data(self, item_type: str, fields: dict[str, Any], base_data: dict[str, Any] | None = None) -> dict[str, Any]:
        """Build a schema-valid Zotero item `data` payload for `item_type`."""
        tmpl = self._template(item_type)
        out = dict(tmpl)
        if base_data:
            for k in (
                "key",
                "version",
                "title",
                "creators",
                "abstractNote",
                "date",
                "DOI",
                "url",
                "accessDate",
                "extra",
                "tags",
                "collections",
                "relations",
            ):
                if k in base_data and (k in out or k in ("key", "version")):
                    out[k] = base_data[k]
            # Carry over any other fields that remain valid in the target schema
            for k, v in base_data.items():
                if k in out and k not in ("itemType",) and not out.get(k):
                    out[k] = v

        for k, v in fields.items():
            if k == "itemType":
                continue
            if k in out:
                out[k] = v
        out["itemType"] = item_type
        return out

    def apply_ops(
        self,
        ops: list[dict[str, Any]],
        dry_run: bool = False,
        pin_new_citekeys: bool = True,
    ) -> tuple[dict[str, int], list[str], list[dict[str, Any]], dict[str, str]]:
        """Apply `create`/`update`/`collect`/`uncollect`/`trash` ops directly via Zotero Web API.

        Returns `(stats, log_lines, undo_ops, created_entry_map)` where `created_entry_map` maps
        optional `_entry_id` -> new Zotero item key.
        """
        view = self.load_library_view()
        cols_state = {k: dict(v) for k, v in view.collections.items()}
        stats: dict[str, int] = {}
        log: list[str] = []
        undo: list[dict[str, Any]] = []
        created_entry_map: dict[str, str] = {}

        def inc(k: str) -> None:
            stats[k] = stats.get(k, 0) + 1

        for op in ops:
            kind = op.get("op")
            try:
                if kind == "create":
                    item_spec = dict(op["item"])
                    item_type = item_spec.get("itemType", "journalArticle")
                    col_paths = op.get("collections") or []
                    log.append(
                        f'CREATE {item_type} "{(item_spec.get("title") or "")[:80]}" '
                        f'in {" | ".join(" > ".join(p) for p in col_paths)}'
                    )
                    inc("create")
                    if dry_run:
                        continue
                    col_keys = [self.ensure_collection_path(p, cols_state, undo) for p in col_paths]
                    payload = self._build_valid_item_data(item_type, item_spec)
                    payload["collections"] = list(dict.fromkeys(col_keys))
                    if pin_new_citekeys and not extract_pinned_citekey(payload.get("extra")):
                        payload["extra"] = set_pinned_citekey(
                            payload.get("extra"), default_citekey_from_zotero(payload)
                        )
                    resp = self.zot.create_items([payload])
                    created = next(iter((resp.get("successful") or {}).values()), None)
                    if not created:
                        inc("errors")
                        log.append(f"  ERROR creating item: {resp.get('failed')}")
                        continue
                    new_key = created["key"]
                    undo.append({"op": "created", "key": new_key})
                    if op.get("_entry_id"):
                        created_entry_map[op["_entry_id"]] = new_key

                elif kind == "update":
                    key = op["key"]
                    fields = dict(op.get("fields") or {})
                    if dry_run:
                        cur = view.by_key.get(key)
                        title = (cur.get("title") if cur else "")[:70]
                        inc("update")
                        log.append(f'UPDATE {key} "{title}" ({op.get("why", "")}): {list(fields.keys())}')
                        continue
                    raw = self.zot.item(key)
                    before = dict(raw["data"])
                    target_type = fields.get("itemType") or before["itemType"]
                    if target_type != before["itemType"]:
                        new_data = self._build_valid_item_data(target_type, fields, base_data=before)
                    else:
                        new_data = dict(before)
                        for fk, fv in fields.items():
                            if fk in new_data:
                                new_data[fk] = fv
                    if new_data == before:
                        inc("unchanged")
                        continue
                    raw["data"] = new_data
                    self.zot.update_item(raw)
                    inc("update")
                    log.append(f'UPDATED {key} "{before.get("title", "")[:70]}" ({list(fields.keys())})')
                    undo.append({"op": "updated", "key": key, "before": before})

                elif kind in ("collect", "uncollect"):
                    key = op["key"]
                    path = op["path"]
                    inc(kind)
                    log.append(f'{kind.upper()} {key} {" > ".join(path)}')
                    if dry_run:
                        continue
                    col_key = self.ensure_collection_path(path, cols_state, undo)
                    raw = self.zot.item(key)
                    cur_cols = list(raw["data"].get("collections") or [])
                    if kind == "collect":
                        if col_key not in cur_cols:
                            cur_cols.append(col_key)
                            raw["data"]["collections"] = cur_cols
                            self.zot.update_item(raw)
                            undo.append({"op": "collect", "key": key, "collection": col_key})
                    else:
                        if col_key in cur_cols:
                            cur_cols.remove(col_key)
                            raw["data"]["collections"] = cur_cols
                            self.zot.update_item(raw)
                            undo.append({"op": "uncollect", "key": key, "collection": col_key})

                elif kind == "trash":
                    key = op["key"]
                    inc("trash")
                    log.append(f"TRASH {key}")
                    if dry_run:
                        continue
                    raw = self.zot.item(key)
                    raw["data"]["deleted"] = 1
                    self.zot.update_item(raw)
                    undo.append({"op": "trashed", "key": key})
            except Exception as exc:
                inc("errors")
                log.append(f"ERROR on {kind} {op.get('key', '')}: {exc}")

        return stats, log, undo, created_entry_map

    def revert_undo(self, undo_ops: list[dict[str, Any]]) -> tuple[int, list[str]]:
        """Revert a list of undo operations recorded by `apply_ops` via Zotero Web API."""
        reverted = 0
        errors: list[str] = []
        for u in reversed(undo_ops):
            op = u.get("op")
            try:
                if op == "createdCollection":
                    col = self.zot.collection(u["key"])
                    self.zot.delete_collection(col)
                    reverted += 1
                elif op == "created":
                    raw = self.zot.item(u["key"])
                    self.zot.delete_item(raw)
                    reverted += 1
                elif op == "trashed":
                    raw = self.zot.item(u["key"])
                    raw["data"]["deleted"] = 0
                    self.zot.update_item(raw)
                    reverted += 1
                elif op == "collect":
                    raw = self.zot.item(u["key"])
                    cols = [c for c in raw["data"].get("collections", []) if c != u["collection"]]
                    raw["data"]["collections"] = cols
                    self.zot.update_item(raw)
                    reverted += 1
                elif op == "uncollect":
                    raw = self.zot.item(u["key"])
                    cols = list(raw["data"].get("collections", []))
                    if u["collection"] not in cols:
                        cols.append(u["collection"])
                    raw["data"]["collections"] = cols
                    self.zot.update_item(raw)
                    reverted += 1
                elif op == "updated":
                    raw = self.zot.item(u["key"])
                    restored = dict(u["before"])
                    restored["key"] = raw["data"]["key"]
                    restored["version"] = raw["data"]["version"]
                    raw["data"] = restored
                    self.zot.update_item(raw)
                    reverted += 1
            except Exception as exc:
                errors.append(f"{op} {u.get('key')}: {exc}")
        return reverted, errors

    def create_entries(
        self,
        entries: list[BibEntry],
        collection_key: str | None = None,
        tags: list[str] | None = None,
        pin_citekey: bool = True,
    ) -> dict[str, Any]:
        """Push new `BibEntry` objects into Zotero (in batches of 50)."""
        payloads: list[dict[str, Any]] = []
        col_keys = [collection_key] if collection_key else None

        for entry in entries:
            ztype = BIB_TO_ZOTERO_TYPE.get(entry.entry_type.lower(), "journalArticle")
            payloads.append(
                bib_entry_to_zotero_payload(
                    entry,
                    self._template(ztype),
                    collection_keys=col_keys,
                    tags=tags,
                    pin_citekey=pin_citekey,
                )
            )

        results: dict[str, Any] = {"successful": {}, "failed": {}, "unchanged": {}}
        for i in range(0, len(payloads), 50):
            batch = payloads[i : i + 50]
            resp = self.zot.create_items(batch)
            for bucket in ("successful", "failed", "unchanged"):
                if isinstance(resp, dict) and bucket in resp:
                    results[bucket].update(resp[bucket])
        return results

    def update_entry_fields(
        self,
        zotero_key: str,
        enriched: BibEntry,
        pin_citekey: str | None = None,
    ) -> bool:
        """Update an existing Zotero item in-place with enriched metadata and/or pinned citekey."""
        raw = self.zot.item(zotero_key)
        data = raw["data"]
        changed = False

        if data.get("itemType") == "preprint" and not enriched.is_preprint and enriched.fields.get("journal"):
            raw["data"] = self._build_valid_item_data("journalArticle", {}, base_data=data)
            data = raw["data"]
            changed = True

        field_map = {
            "journal": "publicationTitle",
            "volume": "volume",
            "number": "issue",
            "pages": "pages",
            "year": "date",
            "publisher": "publisher",
            "doi": "DOI",
        }
        is_journal = data.get("itemType") == "journalArticle"
        for bf, zf in field_map.items():
            if bf in enriched.fields and (zf in data or is_journal):
                new_val = enriched.fields[bf]
                if bf == "pages":
                    new_val = new_val.replace("--", "-")
                if data.get(zf) != new_val:
                    data[zf] = new_val
                    changed = True

        if enriched.author and not enriched.has_truncated_authors:
            current_authors = _zotero_creators_to_bibtex(data.get("creators") or [])
            if re.search(r"\band\s+\{?others\}?\b", current_authors, re.IGNORECASE):
                data["creators"] = _bibtex_authors_to_zotero_creators(enriched.author)
                changed = True

        if pin_citekey:
            new_extra = set_pinned_citekey(data.get("extra"), pin_citekey)
            if new_extra != (data.get("extra") or ""):
                data["extra"] = new_extra
                changed = True

        if not changed:
            return False

        self.zot.update_item(raw)
        return True

    @staticmethod
    def _entries_from_cache_dict(cache: dict[str, Any]) -> list[BibEntry]:
        entries: list[BibEntry] = []
        for item in cache.get("items", {}).values():
            parsed = zotero_item_to_bib_entry(item)
            if parsed is not None:
                entries.append(parsed)
        return entries
