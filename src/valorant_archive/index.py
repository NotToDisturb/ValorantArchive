from __future__ import annotations

import email.utils
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence
from urllib.request import Request, urlopen

USER_AGENT = "valarchive/0.1"
MANIFEST_ID_RE = re.compile(r"^[0-9A-Fa-f]{16}$")
MANIFEST_URL_RE = re.compile(r"([0-9A-F]{16})\.manifest")
VERSION_RE = re.compile(r"\d+\.\d+\.\d+\.\d+")

WOB_URL = "https://raw.githubusercontent.com/WhiteOwlBot/WhiteOwl-public-data/main/manifests.json"
MORILLI_ROOT_URL = "https://api.github.com/repos/Morilli/riot-manifests/contents"
MORILLI_TREE_URL = "https://api.github.com/repos/Morilli/riot-manifests/git/trees/"
MORILLI_RAW_URL = "https://raw.githubusercontent.com/Morilli/riot-manifests/master/VALORANT/"
RIOT_LIVE_URL = (
    "https://clientconfig.rpg.riotgames.com/api/v1/config/public"
    "?namespace=keystone.products.valorant.patchlines"
)

ARES_CORE_MARKER = "++Ares-Core+".encode("utf-16-le")
WINDOWS_ENTRY_KEYS = (
    "manifest",
    "branch",
    "version",
    "date",
    "upload_timestamp",
    "release_timestamp",
)
PAK_FOLDER = "ShooterGame/Content/Paks"
VALID_WIN_BRANCHES = ("ares", "pbe", "release")


def open_url(url: str, method: str = "GET", timeout: int = 60):
    return urlopen(Request(url, method=method, headers={"User-Agent": USER_AGENT}), timeout=timeout)


def get_json(url: str) -> Any:
    with open_url(url) as response:
        return json.loads(response.read().decode("utf-8"))


def get_upload_timestamp(manifest_id: str, cdn_url: str) -> int:
    with open_url(f"{cdn_url}/releases/{manifest_id}.manifest", method="HEAD") as response:
        last_modified = response.headers.get("Last-Modified")
        if not last_modified:
            return 0
        return int(email.utils.parsedate_to_datetime(last_modified).timestamp())


def clean_branch(dirty_branch: str) -> str:
    return dirty_branch if dirty_branch == "pbe" else dirty_branch.split("-")[0]


def parse_shipping_version(shipping_path: Path) -> dict[str, str]:
    """Read branch, version, and build date from VALORANT-Win64-Shipping.exe."""
    data = shipping_path.read_bytes()
    idx = data.find(ARES_CORE_MARKER)
    if idx == -1:
        raise ValueError(f"++Ares-Core+ marker not found in {shipping_path}")
    chunk = data[idx + len(ARES_CORE_MARKER) : idx + len(ARES_CORE_MARKER) + 256]
    parts = [s for s in chunk.decode("utf-16-le", "replace").split("\x00") if s]
    if len(parts) < 2:
        raise ValueError(f"Incomplete version block in {shipping_path}")
    branch = clean_branch(parts[0])
    # 11.02+ inserts a build timestamp before the version string, so match by pattern
    version = next((text for text in parts if VERSION_RE.fullmatch(text)), None)
    if version is None:
        raise ValueError(f"No version string found in {shipping_path}")
    return {"branch": branch, "version": version, "date": parts[1]}


def fetch_wob_manifests() -> list[dict[str, Any]]:
    raw = get_json(WOB_URL)
    out = []
    for item in raw:
        info = item["build_info"]
        out.append(
            {
                "manifest": item["id"],
                "branch": clean_branch(info["branch"]),
                "version": info["version"],
                "date": info["build_date"],
                "upload_timestamp": item["upload_timestamp"],
                "release_timestamp": item["release_timestamp"],
                "platform": (info.get("platforms") or ["windows"])[0],
            }
        )
    return out


def fetch_morilli_manifests(known_versions: set[tuple[str, str]], cdn_url: str) -> list[dict[str, Any]]:
    root = get_json(MORILLI_ROOT_URL)
    valorant_sha = next(entry["sha"] for entry in root if entry["path"] == "VALORANT")
    tree = get_json(f"{MORILLI_TREE_URL}{valorant_sha}?recursive=1")
    if tree.get("truncated"):
        raise RuntimeError("GitHub returned a truncated file tree")

    paths: dict[tuple[str, str], str] = {}
    for entry in tree["tree"]:
        if entry["type"] != "blob":
            continue
        parts = entry["path"].removesuffix(".txt").split("/")
        if not VERSION_RE.fullmatch(parts[-1]):
            continue
        platform = parts[1] if len(parts) == 3 else "windows"
        paths.setdefault((platform, parts[-1]), entry["path"])

    manifests = []
    for (platform, version), rel_path in paths.items():
        if (platform, version) in known_versions:
            continue
        with open_url(f"{MORILLI_RAW_URL}{rel_path}") as response:
            match = MANIFEST_URL_RE.search(response.read().decode("utf-8"))
        if not match:
            continue
        manifest_id = match.group(1)
        manifests.append(
            {
                "manifest": manifest_id,
                "branch": "release",
                "version": version,
                "date": "",
                "upload_timestamp": get_upload_timestamp(manifest_id, cdn_url),
                "release_timestamp": 0,
                "platform": platform,
            }
        )
    return manifests


