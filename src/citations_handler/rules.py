"""Published-version detection and Zotero metadata cleaning rules (merged from zot_fixer).

Rules enforced:
- A preprint is replaced by its journal or main-track conference version.
- An accepted workshop paper replaces a preprint only if the arXiv version is not more recent.
- Published items carry no arXiv traces (arXiv DOI, publisher "arXiv", arxiv.org URL, "arXiv:" in Extra).
- Titles are kept unless normalized words differ (HTML tags cleaned; ALL CAPS titles flagged).
- Years use print/issue year over online-first dates.
- Truncated Google Scholar author lists (`others`) are replaced when a fuller Crossref list is available.
"""

from __future__ import annotations

import re
from typing import Any

from citations_handler import scholar_net as net
from citations_handler.scholar_net import family, norm, sim

CONFS = [
    (r"NeurIPS|NIPS|Neural Information Processing Systems", "NeurIPS", "Advances in Neural Information Processing Systems"),
    (r"\bICML\b|International Conference on Machine Learning", "ICML", "International Conference on Machine Learning"),
    (r"\bICLR\b|Learning Representations", "ICLR", "International Conference on Learning Representations"),
    (r"\bCVPR\b|Computer Vision and Pattern Recognition", "CVPR", "IEEE/CVF Conference on Computer Vision and Pattern Recognition"),
    (r"\bICCV\b|International Conference on Computer Vision", "ICCV", "IEEE/CVF International Conference on Computer Vision"),
    (r"\bECCV\b|European Conference on Computer Vision", "ECCV", "European Conference on Computer Vision"),
    (r"\bAAAI\b", "AAAI", "Proceedings of the AAAI Conference on Artificial Intelligence"),
    (r"\bIJCAI\b", "IJCAI", "International Joint Conference on Artificial Intelligence"),
    (r"\bAISTATS\b|Artificial Intelligence and Statistics", "AISTATS", "International Conference on Artificial Intelligence and Statistics"),
    (r"\bUAI\b|Uncertainty in Artificial Intelligence", "UAI", "Conference on Uncertainty in Artificial Intelligence"),
    (r"\bKDD\b|Knowledge Discovery", "KDD", "ACM SIGKDD Conference on Knowledge Discovery and Data Mining"),
    (r"\bRECOMB\b", "RECOMB", "Research in Computational Molecular Biology"),
    (r"\bMICCAI\b", "MICCAI", "Medical Image Computing and Computer Assisted Intervention"),
    (r"\bLoG\b|Learning on Graphs", "LoG", "Learning on Graphs Conference"),
]
CONF_MONTH = {"NeurIPS": 12, "ICML": 7, "ICLR": 5, "CVPR": 6, "ICCV": 10, "AAAI": 2}
PMLR_YEAR = {"97": 2019, "119": 2020, "139": 2021, "162": 2022, "202": 2023, "235": 2024, "267": 2025, "296": 2026}
WORKSHOP = r"workshop|\bMLSB\b|\bGEM\b|\bLMRL\b|\bGRaM\b|AI4Science|non-archival"
NOT_ACCEPTED = r"submitted|submission|under review|withdrawn|rejected|desk|tutorial|talk|poster session only"
BAD_CONTAINERS = r"SSRN|ChemInform|Research Square|Authorea|Preprints|Qeios|Zenodo|figshare"
PREPRINT_DOI = r"^10\.(48550|1101/20\d\d|64898|26434|21203)/"


def arxiv_ids(item: dict[str, Any]) -> set[str]:
    blob = " ".join(str(item.get(k, "")) for k in ("archiveID", "url", "DOI", "extra", "publicationTitle"))
    return set(re.findall(r"(\d{4}\.\d{4,5})", blob)) if re.search(r"arxiv|10\.48550", blob, re.I) else set()


def is_preprint_item(item: dict[str, Any]) -> bool:
    return item.get("itemType") == "preprint" or bool(
        re.search(r"arxiv|biorxiv|medrxiv|chemrxiv", item.get("publicationTitle") or "", re.I)
    )


def has_truncated_creators(item: dict[str, Any]) -> bool:
    for c in item.get("creators") or []:
        name = (c.get("lastName") or c.get("name") or "").strip().lower()
        if name in ("others", "et al", "et al."):
            return True
    return False


def conf_of(text: str | None) -> tuple[str | None, str | None]:
    for pat, short, proc in CONFS:
        if re.search(pat, text or "", re.I):
            return short, proc
    return None, None


def tidy(s: str | None) -> str:
    s = re.sub(r"<[^>]+>", "", s or "").replace("&amp;", "&").replace("\\&", "&").replace("**", "")
    s = re.sub(r"[‐‑‒−─]", "-", s)
    return re.sub(r"\s+", " ", re.sub(r"\s+:", ":", s)).strip()


