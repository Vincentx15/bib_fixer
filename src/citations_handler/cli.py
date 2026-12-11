"""Unified command-line interface (`cite`) for Google Doc reading list, Zotero, and BibTeX."""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import click
from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.table import Table

from citations_handler import readinglist as rl
from citations_handler import rules, scholar_net as net
from citations_handler.abbreviator import JournalAbbreviator
from citations_handler.cleaner import (
    DEFAULT_STRIP_FIELDS,
    clean_entry,
    deduplicate_entries,
    diff_entries,
)
from citations_handler.config import load_config
from citations_handler.enricher import EnrichmentProposal, MetadataEnricher, needs_enrichment
from citations_handler.matcher import ReferenceIndex, find_duplicates
from citations_handler.models import (
    BibEntry,
    extract_pinned_citekey,
    load_bib_file,
    save_bib_file,
    set_pinned_citekey,
)
from citations_handler.zotero_client import (
    ZoteroClient,
    default_citekey_from_zotero,
    write_change_plan,
)

console = Console()


def _print_health_summary(entries: list[BibEntry], title: str = "Library Health") -> None:
    preprints = sum(1 for e in entries if e.is_preprint)
    missing_doi = sum(1 for e in entries if not e.doi)
    trunc_authors = sum(1 for e in entries if e.has_truncated_authors)
    pinned = sum(1 for e in entries if e.pinned_key)
    dups = find_duplicates(entries)

    table = Table(title=title, show_header=False, box=None)
    table.add_column("Metric", style="bold cyan")
    table.add_column("Value", justify="right")
    table.add_row("Reference entries", str(len(entries)))
    table.add_row("Preprints (arXiv/bioRxiv/etc.)", str(preprints))
    table.add_row("Missing DOI", str(missing_doi))
    table.add_row("Truncated authors ('and others')", str(trunc_authors))
    table.add_row("Pinned Better BibTeX keys", str(pinned))
    table.add_row("Potential duplicate groups", str(len(dups)))
    console.print(table)


def _print_proposals(proposals: list[EnrichmentProposal]) -> None:
    if not proposals:
        console.print("[green]No enrichment updates found.[/green]")
        return

    table = Table(title=f"Proposed Metadata Updates ({len(proposals)})")
    table.add_column("Key", style="cyan", no_wrap=True)
    table.add_column("Type", style="magenta")
    table.add_column("Changes")
    table.add_column("Source", style="dim")

    for p in proposals:
        tag = "[bold green]UPGRADE[/bold green]" if p.is_preprint_upgrade else "enrich"
        change_lines: list[str] = []
        for fname, (old_v, new_v) in p.changes.items():
            ov = (old_v or "—")[:45]
            nv = (new_v or "—")[:55]
            change_lines.append(f"[bold]{fname}[/bold]: [red]{ov}[/red] -> [green]{nv}[/green]")
        table.add_row(p.original.key, tag, "\n".join(change_lines), p.source)

    console.print(table)


def _sync_or_load_zotero(cfg, offline: bool = False) -> tuple[ZoteroClient, list[BibEntry]]:
    try:
        client = ZoteroClient(cfg)
    except RuntimeError as exc:
        raise click.ClickException(str(exc))

    if offline:
        entries = client.load_cached_entries()
        if not entries:
            raise click.ClickException("Local Zotero cache is empty. Run `cite zotero pull` first.")
        return client, entries

    with Progress(SpinnerColumn(), TextColumn("[progress.description]{task.description}"), console=console) as prog:
        prog.add_task("Syncing Zotero library...", total=None)
        entries, summary = client.pull()

    status = "up-to-date" if summary.from_cache else f"+{summary.updated_count} updated, -{summary.deleted_count} deleted"
    console.print(f"[dim]Zotero v{summary.library_version} ({summary.reference_items} items, {status})[/dim]")
    return client, entries


@click.group()
def main() -> None:
    """Unified citations CLI: Google Doc reading list <-> Zotero <-> BibTeX."""


