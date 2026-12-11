"""Automatic ACS / ISO 4 journal abbreviation engine with Crossref fallback and local cache."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from citations_handler.models import BibEntry


def normalize_journal_name(name: str) -> str:
    """Clean a raw journal/venue string for dictionary lookup."""
    s = name.replace("{", "").replace("}", "").replace("\\&", "&")
    s = s.replace("\n", " ").strip().lower()
    return " ".join(s.split())


@dataclass
class AbbreviationStats:
    abbreviated: int = 0
    already_abbreviated: int = 0
    preprints: int = 0
    api_resolved: int = 0
    unknown: dict[str, int] = field(default_factory=dict)


class JournalAbbreviator:
    """Abbreviates journal names using a curated ACS map, local cache, and optional Crossref API."""

    def __init__(
        self,
        map_path: Path,
        cache_path: Path | None = None,
        mailto: str | None = None,
        use_api: bool = True,
    ) -> None:
        self.map_path = map_path
        self.cache_path = cache_path
        self.mailto = mailto
        self.use_api = use_api

        self.curated_map: dict[str, str] = {}
        self.known_abbrevs: set[str] = set()
        self.cache: dict[str, str] = {}
        self._cache_dirty = False

        self._load_maps()

    def _load_maps(self) -> None:
        if self.map_path.exists():
            raw = json.loads(self.map_path.read_text(encoding="utf-8"))
            for k, v in raw.items():
                nk = normalize_journal_name(k)
                self.curated_map[nk] = v
                self.known_abbrevs.add(normalize_journal_name(v))

        if self.cache_path and self.cache_path.exists():
            try:
                raw_cache = json.loads(self.cache_path.read_text(encoding="utf-8"))
                self.cache = {normalize_journal_name(k): v for k, v in raw_cache.items()}
                for v in self.cache.values():
                    self.known_abbrevs.add(normalize_journal_name(v))
            except json.JSONDecodeError:
                self.cache = {}

    def save_cache(self) -> None:
        if self.cache_path and self._cache_dirty:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.cache_path.write_text(
                json.dumps(dict(sorted(self.cache.items())), indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            self._cache_dirty = False

    def _query_crossref_short_title(
        self, journal_name: str, doi: str | None = None, client: httpx.Client | None = None
    ) -> str | None:
        headers = {
            "User-Agent": (
                f"citations-handler/0.2.0 (mailto:{self.mailto})"
                if self.mailto
                else "citations-handler/0.2.0"
            )
        }
        close_client = client is None
        http = client or httpx.Client(timeout=10.0, headers=headers)
        try:
            # 1. Most accurate: look up by DOI if available
            if doi:
                resp = http.get(f"https://api.crossref.org/works/{doi}")
                if resp.status_code == 200:
                    msg = resp.json().get("message", {})
                    short_titles = msg.get("short-container-title") or []
                    if short_titles and short_titles[0].strip():
                        return short_titles[0].strip()

            # 2. Fallback: search works by container-title
            resp = http.get(
                "https://api.crossref.org/works",
                params={"query.container-title": journal_name, "rows": 3},
            )
            if resp.status_code == 200:
                items = resp.json().get("message", {}).get("items", [])
                target_norm = normalize_journal_name(journal_name)
                for item in items:
                    containers = item.get("container-title") or []
                    shorts = item.get("short-container-title") or []
                    if not shorts:
                        continue
                    for c in containers:
                        if normalize_journal_name(c) == target_norm:
                            return shorts[0].strip()
        except httpx.HTTPError:
            return None
        finally:
            if close_client:
                http.close()
        return None

    def abbreviate_name(
        self,
        raw_name: str,
        doi: str | None = None,
        client: httpx.Client | None = None,
    ) -> tuple[str, str]:
        """Return `(abbreviated_name, status)` where status is one of:
        `preprint`, `mapped`, `cached`, `api`, `already_abbreviated`, `unknown`.
        """
        norm = normalize_journal_name(raw_name)
        if not norm:
            return raw_name, "unknown"

        # Preprints with variable IDs/dates
        if "arxiv" in norm:
            return "arXiv", "preprint"
        if norm.startswith("biorxiv") or "biorxiv" in norm:
            return "bioRxiv", "preprint"
        if norm.startswith("medrxiv") or "medrxiv" in norm:
            return "medRxiv", "preprint"
        if norm.startswith("chemrxiv") or "chemrxiv" in norm:
            return "ChemRxiv", "preprint"

        # Curated map
        if norm in self.curated_map:
            return self.curated_map[norm], "mapped"

        # Local cache
        if norm in self.cache:
            return self.cache[norm], "cached"

        # Already matches a known abbreviation (e.g., "J. Chem. Inf. Model.")
        if norm in self.known_abbrevs:
            return raw_name.strip(), "already_abbreviated"

        # Single-word journal names (e.g., "Science", "Cell", "Nature") don't abbreviate
        if re.fullmatch(r"[a-zA-Z0-9\-]+", norm):
            return raw_name.strip(), "already_abbreviated"

        # Crossref API lookup
        if self.use_api:
            short = self._query_crossref_short_title(raw_name, doi=doi, client=client)
            if short:
                self.cache[norm] = short
                self.known_abbrevs.add(normalize_journal_name(short))
                self._cache_dirty = True
                return short, "api"

        return raw_name.strip(), "unknown"

    def abbreviate_entries(self, entries: list[BibEntry]) -> tuple[list[BibEntry], AbbreviationStats]:
        """Abbreviate `journal`/`journaltitle`/`booktitle` fields across entries."""
        stats = AbbreviationStats()
        result: list[BibEntry] = []

        headers = {
            "User-Agent": (
                f"citations-handler/0.2.0 (mailto:{self.mailto})"
                if self.mailto
                else "citations-handler/0.2.0"
            )
        }
        with httpx.Client(timeout=10.0, headers=headers) as client:
            for entry in entries:
                updated = entry.copy()
                vfield = updated.venue_field
                if vfield:
                    raw_venue = updated.fields[vfield]
                    abbrev, status = self.abbreviate_name(
                        raw_venue, doi=updated.doi, client=client
                    )
                    if status == "preprint":
                        updated.fields[vfield] = abbrev
                        stats.preprints += 1
                    elif status in ("mapped", "cached"):
                        updated.fields[vfield] = abbrev
                        stats.abbreviated += 1
                    elif status == "api":
                        updated.fields[vfield] = abbrev
                        stats.abbreviated += 1
                        stats.api_resolved += 1
                    elif status == "already_abbreviated":
                        stats.already_abbreviated += 1
                    else:
                        stats.unknown[raw_venue] = stats.unknown.get(raw_venue, 0) + 1
                result.append(updated)

        self.save_cache()
        return result, stats