def year_in(text: str | None) -> int | None:
    ys = re.findall(r"(?<!\d)(19[89]\d|20[0-3]\d)(?!\d)", text or "")
    return int(ys[-1]) if ys else None


# ----------------------------------------------------------------------------- Crossref -> Zotero
def item_from_crossref(cr: dict[str, Any]) -> dict[str, Any]:
    full = net.crossref_doi(cr["DOI"]) or cr
    item: dict[str, Any] = {"title": tidy((cr.get("title") or [""])[0]), "DOI": cr["DOI"]}
    container = tidy((cr.get("container-title") or [""])[0])
    if cr.get("type") == "proceedings-article":
        item.update(itemType="conferencePaper", proceedingsTitle=container)
        if (cr.get("event") or {}).get("name"):
            item["conferenceName"] = cr["event"]["name"]
    elif cr.get("type") == "book-chapter":
        item.update(itemType="bookSection", bookTitle=container)
    else:
        item.update(itemType="journalArticle", publicationTitle=container)
    for fld in ("published-print", "journal-issue", "issued"):
        src = (full.get(fld) or {}).get("published-print", {}) if fld == "journal-issue" else (full.get(fld) or {})
        dp = (src.get("date-parts") or [[None]])[0]
        if dp and dp[0]:
            item["date"] = "-".join(f"{x:02d}" if i else str(x) for i, x in enumerate(dp))
            break
    for src_k, dst_k in (("volume", "volume"), ("issue", "issue"), ("page", "pages")):
        if cr.get(src_k):
            item[dst_k] = cr[src_k]
    if cr.get("author"):
        item["creators"] = [
            {"creatorType": "author", "lastName": a["family"], "firstName": a.get("given", "")}
            if a.get("family")
            else {"creatorType": "author", "name": a.get("name", "")}
            for a in cr["author"]
        ]
    return item


def crossref_match(item: dict[str, Any], published_only: bool = True) -> dict[str, Any] | None:
    """Best Crossref record for this item: similar title, matching first author, plausible year."""
    title = item.get("title", "")
    fam = family((item.get("creators") or [None])[0])
    date_str = item.get("date") or ""
    year = int(date_str[:4]) if date_str[:4].isdigit() else None
    best: tuple[float, dict[str, Any]] | None = None
    preprint = None
    for cr in net.crossref_search(title, fam):
        s = sim((cr.get("title") or [""])[0], title)
        if s < 0.9:
            continue
        fams = [norm(a.get("family", "")).split(" ")[-1] for a in cr.get("author", [])[:3]]
        if fam and fams and fam not in fams:
            continue
        if cr.get("type") == "posted-content":
            preprint = preprint or cr
            continue
        if cr.get("type") not in ("journal-article", "proceedings-article", "book-chapter"):
            continue
        if re.search(BAD_CONTAINERS, (cr.get("container-title") or [""])[0], re.I):
            continue
        y = ((cr.get("issued") or {}).get("date-parts") or [[None]])[0][0]
        if year and y and (y < year - 1 if published_only else abs(y - year) > 2):
            continue
        if not best or s > best[0]:
            best = (s, cr)
    if best:
        return best[1]
    for rel in ((preprint or {}).get("relation") or {}).get("is-preprint-of", []):
        if rel.get("id-type") == "doi":
            return net.crossref_doi(rel["id"])
    return None


