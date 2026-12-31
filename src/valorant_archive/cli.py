from __future__ import annotations

import json
import os
import platform
import shutil
import signal
import subprocess
from pathlib import Path
from typing import Annotated, Optional

import typer
from rich.console import Console
from rich.table import Table

from valorant_archive import __version__
from urllib.error import URLError

from valorant_archive.config import (
    ArchiveConfig,
    default_cache_dir,
    default_config_path,
    is_wsl,
    load_config,
    render_config_toml,
)
from valorant_archive.engine import get_engine_settings
from valorant_archive.index import ManifestIndex, find_pak_folder, mount_folder_names, parse_shipping_version
from valorant_archive.ops import (
    SHIPPING_EXE_REL,
    download_manifest_file,
    rename_manifest,
    run_bundles,
    run_diff,
    run_index,
    run_manifests,
    run_verify,
)
from valorant_archive.rman import CacheLock, CacheLockedError, RmanRunner, pick_drive, to_tool_path, used_drives

app = typer.Typer(
    name="valarchive",
    help="Index, download, verify, mount, and diff archived VALORANT builds.",
    no_args_is_help=True,
)
console = Console()
err_console = Console(stderr=True)

ConfigOpt = Annotated[
    Optional[Path],
    typer.Option("--config", "-c", help="Path to config.toml (or set VALARCHIVE_CONFIG)."),
]


def _get_cfg(config: Path | None) -> tuple[ArchiveConfig, Path | None]:
    try:
        return load_config(config)
    except Exception as exc:
        err_console.print(f"[red]Config error:[/red] {exc}")
        raise typer.Exit(1)


def _fmt_bytes(num: int) -> str:
    val = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1000:
            return f"{val:.2f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1000
    return f"{val:.2f} PB"


@app.command()
def version() -> None:
    """Show valarchive version."""
    console.print(f"valarchive {__version__}")


@app.command()
def config(
    cfg_path: ConfigOpt = None,
    init: Annotated[bool, typer.Option("--init", help="Write default config.toml.")] = False,
    output: Annotated[Optional[Path], typer.Option("--output", "-o", help="Target path for --init.")] = None,
) -> None:
    """Show resolved config, or write a starter config.toml with --init."""
    cfg, loaded_from = _get_cfg(cfg_path)
    if init:
        dest = output or default_config_path()
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(render_config_toml(cfg), encoding="utf-8")
        console.print(f"[green]Wrote[/green] {dest}")
        return
    src = str(loaded_from) if loaded_from else "defaults + env"
    console.print(f"[dim]# Source: {src}[/dim]")
    console.print(render_config_toml(cfg), end="")


