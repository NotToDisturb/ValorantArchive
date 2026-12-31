from __future__ import annotations

import json
import os
import struct
from pathlib import Path

import pytest
from typer.testing import CliRunner

from valorant_archive.cli import app
from valorant_archive.config import ArchiveConfig, load_config
from valorant_archive.engine import get_engine_settings
from valorant_archive.index import (
    ARES_CORE_MARKER,
    ManifestIndex,
    ResolvedTarget,
    find_pak_folder,
    mount_folder_name,
    mount_folder_names,
    parse_shipping_version,
    read_manifest_id,
)
from valorant_archive.ops import check_rbun_part, rename_manifest, run_verify
from valorant_archive.rman import CacheLock, CacheLockedError, pick_drive, to_tool_path


def _make_manifest(path: Path, manifest_id: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    header = b"RMAN" + b"\x00" * 12 + bytes.fromhex(manifest_id)[::-1] + b"\x00" * 8
    path.write_bytes(header)


def _make_rbun(path: Path, chunk_sizes: list[int], corrupt: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = b"\xAA" * sum(chunk_sizes)
    table = b"".join(struct.pack("<QII", i + 1, 0, sz) for i, sz in enumerate(chunk_sizes))
    if corrupt:
        table = table[:-4] + struct.pack("<I", chunk_sizes[-1] + 99)
    footer = struct.pack("<QII", 0, len(chunk_sizes), 0) + b"RBUN"
    path.write_bytes(payload + table + footer)


def test_to_tool_path_translation() -> None:
    assert to_tool_path("/mnt/f/game_files/valorant/cache/cache.bundle", use_windows_paths=False) == (
        "/mnt/f/game_files/valorant/cache/cache.bundle"
    )
    if os.name != "nt":
        assert to_tool_path("/mnt/f/game_files/valorant/cache/cache.bundle", use_windows_paths=True) == (
            "F:\\game_files\\valorant\\cache\\cache.bundle"
        )
        assert to_tool_path("/mnt/f", use_windows_paths=True) == "F:\\"


def test_parse_shipping_version_old_and_1102_plus(tmp_path: Path) -> None:
    old_exe = tmp_path / "old.exe"
    old_body = "release-08.08\x00May  2 2024\x0008.08.00.2493420\x00".encode("utf-16-le")
    old_exe.write_bytes(b"\x00" * 32 + ARES_CORE_MARKER + old_body)
    assert parse_shipping_version(old_exe) == {
        "branch": "release",
        "version": "08.08.00.2493420",
        "date": "May  2 2024",
    }

    new_exe = tmp_path / "new.exe"
    new_body = "release-13.11\x00Nov 24 2026\x0000:44:09\x0013.11.00.6022148\x00".encode("utf-16-le")
    new_exe.write_bytes(b"\x00" * 32 + ARES_CORE_MARKER + new_body)
    assert parse_shipping_version(new_exe) == {
        "branch": "release",
        "version": "13.11.00.6022148",
        "date": "Nov 24 2026",
    }


def test_manifest_id_read_and_rename(tmp_path: Path) -> None:
    mid = "1559405B13B67E2B"
    raw = tmp_path / "random.manifest"
    _make_manifest(raw, mid)
    assert read_manifest_id(raw) == mid
    renamed = rename_manifest(raw)
    assert renamed.name == f"{mid}.manifest"
    assert renamed.is_file()


def test_rbun_verify_intact_and_corrupt(tmp_path: Path) -> None:
    good = tmp_path / "cache.00001.bundle"
    _make_rbun(good, [100, 250, 50])
    res_good = check_rbun_part(good)
    assert res_good.intact
    assert res_good.chunks == 3
    assert res_good.data_bytes == 400

    bad = tmp_path / "cache.00002.bundle"
    _make_rbun(bad, [100, 250], corrupt=True)
    res_bad = check_rbun_part(bad)
    assert not res_bad.intact


def test_index_schema_and_version_resolution(tmp_path: Path) -> None:
    mjson = tmp_path / "out" / "manifests.json"
    cjson = tmp_path / "out" / "consoles.json"
    mdir = tmp_path / "archive" / "manifests"

    idx = ManifestIndex(mjson, cjson)
    idx.merge(
        [
            {
                "manifest": "1559405B13B67E2B",
                "branch": "release",
                "version": "13.11.00.6022148",
                "date": "Nov 24 2026",
                "upload_timestamp": 1795486796,
                "release_timestamp": 0,
                "platform": "windows",
            },
            {
                "manifest": "AABBCCDDEEFF0011",
                "branch": "release",
                "version": "13.06.00.5590001",
                "date": "",
                "upload_timestamp": 1790000000,
                "release_timestamp": 0,
                "platform": "playstation5",
            },
        ]
    )
    idx.save()

    saved_win = json.loads(mjson.read_text(encoding="utf-8"))
    assert len(saved_win) == 1
    assert list(saved_win[0].keys()) == [
        "manifest",
        "branch",
        "version",
        "date",
        "upload_timestamp",
        "release_timestamp",
    ]

    _make_manifest(mdir / "release" / "1559405B13B67E2B.manifest", "1559405B13B67E2B")
    _make_manifest(mdir / "console" / "AABBCCDDEEFF0011.manifest", "AABBCCDDEEFF0011")

    reloaded = ManifestIndex(mjson, cjson)
    assert reloaded.resolve("13.11", mdir).manifest_id == "1559405B13B67E2B"
    assert reloaded.resolve("1559405b13b67e2b", mdir).manifest_id == "1559405B13B67E2B"
    assert reloaded.resolve("13.06", mdir, platform="playstation5").manifest_id == "AABBCCDDEEFF0011"


def test_cache_lock_blocks_and_clears_stale(tmp_path: Path) -> None:
    lock_file = tmp_path / ".valarchive.lock"
    with CacheLock(lock_file, command="bundles"):
        with pytest.raises(CacheLockedError):
            CacheLock(lock_file, command="mount").acquire()
    assert not lock_file.exists()

    # Stale PID on same host gets auto-cleared
    import socket

    lock_file.write_text(
        json.dumps({"pid": 99999999, "host": socket.gethostname(), "command": "bundles"}),
        encoding="utf-8",
    )
    assert CacheLock.read_active(lock_file) is None
    assert not lock_file.exists()


def test_config_toml_and_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        'archive_dir = "/data/val"\nindex_dir = "/data/idx"\ncdn_workers = 32\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("VALARCHIVE_CDN_WORKERS", "16")
    cfg, loaded = load_config(cfg_file)
    assert loaded == cfg_file
    assert cfg.archive_dir == Path("/data/val")
    assert cfg.cdn_workers == 16


def test_cli_verify_and_list(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    idx_dir = tmp_path / "idx"
    mid = "1559405B13B67E2B"
    _make_manifest(archive / "manifests" / "release" / f"{mid}.manifest", mid)
    _make_rbun(archive / "cache" / "cache.00001.bundle", [64, 128])
    idx = ManifestIndex(idx_dir / "manifests.json", idx_dir / "consoles.json")
    idx.merge(
        [
            {
                "manifest": mid,
                "branch": "release",
                "version": "13.11.00.6022148",
                "date": "Nov 24 2026",
                "upload_timestamp": 1795486796,
                "release_timestamp": 0,
                "platform": "windows",
            }
        ]
    )
    idx.save()

    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        f'archive_dir = "{archive.as_posix()}"\nindex_dir = "{idx_dir.as_posix()}"\n',
        encoding="utf-8",
    )
    runner = CliRunner()
    v_res = runner.invoke(app, ["verify", "--config", str(cfg_file)])
    assert v_res.exit_code == 0, v_res.output

    l_res = runner.invoke(app, ["list", "--config", str(cfg_file), "--json"])
    assert l_res.exit_code == 0, l_res.output
    assert mid in l_res.output


UE_VERSIONS_JSON = Path(__file__).parents[1] / "data" / "ue_versions.json"


@pytest.mark.parametrize(
    ("version", "since", "engine"),
    [
        ("0.48", "0", "4.22"),
        ("0.49", "0.49", "4.23"),
        ("06.09", "6.01", "4.26"),
        ("06.10", "6.10", "4.27"),
        ("11.01", "6.10", "4.27"),
        ("11.02", "11.02", "5.3"),
        ("13.11.00.6022148", "11.02", "5.3"),
    ],
)
def test_engine_settings_ranges(version: str, since: str, engine: str) -> None:
    key, settings = get_engine_settings(version, UE_VERSIONS_JSON)
    assert (key, settings["unreal_engine"]) == (since, engine)


@pytest.mark.parametrize("version", ["6", "6.1", "abc", ""])
def test_engine_settings_rejects_partial_versions(version: str) -> None:
    with pytest.raises(ValueError):
        get_engine_settings(version, UE_VERSIONS_JSON)


def test_cli_ue_options_is_plain_json() -> None:
    res = CliRunner().invoke(app, ["ue", "13.11", "--options"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["ShaderMap.HasExtraBytes"] is True


def test_published_index_is_valid() -> None:
    data = UE_VERSIONS_JSON.parent
    idx = ManifestIndex(data / "manifests.json", data / "consoles.json")
    versions = [e["version"] for e in idx.windows]
    assert versions and all(versions) and len(versions) == len(set(versions))
    ue = json.loads(UE_VERSIONS_JSON.read_text(encoding="utf-8"))
    assert ue["order"] == list(ue["data"])


def test_pick_drive() -> None:
    assert pick_drive(None, {"C", "F"}) == "V:"
    assert pick_drive(None, {"C", "V"}) == "W:"
    assert pick_drive("x", {"C"}) == "X:"
    assert pick_drive("X:\\", {"C"}) == "X:"
    for bad, used in (("c", {"C"}), ("XY", set()), ("", set())):
        with pytest.raises(ValueError):
            pick_drive(bad, used)
    with pytest.raises(ValueError):
        pick_drive(None, set("ABCDEFGHIJKLMNOPQRSTUVWXYZ"))


def test_find_pak_folder_skips_engine_paks() -> None:
    engine = "Engine/Programs/CrashReportClient/Content/Paks/CrashReportClient.pak"
    assert find_pak_folder([engine, "ShooterGame/Content/Paks/a.pak"]) == "ShooterGame/Content/Paks"
    assert find_pak_folder([engine]) is None


def test_mount_folder_name() -> None:
    path = Path("x.manifest")
    assert mount_folder_name(ResolvedTarget("ID", path, {"version": "13.11.00.6022148"})) == "13.11"
    assert mount_folder_name(ResolvedTarget("ID", path, None)) == "ID"


def test_mount_rejects_drive_with_no_drive() -> None:
    res = CliRunner().invoke(app, ["mount", "13.11", "--drive", "X", "--no-drive"])
    assert res.exit_code == 1


def test_mount_folder_names_disambiguates_collisions() -> None:
    path = Path("x.manifest")
    distinct = [
        ResolvedTarget("A", path, {"version": "08.08.00.2493420"}),
        ResolvedTarget("B", path, {"version": "13.11.00.6022148"}),
    ]
    assert mount_folder_names(distinct) == ["08.08", "13.11"]

    same_minor = [
        ResolvedTarget("A", path, {"version": "08.08.00.2493420"}),
        ResolvedTarget("B", path, {"version": "08.08.00.2471014"}),
        ResolvedTarget("C", path, {"version": "13.11.00.6022148"}),
    ]
    assert mount_folder_names(same_minor) == ["08.08.00.2493420", "08.08.00.2471014", "13.11"]

    same_full = [
        ResolvedTarget("ID1", path, {"version": "13.06.00.5590001"}),
        ResolvedTarget("ID2", path, {"version": "13.06.00.5590001"}),
    ]
    assert mount_folder_names(same_full) == ["13.06.00.5590001-ID1", "13.06.00.5590001-ID2"]


def test_mount_prefixed_passes_multiple_manifests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from valorant_archive.config import ArchiveConfig
    from valorant_archive.rman import RmanRunner, ToolBinary

    m1 = tmp_path / "a.manifest"
    m2 = tmp_path / "b.manifest"
    m1.write_bytes(b"RMAN1")
    m2.write_bytes(b"RMAN2")

    captured: dict = {}

    def fake_mount(self, manifest_path, target, extra_args=(), *, cdn=False, cache_path=None):
        captured["names"] = [p.name for p in manifest_path]
        captured["contents"] = [p.read_bytes() for p in manifest_path]
        captured["target"] = target
        captured["extra_args"] = list(extra_args)
        return None, ToolBinary(Path("rman-mount.exe"), True)

    monkeypatch.setattr(RmanRunner, "mount", fake_mount)
    runner = RmanRunner(ArchiveConfig(archive_dir=tmp_path, index_dir=tmp_path))
    runner.mount_prefixed([(m1, "08.08"), (m2, "13.11")], "V:")
    assert captured == {
        "names": ["08.08.manifest", "13.11.manifest"],
        "contents": [b"RMAN1", b"RMAN2"],
        "target": "V:",
        "extra_args": ["--with-prefix"],
    }


def test_index_resolve_fetches_missing_manifest_on_demand(tmp_path: Path) -> None:
    mjson = tmp_path / "manifests.json"
    cjson = tmp_path / "consoles.json"
    mdir = tmp_path / "archive" / "manifests"
    fetch_dir = tmp_path / "cache" / "manifests"

    idx = ManifestIndex(mjson, cjson)
    idx.merge(
        [
            {
                "manifest": "1559405B13B67E2B",
                "branch": "release",
                "version": "13.11.00.6022148",
                "date": "Nov 24 2026",
                "upload_timestamp": 1795486796,
                "release_timestamp": 0,
                "platform": "windows",
            }
        ]
    )
    idx.save()

    calls: list[str] = []

    def fake_fetch(mid: str, dest: Path) -> None:
        calls.append(mid)
        _make_manifest(dest, mid)

    reloaded = ManifestIndex(mjson, cjson)
    first = reloaded.resolve("13.11", mdir, fetch_to=fetch_dir, fetch_fn=fake_fetch)
    second = reloaded.resolve("13.11", mdir, fetch_to=fetch_dir, fetch_fn=fake_fetch)
    assert first.manifest_path == fetch_dir / "1559405B13B67E2B.manifest"
    assert second.manifest_path == first.manifest_path
    assert calls == ["1559405B13B67E2B"]


def test_rman_mount_cdn_mode_skips_lock_and_uses_cdn_args(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    from valorant_archive.config import ArchiveConfig
    from valorant_archive.rman import RmanRunner, ToolBinary

    manifest = tmp_path / "13.11.manifest"
    manifest.write_bytes(b"RMAN")
    cfg = ArchiveConfig(archive_dir=tmp_path / "missing", index_dir=tmp_path)
    with CacheLock(cfg.lock_file, command="bundles"):
        seen_cmds: list[list[str]] = []

        class FakeProc:
            def __init__(self, cmd, **kwargs):
                seen_cmds.append(cmd)
                self.stderr = io.BytesIO(b"The service rman-mount has been started.\n")

            def poll(self):
                return None

        monkeypatch.setattr(RmanRunner, "find_binary", lambda self, name: ToolBinary(Path("rman-mount.exe"), True))
        monkeypatch.setattr("valorant_archive.rman.to_tool_path", lambda p, win: str(p))
        monkeypatch.setattr("valorant_archive.rman.subprocess.Popen", FakeProc)

        runner = RmanRunner(cfg)
        runner.mount(manifest, "V:", cdn=True)
        cache_bundle = tmp_path / "cdn_cache" / "cache.bundle"
        runner.mount(manifest, "V:", cdn=True, cache_path=cache_bundle)

    assert seen_cmds[0] == [
        "rman-mount.exe",
        "--cdn",
        cfg.cdn_url,
        "V:",
        str(manifest),
    ]
    assert seen_cmds[1] == [
        "rman-mount.exe",
        "--cdn",
        cfg.cdn_url,
        "--cache",
        str(cache_bundle),
        "V:",
        str(manifest),
    ]
    assert cache_bundle.parent.is_dir()
