# Citations Handler

Unified CLI (`cite`) connecting your **Google Doc reading list**, **Zotero library** (via Web API), and **project `.bib` files** (reconciliation, preprint upgrading, deduplication, linting, and ACS/ISO 4 journal abbreviation).

Combines the BibTeX cleanup/abbreviation pipeline with the Zotero maintenance and reading-list sync logic formerly in `zot_fixer`.

## Setup

```bash
conda activate citations
pip install -e ".[dev]"
```

Configure Zotero Web API credentials in `.env` (see `.env.example`):

```bash
cp .env.example .env
# Fill in ZOTERO_USER_ID and ZOTERO_API_KEY (https://www.zotero.org/settings/keys/new)
```

`.env`, `.cache/`, `state/`, and `out/` are gitignored.

---

## Unified CLI (`cite`)

### Overview & Health

```bash
# Show Zotero cache status, reading-list baseline, API cache, and local .bib files
cite status

# Incrementally sync your Zotero library into local cache & print health stats
cite zotero pull
```

### 1. Google Doc Reading List ↔ Zotero

Set `READING_LIST_DOC_ID` in `.env` to fetch your Google Doc automatically (no manual download needed—uses `gdrive` if available, falling back to direct Docs `.docx` export), or pass a Google Doc URL/ID or local `.docx` path explicitly:

```bash
# Diff live Google Doc against the previous baseline in state/readinglist/
cite readinglist diff

# Resolve new papers (upgrading preprints to published versions), file under
# references > Reading list > <doc headings>, and write out/readinglist_<date>.md (dry run)
cite readinglist sync

# Apply directly via Zotero Web API (automatically writes an .undo.json snapshot)
cite readinglist sync --apply

# Or pass a local .docx export explicitly:
cite readinglist sync ~/Downloads/Bibliographie.docx --apply
```

### 2. Zotero Library Maintenance & Audit

Uses multi-source scholarly lookups (Crossref, DataCite/arXiv, arXiv abstract pages, bioRxiv API, OpenReview, Semantic Scholar) with the library's rules:
- Preprints upgrade to journal / main-track conference versions (workshops only if arXiv is not newer).
- Published items have arXiv traces stripped; years prefer print year; titles aren't rewritten for case-only diffs.
- Truncated Google Scholar author lists (`others`) are repaired; missing citation keys are pinned in `Extra`.
- Every `--apply` run saves an `.undo.json` file that can be reverted with `cite zotero undo`.

```bash
# Check items added since a date, all preprints, or the whole library (dry run -> out/check_<date>.md)
cite zotero check --since 2026-11-01
cite zotero check --preprints --refresh
cite zotero check --all

# Apply approved updates directly via Zotero Web API
cite zotero check --preprints --refresh --apply

# Revert any --apply run
cite zotero undo out/check_YYYY-MM-DD_HHMM.undo.json
```

### 3. Project `.bib` Files ↔ Zotero & ACS Abbreviation

```bash
# Reconcile a messy project .bib against Zotero (preserving custom cite keys),
# optionally enrich preprints/DOIs, and abbreviate journals to ACS/ISO 4
cite clean bibliography.bib -o final_abbreviated.bib --enrich --abbreviate

# Push unmatched entries into Zotero and pin your custom cite keys for Better BibTeX
cite clean bibliography.bib -o final_abbreviated.bib --push-missing --pin-keys

# Export your whole Zotero library or a specific collection to clean, abbreviated BibTeX
cite export -o reading_list.bib --collection "Reading list" --abbreviate
cite export -o full_library.bib --abbreviate

# Standalone journal abbreviation & field-level diff
cite abbreviate extra_bib_corrected.bib -o final_abbreviated.bib
cite diff bibliography.bib final_abbreviated.bib
```

Custom journal abbreviation overrides live in `data/journal_abbreviations.json`.

---

## Standalone Scripts (Original Pipeline)

The original zero-dependency scripts remain intact as standalone utilities:
- `clean_against_ref.py`: matches `bibliography.bib` against `zotero_ground_truth.bib` by normalized title.
- `journal_extracter.py`: extracts unique journal names into `unique_journals.txt`.
- `abbreviate.py`: abbreviates journals in `extra_bib_corrected.bib` using an inline ACS dictionary.