def fetch_riot_live_manifests(known_ids: set[str], cdn_url: str) -> list[dict[str, Any]]:
    patchlines = get_json(RIOT_LIVE_URL)
    found: dict[str, str] = {}
    for name, patchline in patchlines.items():
        branch = "pbe" if name.endswith(".pbe") else "release"
        for config in patchline.get("platforms", {}).get("win", {}).get("configurations", []):
            match = MANIFEST_URL_RE.search(config.get("patch_url", ""))
            if match and match.group(1) not in known_ids:
                found[match.group(1)] = branch
    return [
        {
            "manifest": manifest_id,
            "branch": branch,
            "version": "",
            "date": "",
            "upload_timestamp": get_upload_timestamp(manifest_id, cdn_url),
            "release_timestamp": 0,
            "platform": "windows",
        }
        for manifest_id, branch in found.items()
    ]


def manifest_folder_for(entry: dict[str, Any]) -> str | None:
    if entry.get("platform", "windows") != "windows":
        return "console"
    branch = entry.get("branch", "")
    return branch if branch in VALID_WIN_BRANCHES else None


def read_manifest_id(path: Path) -> str:
    """Validate RMAN magic and read embedded 8-byte little-endian manifest ID."""
    with path.open("rb") as fh:
        header = fh.read(24)
    if len(header) < 24 or header[:4] != b"RMAN":
        raise ValueError(f"Not a valid RMAN manifest: {path}")
    return header[16:24][::-1].hex().upper()


def _sort_key(entry: dict[str, Any]) -> int:
    rel = entry.get("release_timestamp", 0)
    return entry.get("upload_timestamp", 0) if rel == 0 else rel


