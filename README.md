# ValorantArchive

Data about every known VALORANT build, and `valarchive`, a CLI to index, download, verify, mount and compare them.
It replaces [VersionArchive](https://github.com/NotToDisturb/VersionArchive) and [VersionUtils](https://github.com/NotToDisturb/VersionUtils).

## Data

| File | Contents |
| --- | --- |
| [`data/manifests.json`](data/manifests.json) | Windows builds, one entry per version |
| [`data/consoles.json`](data/consoles.json) | PlayStation 5 and Xbox Series X hotfixes |
| [`data/ue_versions.json`](data/ue_versions.json) | Engine, UModel and FModel settings per version range |

### `manifests.json` and `consoles.json`

| Attribute | Type | Description |
| --- | --- | --- |
| `manifest` | `str` | A hexadecimal string that identifies a patch |
| `branch` | `str` | `release`, `pbe` or `ares` |
| `version` | `str` | The client version visible in-game |
| `date` | `str` | The date of the build, empty for consoles |
| `upload_timestamp` | `int` | UNIX timestamp of when Riot uploaded the version to their CDN |
| `release_timestamp` | `int` | UNIX timestamp of when the version became available to players (`0` if unavailable) |
| `platform` | `str` | Consoles only |

### `ue_versions.json`

Each key in `data` is the first game version that uses those settings. `order` lists the keys, newest first.

| Attribute | Type | Description |
| --- | --- | --- |
| `unreal_engine` | `str` | The Unreal Engine version |
| `umodel` | `str` or `null` | The `game` argument for [this UModel fork](https://github.com/NotToDisturb/UEViewer), `null` if unsupported |
| `fmodel` | `str` | The `UE Versions` value to select in FModel |
| `fmodel_options` | `dict` | The JSON to paste into FModel's `Options`. Use with [ValorantFModel](https://github.com/NotToDisturb/ValorantFModel) |

## CLI

You do not need a local archive to mount a build. Install `valarchive` directly from GitHub, install
[WinFSP](https://winfsp.dev/) (Windows) and put the [`rman`](https://github.com/moonshadow565/rman) tools on `PATH`:

```bash
uv tool install git+https://github.com/NotToDisturb/ValorantArchive
valarchive mount 13.11 --cdn
```

Or run from a local clone:

```bash
git clone https://github.com/NotToDisturb/ValorantArchive
uv tool install --editable ./ValorantArchive
```

It runs on Windows, WSL and Linux, and needs the [`rman`](https://github.com/moonshadow565/rman) tools.
In WSL it can use the Windows `rman-*.exe` files, and translates `/mnt/f/...` paths to `F:\...` for them.

```bash
valarchive doctor            # Check paths, rman tools, lock and disk space
valarchive ue 13.11          # Engine and FModel settings for a version
valarchive list -n 15        # Latest archived builds
valarchive info 13.11        # Look up a version or manifest ID
valarchive sync --dry-run    # Preview index and manifest updates
valarchive sync              # Update the index, manifests and bundles
valarchive verify            # Check cache parts, manifest headers and the index
valarchive mount 13.11 --cdn # Mount directly from Riot's CDN (no local archive needed)
valarchive mount 08.08 13.11 # Mount one or more builds read-only until Enter or Ctrl+C
valarchive diff 13.10 13.11  # Compare files and bundles between two builds
```

A full local archive is large: over 460 GB as of version 13.11.

### Mounting for FModel

On Windows and WSL, `mount` gives the build a temporary drive letter, `V:` if it is free, and prints the path to paste
into FModel, such as `V:\13.11\ShooterGame\Content\Paks`. Pass multiple versions (`valarchive mount 08.08 13.11`) to
mount them together on the same drive. FModel refuses mounts inside a normal folder, and it saves its settings per path,
so each build gets its own version folder.

If no local cache exists (or you pass `--cdn`), `mount` fetches the `.manifest` file on demand and streams chunks
directly from Riot's CDN. Pass `--cdn-cache path/to/cache.bundle` to keep downloaded chunks locally for faster re-reads.

`--drive X` picks the letter. `--no-drive` mounts in a folder instead.
The letter is freed on unmount, and when the terminal closes. If `valarchive` itself is killed, the letter stays until you end
`rman-mount.exe` in the Task Manager.

### Configuration

Run `valarchive config --init` to write a config file, or set `VALARCHIVE_*` environment variables.
See [`config.example.toml`](config.example.toml). The index defaults to the `data` folder of this repository.

### Docker

`Dockerfile` builds `rman` for Linux and installs `valarchive`. Edit the volume paths in `docker-compose.yml`, then:

```bash
docker compose build
docker compose run --rm valarchive doctor
docker compose run --rm valarchive sync
```

### Automatic updates

Nothing runs by itself. `deploy/` has templates for cron, systemd and the Windows Task Scheduler,
and the `Update index` GitHub Action can be started by hand or given a schedule.

## Credits

[floxay](https://github.com/floxay), [Shiick](https://github.com/Shiick), [PixelButts](https://twitter.com/PixelButts),
[Morilli](https://github.com/Morilli/riot-manifests), [WhiteOwlBot](https://github.com/WhiteOwlBot/WhiteOwl-public-data)
and [moonshadow565](https://github.com/moonshadow565/rman).