@app.command()
def doctor(cfg_path: ConfigOpt = None) -> None:
    """Check environment, paths, rman binaries, cache lock, and disk space."""
    cfg, loaded_from = _get_cfg(cfg_path)
    runner = RmanRunner(cfg)

    env_kind = "Windows" if os.name == "nt" else ("WSL" if is_wsl() else f"Linux ({platform.machine()})")
    table = Table(title=f"valarchive doctor ({env_kind})")
    table.add_column("Check")
    table.add_column("Status")
    table.add_column("Detail")

    table.add_row("Config", "[green]OK[/green]", str(loaded_from or "defaults + env"))
    table.add_row(
        "Archive dir",
        "[green]OK[/green]" if cfg.archive_dir.is_dir() else "[red]MISSING[/red]",
        str(cfg.archive_dir),
    )
    table.add_row(
        "Index dir",
        "[green]OK[/green]" if cfg.index_dir.is_dir() else "[red]MISSING[/red]",
        str(cfg.index_dir),
    )

    ok_all = cfg.archive_dir.is_dir() and cfg.index_dir.is_dir()
    for tool_name in ("rman-warmup", "rman-dl", "rman-mount", "rman-ls", "rman-bl"):
        try:
            tool = runner.find_binary(tool_name)
            mode = "win.exe" if tool.is_windows_exe else "native"
            table.add_row(tool_name, f"[green]OK[/green] ({mode})", str(tool.path))
        except FileNotFoundError as exc:
            ok_all = False
            table.add_row(tool_name, "[red]MISSING[/red]", str(exc))

    lock_info = CacheLock.read_active(cfg.lock_file)
    if lock_info:
        table.add_row(
            "Cache lock",
            "[yellow]LOCKED[/yellow]",
            f"{lock_info.get('command')} (pid {lock_info.get('pid')} on {lock_info.get('host')})",
        )
    else:
        table.add_row("Cache lock", "[green]FREE[/green]", str(cfg.lock_file))

    if cfg.archive_dir.exists():
        usage = shutil.disk_usage(cfg.archive_dir)
        table.add_row("Disk free", "[green]OK[/green]", f"{_fmt_bytes(usage.free)} free / {_fmt_bytes(usage.total)}")

    # Check git status if index_dir sits inside a git repo
    repo_root = cfg.index_dir.parent
    if (repo_root / ".git").exists():
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "status", "--porcelain"],
            capture_output=True,
            text=True,
        )
        dirty = len([line for line in proc.stdout.splitlines() if line.strip()])
        status_str = "[green]CLEAN[/green]" if dirty == 0 else f"[yellow]{dirty} modified[/yellow]"
        table.add_row("Index git repo", status_str, str(repo_root))

    console.print(table)
    raise typer.Exit(0 if ok_all else 1)


@app.command()
def index(
    cfg_path: ConfigOpt = None,
    include_wob: Annotated[bool, typer.Option("--include-wob", help="Also query legacy WhiteOwlBot feed.")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Check sources without writing index.")] = False,
    workers: Annotated[Optional[int], typer.Option("--workers", "-w", help="Parallel build-info readers.")] = None,
) -> None:
    """Refresh manifests.json and consoles.json from Morilli and Riot Live."""
    cfg, _ = _get_cfg(cfg_path)
    runner = RmanRunner(cfg)
    res = run_index(
        cfg,
        runner,
        include_wob=include_wob,
        dry_run=dry_run,
        workers=workers,
        log=console.print,
    )
    console.print(
        f"[bold]Index:[/bold] {len(res.added)} added, {len(res.filled)} version-checked, "
        f"{len(res.source_errors)} source error(s), {len(res.build_errors)} build error(s)."
    )
    if res.source_errors or res.build_errors:
        raise typer.Exit(1)


@app.command()
def manifests(
    cfg_path: ConfigOpt = None,
    skip_console: Annotated[bool, typer.Option("--skip-console", help="Skip console manifests.")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="List missing manifests without downloading.")] = False,
) -> None:
    """Download missing .manifest files and verify their headers."""
    cfg, _ = _get_cfg(cfg_path)
    res = run_manifests(cfg, skip_console=skip_console, dry_run=dry_run, log=console.print)
    console.print(
        f"[bold]Manifests:[/bold] {res.present} present, {len(res.downloaded)} downloaded, {len(res.failed)} failed."
    )
    if res.failed:
        raise typer.Exit(1)


