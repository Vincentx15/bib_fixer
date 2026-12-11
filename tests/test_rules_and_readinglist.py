"""Tests for merged zot_fixer rules, reading-list parsing/identification, and Zotero collection views."""

from pathlib import Path

from citations_handler import readinglist as rl
from citations_handler import rules
from citations_handler.zotero_client import ZoteroLibraryView


def test_rules_conf_detection_and_arxiv_trace_cleanup():
    assert rules.conf_of("Accepted at ICLR 2025") == ("ICLR", "International Conference on Learning Representations")
    assert rules.conf_of("Advances in Neural Information Processing Systems") == (
        "NeurIPS",
        "Advances in Neural Information Processing Systems",
    )

    published = {
        "itemType": "journalArticle",
        "DOI": "10.48550/arXiv.2301.10774",
        "publisher": "arXiv",
        "url": "https://arxiv.org/abs/2301.10774",
        "extra": "arXiv:2301.10774 [cs.LG]\nCitation Key: rdesign",
    }
    cleaned = rules.arxiv_trace_cleanup(published)
    assert cleaned["DOI"] == ""
    assert cleaned["publisher"] == ""
    assert cleaned["url"] == ""
    assert cleaned["extra"] == "Citation Key: rdesign"


def test_rules_update_fields_preserves_title_and_repairs_others():
    item = {
        "itemType": "journalArticle",
        "title": "sChemNET: a deep learning framework",
        "creators": [
            {"creatorType": "author", "firstName": "Diego", "lastName": "Galeano"},
            {"creatorType": "author", "name": "others"},
        ],
        "date": "2024-10-20",
        "DOI": "",
    }
    pub = {
        "itemType": "journalArticle",
        "title": "sChemNET: A Deep Learning Framework",  # case-only diff -> should NOT overwrite
        "creators": [
            {"creatorType": "author", "firstName": "Diego", "lastName": "Galeano"},
            {"creatorType": "author", "firstName": "Jeffrey", "lastName": "Haltom"},
        ],
        "date": "2024",
        "DOI": "10.1038/s41467-024-00001-x",
    }
    updates = rules.update_fields(item, pub)
    assert "title" not in updates
    assert "date" not in updates  # already more precise for same year
    assert updates["DOI"] == "10.1038/s41467-024-00001-x"
    assert len(updates["creators"]) == 2


def test_readinglist_url_identification_and_looks_like_title():
    assert rl.identify("https://arxiv.org/pdf/2301.10774v2.pdf") == ("arxiv", "2301.10774")
    assert rl.identify("https://openreview.net/forum?id=abc123XYZ") == ("openreview", "abc123XYZ")
    assert rl.identify("https://www.nature.com/articles/s41467-025-12345-x.pdf") == (
        "doi",
        "10.1038/s41467-025-12345-x",
    )
    assert rl.identify("https://www.biorxiv.org/content/10.1101/2024.03.31.587283v2.full.pdf") == (
        "doi",
        "10.1101/2024.03.31.587283",
    )
    assert rl.identify("https://www.biorxiv.org/content/10.64898/2026.10.09.758016v1.article-info") == (
        "doi",
        "10.64898/2026.10.09.758016",
    )
    assert rl.identify("https://pmc.ncbi.nlm.nih.gov/articles/PMC1234567/") == ("pmcid", "PMC1234567")

    assert rl.looks_like_title("Geometric deep learning of RNA structure") is True
    assert rl.looks_like_title("TODO check this later") is False
    assert rl.looks_like_title("short") is False

    doc_id = "120Pi5bk6IchGdqKrRG6eNAZbQKPX-zQOfGjDE9P2yr0"
    assert rl.extract_google_doc_id(f"https://docs.google.com/document/d/{doc_id}/edit") == doc_id
    assert rl.extract_google_doc_id(doc_id) == doc_id
    assert rl.extract_google_doc_id("/tmp/Bibliographie.docx") is None


def test_zotero_library_view_collection_paths_and_filtering():
    raw_cols = {
        "C1": {"key": "C1", "data": {"key": "C1", "name": "references", "parentCollection": False}},
        "C2": {"key": "C2", "data": {"key": "C2", "name": "Reading list", "parentCollection": "C1"}},
        "C3": {"key": "C3", "data": {"key": "C3", "name": "RNA", "parentCollection": "C2"}},
    }
    raw_items = {
        "I1": {
            "key": "I1",
            "data": {
                "key": "I1",
                "itemType": "journalArticle",
                "title": "RNAmigos2",
                "collections": ["C3"],
                "extra": "Citation Key: rnamigos2",
            },
        },
        "I2": {
            "key": "I2",
            "data": {
                "key": "I2",
                "itemType": "journalArticle",
                "title": "Other paper",
                "collections": ["C1"],
            },
        },
    }
    view = ZoteroLibraryView(raw_items, raw_cols)
    assert view.collection_path("C3") == ["references", "Reading list", "RNA"]
    rl_items = view.items_in_collection("Reading list")
    assert [e.key for e in rl_items] == ["rnamigos2"]
    path_items = view.items_in_collection("references > Reading list > RNA")
    assert [e.key for e in path_items] == ["rnamigos2"]


def test_crossref_search_omits_empty_author(monkeypatch, tmp_path):
    from citations_handler import scholar_net as net

    captured_urls = []
    net.configure(tmp_path / "cache.json", refresh=True)
    monkeypatch.setattr(net, "http", lambda url, **kw: (captured_urls.append(url), {"message": {"items": []}})[1])

    net.crossref_search("StructRSMA: A Proof-of-Concept Framework", author="")
    assert len(captured_urls) == 1
    assert "query.author=" not in captured_urls[0]

    net.crossref_search("StructRSMA: A Proof-of-Concept Framework", author="Mallet")
    assert len(captured_urls) == 2
    assert "query.author=Mallet" in captured_urls[1]


def test_parse_existing_baseline_docx_if_present():
    state_dir = Path(__file__).resolve().parents[1] / "state" / "readinglist"
    baseline = rl.get_latest_baseline(state_dir)
    if baseline and baseline.exists():
        entries = rl.parse_docx(baseline)
        assert len(entries) > 100
        assert all("path" in e and "clean_title" in e for e in entries)