def load_json_list(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return json.loads(path.read_text(encoding="utf-8"))


def save_json_list(path: Path, entries: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    ordered = sorted(entries, key=_sort_key, reverse=True)
    part = path.with_suffix(path.suffix + ".part")
    part.write_text(json.dumps(ordered, indent=4), encoding="utf-8")
    os.replace(part, path)


@dataclass(frozen=True)
class ResolvedTarget:
    manifest_id: str
    manifest_path: Path
    entry: dict[str, Any] | None


def find_pak_folder(paths: Iterable[str]) -> str | None:
    """Return the game's pak folder if the build has one. Engine tools ship their own .pak files elsewhere."""
    return PAK_FOLDER if any(p.startswith(f"{PAK_FOLDER}/") for p in paths) else None


def mount_folder_name(target: ResolvedTarget) -> str:
    """Name a mounted build '13.11', so FModel keeps separate settings per game version."""
    version = target.entry.get("version", "") if target.entry else ""
    return ".".join(version.split(".")[:2]) or target.manifest_id


def mount_folder_names(targets: Sequence[ResolvedTarget]) -> list[str]:
    """Return unique folder names for mounted builds, keeping short '13.11' names unless they collide."""
    base = [mount_folder_name(t) for t in targets]
    counts: dict[str, int] = {}
    for name in base:
        counts[name] = counts.get(name, 0) + 1

    # Disambiguate colliding short versions (e.g. two 08.08 builds) with the full version string
    resolved = [
        (t.entry.get("version") or name) if counts[name] > 1 and t.entry else name
        for t, name in zip(targets, base)
    ]
    resolved_counts: dict[str, int] = {}
    for name in resolved:
        resolved_counts[name] = resolved_counts.get(name, 0) + 1

    # If even the full version collides (e.g. different branch or platform), append the manifest ID
    final: list[str] = []
    seen: set[str] = set()
    for t, name in zip(targets, resolved):
        cand = f"{name}-{t.manifest_id}" if resolved_counts[name] > 1 else name
        if cand in seen:
            idx = 2
            while f"{cand}-{idx}" in seen:
                idx += 1
            cand = f"{cand}-{idx}"
        seen.add(cand)
        final.append(cand)
    return final


class ManifestIndex:
    """Reads/writes manifests.json (read live by disturbo.me, keep its format) and consoles.json."""

    def __init__(self, manifests_json: Path, consoles_json: Path) -> None:
        self.manifests_json = manifests_json
        self.consoles_json = consoles_json
        self.windows: list[dict[str, Any]] = load_json_list(manifests_json)
        self.consoles: list[dict[str, Any]] = load_json_list(consoles_json)

    def all_entries(self) -> list[dict[str, Any]]:
        win = [{**e, "platform": "windows"} for e in self.windows]
        return win + list(self.consoles)

    def save(self) -> None:
        clean_windows = [
            {k: entry[k] for k in WINDOWS_ENTRY_KEYS}
            for entry in self.windows
            if entry.get("version")
        ]
        save_json_list(self.manifests_json, clean_windows)
        save_json_list(self.consoles_json, self.consoles)

    def merge(self, new_entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        archived_ids = {e["manifest"] for e in self.windows} | {e["manifest"] for e in self.consoles}
        added: list[dict[str, Any]] = []
        for entry in new_entries:
            mid = entry["manifest"]
            if mid in archived_ids:
                continue
            archived_ids.add(mid)
            if entry.get("platform", "windows") == "windows":
                clean = {k: entry[k] for k in WINDOWS_ENTRY_KEYS}
                self.windows.append(clean)
                added.append({**clean, "platform": "windows"})
            else:
                self.consoles.append(entry)
                added.append(entry)
        return added

    def _find_or_fetch_manifest(
        self,
        mid: str,
        manifests_dir: Path,
        folder: str | None,
        fetch_to: Path | None,
        fetch_fn: Callable[[str, Path], None] | None,
    ) -> Path | None:
        if folder:
            cand = manifests_dir / folder / f"{mid}.manifest"
            if cand.is_file():
                return cand
        for cand in manifests_dir.glob(f"*/{mid}.manifest"):
            return cand
        if fetch_to is not None:
            cached = fetch_to / f"{mid}.manifest"
            if cached.is_file():
                return cached
            if fetch_fn is not None:
                fetch_fn(mid, cached)
                return cached
        return None

    def resolve(
        self,
        target: str,
        manifests_dir: Path,
        branch: str | None = None,
        platform: str | None = None,
        fetch_to: Path | None = None,
        fetch_fn: Callable[[str, Path], None] | None = None,
    ) -> ResolvedTarget:
        as_path = Path(target)
        if as_path.is_file():
            mid = as_path.stem.upper()
            entry = next((e for e in self.all_entries() if e["manifest"].upper() == mid), None)
            return ResolvedTarget(manifest_id=mid, manifest_path=as_path, entry=entry)

        if MANIFEST_ID_RE.fullmatch(target):
            mid = target.upper()
            entry = next((e for e in self.all_entries() if e["manifest"].upper() == mid), None)
            folder = manifest_folder_for(entry) if entry is not None else None
            mpath = self._find_or_fetch_manifest(mid, manifests_dir, folder, fetch_to, fetch_fn)
            if mpath is None:
                raise FileNotFoundError(f"Manifest {mid} not found in {manifests_dir}")
            return ResolvedTarget(manifest_id=mid, manifest_path=mpath, entry=entry)

        pool = self.all_entries()
        if branch:
            pool = [e for e in pool if e.get("branch") == branch]
        if platform:
            pool = [e for e in pool if e.get("platform", "windows") == platform]
        else:
            win_pool = [e for e in pool if e.get("platform", "windows") == "windows"]
            exact_win = [e for e in win_pool if e.get("version") == target]
            if exact_win:
                pool = win_pool

        exact = [e for e in pool if e.get("version") == target]
        matches = exact or [
            e
            for e in pool
            if e.get("version", "").startswith(target + ".") or e.get("version", "").startswith(target)
        ]
        if not platform and len(matches) > 1:
            win_matches = [e for e in matches if e.get("platform", "windows") == "windows"]
            if win_matches:
                matches = win_matches

        if not matches:
            raise LookupError(f"No build matching '{target}'")
        if len(matches) > 1:
            choices = ", ".join(
                f"{m['version']} ({m['branch']}/{m['platform']}, {m['manifest']})"
                for m in matches[:6]
            )
            raise LookupError(f"Ambiguous target '{target}': {choices}")

        entry = matches[0]
        folder = manifest_folder_for(entry)
        if not folder:
            raise LookupError(f"Unknown folder for {entry['manifest']} ({entry['branch']})")
        mpath = self._find_or_fetch_manifest(entry["manifest"], manifests_dir, folder, fetch_to, fetch_fn)
        if mpath is None:
            expected = manifests_dir / folder / f"{entry['manifest']}.manifest"
            raise FileNotFoundError(f"Manifest file missing on disk: {expected}")
        return ResolvedTarget(manifest_id=entry["manifest"], manifest_path=mpath, entry=entry)