@app.command()
def bundles(
    targets: Annotated[Optional[list[str]], typer.Argument(help="Optional versions, IDs, or manifest paths.")] = None,
    cfg_path: ConfigOpt = None,
    skip_console: Annotated[bool, typer.Option("--skip-console", help="Skip console manifests.")] = False,
    workers: Annotated[Optional[int], typer.Option("--workers", "-w", help="Override CDN worker count.")] = None,
) -> None:
    """Download missing bundle chunks into 64 GB cache parts."""
    cfg, _ = _get_cfg(cfg_path)
    runner = RmanRunner(cfg)

    resolved_paths: list[Path] | None = None
    if targets:
        idx = ManifestIndex(cfg.manifests_json, cfg.consoles_json)
        resolved_paths = []
        for t in targets:
            try:
                resolved_paths.append(idx.resolve(t, cfg.manifests_dir).manifest_path)
            except (LookupError, FileNotFoundError) as exc:
                err_console.print(f"[red]Target error:[/red] {exc}")
                raise typer.Exit(1)

    try:
        ok, out = run_bundles(
            cfg,
            runner,
            targets=resolved_paths,
            skip_console=skip_console,
            workers=workers,
        )
    except CacheLockedError as exc:
        err_console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)

    if out.strip():
        console.print(out.strip())
    if not ok:
        err_console.print("[red]Bundle download had failures; run again to retry.[/red]")
        raise typer.Exit(1)
    console.print("[green]All bundles up to date.[/green]")


@app.command()
def sync(
    cfg_path: ConfigOpt = None,
    skip_index: Annotated[bool, typer.Option("--skip-index", help="Skip index refresh.")] = False,
    skip_manifests: Annotated[bool, typer.Option("--skip-manifests", help="Skip manifest downloads.")] = False,
    skip_bundles: Annotated[bool, typer.Option("--skip-bundles", help="Skip bundle downloads.")] = False,
    skip_console: Annotated[bool, typer.Option("--skip-console", help="Skip console builds.")] = False,
    include_wob: Annotated[bool, typer.Option("--include-wob", help="Also query legacy WhiteOwlBot feed.")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Preview index and manifest changes only.")] = False,
    workers: Annotated[Optional[int], typer.Option("--workers", "-w", help="Override CDN worker count.")] = None,
) -> None:
    """Run full refresh: index -> manifests -> bundles."""
    cfg, _ = _get_cfg(cfg_path)
    runner = RmanRunner(cfg)

    if not skip_index:
        console.rule("1 / 3  Index")
        idx_res = run_index(cfg, runner, include_wob=include_wob, dry_run=dry_run, log=console.print)
        if idx_res.source_errors or idx_res.build_errors:
            err_console.print("[yellow]Index finished with warnings; continuing.[/yellow]")

    if not skip_manifests:
        console.rule("2 / 3  Manifests")
        m_res = run_manifests(cfg, skip_console=skip_console, dry_run=dry_run, log=console.print)
        if m_res.failed:
            err_console.print(f"[red]{len(m_res.failed)} manifest(s) failed.[/red]")
            raise typer.Exit(1)

    if not skip_bundles:
        console.rule("3 / 3  Bundles")
        if dry_run:
            console.print("[dim][dry-run] Skipping rman-warmup bundle download.[/dim]")
        else:
            try:
                ok, out = run_bundles(cfg, runner, skip_console=skip_console, workers=workers)
            except CacheLockedError as exc:
                err_console.print(f"[red]{exc}[/red]")
                raise typer.Exit(1)
            if out.strip():
                console.print(out.strip())
            if not ok:
                err_console.print("[red]Bundle sync incomplete; rerun to retry.[/red]")
                raise typer.Exit(1)

    console.print("[green]Archive sync complete.[/green]")


@app.command()
def verify(
    cfg_path: ConfigOpt = None,
    full: Annotated[bool, typer.Option("--full", help="Also run rman-warmup chunk completeness check.")] = False,
) -> None:
    """Verify RBUN part footers, manifest headers, and index consistency."""
    cfg, _ = _get_cfg(cfg_path)
    res = run_verify(cfg)

    parts_table = Table(title="Cache Parts")
    parts_table.add_column("File")
    parts_table.add_column("Chunks", justify="right")
    parts_table.add_column("Data", justify="right")
    parts_table.add_column("Status")
    for p in res.parts:
        status = "[green]INTACT[/green]" if p.intact else f"[red]BROKEN ({p.error})[/red]"
        parts_table.add_row(p.path.name, f"{p.chunks:,}", _fmt_bytes(p.data_bytes), status)
    console.print(parts_table)

    summary = Table(title="Manifests & Index")
    summary.add_column("Check")
    summary.add_column("Result")
    summary.add_row("Manifests checked", str(res.manifests_checked))
    summary.add_row("Manifest header errors", str(len(res.manifest_errors)))
    summary.add_row("Indexed missing on disk", str(len(res.missing_from_disk)))
    summary.add_row("Windows / Console entries", f"{res.windows_count} / {res.consoles_count}")
    summary.add_row("Missing dates", str(res.missing_dates))
    summary.add_row("Duplicate versions", str(len(res.duplicate_versions)))
    summary.add_row("Index schema", "[green]OK[/green]" if res.schema_ok else "[red]DRIFT[/red]")
    console.print(summary)

    for path_str, msg in res.manifest_errors.items():
        err_console.print(f"[red]Manifest error:[/red] {path_str}: {msg}")
    for rel in res.missing_from_disk[:20]:
        err_console.print(f"[red]Missing on disk:[/red] {rel}")

    ok = res.ok
    if full:
        console.rule("Full Chunk Check (rman-warmup)")
        runner = RmanRunner(cfg)
        try:
            full_ok, out = run_bundles(cfg, runner)
        except CacheLockedError as exc:
            err_console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)
        if out.strip():
            console.print(out.strip())
        ok = ok and full_ok

    raise typer.Exit(0 if ok else 1)


