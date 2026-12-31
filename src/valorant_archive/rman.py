from __future__ import annotations

import json
import os
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from valorant_archive.config import ArchiveConfig, is_wsl

WSL_MNT_RE = re.compile(r"^/mnt/([a-zA-Z])(?:/(.*))?$")
# FModel saves settings per path, so the same letter comes first every time
DRIVE_PREFERENCE = "VWXYZUTSRQPONMLKJIHGFED"


def to_tool_path(path: Path | str, use_windows_paths: bool) -> str:
    """Convert a local Path into the format expected by the target rman binary."""
    raw = str(path)
    if not use_windows_paths:
        return raw
    if os.name == "nt":
        return str(Path(raw))
    resolved = str(Path(raw).resolve()) if not raw.startswith("/mnt/") else raw
    match = WSL_MNT_RE.match(resolved)
    if match:
        drive = match.group(1).upper()
        rest = (match.group(2) or "").replace("/", "\\")
        return f"{drive}:\\{rest}" if rest else f"{drive}:\\"
    proc = subprocess.run(
        ["wslpath", "-w", resolved],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def used_drives() -> set[str]:
    """Letters of the drives Windows has now. Works from Windows and WSL."""
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-Command", "[IO.Directory]::GetLogicalDrives()"],
        capture_output=True,
        stdin=subprocess.DEVNULL,
        text=True,
        check=True,
    )
    return {line.strip()[0].upper() for line in proc.stdout.splitlines() if line.strip()}


def pick_drive(requested: str | None, used: set[str]) -> str:
    """Return a free drive such as 'V:', or the requested one if it is free."""
    if requested is None:
        letter = next((c for c in DRIVE_PREFERENCE if c not in used), None)
        if letter is None:
            raise ValueError("No free drive letter")
        return f"{letter}:"
    match = re.fullmatch(r"([A-Za-z]):?\\?", requested)
    if match is None:
        raise ValueError(f"'{requested}' is not a drive letter")
    letter = match[1].upper()
    if letter in used:
        raise ValueError(f"Drive {letter}: is already in use")
    return f"{letter}:"


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        proc = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )
        return str(pid) in proc.stdout
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class CacheLockedError(RuntimeError):
    """Raised when another valarchive process holds the cache write lock."""


class CacheLock:
    """Cross-platform advisory lock file preventing mounts during bundle downloads."""

    def __init__(self, lock_path: Path, command: str = "bundles") -> None:
        self.lock_path = lock_path
        self.command = command
        self._acquired = False

    @staticmethod
    def read_active(lock_path: Path) -> dict | None:
        if not lock_path.is_file():
            return None
        try:
            info = json.loads(lock_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"pid": None, "host": "unknown", "command": "unknown"}
        if info.get("host") == socket.gethostname():
            pid = info.get("pid")
            if isinstance(pid, int) and not _pid_alive(pid):
                try:
                    lock_path.unlink(missing_ok=True)
                except OSError:
                    pass
                return None
        return info

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        existing = self.read_active(self.lock_path)
        if existing is not None:
            raise CacheLockedError(
                f"Cache is locked by '{existing.get('command')}' "
                f"(pid {existing.get('pid')} on {existing.get('host')}). "
                f"Wait for it to finish, or remove {self.lock_path} if stale."
            )
        payload = json.dumps(
            {
                "pid": os.getpid(),
                "host": socket.gethostname(),
                "command": self.command,
                "started_at": int(time.time()),
            }
        )
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        try:
            fd = os.open(str(self.lock_path), flags)
        except FileExistsError as exc:
            raise CacheLockedError(f"Cache lock already exists: {self.lock_path}") from exc
        try:
            os.write(fd, payload.encode("utf-8"))
        finally:
            os.close(fd)
        self._acquired = True

    def release(self) -> None:
        if self._acquired:
            try:
                self.lock_path.unlink(missing_ok=True)
            finally:
                self._acquired = False

    def __enter__(self) -> CacheLock:
        self.acquire()
        return self

    def __exit__(self, *_: object) -> None:
        self.release()


@dataclass(frozen=True)
class ToolBinary:
    path: Path
    is_windows_exe: bool


