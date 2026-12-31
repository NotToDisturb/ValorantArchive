from __future__ import annotations

import os
import platform
import tomllib
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

MANIFEST_FOLDERS = ("release", "pbe", "cc", "ares", "console")


def is_wsl() -> bool:
    if os.name != "posix":
        return False
    release = platform.release().lower()
    return "microsoft" in release or "wsl" in release


def default_config_path() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
        return base / "valarchive" / "config.toml"
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "valarchive" / "config.toml"


def default_cache_dir() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        return base / "valarchive"
    base = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    return base / "valarchive"


def _default_index_dir() -> Path:
    # Prefer the repository checkout's data/ when running from source or an editable install
    repo_data = Path(__file__).resolve().parents[2] / "data"
    if (repo_data / "manifests.json").is_file():
        return repo_data
    # Fall back to the data files bundled inside non-editable / uvx installs
    pkg_data = Path(__file__).resolve().parent / "data"
    if (pkg_data / "manifests.json").is_file():
        return pkg_data
    return repo_data


def _default_paths() -> dict[str, Path]:
    index_dir = _default_index_dir()
    if os.name == "nt":
        archive_dir, rman_dir = Path("F:/game_files/valorant"), Path("F:/tooling/rman")
    elif is_wsl():
        archive_dir, rman_dir = Path("/mnt/f/game_files/valorant"), Path("/mnt/f/tooling/rman")
    else:
        archive_dir, rman_dir = Path("/data/valorant"), Path("/usr/local/bin")
    return {"archive_dir": archive_dir, "index_dir": index_dir, "rman_dir": rman_dir}


class ArchiveConfig(BaseModel):
    archive_dir: Path
    index_dir: Path
    rman_dir: Path | None = None
    cdn_url: str = "https://valorant.secure.dyn.riotcdn.net/channels/public"
    cache_limit_gb: int = Field(default=64, ge=1)
    cache_buffer_mb: int = Field(default=256, ge=16)
    cdn_workers: int = Field(default=64, ge=1)
    cdn_retries: int = Field(default=8, ge=0)
    index_workers: int = Field(default=4, ge=1)
    include_console: bool = True

    @property
    def manifests_dir(self) -> Path:
        return self.archive_dir / "manifests"

    @property
    def cache_dir(self) -> Path:
        return self.archive_dir / "cache"

    @property
    def cache_bundle(self) -> Path:
        return self.cache_dir / "cache.bundle"

    @property
    def mounts_dir(self) -> Path:
        return self.archive_dir / "mounts"

    @property
    def lock_file(self) -> Path:
        return self.cache_dir / ".valarchive.lock"

    @property
    def manifests_json(self) -> Path:
        return self.index_dir / "manifests.json"

    @property
    def consoles_json(self) -> Path:
        return self.index_dir / "consoles.json"

    @property
    def ue_versions_json(self) -> Path:
        return self.index_dir / "ue_versions.json"


ENV_MAP: dict[str, str] = {
    "VALARCHIVE_ARCHIVE_DIR": "archive_dir",
    "VALARCHIVE_INDEX_DIR": "index_dir",
    "VALARCHIVE_RMAN_DIR": "rman_dir",
    "VALARCHIVE_CDN_URL": "cdn_url",
    "VALARCHIVE_CACHE_LIMIT_GB": "cache_limit_gb",
    "VALARCHIVE_CACHE_BUFFER_MB": "cache_buffer_mb",
    "VALARCHIVE_CDN_WORKERS": "cdn_workers",
    "VALARCHIVE_CDN_RETRIES": "cdn_retries",
    "VALARCHIVE_INDEX_WORKERS": "index_workers",
    "VALARCHIVE_INCLUDE_CONSOLE": "include_console",
}


def find_config_file(explicit: Path | None = None) -> Path | None:
    if explicit is not None:
        return explicit
    env_cfg = os.environ.get("VALARCHIVE_CONFIG")
    if env_cfg:
        return Path(env_cfg)
    for candidate in (Path.cwd() / "config.toml", default_config_path()):
        if candidate.is_file():
            return candidate
    return None


def load_config(explicit: Path | None = None) -> tuple[ArchiveConfig, Path | None]:
    data: dict[str, Any] = dict(_default_paths())
    cfg_path = find_config_file(explicit)
    if cfg_path is not None and cfg_path.is_file():
        with cfg_path.open("rb") as fh:
            file_data = tomllib.load(fh)
        for key, value in file_data.items():
            if key == "rman_dir" and not value:
                data[key] = None
            else:
                data[key] = value
    elif explicit is not None:
        raise FileNotFoundError(f"Config file not found: {explicit}")

    for env_key, field_name in ENV_MAP.items():
        raw = os.environ.get(env_key)
        if raw is not None and raw != "":
            data[field_name] = raw

    return ArchiveConfig.model_validate(data), cfg_path


def render_config_toml(cfg: ArchiveConfig) -> str:
    rman_val = str(cfg.rman_dir) if cfg.rman_dir else ""
    return (
        f'archive_dir = "{cfg.archive_dir.as_posix()}"\n'
        f'index_dir = "{cfg.index_dir.as_posix()}"\n'
        f'rman_dir = "{rman_val.replace(chr(92), "/")}"\n'
        f'cdn_url = "{cfg.cdn_url}"\n'
        f"cache_limit_gb = {cfg.cache_limit_gb}\n"
        f"cache_buffer_mb = {cfg.cache_buffer_mb}\n"
        f"cdn_workers = {cfg.cdn_workers}\n"
        f"cdn_retries = {cfg.cdn_retries}\n"
        f"index_workers = {cfg.index_workers}\n"
        f"include_console = {'true' if cfg.include_console else 'false'}\n"
    )