# ---------------------------------------------------------------------------
# `cite status`
# ---------------------------------------------------------------------------
@main.command("status")
def status_cmd() -> None:
    """Show an overview of Zotero cache, reading-list baseline, and local state."""
    cfg = load_config()
    table = Table(title="Citations System Status", show_header=False, box=None)
    table.add_column("Component", style="bold cyan")
    table.add_column("Status")

    if cfg.has_zotero_credentials:
        table.add_row("Zotero Web API", f"[green]Configured[/green] (user {cfg.zotero_user_id})")
    else:
        table.add_row("Zotero Web API", "[yellow]Not configured[/yellow] (copy .env.example -> .env)")

    if cfg.zotero_cache_path.exists():
        cache = json.loads(cfg.zotero_cache_path.read_text(encoding="utf-8"))
        table.add_row(
            "Zotero Cache",
            f"v{cache.get('version', 0)} ({len(cache.get('items', {}))} items, {len(cache.get('collections', {}))} collections)",
        )
    else:
        table.add_row("Zotero Cache", "[dim]Not synced yet (run `cite zotero pull`)[/dim]")

    baseline = rl.get_latest_baseline(cfg.readinglist_state_dir)
    if baseline:
        mapping_cnt = (
            len(json.loads(cfg.readinglist_mapping_path.read_text(encoding="utf-8")))
            if cfg.readinglist_mapping_path.exists()
            else 0
        )
        doc_info = f" | Google Doc: {cfg.reading_list_doc_id[:12]}..." if cfg.reading_list_doc_id else ""
        table.add_row("Reading List Baseline", f"{baseline.name} ({mapping_cnt} mapped entries{doc_info})")
    else:
        table.add_row("Reading List Baseline", "[dim]None yet[/dim]")

    if cfg.scholar_cache_path.exists():
        size_mb = cfg.scholar_cache_path.stat().st_size / (1024 * 1024)
        table.add_row("Scholarly API Cache", f"{cfg.scholar_cache_path.name} ({size_mb:.1f} MB)")
    else:
        table.add_row("Scholarly API Cache", "[dim]Empty[/dim]")

    bibs = sorted(Path.cwd().glob("*.bib"))
    table.add_row("Local .bib files", ", ".join(b.name for b in bibs) if bibs else "[dim]None in CWD[/dim]")
    console.print(table)


# ---------------------------------------------------------------------------
# `cite zotero` subgroup
# ---------------------------------------------------------------------------
@main.group("zotero")
def zotero_group() -> None:
    """Sync, audit, clean, and undo changes on your Zotero Web API library."""


@zotero_group.command("pull")
@click.option("--full", is_flag=True, help="Force a full refresh instead of incremental sync.")
@click.option("--export", "export_path", type=click.Path(path_type=Path), help="Export pulled library to a .bib file.")
def zotero_pull(full: bool, export_path: Path | None) -> None:
    """Pull your Zotero library into local cache and report health stats."""
    cfg = load_config()
    try:
        client = ZoteroClient(cfg)
    except RuntimeError as exc:
        raise click.ClickException(str(exc))

    with Progress(SpinnerColumn(), TextColumn("[progress.description]{task.description}"), console=console) as prog:
        prog.add_task("Syncing Zotero library...", total=None)
        entries, summary = client.pull(force_full=full)

    status = "up-to-date (from cache)" if summary.from_cache else (
        f"synced (+{summary.updated_count} updated, -{summary.deleted_count} deleted)"
    )
    console.print(f"[bold green]Zotero library v{summary.library_version}[/bold green] — {status}")
    _print_health_summary(entries, title="Zotero Library Health")

    if export_path:
        cleaned = [clean_entry(e) for e in entries]
        save_bib_file(cleaned, export_path)
        console.print(f"Exported {len(cleaned)} entries to [bold]{export_path}[/bold].")


