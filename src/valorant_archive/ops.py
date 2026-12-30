from __future__ import annotations

import collections
import os
import struct
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.error import URLError

from valorant_archive.config import MANIFEST_FOLDERS, ArchiveConfig
from valorant_archive.index import (
    WINDOWS_ENTRY_KEYS,
    ManifestIndex,
    fetch_morilli_manifests,
    fetch_riot_live_manifests,
    fetch_wob_manifests,
    manifest_folder_for,
    open_url,
    parse_shipping_version,
    read_manifest_id,
)
from valorant_archive.rman import CacheLock, RmanRunner

SHIPPING_EXE_REL = "ShooterGame/Binaries/Win64/VALORANT-Win64-Shipping.exe"


@dataclass
class IndexResult:
    added: list[dict[str, Any]] = field(default_factory=list)
    filled: list[str] = field(default_factory=list)
    source_errors: dict[str, str] = field(default_factory=dict)
    build_errors: dict[str, str] = field(default_factory=dict)


@dataclass
class ManifestSyncResult:
    present: int = 0
    downloaded: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)


@dataclass
class PartCheck:
    path: Path
    chunks: int
    data_bytes: int
    intact: bool
    error: str = ""


@dataclass
class VerifyResult:
    parts: list[PartCheck] = field(default_factory=list)
    manifests_checked: int = 0
    manifest_errors: dict[str, str] = field(default_factory=dict)
    missing_from_disk: list[str] = field(default_factory=list)
    windows_count: int = 0
    consoles_count: int = 0
    missing_dates: int = 0
    duplicate_versions: list[str] = field(default_factory=list)
    schema_ok: bool = True

    @property
    def ok(self) -> bool:
        return (
            all(p.intact for p in self.parts)
            and not self.manifest_errors
            and not self.missing_from_disk
            and self.missing_dates == 0
            and not self.duplicate_versions
            and self.schema_ok
        )


def fetch_build_info_remote(
    manifest_id: str,
    cfg: ArchiveConfig,
    runner: RmanRunner,
) -> dict[str, str]:
    """Download only VALORANT-Win64-Shipping.exe via rman-dl and read its version/date."""
    with tempfile.TemporaryDirectory(prefix="valarchive_") as tmp:
        tmp_dir = Path(tmp)
        mpath = tmp_dir / f"{manifest_id}.manifest"
        with open_url(f"{cfg.cdn_url}/releases/{manifest_id}.manifest") as resp:
            mpath.write_bytes(resp.read())
        runner.download_file(mpath, tmp_dir, f"{SHIPPING_EXE_REL}$")
        exe_path = tmp_dir.joinpath(*SHIPPING_EXE_REL.split("/"))
        return parse_shipping_version(exe_path)


def run_index(
    cfg: ArchiveConfig,
    runner: RmanRunner,
    include_wob: bool = False,
    dry_run: bool = False,
    workers: int | None = None,
    log: Callable[[str], None] = lambda _: None,
) -> IndexResult:
    index = ManifestIndex(cfg.manifests_json, cfg.consoles_json)
    result = IndexResult()

    sources: dict[str, Callable[[], list[dict[str, Any]]]] = {}
    if include_wob:
        sources["WhiteOwlBot"] = fetch_wob_manifests
    sources["Morilli"] = lambda: fetch_morilli_manifests(
        {("windows", m["version"]) for m in index.windows}
        | {(c["platform"], c["version"]) for c in index.consoles},
        cfg.cdn_url,
    )
    sources["Riot Live"] = lambda: fetch_riot_live_manifests(
        {m["manifest"] for m in index.windows},
        cfg.cdn_url,
    )

    for name, fetcher in sources.items():
        log(f"Checking {name}...")
        try:
            added = index.merge(fetcher())
            result.added.extend(added)
            for item in added:
                log(f"  + {item['manifest']} ({item.get('platform', 'windows')} {item.get('version') or 'pending'})")
        except Exception as exc:
            result.source_errors[name] = str(exc)
            log(f"  ! {name} failed: {exc}")

    missing_date = [m for m in index.windows if not m.get("date")]
    if missing_date and not dry_run:
        log(f"Reading version info for {len(missing_date)} build(s)...")

        def _fill(entry: dict[str, Any]) -> None:
            mid = entry["manifest"]
            try:
                info = fetch_build_info_remote(mid, cfg, runner)
            except Exception as exc:
                result.build_errors[mid] = str(exc)
                log(f"  ! {mid}: {exc}")
                return
            entry["version"] = info["version"]
            entry["date"] = info["date"]
            result.filled.append(mid)
            log(f"  = {mid}: {entry['version']} ({entry['date']})")

        w = workers if workers is not None else cfg.index_workers
        with ThreadPoolExecutor(max_workers=w) as pool:
            list(pool.map(_fill, missing_date))

    if not dry_run:
        index.save()
    return result