# ----------------------------------------------------------------------------- published version
def find_published(item: dict[str, Any]) -> dict[str, Any]:
    """Return `{'status': journal|conference|workshop|preprint|unsure, 'update': dict|None, 'evidence': str}`."""
    aid = next(iter(sorted(arxiv_ids(item))), None)
    page = net.arxiv_page(aid) if aid else None
    page = page if isinstance(page, dict) else {}
    doi = item.get("DOI") or ""

    # 1. Explicit links: arXiv Related DOI, bioRxiv published DOI, Crossref
    for d, why in (
        (page.get("related_doi"), "arXiv related DOI"),
        (net.biorxiv_published(doi) if re.match(r"10\.(1101|64898)/", doi) else None, "bioRxiv: published as"),
    ):
        if d and not re.match(PREPRINT_DOI, d):
            cr = net.crossref_doi(d)
            if cr:
                return _published(item_from_crossref(cr), f"{why} {d}")

    cr = crossref_match(item)
    if cr:
        return _published(item_from_crossref(cr), f"Crossref {cr['DOI']}")

    # 2. Venue statements: arXiv journal ref / comments, OpenReview decisions, Semantic Scholar
    for field in ("jref", "comments"):
        text = page.get(field) or ""
        if field == "comments" and not re.search(r"accepted|published|to appear|camera[- ]ready|proceedings", text, re.I):
            continue
        if re.search(NOT_ACCEPTED, text, re.I) and not re.search(r"accepted|published", text, re.I):
            continue
        short, proc = conf_of(text)
        yr = year_in(text)
        if short and yr:
            ws = bool(re.search(WORKSHOP, text, re.I))
            return _venue(aid, text if ws else (proc or text), short, yr, ws, f'arXiv {field}: "{text[:120]}"')

    accepted = [
        h
        for h in net.openreview_search(item.get("title", ""))
        if h.get("venue")
        and not re.search(NOT_ACCEPTED + r"|CoRR|arXiv|bioRxiv|^Crossref$", h["venue"], re.I)
        and "dblp.org/journals/" not in (h.get("venueid") or "")
    ]
    accepted.sort(key=lambda h: bool(re.search(WORKSHOP, (h["venue"] or "") + (h.get("venueid") or ""), re.I)))
    if accepted:
        h = accepted[0]
        short, proc = conf_of(h["venue"])
        ws = bool(re.search(WORKSHOP, h["venue"] + (h.get("venueid") or ""), re.I))
        venue = re.sub(r"\s*\b(poster|oral|spotlight|notable[- ]top[- ]\d+%?)\b", "", h["venue"], flags=re.I).strip()
        return _venue(aid, venue if ws or not proc else proc, short, year_in(h["venue"]), ws, f"OpenReview: {h['venue']}")

    s2 = (net.semantic_scholar([f"ARXIV:{aid}"]).get(f"ARXIV:{aid}") if aid else None) or {}
    short, proc = conf_of(s2.get("venue") or "")
    if short:
        j = s2.get("journal") or {}
        dblp = (s2.get("externalIds") or {}).get("DBLP") or ""
        y = None
        if short == "NeurIPS" and str(j.get("volume") or "").isdigit() and "Neural" in (j.get("name") or ""):
            y = 1987 + int(j["volume"])
        if short == "ICML" and str(j.get("volume") or "") in PMLR_YEAR:
            y = PMLR_YEAR[str(j["volume"])]
        m = re.match(r"conf/\w+/\w+?(\d\d)$", dblp)
        if m:
            y = 2000 + int(m.group(1))
        if y:
            return _venue(aid, proc or s2["venue"], short, y, False, f"Semantic Scholar venue {s2['venue']} ({dblp or 'volume ' + str(j.get('volume'))})")
        return {"status": "unsure", "update": None, "evidence": f"Semantic Scholar says {s2['venue']}, year unknown"}

    return {"status": "preprint", "update": None, "evidence": "no published version found"}


def _published(pub: dict[str, Any], evidence: str) -> dict[str, Any]:
    return {
        "status": "conference" if pub["itemType"] == "conferencePaper" else "journal",
        "update": pub,
        "evidence": evidence,
    }


def _venue(
    aid: str | None,
    venue: str,
    short: str | None,
    year: int | None,
    workshop: bool,
    evidence: str,
) -> dict[str, Any]:
    if workshop and aid:
        ar = net.datacite_arxiv(aid)
        if ar and year and ar["latest"][:7] > f"{year}-{CONF_MONTH.get(short or '', 6):02d}":
            return {
                "status": "preprint",
                "update": None,
                "evidence": f'{evidence} — but the arXiv version ({ar["latest"]}) is newer: kept arXiv',
            }
    pub = {
        "itemType": "conferencePaper",
        "proceedingsTitle": venue,
        "conferenceName": venue if workshop or not short else f"{short} {year}",
        "date": str(year or ""),
    }
    return {"status": "workshop" if workshop else "conference", "update": pub, "evidence": evidence}


# ----------------------------------------------------------------------------- building updates
def update_fields(item: dict[str, Any], pub: dict[str, Any]) -> dict[str, Any]:
    """Compute minimal field updates to turn `item` into `pub` according to library rules."""
    out: dict[str, Any] = {"itemType": pub["itemType"]} if pub["itemType"] != item.get("itemType") else {}
    for f in (
        "publicationTitle",
        "proceedingsTitle",
        "bookTitle",
        "conferenceName",
        "volume",
        "issue",
        "pages",
        "date",
        "DOI",
    ):
        new, cur = pub.get(f), item.get(f) or ""
        if not new or str(new).lower() == str(cur).lower():
            continue
        if f == "date" and len(cur) > 4 and year_in(cur) == year_in(new):
            continue
        out[f] = new
    if pub.get("title") and norm(tidy(pub["title"])) != norm(item.get("title")):
        out["title"] = tidy(pub["title"])
    pub_creators = pub.get("creators") or []
    cur_creators = item.get("creators") or []
    if pub_creators and (len(pub_creators) > len(cur_creators) or has_truncated_creators(item)):
        out["creators"] = pub_creators
    out.update(arxiv_trace_cleanup({**item, **out}))
    return out


