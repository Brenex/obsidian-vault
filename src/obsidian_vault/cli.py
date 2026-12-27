"""Typer CLI entrypoint for obsidian-vault."""

from __future__ import annotations

import csv
import json
import logging
from dataclasses import asdict
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from obsidian_vault.config import Settings, load_settings
from obsidian_vault.delicious_import import DeliciousItem, ImportSummary, import_delicious_xml
from obsidian_vault.launchd import install_launchd_plist, uninstall_launchd_plist
from obsidian_vault.models import VALID_MEDIA_TYPES, LookupError, MediaType
from obsidian_vault.normalize import normalize_barcode
from obsidian_vault.plugin import install_obsidian_plugin, uninstall_obsidian_plugin
from obsidian_vault.providers.http import ApiClient
from obsidian_vault.providers.router import enrich_media
from obsidian_vault.queue import (
    ProcessSummary,
    inbox_paths,
    ingest_single_barcode,
    process_queue,
    read_queue,
    resolve_media_type,
    retry_failed_rows,
)
from obsidian_vault.rate_limit import RateLimitRegistry
from obsidian_vault.scaffold import init_vault
from obsidian_vault.vault_writer import build_barcode_index
from obsidian_vault.watcher import watch_vault

app = typer.Typer(
    name="obsidian-vault",
    help="Automated physical media cataloging pipeline for Obsidian Bases.",
    no_args_is_help=True,
)
console = Console()

VaultOpt = Annotated[
    Path | None,
    typer.Option("--vault", help="Target Obsidian vault root"),
]
EnvFileOpt = Annotated[
    Path | None,
    typer.Option("--env-file", help="Path to .env file"),
]


def _resolve_vault(env_file: Path | None, vault: Path | None) -> tuple[Settings, Path]:
    settings = load_settings(env_file=env_file, vault_override=vault)
    vault_root = settings.require_vault_root(vault)
    return settings, vault_root


@app.command("init-vault")
def cmd_init_vault(
    vault: VaultOpt = None,
    env_file: EnvFileOpt = None,
    overwrite_bases: Annotated[
        bool,
        typer.Option("--overwrite-bases", help="Overwrite Catalog.base and ObsidianVault.md"),
    ] = False,
) -> None:
    """Scaffold _inbox/, Library/, Assets/Covers/, Catalog.base, and ObsidianVault.md."""
    _, vault_root = _resolve_vault(env_file, vault)
    written = init_vault(vault_root, overwrite_bases=overwrite_bases)
    console.print(f"[green]Initialized obsidian-vault structure in[/green] {vault_root}")
    for path in written:
        console.print(f"  - Wrote {path.relative_to(vault_root)}")


@app.command("process")
def cmd_process(
    vault: VaultOpt = None,
    env_file: EnvFileOpt = None,
    refresh: Annotated[
        bool,
        typer.Option("--refresh", help="Refresh existing notes while preserving user fields"),
    ] = False,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Inspect queue without writing files or calling APIs")
    ] = False,
    limit: Annotated[
        int | None, typer.Option("--limit", min=1, help="Max queue rows to process in this run")
    ] = None,
    as_json: Annotated[
        bool, typer.Option("--json", help="Emit machine-readable JSON summary to stdout")
    ] = False,
) -> None:
    """Process _inbox/media_queue.csv once."""
    settings, vault_root = _resolve_vault(env_file, vault)
    summary = process_queue(
        settings,
        vault_root=vault_root,
        refresh=refresh,
        dry_run=dry_run,
        limit=limit,
    )
    if as_json:
        typer.echo(json.dumps(asdict(summary)))
    else:
        _print_summary(summary)