def download_manifest_file(manifest_id: str, dest: Path, cdn_url: str) -> None:
    with open_url(f"{cdn_url}/releases/{manifest_id}.manifest") as resp:
        data = resp.read()
    if len(data) < 24 or data[:4] != b"RMAN" or data[16:24][::-1].hex().upper() != manifest_id:
        raise ValueError("unexpected manifest header or ID mismatch")
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    part.write_bytes(data)
    os.replace(part, dest)


def run_manifests(
    cfg: ArchiveConfig,
    skip_console: bool = False,
    dry_run: bool = False,
    log: Callable[[str], None] = lambda _: None,
) -> ManifestSyncResult:
    index = ManifestIndex(cfg.manifests_json, cfg.consoles_json)
    entries = index.all_entries()
    if skip_console or not cfg.include_console:
        entries = [e for e in entries if e.get("platform", "windows") == "windows"]

    res = ManifestSyncResult()
    for entry in entries:
        mid = entry["manifest"]
        folder = manifest_folder_for(entry)
        if not folder:
            res.failed[mid] = f"unknown branch '{entry.get('branch')}'"
            continue
        dest = cfg.manifests_dir / folder / f"{mid}.manifest"
        if dest.is_file():
            res.present += 1
            continue
        if dry_run:
            res.downloaded.append(mid)
            log(f"  [dry-run] would download {mid} ({folder}, {entry.get('version', '')})")
            continue
        try:
            download_manifest_file(mid, dest, cfg.cdn_url)
            res.downloaded.append(mid)
            log(f"  + {mid} ({folder}, {entry.get('version', '')})")
        except (URLError, OSError, ValueError) as exc:
            res.failed[mid] = str(exc)
            log(f"  ! {mid}: {exc}")
    return res


def run_bundles(
    cfg: ArchiveConfig,
    runner: RmanRunner,
    targets: list[Path] | None = None,
    skip_console: bool = False,
    workers: int | None = None,
) -> tuple[bool, str]:
    if targets:
        inputs = [p for p in targets if p.exists()]
    else:
        folders = [
            f
            for f in MANIFEST_FOLDERS
            if not ((skip_console or not cfg.include_console) and f == "console")
        ]
        inputs = [cfg.manifests_dir / f for f in folders if (cfg.manifests_dir / f).exists()]
    if not inputs:
        raise FileNotFoundError(f"No manifest inputs found under {cfg.manifests_dir}")

    with CacheLock(cfg.lock_file, command="bundles"):
        rc, out = runner.warmup(inputs, workers=workers)
    ok = rc == 0 and "FAIL" not in out and "ALL DONE!" in out
    return ok, out


def check_rbun_part(path: Path) -> PartCheck:
    """Validate an RBUN bundle's 20-byte footer and chunk entry byte sum."""
    size = path.stat().st_size
    if size < 20:
        return PartCheck(path=path, chunks=0, data_bytes=0, intact=False, error="file too small")
    with path.open("rb") as fh:
        fh.seek(size - 20)
        footer = fh.read(20)
        if footer[16:20] != b"RBUN":
            return PartCheck(path=path, chunks=0, data_bytes=0, intact=False, error="missing RBUN magic")
        chunk_count = struct.unpack("<I", footer[8:12])[0]
        table_offset = size - 20 - 16 * chunk_count
        if table_offset < 0:
            return PartCheck(path=path, chunks=chunk_count, data_bytes=0, intact=False, error="invalid chunk table offset")
        fh.seek(table_offset)
        table = fh.read(16 * chunk_count)
    total = sum(entry[2] for entry in struct.iter_unpack("<QII", table))
    intact = total == table_offset
    return PartCheck(
        path=path,
        chunks=chunk_count,
        data_bytes=table_offset,
        intact=intact,
        error="" if intact else f"byte sum mismatch ({total} != {table_offset})",
    )


