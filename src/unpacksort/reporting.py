"""Deterministic atomic manifest and human report rendering."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from unpacksort.journal import Journal, StateConflictError
from unpacksort.models import ExitOutcome, Status
from unpacksort.policy import Accounting, Policy
from unpacksort.storage import PublicationError, commit_without_clobbering

OUTPUT_NAMES = ("manifest.jsonl", "report.txt")


def is_failure(record: dict[str, Any]) -> bool:
    """Tell whether something about this record could not be processed.

    A damaged file can have the bytes of a file that was published under another
    name. It is then a duplicate, but its own problem still counts.
    """

    status = record["status"]
    return bool(
        status == Status.UNPROCESSED.value
        or (status == Status.DUPLICATE.value and record.get("reason"))
    )


def outcome_for(plan: Iterable[dict[str, Any]]) -> ExitOutcome:
    """Derive success versus durable partial success."""

    if any(is_failure(record) for record in plan):
        return ExitOutcome.PARTIAL
    return ExitOutcome.SUCCESS


def _file_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def require_own_report(path: Path, journal: Journal, *, name: str | None = None) -> bool:
    """Whether *path* exists; refuse it when it is not what this journal wrote."""

    if not os.path.lexists(path):
        return False
    known = journal.report_digests(name or path.name)
    if not known or path.is_symlink() or not path.is_file() or _file_digest(path) not in known:
        msg = (
            f"{name or path.name} in the destination is not from this run; move it away or choose "
            "another destination"
        )
        raise StateConflictError(msg)
    return True


def write_outputs(
    destination: Path,
    *,
    staging: Path,
    journal: Journal,
    source: dict[str, str],
    policy: Policy,
    accounting: Accounting,
    containers: Iterable[dict[str, Any]],
    plan: Iterable[dict[str, Any]],
) -> tuple[Path, Path, ExitOutcome]:
    """Atomically publish deterministic JSONL and text result contracts."""

    outcome = ExitOutcome.SUCCESS
    statuses: Counter[str] = Counter()
    groups: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    run_record = {
        "record_type": "run",
        "schema_version": 1,
        "tool": "unpacksort",
        "source": source,
        "policy": {
            "detector_version": policy.detector_version,
            "layout": policy.layout,
            "max_container_bytes": policy.max_container_bytes,
            "max_depth": policy.max_depth,
            "max_expansion_ratio": policy.max_expansion_ratio,
            "max_member_bytes": policy.max_member_bytes,
            "max_members_per_container": policy.max_members_per_container,
            "max_members_run": policy.max_members_run,
            "max_run_bytes": policy.max_run_bytes,
            "pdf_only": policy.pdf_only,
            "policy_version": policy.policy_version,
        },
    }

    def manifest_lines() -> Iterable[str]:
        nonlocal outcome
        yield json.dumps(run_record, sort_keys=True, separators=(",", ":"))
        for container in containers:
            yield json.dumps(
                {"record_type": "container", **container},
                sort_keys=True,
                separators=(",", ":"),
            )
        for occurrence in plan:
            status = str(occurrence["status"])
            statuses[status] += 1
            groups[str(occurrence["detection"]["group"])] += 1
            if occurrence.get("reason"):
                reasons[str(occurrence["reason"])] += 1
            if is_failure(occurrence):
                outcome = ExitOutcome.PARTIAL
            yield json.dumps(
                {"record_type": "occurrence", **occurrence},
                sort_keys=True,
                separators=(",", ":"),
            )

    manifest = destination / OUTPUT_NAMES[0]
    _atomic_lines(manifest, staging, manifest_lines(), journal)

    report_lines = [
        "unpacksort report",
        f"outcome: {'partial' if outcome == ExitOutcome.PARTIAL else 'complete'}",
        f"layout: {policy.layout}",
        f"pdf_only: {str(policy.pdf_only).lower()}",
        f"logical_members: {accounting.members}",
        f"logical_expanded_bytes: {accounting.expanded_bytes}",
        "",
        "status counts:",
        *[f"  {key}: {statuses[key]}" for key in sorted(statuses)],
        "",
        "group counts:",
        *[f"  {key}: {groups[key]}" for key in sorted(groups)],
        "",
        "reason counts:",
        *([f"  {key}: {reasons[key]}" for key in sorted(reasons)] or ["  none: 0"]),
        "",
        "limits:",
        f"  depth: {policy.max_depth}",
        f"  members_per_container: {policy.max_members_per_container}",
        f"  members_run: {policy.max_members_run}",
        f"  member_bytes: {policy.max_member_bytes}",
        f"  container_bytes: {policy.max_container_bytes}",
        f"  run_bytes: {policy.max_run_bytes}",
        f"  expansion_ratio: {policy.max_expansion_ratio:g}",
    ]
    report = destination / OUTPUT_NAMES[1]
    _atomic_lines(report, staging, report_lines, journal)
    return manifest, report, outcome


def _atomic_lines(path: Path, staging: Path, lines: Iterable[str], journal: Journal) -> None:
    # The private folder is on the same filesystem and holds no file of the user.
    temporary = staging / f"blob-{path.name}.tmp"
    temporary.unlink(missing_ok=True)
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as stream:
            for line in lines:
                stream.write(line)
                stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        digest = _file_digest(temporary)
        # Recorded first: after an interruption the file is still known as ours.
        journal.expect_report(path.name, digest)
        previous = _take_own_report(path, staging, journal)
        try:
            commit_without_clobbering(temporary, path)
        except BaseException:
            if previous is not None:
                _put_back(previous, path)
            raise
        journal.record_report(path.name, digest)
        if previous is not None:
            # Kept until the next run: a program can still save into the open file.
            previous.replace(staging / f"previous-{path.name}")
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _take_own_report(path: Path, staging: Path, journal: Journal) -> Path | None:
    """Move the earlier report aside, and prove there that it is the one we wrote.

    Somebody can save notes into the report at any moment. Behind its name the
    content could still change after the check; moved aside, it can not.
    """
    if not require_own_report(path, journal):
        return None
    # Not a "blob-" name: those are cleared at the next start, whatever they hold.
    previous = staging / f"previous-{secrets.token_hex(8)}-{path.name}"
    path.rename(previous)
    try:
        require_own_report(previous, journal, name=path.name)
    except BaseException:
        _put_back(previous, path)
        raise
    return previous


def _put_back(previous: Path, path: Path) -> None:
    """Return a report to its name, or beside it when a new file took that name."""
    try:
        commit_without_clobbering(previous, path)
    except PublicationError:
        kept = path.with_name(f"{path.stem}-kept-{secrets.token_hex(4)}{path.suffix}")
        commit_without_clobbering(previous, kept)