@app.command("add")
def cmd_add(
    barcode: Annotated[str, typer.Argument(help="ISBN, UPC, or EAN barcode to catalog")],
    media_type: Annotated[
        str,
        typer.Option("--type", "-t", help="book, movie, music, game, or auto (ISBN -> book)"),
    ] = "auto",
    fmt: Annotated[
        str,
        typer.Option("--format", "-f", help="Physical format (e.g., Hardcover, 4K UHD, PS5)"),
    ] = "",
    refresh: Annotated[
        bool,
        typer.Option("--refresh", help="Refresh existing note while preserving user fields"),
    ] = False,
    vault: VaultOpt = None,
    env_file: EnvFileOpt = None,
    as_json: Annotated[
        bool, typer.Option("--json", help="Emit machine-readable JSON result to stdout")
    ] = False,
) -> None:
    """Enrich and catalog a single barcode directly into the vault (without CSV queue)."""
    settings, vault_root = _resolve_vault(env_file, vault)
    try:
        note_path, action, source = ingest_single_barcode(
            settings,
            vault_root=vault_root,
            barcode=barcode,
            media_type=media_type,
            fmt=fmt,
            refresh=refresh,
        )
    except LookupError as exc:
        if as_json:
            typer.echo(
                json.dumps(
                    {
                        "ok": False,
                        "barcode": barcode,
                        "error_code": exc.error_code,
                        "reason": exc.reason,
                    }
                )
            )
        else:
            console.print(f"[red]Lookup failed ({exc.error_code}):[/red] {exc.reason}")
        raise typer.Exit(code=1) from exc

    rel = note_path.relative_to(vault_root).as_posix()
    if as_json:
        typer.echo(
            json.dumps(
                {
                    "ok": True,
                    "barcode": barcode,
                    "action": action,
                    "note_path": rel,
                    "source": source,
                }
            )
        )
    else:
        console.print(f"[green]{action}[/green] {rel} [dim](source: {source})[/dim]")


@app.command("lookup")
def cmd_lookup(
    barcode: Annotated[str, typer.Argument(help="ISBN, UPC, or EAN barcode to inspect")],
    media_type: Annotated[
        str,
        typer.Option("--type", "-t", help="book, movie, music, game, or auto (ISBN -> book)"),
    ] = "auto",
    fmt: Annotated[
        str,
        typer.Option("--format", "-f", help="Optional format hint for provider ranking"),
    ] = "",
    env_file: EnvFileOpt = None,
) -> None:
    """Dry-lookup a single barcode against APIs and print resolved metadata without writing."""
    settings = load_settings(env_file=env_file)
    try:
        resolved_type = resolve_media_type(media_type, barcode)
        norm = normalize_barcode(barcode, resolved_type)
        with ApiClient(settings) as client:
            media = enrich_media(client, resolved_type, norm, fmt)
    except LookupError as exc:
        console.print(f"[red]Lookup failed ({exc.error_code}):[/red] {exc.reason}")
        raise typer.Exit(code=1) from exc

    table = Table(title=f"obsidian-vault Lookup — {media.barcode}")
    table.add_column("Field", style="bold")
    table.add_column("Value")
    table.add_row("Title", media.title)
    table.add_row("Media Type", media.media_type)
    table.add_row("Creator", media.creator or "—")
    table.add_row("Release Year", str(media.release_year) if media.release_year else "—")
    table.add_row("Format", media.format or "—")
    table.add_row("Genres", ", ".join(media.genres) if media.genres else "—")
    table.add_row("Source", media.source or "—")
    table.add_row("Cover Candidates", str(len(media.cover_candidates)))
    if media.synopsis:
        preview = media.synopsis[:180] + ("..." if len(media.synopsis) > 180 else "")
        table.add_row("Synopsis", preview)
    console.print(table)