def run_verify(cfg: ArchiveConfig) -> VerifyResult:
    res = VerifyResult()
    if cfg.cache_dir.is_dir():
        for part in sorted(cfg.cache_dir.glob("cache*.bundle")):
            res.parts.append(check_rbun_part(part))

    if cfg.manifests_dir.is_dir():
        for mfile in sorted(cfg.manifests_dir.glob("*/*.manifest")):
            res.manifests_checked += 1
            try:
                embedded = read_manifest_id(mfile)
                if embedded != mfile.stem.upper():
                    res.manifest_errors[str(mfile)] = f"filename {mfile.stem} != header {embedded}"
            except (OSError, ValueError) as exc:
                res.manifest_errors[str(mfile)] = str(exc)

    index = ManifestIndex(cfg.manifests_json, cfg.consoles_json)
    res.windows_count = len(index.windows)
    res.consoles_count = len(index.consoles)
    res.missing_dates = sum(1 for e in index.windows if not e.get("date"))
    counts = collections.Counter(e.get("version", "") for e in index.windows)
    res.duplicate_versions = [v for v, n in counts.items() if n > 1]
    res.schema_ok = all(tuple(e.keys()) == WINDOWS_ENTRY_KEYS for e in index.windows)

    for entry in index.all_entries():
        folder = manifest_folder_for(entry)
        if not folder:
            continue
        mpath = cfg.manifests_dir / folder / f"{entry['manifest']}.manifest"
        if not mpath.is_file():
            res.missing_from_disk.append(f"{folder}/{entry['manifest']}.manifest")

    return res


def run_diff(runner: RmanRunner, old_manifest: Path, new_manifest: Path) -> dict[str, Any]:
    old_rows = runner.list_files(old_manifest)
    new_rows = runner.list_files(new_manifest)

    old_ids = {path: fid for fid, path, _ in old_rows}
    old_sizes = {path: size for _, path, size in old_rows}
    new_ids = {path: fid for fid, path, _ in new_rows}
    new_sizes = {path: size for _, path, size in new_rows}

    old_paths = set(old_ids)
    new_paths = set(new_ids)
    shared = old_paths & new_paths
    unchanged = [p for p in sorted(shared) if old_ids[p] == new_ids[p]]
    changed = [p for p in sorted(shared) if old_ids[p] != new_ids[p]]
    deleted = sorted(old_paths - new_paths)
    added = sorted(new_paths - old_paths)

    old_bundles = set(runner.list_bundles(old_manifest))
    new_bundles = set(runner.list_bundles(new_manifest))
    kept_bundles = sorted(old_bundles & new_bundles)
    deleted_bundles = sorted(old_bundles - new_bundles)
    added_bundles = sorted(new_bundles - old_bundles)

    return {
        "file_diff": {
            "unchanged_files": unchanged,
            "changed_files": changed,
            "deleted_files": deleted,
            "added_files": added,
            "unchanged_files_count": len(unchanged),
            "changed_files_count": len(changed),
            "deleted_files_count": len(deleted),
            "added_files_count": len(added),
            "unchanged_files_size": sum(old_sizes[p] for p in unchanged),
            "changed_files_size": sum(new_sizes[p] for p in changed),
            "deleted_files_size": sum(old_sizes[p] for p in deleted),
            "added_files_size": sum(new_sizes[p] for p in added),
        },
        "bundle_diff": {
            "kept_bundles": kept_bundles,
            "deleted_bundles": deleted_bundles,
            "added_bundles": added_bundles,
            "kept_bundles_count": len(kept_bundles),
            "deleted_bundles_count": len(deleted_bundles),
            "added_bundles_count": len(added_bundles),
        },
    }


def rename_manifest(path: Path) -> Path:
    manifest_id = read_manifest_id(path)
    target = path.with_name(f"{manifest_id}.manifest")
    if target != path:
        path.rename(target)
    return target