@app.command("list")
def list_builds(
    cfg_path: ConfigOpt = None,
    branch: Annotated[Optional[str], typer.Option("--branch", "-b", help="Filter branch (release, pbe, ares).")] = None,
    platform_filter: Annotated[Optional[str], typer.Option("--platform", "-p", help="Filter platform.")] = None,
    search: Annotated[Optional[str], typer.Option("--search", "-s", help="Substring match on version/ID/date.")] = None,
    limit: Annotated[int, typer.Option("--limit", "-n", help="Max rows (0 = all).")] = 20,
    as_json: Annotated[bool, typer.Option("--json", help="Emit JSON output.")] = False,
) -> None:
    """List archived VALORANT builds."""
    cfg, _ = _get_cfg(cfg_path)
    idx = ManifestIndex(cfg.manifests_json, cfg.consoles_json)
    rows = idx.all_entries()

    if branch:
        rows = [r for r in rows if r.get("branch") == branch]
    if platform_filter:
        rows = [r for r in rows if r.get("platform", "windows") == platform_filter]
    if search:
        q = search.lower()
        rows = [
            r
            for r in rows
            if q in r.get("version", "").lower()
            or q in r.get("manifest", "").lower()
            or q in r.get("date", "").lower()
        ]
    total = len(rows)
    if limit > 0:
        rows = rows[:limit]

    if as_json:
        console.print_json(json.dumps(rows))
        return

    table = Table(title=f"Archived Builds ({len(rows)} of {total})")
    table.add_column("Version", style="bold")
    table.add_column("Branch")
    table.add_column("Platform")
    table.add_column("Build Date")
    table.add_column("Manifest ID", style="cyan")
    for r in rows:
        table.add_row(
            r.get("version", ""),
            r.get("branch", ""),
            r.get("platform", "windows"),
            r.get("date", ""),
            r.get("manifest", ""),
        )
    console.print(table)


