"""Tests for BibTeX cleaner, deduplicator, diff, and journal abbreviator."""

import json
from pathlib import Path

from citations_handler.abbreviator import JournalAbbreviator
from citations_handler.cleaner import (
    clean_entry,
    deduplicate_entries,
    diff_entries,
    escape_latex_ampersand,
    protect_title_acronyms,
)
from citations_handler.models import BibEntry


def test_protect_title_acronyms_no_double_bracing():
    raw = "Deep learning for {RNA} and 3D DNA structure with AlphaFold3"
    protected = protect_title_acronyms(raw)
    assert "{RNA}" in protected
    assert "{{RNA}}" not in protected
    assert "{3D}" in protected
    assert "{DNA}" in protected
    assert "{AlphaFold3}" in protected


def test_escape_latex_ampersand():
    assert escape_latex_ampersand("Chemistry & Biology") == r"Chemistry \& Biology"
    assert escape_latex_ampersand(r"Chemistry \& Biology") == r"Chemistry \& Biology"


def test_clean_entry_strips_bloat_and_bogus_biorxiv_pages():
    entry = BibEntry(
        key="smartbind",
        fields={
            "title": "RNA binder discovery",
            "journal": "bioRxiv",
            "pages": "2025--09",
            "abstract": "Very long abstract...",
            "file": "/tmp/paper.pdf",
            "doi": "https://doi.org/10.1101/2025.09.01.123456",
        },
    )
    cleaned = clean_entry(entry)
    assert "abstract" not in cleaned.fields
    assert "file" not in cleaned.fields
    assert "pages" not in cleaned.fields
    assert cleaned.fields["doi"] == "10.1101/2025.09.01.123456"
    assert "{RNA}" in cleaned.fields["title"]


def test_deduplicate_and_diff():
    e1 = BibEntry(key="k1", fields={"title": "RNA Folding", "year": "2024"})
    e2 = BibEntry(key="k2", fields={"title": "{RNA} Folding", "year": "2024"})
    e3 = BibEntry(key="k3", fields={"title": "Other Work", "year": "2023"})

    dedup = deduplicate_entries([e1, e2, e3])
    assert [e.key for e in dedup.entries] == ["k1", "k3"]
    assert dedup.removed_duplicates == [("k2", "k1")]

    e1_mod = BibEntry(key="k1", fields={"title": "RNA Folding", "year": "2025", "doi": "10.1000/x"})
    d = diff_entries([e1, e3], [e1_mod])
    assert d.removed == ["k3"]
    assert d.added == []
    assert len(d.modified) == 1
    assert d.modified[0].changed_fields["year"] == ("2024", "2025")
    assert d.modified[0].changed_fields["doi"] == (None, "10.1000/x")


def test_abbreviator_curated_preprints_and_cache(tmp_path: Path, monkeypatch):
    map_file = tmp_path / "abbrevs.json"
    cache_file = tmp_path / "cache.json"
    map_file.write_text(
        json.dumps(
            {
                "journal of chemical information and modeling": "J. Chem. Inf. Model.",
                "chemistry & biology": "Chem. Biol.",
            }
        ),
        encoding="utf-8",
    )

    abbrev = JournalAbbreviator(map_path=map_file, cache_path=cache_file, use_api=True)

    # Mock Crossref lookup for a journal not in curated map
    monkeypatch.setattr(
        abbrev,
        "_query_crossref_short_title",
        lambda name, doi=None, client=None: "Nat. Rev. Genetics"
        if "genetics" in name.lower()
        else None,
    )

    entries = [
        BibEntry(key="a", fields={"journal": "Journal of Chemical Information and Modeling"}),
        BibEntry(key="b", fields={"journal": r"Chemistry \& Biology"}),
        BibEntry(key="c", fields={"journal": "arXiv preprint arXiv:2301.10774"}),
        BibEntry(key="d", fields={"journal": "bioRxiv 2025.06.14.659707"}),
        BibEntry(key="e", fields={"journal": "Nature Reviews Genetics"}),
        BibEntry(key="f", fields={"journal": "Unknown Workshop Proceedings"}),
    ]

    updated, stats = abbrev.abbreviate_entries(entries)
    by_key = {e.key: e.fields["journal"] for e in updated}

    assert by_key["a"] == "J. Chem. Inf. Model."
    assert by_key["b"] == "Chem. Biol."
    assert by_key["c"] == "arXiv"
    assert by_key["d"] == "bioRxiv"
    assert by_key["e"] == "Nat. Rev. Genetics"
    assert by_key["f"] == "Unknown Workshop Proceedings"
    assert stats.api_resolved == 1
    assert stats.preprints == 2
    assert "Unknown Workshop Proceedings" in stats.unknown
    assert cache_file.exists()
    cached = json.loads(cache_file.read_text(encoding="utf-8"))
    assert cached["nature reviews genetics"] == "Nat. Rev. Genetics"
