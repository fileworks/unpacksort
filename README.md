<img src=".github/icon.svg" alt="" width="72" height="72" align="left">

# unpacksort

`unpacksort` safely recovers files from an mbox or a directory, recursively opens
supported archives and attached messages, removes byte-identical duplicates, and
publishes a deterministic type-grouped result with complete provenance.

## Overview

It supports Python 3.12+, ZIP/ZIP64, TAR (plain, gzip, bzip2, xz, and zstandard),
7z, parser-validated PDFs, and common ZIP application packages. RAR is detected
and retained as unprocessed; source links and archive links are never followed.

Deterministic means the same input produces the same output, every time — which
is what makes a recovery run something you can check rather than something you
have to trust.

## Status

Source is public and installable from a reviewed release tag. Prebuilt wheels are
private owner downloads. See [installation](docs/install.md) for both routes;
source visibility does not imply public binary distribution.

## Install

This page describes the current source. Anything listed under *Unreleased* in the
[changelog](CHANGELOG.md) is not in the released version yet.

**Public source installation needs no account or private repository access.**
Install Python 3.12+, pipx and Git. Replace `RELEASE_TAG` with a stable tag
from [public tags](https://github.com/fileworks/unpacksort/tags), then run:

```console
pipx install git+https://github.com/fileworks/unpacksort.git@RELEASE_TAG
unpacksort --version
unpacksort --help
```

The [installation guide](docs/install.md) includes prerequisite setup for
Windows/macOS/Linux, updates and optional uv commands.

The owner also has private prebuilt wheels through the
[authenticated release guide](https://github.com/fileworks/private-releases#installation).
Private wheels/tap require separate GitHub access; they are optional.
On Apple Silicon Macs, after [private tap setup](https://github.com/fileworks/homebrew-tap#install),
use `HOMEBREW_NO_AUTO_UPDATE=1 brew install fileworks/tap/unpacksort`.
On Intel Macs, use the [verified wheel installer](https://github.com/fileworks/homebrew-tap#intel-mac-and-linux),
which supplies Python and isolated tools through uv without Homebrew.
PyPI and WinGet distribution are retired.

## Quick start

```console
unpacksort ~/Mail/archive.mbox ~/Recovered
unpacksort ~/Downloads ~/Recovered --flatten
unpacksort ~/Mail/archive.mbox ~/Recovered-PDFs --pdf-only
```

Hierarchy mode is the default. It preserves source, message, and archive ancestry
beneath fixed type groups. Flatten mode publishes directly beneath each group;
distinct collisions are named `name.ext`, `name_1.ext`, and so on. Byte-identical
occurrences reference one canonical file and do not consume suffixes.

A successful run writes `manifest.jsonl` and `report.txt`. Exit `1` means the
result is trustworthy but partial—for example because an encrypted, corrupt,
unsafe, limit-blocked, or unsupported item was retained or reported. Re-run the
same command to resume compatible committed work.

See the [operating manual](docs/manual.md), [release and channel setup](docs/release.md),
and [security policy](SECURITY.md).

## Safety model

Inputs are treated as personal but potentially malformed. Extraction is bounded,
staged privately, content-addressed, and published atomically. Archive paths
never directly control public paths. The application does not isolate parsers in
a process or VM and is not a malware scanner.

## Usage

```console
unpacksort SOURCE DESTINATION [options]
```

| Option | Effect |
|---|---|
| `--flatten` | One directory per type instead of mirroring the source layout |
| `--pdf-only` | Extract and validate PDFs, ignore everything else |
| `--log-file PATH` | Write bounded rotating progress and diagnostics (default: beside destination) |
| `--verbose` | Include debug diagnostics in the logfile |

`unpacksort --help` is authoritative.

## Configuration

There is no configuration file. Behaviour and all seven safety limits are set by
explicit command-line flags; run `unpacksort --help` for their names, defaults,
and minimum values. Raising a limit is an operator decision and expands the
resource budget for untrusted input, so scheduled jobs should pin reviewed
values rather than accept input-controlled arguments.

## Exit codes

`immich-export`, `paperless-export` and `unpacksort` share one exit-code
vocabulary, so a script can branch on the code without knowing which tool it
ran. The class of outcome is the same everywhere; the specific condition is
this tool's, and the table below is what it means here.

| Code | Name | Meaning |
|---|---|---|
| 0 | `SUCCESS` | everything asked for was done |
| 1 | `PARTIAL` | some content was published and some was not; the report names each stable reason |
| 2 | `USAGE` | bad flags or an unusable input path — nothing was attempted |
| 3 | `CONFLICT` | the destination holds an incompatible journal or a frozen plan |
| 4 | `FATAL` | unexpected failure, or output that could not be written |
| 130 | `INTERRUPTED` | cancelled by the operator; committed journal work can be resumed |

## Troubleshooting

**A RAR archive was not extracted.** RAR is detected and retained unprocessed;
`unpacksort` does not bundle a RAR implementation.

**The run stopped at a safety limit.** The manifest names which limit and which
container tripped it. That is the intended behaviour for a suspicious archive.

**A PDF was rejected.** PDFs are parser-validated; a file that cannot be parsed
is retained as-is rather than published as a valid document.

**The output differs between two runs of the same input.** It should not. That is
a bug worth reporting, with the two manifests.

## Development

[Agent routes](AGENTS.md) and [maintained decisions](docs/decisions.md) point to
the relevant contracts; private workspace notes are optional.

```console
uv sync --locked --all-groups
uv run ruff check . && uv run ruff format --check .   # lint
uv run mypy                                           # strict types
uv run pytest                                         # tests
uv build                                              # sdist + wheel
```

Renovate batches routine non-major updates into weekly `fix(deps)` pull
requests, one per ecosystem (Python packages, CI actions), and squash-merges each
only after all checks pass. Direct Python dependencies are exact pins, so each lock update installs
exactly the release that passed the seven-day soak, within `requires-python`.
Python runtime moves, updates under a sub-major cap, and major, replacement, and rollback updates require explicit Dependency
Dashboard approval and never auto-merge; urgent vulnerability updates require
separate review. Candidates must pass source and installed-wheel E2E
checks. Private publication is a separate authorized step; standalone Windows
CLI binaries are not provided. See [docs/release.md](docs/release.md).

Use an ignored `CLAUDE.local.md` at the repository root for per-clone paths,
commands, or private preferences. Never store credentials or other secrets
there.

## Security

Report vulnerabilities privately as described in [SECURITY.md](SECURITY.md).
Parsers run in-process: `unpacksort` bounds extraction and never follows links,
but it is not a malware scanner or a sandbox. Process hostile data inside an
additional operating-system sandbox.

## License

MIT — see [LICENSE](LICENSE).

## Development approach

This project was generated AI-first, with AI assistance used throughout its implementation.