@app.command()
def info(
    target: Annotated[str, typer.Argument(help="Version (e.g. 13.11), manifest ID, or .manifest path.")],
    cfg_path: ConfigOpt = None,
    branch: Annotated[Optional[str], typer.Option("--branch", "-b")] = None,
    platform_filter: Annotated[Optional[str], typer.Option("--platform", "-p")] = None,
    read_exe: Annotated[bool, typer.Option("--read-exe", help="Mount cache and read live version from exe.")] = False,
) -> None:
    """Show metadata for a build (optionally mount and read version from its binary)."""
    cfg, _ = _get_cfg(cfg_path)
    idx = ManifestIndex(cfg.manifests_json, cfg.consoles_json)
    try:
        resolved = idx.resolve(target, cfg.manifests_dir, branch=branch, platform=platform_filter)
    except (LookupError, FileNotFoundError) as exc:
        err_console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)

    table = Table(title=f"Build {resolved.manifest_id}")
    table.add_column("Field")
    table.add_column("Value")
    table.add_row("Manifest ID", resolved.manifest_id)
    table.add_row("Manifest path", str(resolved.manifest_path))
    if resolved.entry:
        table.add_row("Version", resolved.entry.get("version", ""))
        table.add_row("Branch", resolved.entry.get("branch", ""))
        table.add_row("Platform", resolved.entry.get("platform", "windows"))
        table.add_row("Build date", resolved.entry.get("date", ""))

    if read_exe:
        import tempfile

        runner = RmanRunner(cfg)
        try:
            with tempfile.TemporaryDirectory(prefix="valarchive_info_") as tmp:
                tmp_dir = Path(tmp)
                runner.download_file(
                    resolved.manifest_path,
                    tmp_dir,
                    f"{SHIPPING_EXE_REL}$",
                    use_cache=True,
                )
                exe_path = tmp_dir.joinpath(*SHIPPING_EXE_REL.split("/"))
                live = parse_shipping_version(exe_path)
            table.add_row("Live branch (exe)", live["branch"])
            table.add_row("Live version (exe)", live["version"])
            table.add_row("Live date (exe)", live["date"])
        except (CacheLockedError, RuntimeError, FileNotFoundError, ValueError) as exc:
            err_console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)

    console.print(table)


@app.command()
def ue(
    version: Annotated[str, typer.Argument(help="Version, e.g. 13.11 or 13.11.00.6022148.")],
    cfg_path: ConfigOpt = None,
    options: Annotated[bool, typer.Option("--options", help="Print only the FModel options JSON.")] = False,
) -> None:
    """Show the Unreal Engine, UModel and FModel settings for a version."""
    cfg, _ = _get_cfg(cfg_path)
    try:
        since, settings = get_engine_settings(version, cfg.ue_versions_json)
    except (ValueError, OSError) as exc:
        err_console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)

    options_json = json.dumps(settings["fmodel_options"], indent=2)
    if options:
        typer.echo(options_json)
        return
    table = Table(title=f"Settings for {version} (same since {since})")
    table.add_column("Field")
    table.add_column("Value")
    table.add_row("Unreal Engine", settings["unreal_engine"])
    table.add_row("UModel", settings["umodel"] or "unsupported")
    table.add_row("FModel version", settings["fmodel"])
    table.add_row("FModel options", options_json)
    console.print(table)