class RmanRunner:
    """Platform-aware wrapper for moonshadow565/rman binaries (Linux, WSL, Windows)."""

    def __init__(self, cfg: ArchiveConfig) -> None:
        self.cfg = cfg

    def find_binary(self, name: str) -> ToolBinary:
        candidates: list[Path] = []
        if self.cfg.rman_dir is not None:
            if os.name == "nt":
                candidates.extend([self.cfg.rman_dir / f"{name}.exe", self.cfg.rman_dir / name])
            else:
                candidates.extend([self.cfg.rman_dir / name, self.cfg.rman_dir / f"{name}.exe"])
        for cand in candidates:
            if cand.is_file():
                return ToolBinary(path=cand, is_windows_exe=cand.suffix.lower() == ".exe")

        which_names = [f"{name}.exe", name] if os.name == "nt" else [name, f"{name}.exe"]
        for bin_name in which_names:
            found = shutil.which(bin_name)
            if found:
                p = Path(found)
                return ToolBinary(path=p, is_windows_exe=p.suffix.lower() == ".exe")

        loc = str(self.cfg.rman_dir) if self.cfg.rman_dir else "PATH"
        raise FileNotFoundError(f"Could not find '{name}' in {loc} or PATH")

    def warmup(self, inputs: Sequence[Path], workers: int | None = None) -> tuple[int, str]:
        tool = self.find_binary("rman-warmup")
        w = workers if workers is not None else self.cfg.cdn_workers
        cmd = [
            str(tool.path),
            "--cache",
            to_tool_path(self.cfg.cache_bundle, tool.is_windows_exe),
            "--cache-limit",
            str(self.cfg.cache_limit_gb),
            "--cache-buffer",
            str(self.cfg.cache_buffer_mb),
            "--cdn",
            self.cfg.cdn_url,
            "--cdn-workers",
            str(w),
            "--cdn-interval",
            "10",
            "--cdn-retry",
            str(self.cfg.cdn_retries),
            "--cdn-lowspeed-time",
            "30",
            *[to_tool_path(p, tool.is_windows_exe) for p in inputs],
        ]
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            text=True,
        )
        return proc.returncode, proc.stdout

    def download_file(
        self,
        manifest_path: Path,
        out_dir: Path,
        path_regex: str,
        use_cache: bool = False,
    ) -> None:
        if use_cache:
            active = CacheLock.read_active(self.cfg.lock_file)
            if active is not None:
                raise CacheLockedError(
                    f"Cannot read cache while '{active.get('command')}' holds the lock "
                    f"(pid {active.get('pid')})."
                )
        tool = self.find_binary("rman-dl")
        cmd = [
            str(tool.path),
            "--no-progress",
            "--filter-path",
            path_regex,
            "--cdn",
            self.cfg.cdn_url,
        ]
        if use_cache and self.cfg.cache_bundle.is_file():
            cmd.extend(
                [
                    "--cache",
                    to_tool_path(self.cfg.cache_bundle, tool.is_windows_exe),
                    "--cache-readonly",
                ]
            )
        cmd.extend(
            [
                to_tool_path(manifest_path, tool.is_windows_exe),
                to_tool_path(out_dir, tool.is_windows_exe),
            ]
        )
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            text=True,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"rman-dl failed ({proc.returncode}): {proc.stderr.strip()}")

    def list_files(self, manifest_path: Path) -> list[tuple[str, str, int]]:
        tool = self.find_binary("rman-ls")
        cmd = [
            str(tool.path),
            "--format",
            "{fileId},{path},{size}",
            to_tool_path(manifest_path, tool.is_windows_exe),
        ]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            text=True,
            check=True,
        )
        rows: list[tuple[str, str, int]] = []
        for line in proc.stdout.splitlines():
            if not line.strip():
                continue
            file_id, path, size = line.rsplit(",", 2)
            rows.append((file_id, path, int(size)))
        return rows

    def list_bundles(self, manifest_path: Path) -> list[str]:
        tool = self.find_binary("rman-bl")
        cmd = [
            str(tool.path),
            "--format",
            f"{self.cfg.cdn_url}/bundles/{{bundleId}}.bundle",
            to_tool_path(manifest_path, tool.is_windows_exe),
        ]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            text=True,
            check=True,
        )
        return [line.strip() for line in proc.stdout.splitlines() if line.strip()]

    def mount_prefixed(
        self,
        builds: Sequence[tuple[Path, str]],
        target: Path | str,
        *,
        cdn: bool = False,
        cache_path: Path | None = None,
    ) -> tuple[subprocess.Popen[bytes], ToolBinary]:
        """Mount one or more builds at <target>\\<folder>. Windows frees a drive letter when rman-mount ends.

        FModel refuses folder links, but the root of a drive is not one.
        """
        if not builds:
            raise ValueError("At least one build is required")
        with tempfile.TemporaryDirectory(prefix="valarchive_mount_") as tmp:
            # --with-prefix names each top-level folder after its manifest file
            named_paths: list[Path] = []
            for manifest_path, folder in builds:
                named = Path(tmp) / f"{folder}.manifest"
                shutil.copyfile(manifest_path, named)
                named_paths.append(named)
            return self.mount(
                named_paths,
                target,
                extra_args=["--with-prefix"],
                cdn=cdn,
                cache_path=cache_path,
            )

    def mount_drive(
        self,
        manifest_path: Path,
        drive: str,
        folder: str,
        *,
        cdn: bool = False,
        cache_path: Path | None = None,
    ) -> tuple[subprocess.Popen[bytes], ToolBinary]:
        """Mount a single build at <drive>\\<folder>."""
        return self.mount_prefixed([(manifest_path, folder)], drive, cdn=cdn, cache_path=cache_path)

    def mount(
        self,
        manifest_path: Path | Sequence[Path],
        target: Path | str,
        extra_args: Sequence[str] = (),
        *,
        cdn: bool = False,
        cache_path: Path | None = None,
    ) -> tuple[subprocess.Popen[bytes], ToolBinary]:
        """Mount one or more builds at a folder, or at a Windows drive given as text such as 'V:'."""
        paths = [manifest_path] if isinstance(manifest_path, Path) else list(manifest_path)
        if not paths:
            raise ValueError("At least one manifest path is required")
        if not cdn:
            active = CacheLock.read_active(self.cfg.lock_file)
            if active is not None:
                raise CacheLockedError(
                    f"Cannot mount while '{active.get('command')}' holds the cache lock "
                    f"(pid {active.get('pid')})."
                )
            if not self.cfg.cache_bundle.is_file():
                raise FileNotFoundError(
                    f"Local cache not found at {self.cfg.cache_bundle}. Pass --cdn to stream from Riot's CDN."
                )
        tool = self.find_binary("rman-mount")
        if isinstance(target, Path):
            (target.parent if tool.is_windows_exe else target).mkdir(parents=True, exist_ok=True)
            output_arg = to_tool_path(target, tool.is_windows_exe)
        else:
            output_arg = target

        source_args: list[str]
        if cdn:
            source_args = ["--cdn", self.cfg.cdn_url]
            if cache_path is not None:
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                source_args.extend(["--cache", to_tool_path(cache_path, tool.is_windows_exe)])
        else:
            source_args = [
                "--cache",
                to_tool_path(self.cfg.cache_bundle, tool.is_windows_exe),
                "--cache-readonly",
            ]

        cmd = [
            str(tool.path),
            *source_args,
            *extra_args,
            output_arg,
            *(to_tool_path(p, tool.is_windows_exe) for p in paths),
        ]
        kwargs: dict = {
            "stderr": subprocess.PIPE,
            "stdin": subprocess.DEVNULL,
        }
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        proc = subprocess.Popen(cmd, **kwargs)
        output = b""
        assert proc.stderr is not None
        if tool.is_windows_exe:
            while True:
                line = proc.stderr.readline()
                output += line
                if not line and proc.poll() is not None:
                    raise RuntimeError(f"rman-mount failed:\n{output.decode('utf-8', 'replace')}")
                if b"The service rman-mount has been started." in line:
                    return proc, tool
        else:
            mount_path = Path(target)
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    err = proc.stderr.read().decode("utf-8", "replace")
                    raise RuntimeError(f"rman-mount failed:\n{err}")
                if mount_path.is_dir() and any(mount_path.iterdir()):
                    return proc, tool
                time.sleep(0.1)
            self.unmount(proc, tool, mount_path)
            raise TimeoutError(f"Timed out waiting for FUSE mount at {mount_path}")

    def unmount(self, proc: subprocess.Popen[bytes], tool: ToolBinary, mount_path: Path | None = None) -> None:
        if proc.poll() is None:
            if os.name == "nt":
                proc.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
        if not tool.is_windows_exe and os.name == "posix" and not is_wsl():
            fusermount = shutil.which("fusermount3") or shutil.which("fusermount")
            if fusermount and mount_path is not None and mount_path.exists():
                subprocess.run([fusermount, "-u", str(mount_path)], stderr=subprocess.DEVNULL)
