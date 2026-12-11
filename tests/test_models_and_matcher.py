"""Tests for models, BibTeX parsing, and multi-stage matching."""

from citations_handler.matcher import ReferenceIndex, find_duplicates
from citations_handler.models import (
    BibEntry,
    extract_arxiv_id,
    extract_pinned_citekey,
    format_bibtex,
    normalize_doi,
    normalize_text,
    parse_bibtex_string,
    set_pinned_citekey,
)


def test_normalize_text_latex_and_braces():
    assert normalize_text(r"Geometric \textit{RNA}--ligand {3D} binding") == "geometricrnaligand3dbinding"
    assert normalize_text(r"Waldisp{\"u}hl, J{\'e}r{\^o}me") == "waldispuhljerome"
    assert normalize_text(r"Chemistry \& Biology") == "chemistryandbiology"


def test_normalize_doi_and_arxiv():
    assert normalize_doi("https://doi.org/10.1038/s41467-025-12345-x") == "10.1038/s41467-025-12345-x"
    assert normalize_doi("doi:10.1021/acs.jcim.5c00123.") == "10.1021/acs.jcim.5c00123"
    assert normalize_doi("not-a-doi") is None

    assert extract_arxiv_id("arXiv preprint arXiv:2301.10774v2") == "2301.10774"
    assert extract_arxiv_id("https://arxiv.org/abs/2210.16392") == "2210.16392"
    assert extract_arxiv_id("Nature Communications") is None


def test_pinned_citekey_helpers():
    assert extract_pinned_citekey("Citation Key: rnamigos2\nOther: note") == "rnamigos2"
    assert extract_pinned_citekey("No key here") is None

    updated = set_pinned_citekey("tex.ids: old", "rnamigos2")
    assert "Citation Key: rnamigos2" in updated
    assert "tex.ids: old" in updated

    replaced = set_pinned_citekey("Citation Key: oldkey\nOther: val", "newkey")
    assert extract_pinned_citekey(replaced) == "newkey"
    assert "oldkey" not in replaced


def test_multiline_bibtex_roundtrip():
    bib = """
    @article{rnamigos2,
      title = {{RNAmigos2}: accelerated structure-based
               {RNA} virtual screening with deep graph learning},
      author = {Carvajal-Patiño, Juan G and Mallet, Vincent},
      journal = {Nature Communications},
      year = {2025},
      volume = {16},
      pages = {2799}
    }
    """
    entries = parse_bibtex_string(bib)
    assert len(entries) == 1
    e = entries[0]
    assert e.key == "rnamigos2"
    assert "virtual screening" in e.title
    assert "\n" not in e.title

    serialized = format_bibtex(entries)
    reparsed = parse_bibtex_string(serialized)
    assert reparsed[0].title == e.title
    assert reparsed[0].key == "rnamigos2"


def test_staged_matching():
    refs = [
        BibEntry(
            key="zot_doi",
            fields={
                "title": "Totally Different Formatting Title",
                "author": "Doe, Jane",
                "doi": "10.1021/acs.jcim.5c00001",
                "year": "2025",
            },
        ),
        BibEntry(
            key="zot_arxiv",
            fields={
                "title": "RDesign: hierarchical representation learning",
                "author": "Tan, Cheng",
                "journal": "arXiv preprint arXiv:2301.10774",
                "year": "2023",
            },
        ),
        BibEntry(
            key="zot_exact",
            fields={
                "title": "{RNA}--ligand interaction scoring via data perturbation",
                "author": "Ma, Hongli",
                "year": "2025",
            },
        ),
        BibEntry(
            key="zot_fuzzy",
            fields={
                "title": "Geometric deep learning of RNA structure prediction methods",
                "author": "Townshend, Raphael",
                "year": "2021",
            },
        ),
    ]
    index = ReferenceIndex(refs)

    # Stage 1: DOI
    m1 = index.match(BibEntry(key="q1", fields={"title": "Short title", "doi": "https://doi.org/10.1021/acs.jcim.5c00001"}))
    assert m1 is not None and m1.method == "doi" and m1.reference.key == "zot_doi"

    # Stage 2: arXiv ID
    m2 = index.match(BibEntry(key="q2", fields={"title": "RDesign different subtitle", "eprint": "2301.10774v1"}))
    assert m2 is not None and m2.method == "arxiv" and m2.reference.key == "zot_arxiv"

    # Stage 3: Exact normalized title
    m3 = index.match(BibEntry(key="q3", fields={"title": "RNA-ligand interaction scoring via data perturbation"}))
    assert m3 is not None and m3.method == "exact_title" and m3.reference.key == "zot_exact"

    # Stage 4: Fuzzy title with author surname agreement
    m4 = index.match(
        BibEntry(
            key="q4",
            fields={
                "title": "Geometric deep learning of RNA structure prediction method",
                "author": "Townshend, R",
                "year": "2021",
            },
        )
    )
    assert m4 is not None and m4.method == "fuzzy_title" and m4.reference.key == "zot_fuzzy"


def test_find_duplicates():
    entries = [
        BibEntry(key="a", fields={"title": "Same Paper Title", "doi": "10.1000/abc"}),
        BibEntry(key="b", fields={"title": "Same Paper Title", "doi": "10.1000/abc"}),
        BibEntry(key="c", fields={"title": "Unique Paper"}),
    ]
    dups = find_duplicates(entries)
    assert len(dups) == 1
    assert {e.key for e in dups[0]} == {"a", "b"}