@app.command()
def mount(
    targets: Annotated[
        list[str],
        typer.Argument(help="One or more versions (e.g. 08.08 13.11), manifest IDs, or .manifest paths."),
    ],
    cfg_path: ConfigOpt = None,
    branch: Annotated[Optional[str], typer.Option("--branch", "-b")] = None,
    platform_filter: Annotated[Optional[str], typer.Option("--platform", "-p")] = None,
    drive: Annotated[Optional[str], typer.Option("--drive", "-d", help="Drive letter to use, e.g. X.")] = None,
    no_drive: Annotated[bool, typer.Option("--no-drive", help="Mount in a folder instead of a drive letter.")] = False,
    cdn: Annotated[
        bool,
        typer.Option("--cdn", help="Stream chunks from Riot's CDN instead of the local cache."),
    ] = False,
    cdn_cache: Annotated[
        Optional[Path],
        typer.Option("--cdn-cache", help="Optional local cache bundle file to store chunks downloaded from CDN."),
    ] = None,
) -> None:
    """Mount one or more builds read-only until Enter or Ctrl+C. Streams from Riot's CDN if no local cache exists."""
    if drive and no_drive:
        err_console.print("[red]Use either --drive or --no-drive.[/red]")
        raise typer.Exit(1)

    cfg, _ = _get_cfg(cfg_path)
    use_cdn = cdn or cdn_cache is not None or not cfg.cache_bundle.is_file()
    if use_cdn and not cdn and cdn_cache is None:
        console.print("[yellow]No local cache found; streaming from Riot CDN.[/yellow]")

    idx = ManifestIndex(cfg.manifests_json, cfg.consoles_json)
    fetch_to = default_cache_dir() / "manifests" if use_cdn else None

    def _fetch_manifest(mid: str, dest: Path) -> None:
        console.print(f"[dim]Downloading manifest {mid}...[/dim]")
        download_manifest_file(mid, dest, cfg.cdn_url)

    resolved_list = []
    seen_ids: set[str] = set()
    try:
        for target in targets:
            res = idx.resolve(
                target,
                cfg.manifests_dir,
                branch=branch,
                platform=platform_filter,
                fetch_to=fetch_to,
                fetch_fn=_fetch_manifest if use_cdn else None,
            )
            if res.manifest_id not in seen_ids:
                seen_ids.add(res.manifest_id)
                resolved_list.append(res)
    except (LookupError, FileNotFoundError, URLError, ValueError, OSError) as exc:
        err_console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)

    # Closing the terminal must unmount too, or rman-mount.exe lives on and keeps the letter
    for name in ("SIGHUP", "SIGTERM"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), signal.default_int_handler)

    runner = RmanRunner(cfg)
    mount_path: Path | None = None
    mounts_root = default_cache_dir() / "mounts" if (use_cdn and not cfg.archive_dir.exists()) else cfg.mounts_dir
    folders = mount_folder_names(resolved_list)
    try:
        use_drive = runner.find_binary("rman-mount").is_windows_exe and not no_drive
        if drive and not use_drive:
            raise ValueError("Drive letters need the Windows rman-mount.exe")
        pak_folders = [
            find_pak_folder(path for _, path, _ in runner.list_files(r.manifest_path)) for r in resolved_list
        ]
        if use_drive:
            letter = pick_drive(drive, used_drives())
            builds = [(r.manifest_path, folder) for r, folder in zip(resolved_list, folders)]
            proc, tool = runner.mount_prefixed(builds, letter, cdn=use_cdn, cache_path=cdn_cache)
            mount_root = letter
            roots = [f"{letter}\\{folder}" for folder in folders]
        elif len(resolved_list) == 1:
            mount_path = mounts_root / resolved_list[0].manifest_id
            proc, tool = runner.mount(resolved_list[0].manifest_path, mount_path, cdn=use_cdn, cache_path=cdn_cache)
            mount_root = to_tool_path(mount_path, tool.is_windows_exe)
            roots = [mount_root]
        else:
            dir_name = "_".join(folders[:3]) if len(folders) <= 3 else f"{'_'.join(folders[:3])}+{len(folders) - 3}"
            mount_path = mounts_root / dir_name
            builds = [(r.manifest_path, folder) for r, folder in zip(resolved_list, folders)]
            proc, tool = runner.mount_prefixed(builds, mount_path, cdn=use_cdn, cache_path=cdn_cache)
            mount_root = to_tool_path(mount_path, tool.is_windows_exe)
            sep = "\\" if tool.is_windows_exe else "/"
            roots = [f"{mount_root}{sep}{folder}" for folder in folders]
    except (CacheLockedError, RuntimeError, ValueError, OSError, subprocess.CalledProcessError) as exc:
        err_console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)

    source_tag = " [cyan](CDN)[/cyan]" if use_cdn else ""
    if len(resolved_list) == 1:
        res = resolved_list[0]
        ver_label = res.entry.get("version", "") if res.entry else ""
        console.print(f"[green]Mounted[/green]{source_tag} {res.manifest_id} {ver_label} at {roots[0]}")
    else:
        console.print(f"[green]Mounted[/green]{source_tag} {len(resolved_list)} builds at {mount_root}")
        for res, root in zip(resolved_list, roots):
            ver_label = res.entry.get("version", "") if res.entry else ""
            console.print(f"  {res.manifest_id} {ver_label} -> {root}")

    separator = "\\" if tool.is_windows_exe else "/"
    fmodel_paths = [
        separator.join([root, *pak.split("/")])
        for root, pak in zip(roots, pak_folders)
        if pak
    ]
    if fmodel_paths:
        console.print("Path for FModel:" if len(fmodel_paths) == 1 else "Paths for FModel:")
        for path in fmodel_paths:
            typer.echo(path)
    if tool.is_windows_exe and os.name != "nt":
        console.print("[dim]Windows apps can see it, WSL can't.[/dim]")
    try:
        input("Press Enter (or Ctrl+C) to unmount: ")
    except (KeyboardInterrupt, EOFError):
        pass
    finally:
        runner.unmount(proc, tool, mount_path)
        console.print("[green]Unmounted.[/green]")