@app.command("watch")
def cmd_watch(
    vault: VaultOpt = None,
    env_file: EnvFileOpt = None,
    refresh: Annotated[
        bool,
        typer.Option("--refresh", help="Refresh existing notes while preserving user fields"),
    ] = False,
    notify: Annotated[
        bool,
        typer.Option("--notify", help="Send a macOS notification when a batch is processed"),
    ] = False,
) -> None:
    """Continuously watch _inbox/media_queue.csv for new scans from iCloud Drive."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    settings, vault_root = _resolve_vault(env_file, vault)
    console.print(f"[cyan]Watching[/cyan] {vault_root / '_inbox' / 'media_queue.csv'} ...")
    try:
        watch_vault(
            settings,
            vault_root=vault_root,
            refresh=refresh,
            notify=notify,
            on_batch=_print_summary,
        )
    except KeyboardInterrupt:
        console.print("\n[yellow]Stopped obsidian-vault watcher.[/yellow]")


@app.command("import-delicious")
def cmd_import_delicious(
    xml_path: Annotated[
        Path,
        typer.Argument(
            exists=True,
            dir_okay=False,
            readable=True,
            help="Path to Delicious Library XML export file",
        ),
    ],
    vault: VaultOpt = None,
    env_file: EnvFileOpt = None,
    no_enrich: Annotated[
        bool,
        typer.Option(
            "--no-enrich",
            help="Import directly from XML without calling external metadata APIs",
        ),
    ] = False,
    refresh: Annotated[
        bool,
        typer.Option("--refresh", help="Refresh existing notes while preserving user fields"),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Preview items without writing files or calling APIs"),
    ] = False,
    use_today_date: Annotated[
        bool,
        typer.Option(
            "--use-today-date",
            help="Set date_added to today instead of Delicious Library's creationDate",
        ),
    ] = False,
    media_type: Annotated[
        str | None,
        typer.Option(
            "--type",
            "-t",
            help="Only import one media type: book, movie, music, or game",
        ),
    ] = None,
    limit: Annotated[
        int | None,
        typer.Option("--limit", min=1, help="Max items to import in this run"),
    ] = None,
    quiet: Annotated[
        bool,
        typer.Option("--quiet", "-q", help="Only print the final summary table"),
    ] = False,
) -> None:
    """Import a Delicious Library XML export into the vault with hybrid API enrichment."""
    settings, vault_root = _resolve_vault(env_file, vault)

    resolved_filter: MediaType | None = None
    if media_type is not None:
        normalized_mt = media_type.strip().lower()
        if normalized_mt not in VALID_MEDIA_TYPES:
            console.print(
                f"[red]Invalid --type '{media_type}'.[/red] "
                f"Expected one of: {', '.join(VALID_MEDIA_TYPES)}."
            )
            raise typer.Exit(code=1)
        resolved_filter = normalized_mt  # type: ignore[assignment]

    def _progress(idx: int, total: int, item: DeliciousItem, action: str, source: str) -> None:
        if quiet:
            return
        if action in ("created", "refreshed"):
            style = "green"
        elif action in ("skipped", "would_create", "would_refresh"):
            style = "dim"
        else:
            style = "red"
        fmt_label = f" [{item.format}]" if item.format else ""
        console.print(
            f"[{idx}/{total}] [{style}]{action}[/{style}] "
            f"{item.media_type}: {item.title}{fmt_label} [dim]({source})[/dim]"
        )

    summary = import_delicious_xml(
        settings,
        vault_root=vault_root,
        xml_path=xml_path.expanduser().resolve(),
        enrich=not no_enrich,
        refresh=refresh,
        dry_run=dry_run,
        use_today_date=use_today_date,
        media_type_filter=resolved_filter,
        limit=limit,
        on_progress=_progress,
    )
    _print_import_summary(summary)


@app.command("retry-failed")
def cmd_retry_failed(
    vault: VaultOpt = None,
    env_file: EnvFileOpt = None,
    error_code: Annotated[
        str | None, typer.Option("--error-code", help="Only retry rows matching this error_code")
    ] = None,
    as_json: Annotated[
        bool, typer.Option("--json", help="Emit machine-readable JSON result to stdout")
    ] = False,
) -> None:
    """Move failed rows from _inbox/media_failed.csv back into _inbox/media_queue.csv."""
    settings, vault_root = _resolve_vault(env_file, vault)
    moved = retry_failed_rows(vault_root, state_dir=settings.state_dir, error_code=error_code)
    if as_json:
        typer.echo(json.dumps({"requeued": moved}))
    else:
        console.print(f"[green]Re-queued {moved} failed row(s).[/green]")


@app.command("status")
def cmd_status(
    vault: VaultOpt = None,
    env_file: EnvFileOpt = None,
    as_json: Annotated[
        bool, typer.Option("--json", help="Emit machine-readable JSON status to stdout")
    ] = False,
) -> None:
    """Show queue counts, library totals by media type, and UPCitemdb daily quota."""
    settings, vault_root = _resolve_vault(env_file, vault)
    queue_path, processed_path, failed_path = inbox_paths(vault_root)

    queued_rows, _ = read_queue(queue_path)
    processed_count = _count_csv_data_rows(processed_path)
    failed_count = _count_csv_data_rows(failed_path)

    notes_by_type: dict[str, int] = {}
    for media_type in VALID_MEDIA_TYPES:
        folder = vault_root / "Library" / media_type
        notes_by_type[media_type] = len(list(folder.glob("*.md"))) if folder.exists() else 0

    indexed = len(build_barcode_index(vault_root))
    registry = RateLimitRegistry(settings)
    upc_remaining = registry.upcitemdb_daily.remaining()
    upc_limit = registry.upcitemdb_daily.daily_limit

    if as_json:
        typer.echo(
            json.dumps(
                {
                    "vault_root": str(vault_root),
                    "queued": len(queued_rows),
                    "processed": processed_count,
                    "failed": failed_count,
                    "notes": notes_by_type,
                    "indexed_barcodes": indexed,
                    "upcitemdb_remaining": upc_remaining,
                    "upcitemdb_limit": upc_limit,
                }
            )
        )
        return

    table = Table(title=f"obsidian-vault Status — {vault_root}")
    table.add_column("Metric", style="bold")
    table.add_column("Value", justify="right")

    table.add_row("Queued (_inbox/media_queue.csv)", str(len(queued_rows)))
    table.add_row("Processed (_inbox/media_processed.csv)", str(processed_count))
    table.add_row("Failed (_inbox/media_failed.csv)", str(failed_count))

    for media_type in VALID_MEDIA_TYPES:
        table.add_row(f"Notes: Library/{media_type}", str(notes_by_type[media_type]))

    table.add_row("Indexed barcode keys", str(indexed))
    table.add_row(
        "UPCitemdb daily remaining",
        f"{upc_remaining} / {upc_limit}",
    )
    console.print(table)


@app.command("doctor")
def cmd_doctor(
    vault: VaultOpt = None,
    env_file: EnvFileOpt = None,
    ping: Annotated[
        bool,
        typer.Option("--ping", help="Test live connectivity to configured external APIs"),
    ] = False,
) -> None:
    """Validate vault scaffolding, iCloud download state, API credentials, and quotas."""
    settings = load_settings(env_file=env_file, vault_override=vault)
    vault_root = vault.expanduser().resolve() if vault else settings.vault_root

    table = Table(title="obsidian-vault Doctor")
    table.add_column("Check", style="bold")
    table.add_column("Status")
    table.add_column("Details")

    if vault_root is None:
        table.add_row("VAULT_ROOT", "[red]MISSING[/red]", "Set VAULT_ROOT in .env or pass --vault")
    elif not vault_root.exists():
        table.add_row("VAULT_ROOT", "[red]NOT FOUND[/red]", str(vault_root))
    else:
        table.add_row("VAULT_ROOT", "[green]OK[/green]", str(vault_root))
        for rel in ("_inbox/media_queue.csv", "Library", "Assets/Covers", "Catalog.base"):
            target = vault_root / rel
            status = "[green]OK[/green]" if target.exists() else "[yellow]MISSING[/yellow]"
            detail = (
                str(rel)
                if target.exists()
                else f"Run `obsidian-vault init-vault` to create {rel}"
            )
            table.add_row(f"Vault: {rel}", status, detail)

        evicted = _find_icloud_placeholders(vault_root)
        if evicted:
            table.add_row(
                "iCloud Downloads",
                "[yellow]WARN[/yellow]",
                f"{len(evicted)} evicted .icloud file(s). Right-click vault -> Keep Downloaded.",
            )
        else:
            table.add_row("iCloud Downloads", "[green]OK[/green]", "No evicted .icloud files found")

    cred_checks = [
        ("Open Library (Books)", True, "No key required"),
        (
            "Google Books (Books fallback)",
            bool(settings.google_books_api_key),
            "Configured" if settings.google_books_api_key else "Optional (unauthenticated quota)",
        ),
        (
            "Discogs (Music primary)",
            bool(settings.discogs_token),
            "Configured" if settings.discogs_token else "Set DISCOGS_TOKEN in .env",
        ),
        ("MusicBrainz (Music fallback)", True, "No key required"),
        (
            "ScanDex (Games primary)",
            bool(settings.scandex_api_token),
            "Configured" if settings.scandex_api_token else "Optional (falls back to IGDB/RAWG)",
        ),
        (
            "IGDB / Twitch (Games)",
            bool(settings.twitch_client_id and settings.twitch_client_secret),
            "Configured"
            if (settings.twitch_client_id and settings.twitch_client_secret)
            else "Optional (set TWITCH_CLIENT_ID & TWITCH_CLIENT_SECRET)",
        ),
        (
            "RAWG (Games fallback)",
            bool(settings.rawg_api_key),
            "Configured" if settings.rawg_api_key else "Optional (set RAWG_API_KEY)",
        ),
        (
            "TheGamesDB (Game boxart)",
            bool(settings.thegamesdb_api_key),
            "Configured" if settings.thegamesdb_api_key else "Optional (set THEGAMESDB_API_KEY)",
        ),
        (
            "SteamGridDB (Game grids)",
            bool(settings.steamgriddb_api_key),
            "Configured" if settings.steamgriddb_api_key else "Optional (set STEAMGRIDDB_API_KEY)",
        ),
        (
            "MobyGames (Retro covers)",
            bool(settings.mobygames_api_key),
            "Configured" if settings.mobygames_api_key else "Optional (paid MOBYGAMES_API_KEY)",
        ),
        (
            "TMDB (Movies)",
            bool(settings.tmdb_read_access_token or settings.tmdb_api_key),
            "Configured"
            if (settings.tmdb_read_access_token or settings.tmdb_api_key)
            else "Set TMDB_READ_ACCESS_TOKEN or TMDB_API_KEY in .env",
        ),
    ]
    for label, ok, detail in cred_checks:
        badge = "[green]OK[/green]" if ok else "[yellow]UNSET[/yellow]"
        table.add_row(label, badge, detail)

    registry = RateLimitRegistry(settings)
    tier = "Paid key configured" if settings.upcitemdb_user_key else "Free trial tier"
    rem = registry.upcitemdb_daily.remaining()
    limit = registry.upcitemdb_daily.daily_limit
    table.add_row(
        "UPCitemdb Quota",
        "[green]OK[/green]" if rem > 0 else "[red]EXHAUSTED[/red]",
        f"{rem} / {limit} remaining today ({tier})",
    )

    if ping:
        _append_ping_checks(table, settings)

    console.print(table)


@app.command("install-plugin")
def cmd_install_plugin(
    vault: VaultOpt = None,
    env_file: Annotated[
        Path, typer.Option("--env-file", help="Path to .env file")
    ] = Path(".env"),
    enable: Annotated[
        bool,
        typer.Option(
            "--enable",
            help="Register plugin in .obsidian/community-plugins.json so Obsidian loads it",
        ),
    ] = False,
    overwrite_settings: Annotated[
        bool,
        typer.Option(
            "--overwrite-settings",
            help="Reset plugin data.json to default paths and intervals",
        ),
    ] = False,
) -> None:
    """Install the Obsidian desktop plugin into <vault>/.obsidian/plugins/obsidian-vault-queue."""
    resolved_env = env_file.resolve() if env_file.exists() else None
    _, vault_root = _resolve_vault(resolved_env, vault)
    result = install_obsidian_plugin(
        vault_root=vault_root,
        env_file=resolved_env,
        enable=enable,
        overwrite_settings=overwrite_settings,
    )
    console.print(f"[green]Installed Obsidian plugin in:[/green] {result.plugin_dir}")
    for path in result.copied_files:
        console.print(f"  - Wrote {path.name}")
    console.print(f"  - Configured {result.data_json_path.name}")
    if result.enabled_in_community_plugins:
        console.print("  - Enabled in .obsidian/community-plugins.json")
    elif not enable:
        console.print(
            "[dim]Enable 'Obsidian Vault Queue' in Obsidian → Settings → Community plugins "
            "(or re-run with --enable), then reload Obsidian.[/dim]"
        )
    if result.launchd_installed:
        console.print(
            "[yellow]Note:[/yellow] The macOS launchd background service is also installed. "
            "Both share vault locks safely, or run `obsidian-vault uninstall-launchd` "
            "if you want Obsidian to handle queue syncing exclusively."
        )


@app.command("uninstall-plugin")
def cmd_uninstall_plugin(
    vault: VaultOpt = None,
    env_file: EnvFileOpt = None,
) -> None:
    """Remove the obsidian-vault-queue plugin from the target Obsidian vault."""
    _, vault_root = _resolve_vault(env_file, vault)
    removed = uninstall_obsidian_plugin(vault_root=vault_root, disable=True)
    if removed:
        console.print(f"[green]Removed Obsidian plugin from[/green] {vault_root}")
    else:
        console.print("[yellow]No obsidian-vault-queue plugin found in vault.[/yellow]")


@app.command("install-launchd")
def cmd_install_launchd(
    vault: VaultOpt = None,
    env_file: Annotated[
        Path, typer.Option("--env-file", help="Path to .env file")
    ] = Path(".env"),
    load: Annotated[
        bool, typer.Option("--load", help="Immediately bootstrap the agent via launchctl")
    ] = False,
) -> None:
    """Install a macOS LaunchAgent plist to run `obsidian-vault watch` on login."""
    _, vault_root = _resolve_vault(env_file if env_file.exists() else None, vault)
    dest, msg = install_launchd_plist(
        vault_root=vault_root,
        env_file=env_file.resolve(),
        load=load,
    )
    console.print(f"[green]Wrote LaunchAgent plist:[/green] {dest}")
    console.print(msg)


@app.command("uninstall-launchd")
def cmd_uninstall_launchd() -> None:
    """Unload and remove the obsidian-vault macOS LaunchAgent plist."""
    removed = uninstall_launchd_plist(unload=True)
    if removed:
        console.print("[green]Removed LaunchAgent plist.[/green]")
    else:
        console.print("[yellow]No LaunchAgent plist found.[/yellow]")


def _count_csv_data_rows(path: Path) -> int:
    if not path.exists():
        return 0
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        rows = [row for row in csv.reader(handle) if any(cell.strip() for cell in row)]
    if not rows:
        return 0
    if rows[0] and rows[0][0].strip().lower() == "barcode":
        return max(0, len(rows) - 1)
    return len(rows)


def _find_icloud_placeholders(vault_root: Path) -> list[Path]:
    found: list[Path] = []
    for rel in ("_inbox", "Library", "Assets/Covers"):
        folder = vault_root / rel
        if folder.exists():
            found.extend(folder.rglob("*.icloud"))
    return found


def _append_ping_checks(table: Table, settings: Settings) -> None:
    with ApiClient(settings) as client:
        # Open Library lightweight check
        try:
            resp = client.get(
                "openlibrary",
                "https://openlibrary.org/api/books",
                params={"bibkeys": "ISBN:9780441172719", "format": "json"},
            )
            ok = resp.status_code == 200
            table.add_row(
                "Ping: Open Library",
                "[green]OK[/green]" if ok else "[red]FAIL[/red]",
                f"HTTP {resp.status_code}",
            )
        except Exception as exc:
            table.add_row("Ping: Open Library", "[red]FAIL[/red]", str(exc))

        if settings.discogs_token:
            try:
                resp = client.get(
                    "discogs",
                    "https://api.discogs.com/database/search",
                    params={"q": "Miles Davis", "per_page": 1},
                    headers={"Authorization": f"Discogs token={settings.discogs_token}"},
                )
                ok = resp.status_code == 200
                table.add_row(
                    "Ping: Discogs",
                    "[green]OK[/green]" if ok else "[red]FAIL[/red]",
                    f"HTTP {resp.status_code}",
                )
            except Exception as exc:
                table.add_row("Ping: Discogs", "[red]FAIL[/red]", str(exc))

        if settings.tmdb_read_access_token or settings.tmdb_api_key:
            try:
                headers: dict[str, str] = {}
                params: dict[str, str] = {}
                if settings.tmdb_read_access_token:
                    headers["Authorization"] = f"Bearer {settings.tmdb_read_access_token}"
                elif settings.tmdb_api_key:
                    params["api_key"] = settings.tmdb_api_key
                resp = client.get(
                    "tmdb",
                    "https://api.themoviedb.org/3/configuration",
                    params=params,
                    headers=headers,
                )
                ok = resp.status_code == 200
                table.add_row(
                    "Ping: TMDB",
                    "[green]OK[/green]" if ok else "[red]FAIL[/red]",
                    f"HTTP {resp.status_code}",
                )
            except Exception as exc:
                table.add_row("Ping: TMDB", "[red]FAIL[/red]", str(exc))


def _print_summary(summary: ProcessSummary) -> None:
    prefix = "[DRY RUN] " if summary.dry_run else ""
    console.print(
        f"{prefix}Queued={summary.queued} | Created={summary.created} | "
        f"Refreshed={summary.refreshed} | Duplicates={summary.duplicates_skipped} | "
        f"Failed={summary.failed}"
    )


def _print_import_summary(summary: ImportSummary) -> None:
    title = "Delicious Library Import" + (" (DRY RUN)" if summary.dry_run else "")
    table = Table(title=title)
    table.add_column("Metric", style="bold")
    table.add_column("Value", justify="right")

    table.add_row("Total parsed", str(summary.total_parsed))
    for mt in VALID_MEDIA_TYPES:
        if mt in summary.by_type:
            table.add_row(f"  - {mt}", str(summary.by_type[mt]))
    table.add_row("Created" if not summary.dry_run else "Would create", str(summary.created))
    table.add_row("Refreshed" if not summary.dry_run else "Would refresh", str(summary.refreshed))
    table.add_row("Duplicates skipped", str(summary.duplicates_skipped))
    if not summary.dry_run:
        table.add_row("API enriched", str(summary.enriched_api))
        table.add_row("XML fallback", str(summary.xml_fallback))
        table.add_row("Covers cached", str(summary.covers_cached))
        table.add_row("Failed", str(summary.failed))
    console.print(table)
