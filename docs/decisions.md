# Maintained decisions

Current choices, not a session log. The linked contract owns implementation detail.
When a lasting choice changes, update its row and the affected instructions in the
same change; record the new date/reason. Release observations belong in release
evidence rather than this table. Personal/security setup never belongs in a public
decision record. Missing private notes do not block ordinary work.

| Date | Choice | Reason | Owning documentation |
|---|---|---|---|
| 2026-12-24 | A mailbox in the source counts as a folder, not as a container | The container limits reject a container as a whole. A large mailbox would then give no result at all, although its messages are independent | [safety limits](manual.md#safety-limits) |
| 2026-12-24 | Existing report files stop the run unless its own journal wrote them; the logfile stays out of source and destination | Both could overwrite or extend a file of the user | [journal and staging](manual.md#journal-staging-resume-and-cleanup) |
| 2026-12-23 | Nothing extracted means the original is published; a parser failure is contained in its file | Mail-like letters, body-only mail, zero-filled files and damaged TARs disappeared from results reported as complete, and one damaged archive ended the whole run. Only private staging and journal failures stay fatal. | [manual](manual.md) |
| 2026-11-02 | Intel Macs use verified wheels; Homebrew installs target Apple Silicon | Avoid unsupported Intel Homebrew source builds while retaining native installation coverage | [installation](../README.md#install) |
| 2026-11-01 | Audit the portable lock rather than host-filtered requirements | CPython audits skipped the vulnerable PyPy Brotli alternative; PEP 751 auditing covers all locked variants without dependency installation | [contributing](../CONTRIBUTING.md#ci-cadence) |
| 2026-11-01 | Monthly scale and static checks once; full native matrices retained | Reduce repeated scale and static work; artifact E2E stays on every platform/interpreter and weekly full CI remains release evidence | [contributing](../CONTRIBUTING.md#ci-cadence) |
| 2026-10-19 | Direct Python dependencies are exact pins; only deliberate sub-major caps stay ranges | Renovate offers only releases older than seven days, but `uv lock --upgrade-package` takes the newest release a range allows, which can still be soaking, and Renovate then fails the lane with an artifact error (renovatebot/renovate#41624; seen in fileworks/media-sorter #132). This is an end-user CLI installed through pipx or the tap, so exact pins also give installs the versions CI tested. `tests/test_dependency_pins.py` guards it. | [README](../README.md#development) |
| 2026-10-11 | Source reads are confined at open time, not only at inventory | A path or ancestor swapped for a link after the scan could redirect reads outside the source; every read now proves the opened handle is a regular file below the root and fails closed as `unsafe_entry`. | [manual](manual.md) |
| 2026-10-04 | Choose a published stable source tag at install time | Keep anonymous installation reproducible without stale README version literals or unreleased main installs. | [install](install.md) |
| 2026-10-03 | Portable agent routes and task-time documentation maintenance | Standalone development stays self-contained; docs/routes change with behavior. | [agent guide](../AGENTS.md) |
| 2026-10-03 | Pin Linux image; preserve complete public CI | Avoid automatic OS migration while keeping required check names, native evidence and installed-wheel matrices. | [contributing](../CONTRIBUTING.md) |
| 2026-10-02 | Public source, optional private prebuilt wheels/tap | A general portfolio tool remains anonymously installable from a versioned source tag. | [install](install.md) |
| 2026-10-02 | Deterministic, bounded archive recovery | Keep provenance and supported-type limits; unsafe links/containers remain unprocessed. | [manual](manual.md) |
| 2026-10-02 | No PyPI, WinGet or standalone CLI binaries | Current source/wheel/Homebrew routes cover the supported use case. | [release](release.md) |

All applications were generated AI-first. Commit authorship uses the owner's
configured identity; this does not imply unaided implementation.