@app.command()
def diff(
    old_target: Annotated[str, typer.Argument(help="Older version, manifest ID, or .manifest path.")],
    new_target: Annotated[str, typer.Argument(help="Newer version, manifest ID, or .manifest path.")],
    cfg_path: ConfigOpt = None,
    output: Annotated[Optional[Path], typer.Option("--output", "-o", help="Write full JSON diff to file.")] = None,
) -> None:
    """Compare files and bundles between two builds."""
    cfg, _ = _get_cfg(cfg_path)
    idx = ManifestIndex(cfg.manifests_json, cfg.consoles_json)
    try:
        old_res = idx.resolve(old_target, cfg.manifests_dir)
        new_res = idx.resolve(new_target, cfg.manifests_dir)
    except (LookupError, FileNotFoundError) as exc:
        err_console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)

    runner = RmanRunner(cfg)
    result = run_diff(runner, old_res.manifest_path, new_res.manifest_path)

    fd = result["file_diff"]
    bd = result["bundle_diff"]
    table = Table(title=f"Diff {old_res.manifest_id} -> {new_res.manifest_id}")
    table.add_column("Category")
    table.add_column("Count", justify="right")
    table.add_column("Size", justify="right")
    table.add_row("Files added", str(fd["added_files_count"]), _fmt_bytes(fd["added_files_size"]))
    table.add_row("Files changed", str(fd["changed_files_count"]), _fmt_bytes(fd["changed_files_size"]))
    table.add_row("Files deleted", str(fd["deleted_files_count"]), _fmt_bytes(fd["deleted_files_size"]))
    table.add_row("Files unchanged", str(fd["unchanged_files_count"]), _fmt_bytes(fd["unchanged_files_size"]))
    table.add_row("Bundles added", str(bd["added_bundles_count"]), "-")
    table.add_row("Bundles deleted", str(bd["deleted_bundles_count"]), "-")
    table.add_row("Bundles kept", str(bd["kept_bundles_count"]), "-")
    console.print(table)

    if output is not None:
        output.write_text(json.dumps(result, indent=4), encoding="utf-8")
        console.print(f"[green]Wrote diff to[/green] {output}")


@app.command()
def rename(
    manifest_file: Annotated[Path, typer.Argument(help="Path to a .manifest file to rename by its header ID.")],
) -> None:
    """Rename a .manifest file to its embedded 16-hex manifest ID."""
    if not manifest_file.is_file():
        err_console.print(f"[red]File not found:[/red] {manifest_file}")
        raise typer.Exit(1)
    try:
        new_path = rename_manifest(manifest_file)
    except ValueError as exc:
        err_console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)
    console.print(f"[green]Renamed[/green] {manifest_file.name} -> {new_path.name}")