def arxiv_trace_cleanup(item: dict[str, Any]) -> dict[str, Any]:
    """Fields to clear on a published item that still carries arXiv identifiers."""
    if item.get("itemType") == "preprint":
        return {}
    out: dict[str, Any] = {}
    if re.match(PREPRINT_DOI, item.get("DOI") or "", re.I):
        out["DOI"] = ""
    if (item.get("publisher") or "").strip().lower() == "arxiv":
        out["publisher"] = ""
    if "arxiv.org" in (item.get("url") or ""):
        out["url"] = ""
    extra = item.get("extra") or ""
    if re.search(r"^arXiv:.*$", extra, re.M | re.I):
        out["extra"] = re.sub(r"^arXiv:.*$\n?", "", extra, flags=re.M | re.I).strip()
    return out


def check_zotero_item(item: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Audit a single Zotero `data` dict and return `(fields_to_update, human_notes)`."""
    out: dict[str, Any] = {}
    notes: list[str] = []

    if is_preprint_item(item) or re.search(r"workshop", item.get("proceedingsTitle") or "", re.I):
        pub = find_published(item)
        already_workshop = item.get("itemType") == "conferencePaper"
        if pub["update"] and not (already_workshop and pub["status"] == "workshop"):
            out.update(update_fields(item, pub["update"]))
            notes.append(f"{pub['status']}: {pub['evidence']}")
        elif pub["status"] == "unsure":
            notes.append(f"check by hand: {pub['evidence']}")
    else:
        cr = None
        if not item.get("DOI") and item.get("itemType") in ("journalArticle", "conferencePaper", "bookSection"):
            cr = crossref_match(item, published_only=False)
            venue = item.get("publicationTitle") or item.get("proceedingsTitle") or item.get("bookTitle") or ""
            container = (cr.get("container-title") or [""])[0] if cr else ""
            same_venue = (
                not venue
                or sim(venue, container) > 0.5
                or (conf_of(venue)[0] is not None and conf_of(venue)[0] == conf_of(container)[0])
            )
            if cr and sim((cr.get("title") or [""])[0], item.get("title")) > 0.95 and same_venue:
                out["DOI"] = cr["DOI"]
                notes.append("DOI from Crossref")

        # Repair truncated Google Scholar author lists (`others`)
        if has_truncated_creators(item):
            if cr is None and item.get("DOI"):
                cr = net.crossref_doi(item["DOI"])
            if cr is None:
                cr = crossref_match(item, published_only=False)
            if cr and cr.get("author"):
                pub_item = item_from_crossref(cr)
                if pub_item.get("creators") and len(pub_item["creators"]) >= len(item.get("creators") or []):
                    out["creators"] = pub_item["creators"]
                    notes.append("repaired truncated authors ('others')")

        out.update(arxiv_trace_cleanup(item))

    t = item.get("title") or ""
    if re.search(r"<[^>]+>", t):
        out["title"] = tidy(t)
        notes.append("cleaned HTML tags in title")
    letters = [c for c in t if c.isalpha()]
    if len(letters) > 15 and sum(c.isupper() for c in letters) / len(letters) > 0.9:
        notes.append("title in ALL CAPS: fix by hand")

    return out, notes


def find_zotero_duplicates(items: list[dict[str, Any]]) -> list[tuple[dict[str, Any], dict[str, Any], str]]:
    """Find duplicate pairs in Zotero `data` dicts by DOI or normalized title + first author."""
    seen: dict[str, dict[str, Any]] = {}
    pairs: list[tuple[dict[str, Any], dict[str, Any], str]] = []
    for i in items:
        sigs = (
            ((i.get("DOI") or "").strip().lower(), "same DOI"),
            (norm(i.get("title")) + "|" + family((i.get("creators") or [None])[0]), "same title and author"),
        )
        for sig, why in sigs:
            if not sig or sig == "|":
                continue
            if sig in seen and seen[sig]["key"] != i["key"]:
                pairs.append((seen[sig], i, why))
            else:
                seen[sig] = i
    unique: dict[tuple[str, str], tuple[dict[str, Any], dict[str, Any], str]] = {}
    for a, b, why in pairs:
        unique.setdefault(tuple(sorted((a["key"], b["key"]))), (a, b, why))
    return list(unique.values())
