"""Tests for metadata enrichment proposals and Zotero item conversions."""

from citations_handler.enricher import MetadataEnricher
from citations_handler.models import BibEntry
from citations_handler.zotero_client import bib_entry_to_zotero_payload, zotero_item_to_bib_entry


def test_enricher_preprint_upgrade_and_truncated_authors():
    enricher = MetadataEnricher()
    preprint = BibEntry(
        key="rnamigos2",
        fields={
            "title": "RNAmigos2: accelerated structure-based RNA virtual screening",
            "author": "Carvajal-Patino, Juan and Mallet, Vincent and {others}",
            "journal": "bioRxiv",
            "pages": "2024--03",
            "year": "2024",
        },
    )
    cand = {
        "title": "RNAmigos2: accelerated structure-based RNA virtual screening",
        "author": "Carvajal-Patino, Juan and Mallet, Vincent and Oliver, Carlos and Waldispuhl, Jerome",
        "journal": "Nature Communications",
        "volume": "16",
        "number": "1",
        "pages": "2799",
        "year": "2025",
        "doi": "10.1038/s41467-025-12345-x",
        "_type": "journal-article",
    }

    prop = enricher._build_proposal(preprint, cand, source="crossref", cand_is_preprint=False)
    assert prop is not None
    assert prop.is_preprint_upgrade is True
    assert prop.enriched.fields["journal"] == "Nature Communications"
    assert prop.enriched.fields["doi"] == "10.1038/s41467-025-12345-x"
    assert "others" not in prop.enriched.fields["author"].lower()
    assert "Repaired truncated author list" in prop.reasons


def test_enricher_rejects_earlier_year_false_upgrade():
    enricher = MetadataEnricher()
    preprint = BibEntry(
        key="new_preprint",
        fields={"title": "Some New Paper", "journal": "bioRxiv", "year": "2025"},
    )
    older_cand = {
        "title": "Some New Paper",
        "journal": "Nature",
        "year": "2020",
        "doi": "10.1038/old",
        "_type": "journal-article",
    }
    assert enricher._build_proposal(preprint, older_cand, source="crossref", cand_is_preprint=False) is None


def test_zotero_item_roundtrip():
    raw_item = {
        "key": "ABCD1234",
        "version": 42,
        "data": {
            "key": "ABCD1234",
            "version": 42,
            "itemType": "journalArticle",
            "title": "RNAmigos2: accelerated structure-based RNA virtual screening",
            "creators": [
                {"creatorType": "author", "firstName": "Juan G", "lastName": "Carvajal-Patiño"},
                {"creatorType": "author", "firstName": "Vincent", "lastName": "Mallet"},
            ],
            "publicationTitle": "Nature Communications",
            "volume": "16",
            "issue": "1",
            "pages": "2799",
            "date": "2025-03-21",
            "DOI": "https://doi.org/10.1038/s41467-025-00001-x",
            "extra": "Citation Key: rnamigos2",
            "tags": [{"tag": "RNA"}],
            "collections": ["COL1"],
        },
    }
    entry = zotero_item_to_bib_entry(raw_item)
    assert entry is not None
    assert entry.key == "rnamigos2"
    assert entry.zotero_key == "ABCD1234"
    assert entry.fields["year"] == "2025"
    assert entry.fields["doi"] == "10.1038/s41467-025-00001-x"
    assert entry.pinned_key == "rnamigos2"

    template = {
        "itemType": "journalArticle",
        "title": "",
        "creators": [],
        "publicationTitle": "",
        "volume": "",
        "issue": "",
        "pages": "",
        "date": "",
        "DOI": "",
        "publisher": "",
        "url": "",
        "extra": "",
        "tags": [],
        "collections": [],
    }
    payload = bib_entry_to_zotero_payload(entry, template, collection_keys=["COL2"], tags=["auto-imported"])
    assert payload["publicationTitle"] == "Nature Communications"
    assert payload["DOI"] == "10.1038/s41467-025-00001-x"
    assert "Citation Key: rnamigos2" in payload["extra"]
    assert payload["collections"] == ["COL2"]
    assert payload["tags"] == [{"tag": "auto-imported"}]