@zotero_group.command("check")
@click.option("--since", type=str, default=None, help="Check items added on/after YYYY-MM-DD.")
@click.option("--preprints", is_flag=True, help="Check all preprints (arXiv/bioRxiv/etc.) for published versions.")
@click.option("--all", "check_all", is_flag=True, help="Check every reference item in the library.")
@click.option("--limit", type=int, default=None, help="Limit number of items checked (useful for quick tests).")
@click.option("--refresh", is_flag=True, help="Bypass cached scholarly API lookups to check for newly published versions.")
@click.option("--offline", is_flag=True, help="Use cached Zotero library without syncing first.")
@click.option("--apply", "apply_changes", is_flag=True, help="Apply updates directly to Zotero via Web API (with undo log).")
@click.option("--yes", is_flag=True, help="Skip confirmation prompt when applying changes.")
def zotero_check(
    since: str | None,
    preprints: bool,
    check_all: bool,
    limit: int | None,
    refresh: bool,
    offline: bool,
    apply_changes: bool,
    yes: bool,
) -> None:
    """Check Zotero items using multi-source rules (Crossref, arXiv, bioRxiv, OpenReview, S2).

    Upgrades preprints to published versions, fills missing DOIs, cleans arXiv traces,
    repairs truncated `'others'` authors, pins missing citation keys, and reports duplicates.
    Writes a `.json` plan and `.md` report to `out/`. Dry-run by default; pass `--apply` to push to Zotero.
    """
    if not (since or preprints or check_all):
        raise click.ClickException("Specify one of `--since YYYY-MM-DD`, `--preprints`, or `--all`.")

    cfg = load_config()
    net.configure(cfg.scholar_cache_path, refresh=refresh)
    client, _ = _sync_or_load_zotero(cfg, offline=offline)
    view = client.load_library_view()

    targets = [
        i
        for i in view.items
        if (
            check_all
            or (preprints and (rules.is_preprint_item(i) or re.search(r"workshop", i.get("proceedingsTitle") or "", re.I)))
            or (since and (i.get("dateAdded") or "")[:10] >= since)
        )
    ]
    if limit is not None:
        targets = targets[:limit]

    console.print(f"Checking [bold]{len(targets)}[/bold] Zotero items via Crossref / arXiv / bioRxiv / OpenReview / S2...")
    with Progress(SpinnerColumn(), TextColumn("[progress.description]{task.description}"), console=console) as prog:
        task = prog.add_task("Auditing items...", total=len(targets))
        results: list[tuple[dict, list[str]]] = [({}, [])] * len(targets)

        def _worker(idx_item: tuple[int, dict]) -> tuple[int, tuple[dict, list[str]]]:
            idx, item = idx_item
            return idx, rules.check_zotero_item(item)

        with ThreadPoolExecutor(max_workers=4) as ex:
            completed = 0
            for idx, res in ex.map(_worker, enumerate(targets)):
                results[idx] = res
                completed += 1
                prog.update(task, completed=completed, description=f"Checked [{completed}/{len(targets)}]")

    net.save_cache()

    ops: list[dict] = []
    report = ["# Check", ""]
    for item, (fields, notes) in zip(targets, results):
        if not extract_pinned_citekey(item.get("extra")):
            base_extra = fields.get("extra", item.get("extra"))
            fields["extra"] = set_pinned_citekey(base_extra, default_citekey_from_zotero(item))
            notes.append("pin citation key")
        if fields:
            ops.append(
                {
                    "op": "update",
                    "key": item["key"],
                    "fields": fields,
                    "why": "; ".join(notes) or "metadata cleanup",
                }
            )
        if notes:
            report.append(f"- {item.get('title', '')[:80]} ({item['key']}) — {'; '.join(notes)}")

    dups = rules.find_zotero_duplicates(view.items)
    report.insert(1, f"{len(targets)} items checked, {len(ops)} to update, {len(dups)} duplicate pairs in the library.")
    if dups:
        report += ["", "## Duplicates (merge in Zotero -> Duplicate Items)", ""]
        report += [
            f"- {a.get('title', '')[:70]} ({a['key']}) / {b.get('title', '')[:70]} ({b['key']}) — {why}"
            for a, b, why in dups
        ]

    json_path, md_path = write_change_plan(cfg.out_dir, "check", ops, report)
    console.print(f"[bold]Plan written:[/bold] [cyan]{md_path}[/cyan] ({len(ops)} updates, {len(dups)} duplicate pairs)")

    if ops:
        tbl = Table(title=f"Proposed Zotero Updates ({len(ops)})")
        tbl.add_column("Key", style="cyan", no_wrap=True)
        tbl.add_column("Title")
        tbl.add_column("Why", style="green")
        for op in ops[:30]:
            it = view.by_key.get(op["key"], {})
            tbl.add_row(op["key"], (it.get("title") or "")[:55], op.get("why", "")[:70])
        console.print(tbl)
        if len(ops) > 30:
            console.print(f"[dim]... and {len(ops) - 30} more (see {md_path})[/dim]")

    if not ops:
        return
    if not apply_changes:
        console.print(f"[yellow]Dry run:[/yellow] review [cyan]{md_path}[/cyan], then re-run with `--apply` to push via Zotero Web API.")
        return

    if not yes and not click.confirm(f"Apply {len(ops)} updates directly to your Zotero library?"):
        console.print("Aborted — no changes written to Zotero.")
        return

    stats, log_lines, undo_ops, _ = client.apply_ops(ops, dry_run=False)
    undo_path = json_path.with_suffix(".undo.json")
    log_path = json_path.with_suffix(".applied.log")
    undo_path.write_text(json.dumps(undo_ops, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    log_path.write_text(json.dumps(stats) + "\n\n" + "\n".join(log_lines) + "\n", encoding="utf-8")

    console.print(f"[bold green]Applied:[/bold green] {stats}")
    console.print(f"Undo snapshot saved to [cyan]{undo_path}[/cyan] (revert with `cite zotero undo {undo_path}`).")
    client.pull()


@zotero_group.command("undo")
@click.argument("undo_file", type=click.Path(exists=True, path_type=Path))
@click.option("--yes", is_flag=True, help="Skip confirmation prompt.")
def zotero_undo(undo_file: Path, yes: bool) -> None:
    """Revert a previous `--apply` run using its `.undo.json` snapshot."""
    cfg = load_config()
    try:
        client = ZoteroClient(cfg)
    except RuntimeError as exc:
        raise click.ClickException(str(exc))

    undo_ops = json.loads(undo_file.read_text(encoding="utf-8"))
    if not yes and not click.confirm(f"Revert {len(undo_ops)} Zotero operations from {undo_file.name}?"):
        console.print("Aborted.")
        return

    reverted, errors = client.revert_undo(undo_ops)
    console.print(f"[bold green]Reverted {reverted}/{len(undo_ops)} operations.[/bold green]")
    for err in errors:
        console.print(f"[red]Error:[/red] {err}")
    client.pull()


# ---------------------------------------------------------------------------
# `cite readinglist` subgroup (Google Doc reading list <-> Zotero)
# ---------------------------------------------------------------------------
@main.group("readinglist")
def readinglist_group() -> None:
    """Sync and diff your Google Doc reading list (`.docx` export) with Zotero."""


@readinglist_group.command("diff")
@click.argument("source", type=str, required=False, default=None)
def readinglist_diff(source: str | None) -> None:
    """Diff your reading list (Google Doc from .env, URL/ID, or local .docx) against the previous snapshot."""
    cfg = load_config()
    try:
        docx_path, how = rl.resolve_readinglist_source(source, cfg.reading_list_doc_id, cfg.cache_dir)
    except RuntimeError as exc:
        raise click.ClickException(str(exc))

    if how != "local":
        console.print(f"[dim]Fetched live Google Doc via {how} -> {docx_path}[/dim]")

    prev = rl.get_latest_baseline(cfg.readinglist_state_dir)
    entries = rl.parse_docx(docx_path)
    if not prev:
        console.print(f"Parsed [bold]{len(entries)}[/bold] entries (no previous baseline in {cfg.readinglist_state_dir}).")
        return

    changes = rl.diff_reading_lists(rl.parse_docx(prev), entries)
    console.print(
        f"Diff vs [cyan]{prev.name}[/cyan] ({len(entries)} total entries): "
        f"[green]+{len(changes['added'])} added[/green], "
        f"[red]-{len(changes['removed'])} removed[/red], "
        f"[yellow]{len(changes['moved'])} moved[/yellow], "
        f"{len(changes['comments'])} comments edited."
    )
    for e in changes["added"][:35]:
        console.print(f"  [green]+[/green] {' > '.join(e['path'][-2:])}: {e['clean_title'][:80]}")
    for e in changes["removed"][:25]:
        console.print(f"  [red]-[/red] {e['clean_title'][:80]}")
    for old_e, new_e in changes["moved"][:15]:
        console.print(f"  [yellow]~[/yellow] {new_e['clean_title'][:60]}: {' > '.join(old_e['path'][-2:])} -> {' > '.join(new_e['path'][-2:])}")


@readinglist_group.command("sync")
@click.argument("source", type=str, required=False, default=None)
@click.option("--offline", is_flag=True, help="Use cached Zotero library without syncing first.")
@click.option("--apply", "apply_changes", is_flag=True, help="Apply planned creates/moves directly to Zotero via Web API.")
@click.option("--yes", is_flag=True, help="Skip confirmation prompt when applying.")
def readinglist_sync(source: str | None, offline: bool, apply_changes: bool, yes: bool) -> None:
    """Sync your Google Doc reading list (from .env, URL/ID, or local .docx) into Zotero."""
    cfg = load_config()
    try:
        docx_path, how = rl.resolve_readinglist_source(source, cfg.reading_list_doc_id, cfg.cache_dir)
    except RuntimeError as exc:
        raise click.ClickException(str(exc))

    if how != "local":
        console.print(f"[dim]Fetched live Google Doc via {how} -> {docx_path}[/dim]")

    net.configure(cfg.scholar_cache_path)
    client, _ = _sync_or_load_zotero(cfg, offline=offline)
    view = client.load_library_view()

    with Progress(SpinnerColumn(), TextColumn("[progress.description]{task.description}"), console=console) as prog:
        prog.add_task(f"Parsing & resolving {docx_path.name}...", total=None)
        plan = rl.plan_readinglist_sync(
            docx_path=docx_path,
            lib_view=view,
            state_dir=cfg.readinglist_state_dir,
            root_collection=cfg.zotero_root_collection,
            reading_list_collection=cfg.zotero_reading_list_collection,
            save_state=apply_changes,
        )

    json_path, md_path = write_change_plan(cfg.out_dir, "readinglist", plan.ops, plan.report_lines)
    n_create = sum(o["op"] == "create" for o in plan.ops)
    n_collect = sum(o["op"] == "collect" for o in plan.ops)
    n_uncollect = sum(o["op"] == "uncollect" for o in plan.ops)

    console.print(
        f"Parsed [bold]{plan.entries_count}[/bold] entries ({plan.already_in_zotero} already mapped in Zotero): "
        f"[green]{n_create} to create[/green], [cyan]{n_collect} to file[/cyan], "
        f"[yellow]{n_uncollect} to un-file[/yellow], [red]{len(plan.unresolved)} unresolved[/red]."
    )
    console.print(f"Report written to [cyan]{md_path}[/cyan]")

    if not plan.ops:
        console.print("[green]Reading list is already in sync with Zotero![/green]")
        return

    if not apply_changes:
        console.print(f"[yellow]Dry run:[/yellow] review [cyan]{md_path}[/cyan], then re-run with `--apply` to sync into Zotero.")
        return

    if not yes and not click.confirm(f"Apply {len(plan.ops)} reading-list operations to Zotero?"):
        console.print("Aborted — no changes written to Zotero.")
        return

    stats, log_lines, undo_ops, created_map = client.apply_ops(plan.ops, dry_run=False, pin_new_citekeys=True)
    undo_path = json_path.with_suffix(".undo.json")
    log_path = json_path.with_suffix(".applied.log")
    undo_path.write_text(json.dumps(undo_ops, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    log_path.write_text(json.dumps(stats) + "\n\n" + "\n".join(log_lines) + "\n", encoding="utf-8")

    # Record newly created Zotero keys in mapping.json
    if created_map and cfg.readinglist_mapping_path.exists():
        mapping = json.loads(cfg.readinglist_mapping_path.read_text(encoding="utf-8"))
        mapping.update(created_map)
        cfg.readinglist_mapping_path.write_text(json.dumps(mapping, indent=1, ensure_ascii=False), encoding="utf-8")

    console.print(f"[bold green]Applied:[/bold green] {stats}")
    console.print(f"Undo snapshot saved to [cyan]{undo_path}[/cyan].")
    client.pull()


# ---------------------------------------------------------------------------
# `cite export` (Zotero -> clean / abbreviated `.bib`)
# ---------------------------------------------------------------------------
@main.command("export")
@click.option("-o", "--output", "output_bib", type=click.Path(path_type=Path), required=True, help="Output .bib path.")
@click.option("--collection", "collection_query", type=str, default=None, help="Filter to a Zotero collection name, key, or path (e.g. 'Reading list' or 'references > Reading list > RNA').")
@click.option("--abbreviate/--no-abbreviate", default=True, help="Abbreviate journal names to ACS/ISO 4 style.")
@click.option("--protect-acronyms/--no-protect-acronyms", default=True, help="Protect acronym capitalization in titles.")
@click.option("--offline", is_flag=True, help="Use cached Zotero library and local abbreviation maps only.")
def export_cmd(
    output_bib: Path,
    collection_query: str | None,
    abbreviate: bool,
    protect_acronyms: bool,
    offline: bool,
) -> None:
    """Export your Zotero library (or a specific collection) to a clean, abbreviated `.bib` file."""
    cfg = load_config()
    client, all_entries = _sync_or_load_zotero(cfg, offline=offline)

    if collection_query:
        view = client.load_library_view()
        entries = view.items_in_collection(collection_query)
        if not entries:
            raise click.ClickException(f"No items found in collection matching '{collection_query}'.")
        console.print(f"Selected [bold]{len(entries)}[/bold] entries from collection [cyan]{collection_query}[/cyan].")
    else:
        entries = all_entries

    cleaned = [clean_entry(e, strip_fields=DEFAULT_STRIP_FIELDS, protect_acronyms=protect_acronyms) for e in entries]

    if abbreviate:
        abbrev = JournalAbbreviator(
            map_path=cfg.journal_map_path,
            cache_path=cfg.journal_cache_path,
            mailto=cfg.crossref_mailto,
            use_api=not offline,
        )
        cleaned, stats = abbrev.abbreviate_entries(cleaned)
        console.print(
            f"Abbreviations: [green]{stats.abbreviated}[/green] abbreviated, "
            f"{stats.preprints} preprints, {stats.already_abbreviated} already short, "
            f"[yellow]{len(stats.unknown)}[/yellow] unknown."
        )

    save_bib_file(cleaned, output_bib)
    console.print(f"[bold green]Exported {len(cleaned)} entries to {output_bib}.[/bold green]")


# ---------------------------------------------------------------------------
# `cite clean` (Project `.bib` <-> Zotero)
# ---------------------------------------------------------------------------
@main.command("clean")
@click.argument("input_bib", type=click.Path(exists=True, path_type=Path))
@click.option("-o", "--output", "output_bib", type=click.Path(path_type=Path), required=True, help="Output cleaned .bib path.")
@click.option("--ref", "ref_bib", type=click.Path(exists=True, path_type=Path), default=None, help="Use a local .bib file as reference instead of Zotero.")
@click.option("--offline", is_flag=True, help="Use cached Zotero library and local abbreviation maps only.")
@click.option("--enrich", is_flag=True, help="Enrich preprints, missing DOIs, and truncated authors via Crossref/OpenAlex.")
@click.option("--abbreviate/--no-abbreviate", default=True, help="Abbreviate journal names to ACS/ISO 4 style.")
@click.option("--deduplicate/--no-deduplicate", default=False, help="Drop duplicate entries (by default duplicates are only reported as warnings to avoid breaking LaTeX \\cite keys).")
@click.option("--protect-acronyms/--no-protect-acronyms", default=True, help="Protect acronym capitalization in titles.")
@click.option("--missing-out", type=click.Path(path_type=Path), default=None, help="Write unmatched entries to a separate .bib file.")
@click.option("--push-missing", is_flag=True, help="Push unmatched entries into Zotero.")
@click.option("--collection", "collection_name", type=str, default=None, help="Target Zotero collection name/key when using --push-missing.")
@click.option("--pin-keys", is_flag=True, help="Pin your project's custom cite keys into matched Zotero items' Extra field.")
@click.option("--dry-run", is_flag=True, help="Preview actions without writing output files or modifying Zotero.")
@click.option("--yes", is_flag=True, help="Skip confirmation prompts for Zotero writes.")
def clean_cmd(
    input_bib: Path,
    output_bib: Path,
    ref_bib: Path | None,
    offline: bool,
    enrich: bool,
    abbreviate: bool,
    deduplicate: bool,
    protect_acronyms: bool,
    missing_out: Path | None,
    push_missing: bool,
    collection_name: str | None,
    pin_keys: bool,
    dry_run: bool,
    yes: bool,
) -> None:
    """Reconcile a project `.bib` against Zotero, enrich metadata, abbreviate journals, and format cleanly."""
    cfg = load_config()
    project_entries = load_bib_file(input_bib)
    console.print(f"Loaded [bold]{len(project_entries)}[/bold] entries from [cyan]{input_bib}[/cyan].")

    # 1. Load reference library (local --ref OR Zotero)
    zotero_client: ZoteroClient | None = None
    ref_entries: list[BibEntry] = []
    if ref_bib is not None:
        ref_entries = load_bib_file(ref_bib)
        console.print(f"Using local reference [cyan]{ref_bib}[/cyan] ({len(ref_entries)} entries).")
    elif cfg.has_zotero_credentials:
        zotero_client, ref_entries = _sync_or_load_zotero(cfg, offline=offline)
    else:
        console.print("[yellow]No Zotero credentials or --ref provided; running standalone clean without reference matching.[/yellow]")

    # 2. Match project entries against reference library (preserving custom project citekeys!)
    matched_entries: list[BibEntry] = []
    missing_entries: list[BibEntry] = []
    matched_zotero_pairs: list[tuple[str, BibEntry]] = []
    match_counts = {"doi": 0, "arxiv": 0, "exact_title": 0, "fuzzy_title": 0}

    if ref_entries:
        index = ReferenceIndex(ref_entries)
        for entry in project_entries:
            res = index.match(entry)
            if res is not None:
                merged = res.reference.copy()
                merged.key = entry.key
                if not merged.doi and entry.doi:
                    merged.fields["doi"] = entry.doi
                matched_entries.append(merged)
                match_counts[res.method] += 1
                if res.reference.zotero_key:
                    matched_zotero_pairs.append((entry.key, res.reference))
            else:
                matched_entries.append(entry.copy())
                missing_entries.append(entry.copy())

        console.print(
            f"Matched [bold green]{sum(match_counts.values())}[/bold green]/{len(project_entries)} "
            f"(DOI: {match_counts['doi']}, arXiv: {match_counts['arxiv']}, "
            f"exact title: {match_counts['exact_title']}, fuzzy: {match_counts['fuzzy_title']}); "
            f"[yellow]{len(missing_entries)}[/yellow] not in reference."
        )
    else:
        matched_entries = [e.copy() for e in project_entries]

    # 3. Optional enrichment via Crossref & OpenAlex
    if enrich:
        if offline:
            console.print("[yellow]Skipping --enrich because --offline was specified.[/yellow]")
        else:
            enricher = MetadataEnricher(mailto=cfg.crossref_mailto)
            targets = [e for e in matched_entries if needs_enrichment(e)]
            console.print(f"Enriching [bold]{len(targets)}[/bold] candidate entries via Crossref & OpenAlex...")
            proposals = enricher.enrich_entries(targets, only_needed=False)
            _print_proposals(proposals)
            prop_by_key = {p.original.key: p.enriched for p in proposals}
            matched_entries = [prop_by_key.get(e.key, e) for e in matched_entries]

    # 4. Lint & clean fields + duplicate check
    cleaned = [
        clean_entry(e, strip_fields=DEFAULT_STRIP_FIELDS, protect_acronyms=protect_acronyms)
        for e in matched_entries
    ]
    dedup_res = deduplicate_entries(cleaned)
    if dedup_res.removed_duplicates:
        if deduplicate:
            cleaned = dedup_res.entries
            console.print(f"[yellow]Removed {len(dedup_res.removed_duplicates)} duplicate entries:[/yellow]")
        else:
            console.print(
                f"[yellow]Warning: found {len(dedup_res.removed_duplicates)} duplicate entries "
                f"(kept to preserve LaTeX \\cite keys; pass --deduplicate to drop):[/yellow]"
            )
        for rem, kept in dedup_res.removed_duplicates:
            console.print(f"  - [red]{rem}[/red] duplicates [green]{kept}[/green]")

    # 5. Journal abbreviation
    if abbreviate:
        abbrev = JournalAbbreviator(
            map_path=cfg.journal_map_path,
            cache_path=cfg.journal_cache_path,
            mailto=cfg.crossref_mailto,
            use_api=not offline,
        )
        cleaned, stats = abbrev.abbreviate_entries(cleaned)
        console.print(
            f"Abbreviations: [green]{stats.abbreviated}[/green] abbreviated "
            f"({stats.api_resolved} via Crossref), {stats.preprints} preprints, "
            f"{stats.already_abbreviated} already short, [yellow]{len(stats.unknown)}[/yellow] unknown."
        )
        if stats.unknown:
            unk_table = Table(title="Unrecognized Venues (add to data/journal_abbreviations.json)")
            unk_table.add_column("Venue")
            unk_table.add_column("Count", justify="right")
            for venue, cnt in sorted(stats.unknown.items()):
                unk_table.add_row(venue, str(cnt))
            console.print(unk_table)

    # 6. Write outputs
    if dry_run:
        console.print("[yellow]Dry run enabled — no files written and no Zotero mutations performed.[/yellow]")
        return

    save_bib_file(cleaned, output_bib)
    console.print(f"[bold green]Saved {len(cleaned)} cleaned entries to {output_bib}.[/bold green]")

    if missing_out and missing_entries:
        save_bib_file([clean_entry(e) for e in missing_entries], missing_out)
        console.print(f"Saved {len(missing_entries)} missing entries to [cyan]{missing_out}[/cyan].")

    # 7. Optional Zotero writes (--push-missing / --pin-keys)
    if push_missing and missing_entries:
        if zotero_client is None:
            console.print("[red]Cannot --push-missing without Zotero Web API credentials.[/red]")
        else:
            target_col_name = collection_name or cfg.zotero_default_collection or cfg.zotero_root_collection
            col_key = zotero_client.resolve_collection_key(target_col_name) if target_col_name else None
            if target_col_name and col_key is None:
                console.print(f"[yellow]Warning: Zotero collection '{target_col_name}' not found; adding to root library.[/yellow]")
            if yes or click.confirm(f"Push {len(missing_entries)} missing entries into Zotero?"):
                res = zotero_client.create_entries(
                    missing_entries,
                    collection_key=col_key,
                    tags=["auto-imported"],
                    pin_citekey=True,
                )
                console.print(
                    f"[bold green]Pushed to Zotero:[/bold green] "
                    f"{len(res['successful'])} created, {len(res['failed'])} failed."
                )

    if pin_keys and matched_zotero_pairs:
        if zotero_client is None:
            console.print("[red]Cannot --pin-keys without Zotero Web API credentials.[/red]")
        else:
            to_pin = [
                (pkey, zentry)
                for pkey, zentry in matched_zotero_pairs
                if zentry.zotero_key and zentry.pinned_key != pkey
            ]
            if to_pin and (yes or click.confirm(f"Pin custom cite keys on {len(to_pin)} Zotero items?")):
                pinned_count = 0
                for pkey, zentry in to_pin:
                    if zentry.zotero_key and zotero_client.update_entry_fields(
                        zentry.zotero_key, zentry, pin_citekey=pkey
                    ):
                        pinned_count += 1
                console.print(f"[bold green]Pinned cite keys on {pinned_count} Zotero items.[/bold green]")


# ---------------------------------------------------------------------------
# `cite abbreviate` & `cite diff`
# ---------------------------------------------------------------------------
@main.command("abbreviate")
@click.argument("input_bib", type=click.Path(exists=True, path_type=Path))
@click.option("-o", "--output", "output_bib", type=click.Path(path_type=Path), required=True, help="Output abbreviated .bib path.")
@click.option("--no-api", is_flag=True, help="Disable Crossref API fallback for unknown journals.")
def abbreviate_cmd(input_bib: Path, output_bib: Path, no_api: bool) -> None:
    """Abbreviate journal names in a `.bib` file to ACS / ISO 4 style."""
    cfg = load_config()
    entries = load_bib_file(input_bib)
    abbrev = JournalAbbreviator(
        map_path=cfg.journal_map_path,
        cache_path=cfg.journal_cache_path,
        mailto=cfg.crossref_mailto,
        use_api=not no_api,
    )
    updated, stats = abbrev.abbreviate_entries(entries)
    save_bib_file(updated, output_bib)
    console.print(
        f"[bold green]Saved {len(updated)} entries to {output_bib}[/bold green] "
        f"(abbreviated: {stats.abbreviated}, preprints: {stats.preprints}, "
        f"already short: {stats.already_abbreviated}, unknown: {len(stats.unknown)})."
    )
    if stats.unknown:
        unk_table = Table(title="Unrecognized Venues")
        unk_table.add_column("Venue")
        unk_table.add_column("Count", justify="right")
        for venue, cnt in sorted(stats.unknown.items()):
            unk_table.add_row(venue, str(cnt))
        console.print(unk_table)


@main.command("diff")
@click.argument("old_bib", type=click.Path(exists=True, path_type=Path))
@click.argument("new_bib", type=click.Path(exists=True, path_type=Path))
@click.option("--limit", type=int, default=30, help="Maximum number of modified entries to print.")
def diff_cmd(old_bib: Path, new_bib: Path, limit: int) -> None:
    """Show a field-level diff between two `.bib` files."""
    old_entries = load_bib_file(old_bib)
    new_entries = load_bib_file(new_bib)
    d = diff_entries(old_entries, new_entries)

    console.print(
        f"Added: [green]{len(d.added)}[/green] | "
        f"Removed: [red]{len(d.removed)}[/red] | "
        f"Modified: [yellow]{len(d.modified)}[/yellow] | "
        f"Unchanged: {d.unchanged}"
    )

    if d.added:
        console.print(f"[green]+ Added ({len(d.added)}):[/green] " + ", ".join(d.added[:20]))
    if d.removed:
        console.print(f"[red]- Removed ({len(d.removed)}):[/red] " + ", ".join(d.removed[:20]))

    if d.modified:
        table = Table(title=f"Modified Entries (showing up to {limit} of {len(d.modified)})")
        table.add_column("Key", style="cyan", no_wrap=True)
        table.add_column("Field Changes")
        for m in d.modified[:limit]:
            lines = []
            for fname, (ov, nv) in m.changed_fields.items():
                lines.append(f"[bold]{fname}[/bold]: [red]{(ov or '—')[:45]}[/red] -> [green]{(nv or '—')[:55]}[/green]")
            table.add_row(m.key, "\n".join(lines))
        console.print(table)


if __name__ == "__main__":
    main()
