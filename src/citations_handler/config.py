"""Configuration and paths for citations_handler."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


def find_repo_root() -> Path:
    """Locate the repository root (directory containing pyproject.toml) or fall back to CWD."""
    here = Path(__file__).resolve()
    for parent in [here.parent, *here.parents]:
        if (parent / "pyproject.toml").exists():
            return parent
    return Path.cwd()


@dataclass
class AppConfig:
    repo_root: Path
    cache_dir: Path
    data_dir: Path
    state_dir: Path
    out_dir: Path
    zotero_user_id: str | None
    zotero_api_key: str | None
    zotero_library_type: str
    zotero_default_collection: str | None
    zotero_root_collection: str
    zotero_reading_list_collection: str
    reading_list_doc_id: str | None
    crossref_mailto: str | None
    s2_api_key: str | None
    translation_server: str

    @property
    def zotero_cache_path(self) -> Path:
        return self.cache_dir / "zotero_library.json"

    @property
    def journal_cache_path(self) -> Path:
        return self.cache_dir / "journal_cache.json"

    @property
    def journal_map_path(self) -> Path:
        return self.data_dir / "journal_abbreviations.json"

    @property
    def scholar_cache_path(self) -> Path:
        return self.state_dir / "cache.json"

    @property
    def readinglist_state_dir(self) -> Path:
        return self.state_dir / "readinglist"

    @property
    def readinglist_mapping_path(self) -> Path:
        return self.readinglist_state_dir / "mapping.json"

    @property
    def has_zotero_credentials(self) -> bool:
        return bool(self.zotero_user_id and self.zotero_api_key)

    def ensure_dirs(self) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.readinglist_state_dir.mkdir(parents=True, exist_ok=True)
        self.out_dir.mkdir(parents=True, exist_ok=True)


def load_config(env_file: Path | None = None) -> AppConfig:
    """Load configuration from `.env` (CWD and repo root) and environment variables."""
    repo_root = find_repo_root()
    if env_file and env_file.exists():
        load_dotenv(env_file, override=False)
    else:
        for candidate in (Path.cwd() / ".env", repo_root / ".env"):
            if candidate.exists():
                load_dotenv(candidate, override=False)

    cache_dir = Path(os.getenv("CITATIONS_CACHE_DIR", str(repo_root / ".cache")))
    data_dir = repo_root / "data"
    state_dir = Path(os.getenv("CITATIONS_STATE_DIR", str(repo_root / "state")))
    out_dir = Path(os.getenv("CITATIONS_OUT_DIR", str(repo_root / "out")))

    return AppConfig(
        repo_root=repo_root,
        cache_dir=cache_dir,
        data_dir=data_dir,
        state_dir=state_dir,
        out_dir=out_dir,
        zotero_user_id=os.getenv("ZOTERO_USER_ID") or None,
        zotero_api_key=os.getenv("ZOTERO_API_KEY") or None,
        zotero_library_type=os.getenv("ZOTERO_LIBRARY_TYPE", "user").strip() or "user",
        zotero_default_collection=os.getenv("ZOTERO_DEFAULT_COLLECTION") or None,
        zotero_root_collection=os.getenv("ZOTERO_ROOT_COLLECTION", "references").strip() or "references",
        zotero_reading_list_collection=os.getenv("ZOTERO_READING_LIST_COLLECTION", "Reading list").strip() or "Reading list",
        reading_list_doc_id=os.getenv("READING_LIST_DOC_ID") or None,
        crossref_mailto=os.getenv("CROSSREF_MAILTO") or None,
        s2_api_key=os.getenv("S2_API_KEY") or None,
        translation_server=os.getenv("TRANSLATION_SERVER", "http://127.0.0.1:1969").strip(),
    )
