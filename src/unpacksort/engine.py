"""Journal-authoritative discovery, planning, publication, and reporting."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import stat
import tempfile
import weakref
from collections.abc import Callable, Iterable, Iterator
from contextlib import suppress
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

from unpacksort import __version__
from unpacksort.containers import FATAL_ERRORS, ContainerFailureError, adapter_for
from unpacksort.detection import detect
from unpacksort.journal import Journal, StateConflictError
from unpacksort.mail import (
    MailLeaf,
    is_confirmed_mbox,
    is_confirmed_message,
    iter_mbox,
    iter_message_path,
)
from unpacksort.models import (
    AncestryNode,
    Blob,
    ContainerRecord,
    DetectionMethod,
    DetectionResult,
    Diagnostic,
    ExitOutcome,
    Group,
    Occurrence,
    Reason,
    SourceIdentity,
    Status,
)
from unpacksort.planner import iter_freeze_plan
from unpacksort.policy import Accounting, ContainerAccounting, LimitExceededError, Policy
from unpacksort.progress import NullProgress, ProgressSink
from unpacksort.reporting import OUTPUT_NAMES, is_failure, write_outputs
from unpacksort.safety import portable_text_key, safe_component
from unpacksort.source_io import UnsafeSourceError, open_source
from unpacksort.storage import BlobStore

_LOGGER = logging.getLogger(__name__)


class _RecordSink(Protocol):
    def record_occurrence(self, occurrence: Occurrence) -> None:
        """Record one occurrence."""

    def record_container(self, container: ContainerRecord) -> None:
        """Record one container."""

    def record_occurrence_record(self, record: dict[str, Any]) -> None:
        """Record one serialized occurrence."""

    def record_container_record(self, record: dict[str, Any]) -> None:
        """Record one serialized container."""


class _RecordBuffer:
    """Disk-backed tentative subtree preserving all-or-nothing expansion."""

    def __init__(self) -> None:
        self.unprocessed = 0
        self._connection = sqlite3.connect("")
        self._connection.execute(
            "CREATE TABLE records ("
            "ordinal INTEGER PRIMARY KEY AUTOINCREMENT, "
            "kind TEXT NOT NULL, payload TEXT NOT NULL)"
        )

    def record_occurrence(self, occurrence: Occurrence) -> None:
        self.record_occurrence_record(occurrence.to_record())

    def record_container(self, container: ContainerRecord) -> None:
        self.record_container_record(container.to_record())

    def record_occurrence_record(self, record: dict[str, Any]) -> None:
        self.unprocessed += record["status"] == Status.UNPROCESSED.value
        self._record("occurrence", record)

    def record_container_record(self, record: dict[str, Any]) -> None:
        self._record("container", record)

    def _record(self, kind: str, record: dict[str, Any]) -> None:
        self._connection.execute(
            "INSERT INTO records(kind, payload) VALUES (?, ?)",
            (kind, json.dumps(record, sort_keys=True, separators=(",", ":"))),
        )

    def flush(self, target: _RecordSink) -> None:
        try:
            rows = self._connection.execute(
                "SELECT kind, payload FROM records "
                "ORDER BY CASE kind WHEN 'container' THEN 0 ELSE 1 END, ordinal"
            )
            for kind, payload in rows:
                record = json.loads(str(payload))
                if kind == "container":
                    target.record_container_record(record)
                else:
                    target.record_occurrence_record(record)
        finally:
            self.close()

    def close(self) -> None:
        self._connection.close()


class _SourceInventory:
    """One disk-backed traversal reused by fingerprinting and discovery."""

    def __init__(
        self,
        source: Path,
        *,
        on_file: Callable[[], object] | None = None,
    ) -> None:
        self._path: str | None = None
        self._connection: sqlite3.Connection | None = None
        if source.is_file():
            self.identity = fingerprint_source(source, on_file=on_file)
            self._finalizer = weakref.finalize(self, _cleanup_inventory, None, None)
            return
        descriptor, self._path = tempfile.mkstemp(
            prefix="unpacksort-source-",
            suffix=".sqlite",
        )
        os.close(descriptor)
        self._connection = sqlite3.connect(self._path)
        self._connection.execute(
            "CREATE TABLE entries ("
            "ordinal INTEGER PRIMARY KEY, "
            "path TEXT NOT NULL, relative_path TEXT NOT NULL, "
            "ancestry TEXT NOT NULL, unsafe_reason TEXT)"
        )
        digest = hashlib.sha256(b"directory\0")
        for ordinal, (candidate, relative, ancestry, unsafe_reason) in enumerate(
            _walk_directory(source)
        ):
            digest.update(_entry_record(candidate, relative, unsafe_reason, source, on_file))
            self._connection.execute(
                "INSERT INTO entries("
                "ordinal, path, relative_path, ancestry, unsafe_reason"
                ") VALUES (?, ?, ?, ?, ?)",
                (
                    ordinal,
                    str(candidate),
                    relative,
                    json.dumps(
                        [
                            {
                                "kind": node.kind,
                                "identifier": node.identifier,
                                "original_name": node.original_name,
                            }
                            for node in ancestry
                        ],
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                    None if unsafe_reason is None else unsafe_reason.value,
                ),
            )
        self._connection.commit()
        self.identity = SourceIdentity("directory", source.name, digest.hexdigest())
        self._finalizer = weakref.finalize(
            self,
            _cleanup_inventory,
            self._connection,
            self._path,
        )

    def entries(
        self,
    ) -> Iterator[tuple[Path, str, tuple[AncestryNode, ...], Reason | None]]:
        """Stream the captured directory inventory in source order."""

        if self._connection is None:
            return
        rows = self._connection.execute(
            "SELECT path, relative_path, ancestry, unsafe_reason FROM entries ORDER BY ordinal"
        )
        for path, relative, ancestry_payload, unsafe_reason in rows:
            ancestry = tuple(
                AncestryNode(
                    str(item["kind"]),
                    str(item["identifier"]),
                    (None if item.get("original_name") is None else str(item["original_name"])),
                )
                for item in json.loads(str(ancestry_payload))
            )
            yield (
                Path(str(path)),
                str(relative),
                ancestry,
                None if unsafe_reason is None else Reason(str(unsafe_reason)),
            )

    def close(self) -> None:
        """Close and remove the run-local inventory."""

        self._finalizer()
        self._connection = None
        self._path = None


def _cleanup_inventory(
    connection: sqlite3.Connection | None,
    path: str | None,
) -> None:
    if connection is not None:
        connection.close()
    if path is not None:
        Path(path).unlink(missing_ok=True)


class Processor:
    """Execute one deterministic destination-local run."""

    def __init__(
        self,
        source: Path,
        destination: Path,
        policy: Policy,
        *,
        progress: ProgressSink | None = None,
    ) -> None:
        """Prepare a run without mutating its destination."""
        self.source = source
        self.destination = destination
        self.policy = policy
        self.progress = progress or NullProgress()
        self.accounting = Accounting(policy)
        self.progress.phase("fingerprint")
        self._inventory = _SourceInventory(source, on_file=self.progress.advance)
        self.source_identity = self._inventory.identity

    def run(self) -> tuple[Path, Path, ExitOutcome]:
        """Discover or resume, freeze, publish, and commit final reports."""

        self.destination.mkdir(parents=True, exist_ok=True)
        try:
            with Journal(self.destination) as journal:
                journal.prepare(self.source_identity, self.policy, tool_version=__version__)
                self._refuse_foreign_reports(journal)
                store = BlobStore(journal)
                store.require_no_replace_publication()
                resumed = journal.phase != "discovery"
                if not resumed:
                    self.progress.phase("discovery")
                    self._discover(journal, store)
                    journal.set_accounting(
                        members=self.accounting.members,
                        expanded_bytes=self.accounting.expanded_bytes,
                    )
                    self.progress.phase("plan")
                    journal.freeze(
                        iter_freeze_plan(
                            journal.iter_occurrence_records(),
                            self.policy,
                        )
                    )
                else:
                    self.accounting.members, self.accounting.expanded_bytes = journal.accounting()
                self.progress.phase("publish", total=journal.plan_count())
                self._publish(journal, store, journal.iter_plan_records(), count_failures=resumed)
                self.progress.phase("report")
                self._refuse_foreign_reports(journal)
                journal.claim_reports()
                manifest, report, outcome = write_outputs(
                    self.destination,
                    staging=store.temp,
                    source={
                        "fingerprint": self.source_identity.fingerprint,
                        "kind": self.source_identity.kind,
                        "root_name": self.source_identity.root_name,
                    },
                    policy=self.policy,
                    accounting=self.accounting,
                    containers=journal.iter_container_records(),
                    plan=journal.iter_plan_records(),
                )
                journal.complete("partial" if outcome == ExitOutcome.PARTIAL else "complete")
                return manifest, report, outcome
        finally:
            self._inventory.close()

    def _refuse_foreign_reports(self, journal: Journal) -> None:
        """Never replace a report file that this journal did not write."""

        if journal.owns_reports:
            return
        for name in OUTPUT_NAMES:
            if os.path.lexists(self.destination / name):
                msg = (
                    f"{name} in the destination is not from this run; move it away or choose "
                    "another destination"
                )
                raise StateConflictError(msg)

    def _record_occurrence(self, journal: _RecordSink, occurrence: Occurrence) -> None:
        journal.record_occurrence(occurrence)
        # A tentative subtree is counted when it is committed.
        if isinstance(journal, Journal) and occurrence.status is Status.UNPROCESSED:
            self.progress.failed()

    def _commit_subtree(self, subtree: _RecordBuffer, journal: _RecordSink) -> None:
        subtree.flush(journal)
        if isinstance(journal, Journal) and subtree.unprocessed:
            self.progress.failed(subtree.unprocessed)

    def _discover(self, journal: Journal, store: BlobStore) -> None:
        if self.source.is_file():
            self._discover_mbox(
                self.source,
                self.source.parent,
                journal,
                store,
                source_path=self.source.name,
                ancestry=(),
                identity=_source_identity(self.source, self.source.parent),
            )
            return
        for path, relative_path, ancestry, unsafe_reason in self._inventory.entries():
            self.progress.advance()
            if unsafe_reason is not None:
                self._record_failure(
                    journal,
                    source_path=relative_path,
                    logical_name=path.name,
                    ancestry=ancestry,
                    reason=unsafe_reason,
                )
                continue
            try:
                identity = _source_identity(path, self.source)
                if is_confirmed_mbox(path, identity=identity):
                    self._discover_mbox(
                        path,
                        self.source,
                        journal,
                        store,
                        source_path=relative_path,
                        ancestry=ancestry,
                        identity=identity,
                    )
                    continue
                blob = self._ingest_path(path, self.source, store, ())
                self._process_blob(
                    blob,
                    logical_name=path.name,
                    source_path=relative_path,
                    ancestry=ancestry,
                    depth=0,
                    ancestor_digests=frozenset(),
                    journal=journal,
                    store=store,
                    metadata={},
                    diagnostics=(),
                )
            except (OSError, LimitExceededError) as error:
                if isinstance(error, LimitExceededError):
                    reason = error.reason
                elif isinstance(error, UnsafeSourceError):
                    # Replaced by a link or special file after inventory: fail
                    # closed rather than read whatever it now points at.
                    reason = Reason.UNSAFE_ENTRY
                else:
                    reason = Reason.UNREADABLE
                self._record_failure(
                    journal,
                    source_path=relative_path,
                    logical_name=path.name,
                    ancestry=ancestry,
                    reason=reason,
                )

    def _discover_mbox(
        self,
        path: Path,
        root: Path,
        journal: Journal,
        store: BlobStore,
        *,
        source_path: str,
        ancestry: tuple[AncestryNode, ...],
        identity: os.stat_result,
    ) -> None:
        empty = True
        for leaf in iter_mbox(path, identity=identity):
            empty = False
            self._process_mail_leaf(
                leaf,
                journal,
                store,
                source_path=source_path,
                ancestor_digests=frozenset(),
                source_ancestry=ancestry,
            )
        if empty:
            self._retain_empty_mail(
                self._ingest_path(path, root, store, ()),
                journal,
                logical_name=path.name,
                source_path=source_path,
                ancestry=ancestry,
            )

    def _process_mail_leaf(
        self,
        leaf: MailLeaf,
        journal: _RecordSink,
        store: BlobStore,
        *,
        source_path: str,
        ancestor_digests: frozenset[str],
        source_ancestry: tuple[AncestryNode, ...] = (),
        budgets: tuple[ContainerAccounting, ...] = (),
    ) -> None:
        ancestry = (*source_ancestry, *leaf.ancestry)
        depth = sum(node.kind in {"message", "archive"} for node in ancestry)
        if depth > self.policy.max_depth:
            self._record_failure(
                journal,
                source_path=source_path,
                logical_name=leaf.logical_name,
                ancestry=ancestry,
                reason=Reason.DEPTH_LIMIT,
                diagnostics=leaf.diagnostics,
                metadata=leaf.metadata,
            )
            return
        if leaf.payload is None:
            self._record_failure(
                journal,
                source_path=source_path,
                logical_name=leaf.logical_name,
                ancestry=ancestry,
                reason=leaf.reason or Reason.UNREADABLE,
                diagnostics=leaf.diagnostics,
                metadata=leaf.metadata,
            )
            return
        try:
            blob = self._ingest_bytes(leaf.payload, store, budgets)
        except LimitExceededError as error:
            if budgets:
                owner = error.owner or budgets[-1].identifier
                raise ContainerFailureError(error.reason, owner=owner) from error
            self._record_failure(
                journal,
                source_path=source_path,
                logical_name=leaf.logical_name,
                ancestry=ancestry,
                reason=error.reason,
                diagnostics=leaf.diagnostics,
                metadata=leaf.metadata,
            )
            return
        self._process_blob(
            blob,
            logical_name=leaf.logical_name,
            source_path=source_path,
            ancestry=ancestry,
            depth=depth,
            ancestor_digests=ancestor_digests,
            journal=journal,
            store=store,
            metadata=leaf.metadata,
            diagnostics=leaf.diagnostics,
            force_atomic=leaf.attached_message,
            budgets=budgets,
        )

    def _retain_empty_mail(
        self,
        blob: Blob,
        journal: _RecordSink,
        *,
        logical_name: str,
        source_path: str,
        ancestry: tuple[AncestryNode, ...],
        diagnostics: tuple[Diagnostic, ...] = (),
        metadata: dict[str, str] | None = None,
        mbox: bool = True,
    ) -> None:
        """Keep a mail-like file that yielded no parts.

        A letter with ``Date:`` and ``Subject:`` lines looks like a message, and
        a message with only a display body yields nothing. Without its original
        the text would be missing from a complete result.
        """

        detection = detect(blob.path, logical_name)
        suffix = PurePosixPath(logical_name).suffix.casefold()
        if detection.container is not None or suffix in {"", ".eml", ".mbox"}:
            detection = DetectionResult(
                "application/mbox" if mbox else "message/rfc822",
                Group.EMAIL,
                ".mbox" if mbox else ".eml",
                DetectionMethod.PARSER,
            )
        self._record_atomic(
            blob,
            journal,
            detection,
            logical_name=logical_name,
            source_path=source_path,
            ancestry=ancestry,
            diagnostics=diagnostics,
            metadata=metadata or {},
        )

    def _record_atomic(
        self,
        blob: Blob,
        journal: _RecordSink,
        detection: DetectionResult,
        *,
        logical_name: str,
        source_path: str,
        ancestry: tuple[AncestryNode, ...],
        diagnostics: tuple[Diagnostic, ...],
        metadata: dict[str, str],
    ) -> None:
        """Record one file that is published as it is, subject to the PDF policy."""

        skipped = self.policy.pdf_only and detection.group is not Group.PDF
        self._record_blob_occurrence(
            journal,
            blob,
            logical_name,
            source_path,
            ancestry,
            detection,
            Status.SKIPPED if skipped else Status.ELIGIBLE,
            Reason.POLICY_NON_PDF if skipped else None,
            diagnostics,
            metadata,
        )

    def _process_blob(
        self,
        blob: Blob,
        *,
        logical_name: str,
        source_path: str,
        ancestry: tuple[AncestryNode, ...],
        depth: int,
        ancestor_digests: frozenset[str],
        journal: _RecordSink,
        store: BlobStore,
        metadata: dict[str, str],
        diagnostics: tuple[Diagnostic, ...],
        force_atomic: bool = False,
        budgets: tuple[ContainerAccounting, ...] = (),
    ) -> None:
        """Process one file; an unexpected parser failure stays inside that file."""

        try:
            self._expand_blob(
                blob,
                logical_name=logical_name,
                source_path=source_path,
                ancestry=ancestry,
                depth=depth,
                ancestor_digests=ancestor_digests,
                journal=journal,
                store=store,
                metadata=metadata,
                diagnostics=diagnostics,
                force_atomic=force_atomic,
                budgets=budgets,
            )
        except (ContainerFailureError, LimitExceededError, *FATAL_ERRORS):
            raise
        except Exception as error:
            _LOGGER.exception("could not process %s; keeping the original", source_path)
            self._record_blob_occurrence(
                journal,
                blob,
                logical_name,
                source_path,
                ancestry,
                DetectionResult(
                    "application/octet-stream",
                    Group.ARCHIVES_UNPROCESSED,
                    PurePosixPath(logical_name).suffix or ".bin",
                    DetectionMethod.UNKNOWN,
                    reason=Reason.PROCESSING_ERROR,
                ),
                Status.UNPROCESSED,
                Reason.PROCESSING_ERROR,
                (*diagnostics, Diagnostic(Reason.PROCESSING_ERROR.value, type(error).__name__)),
                metadata,
            )

    def _expand_blob(
        self,
        blob: Blob,
        *,
        logical_name: str,
        source_path: str,
        ancestry: tuple[AncestryNode, ...],
        depth: int,
        ancestor_digests: frozenset[str],
        journal: _RecordSink,
        store: BlobStore,
        metadata: dict[str, str],
        diagnostics: tuple[Diagnostic, ...],
        force_atomic: bool = False,
        budgets: tuple[ContainerAccounting, ...] = (),
    ) -> None:
        if not force_atomic and (is_confirmed_mbox(blob.path) or is_confirmed_message(blob.path)):
            self._process_mail_container(
                blob,
                logical_name=logical_name,
                source_path=source_path,
                ancestry=ancestry,
                depth=depth,
                ancestor_digests=ancestor_digests,
                journal=journal,
                store=store,
                metadata=metadata,
                diagnostics=diagnostics,
                budgets=budgets,
            )
            return
        detection = detect(blob.path, logical_name)
        if force_atomic:
            detection = DetectionResult(
                "message/rfc822",
                Group.EMAIL,
                ".eml",
                DetectionMethod.PARSER,
            )
        if detection.reason is not None:
            self._record_blob_occurrence(
                journal,
                blob,
                logical_name,
                source_path,
                ancestry,
                detection,
                Status.UNPROCESSED,
                detection.reason,
                diagnostics,
                metadata,
            )
            return
        if detection.container is None or force_atomic:
            self._record_atomic(
                blob,
                journal,
                detection,
                logical_name=logical_name,
                source_path=source_path,
                ancestry=ancestry,
                diagnostics=diagnostics,
                metadata=metadata,
            )
            return
        container_id = _stable_id(
            "container",
            *self._sort_key(source_path, ancestry, logical_name),
            blob.digest,
        )
        if depth >= self.policy.max_depth:
            self._container_failure(
                journal,
                blob,
                logical_name,
                source_path,
                ancestry,
                detection,
                container_id,
                Reason.DEPTH_LIMIT,
            )
            return
        if blob.digest in ancestor_digests:
            self._container_failure(
                journal,
                blob,
                logical_name,
                source_path,
                ancestry,
                detection,
                container_id,
                Reason.CYCLE,
            )
            return
        try:
            container_budget = ContainerAccounting(self.policy, container_id)
            members = adapter_for(detection.container).members(
                blob,
                store,
                self.policy,
                self.accounting,
                (*budgets, container_budget),
            )
        except ContainerFailureError as error:
            if error.owner is not None and error.owner != container_id:
                raise
            self._container_failure(
                journal,
                blob,
                logical_name,
                source_path,
                ancestry,
                detection,
                container_id,
                error.reason,
            )
            return
        archive_node = AncestryNode("archive", logical_name, logical_name)
        subtree = _RecordBuffer()
        self.progress.phase("expand", total=len(members))
        try:
            for member in members:
                member_path = PurePosixPath(member.name.replace("\\", "/"))
                parent_nodes = tuple(
                    AncestryNode("archive_path", component, component)
                    for component in member_path.parent.parts
                    if component not in {"", "."}
                )
                member_index = AncestryNode(
                    "archive_member_index",
                    f"member-{member.index:06d}",
                )
                self._process_blob(
                    member.blob,
                    logical_name=member_path.name,
                    source_path=source_path,
                    ancestry=(*ancestry, archive_node, *parent_nodes, member_index),
                    depth=depth + 1,
                    ancestor_digests=ancestor_digests | {blob.digest},
                    journal=subtree,
                    store=store,
                    metadata={
                        "archive_member_name": member.name,
                        "archive_member_index": str(member.index),
                        "archive_declared_size": str(member.declared_size),
                        "archive_compressed_size": (
                            "" if member.compressed_size is None else str(member.compressed_size)
                        ),
                    },
                    diagnostics=(),
                    budgets=(*budgets, container_budget),
                )
                self.progress.advance()
        except ContainerFailureError as error:
            self.progress.phase("discovery")
            if error.owner != container_id:
                subtree.close()
                raise
            subtree.close()
            self._container_failure(
                journal,
                blob,
                logical_name,
                source_path,
                ancestry,
                detection,
                container_id,
                error.reason,
            )
            return
        except BaseException:
            subtree.close()
            raise
        if not members:
            # A valid archive without files is kept as it is, so that nothing
            # from the source is missing from the result.
            self._record_atomic(
                blob,
                subtree,
                detection,
                logical_name=logical_name,
                source_path=source_path,
                ancestry=ancestry,
                diagnostics=diagnostics,
                metadata=metadata,
            )
        subtree.record_container(
            ContainerRecord(
                container_id=container_id,
                sort_key=self._sort_key(source_path, ancestry, logical_name),
                kind=detection.container,
                digest=blob.digest,
                source_path=source_path,
                ancestry=ancestry,
                status="expanded",
                member_count=len(members),
                expanded_bytes=container_budget.expanded_bytes,
            )
        )
        self._commit_subtree(subtree, journal)
        self.progress.phase("discovery")

    def _process_mail_container(
        self,
        blob: Blob,
        *,
        logical_name: str,
        source_path: str,
        ancestry: tuple[AncestryNode, ...],
        depth: int,
        ancestor_digests: frozenset[str],
        journal: _RecordSink,
        store: BlobStore,
        metadata: dict[str, str],
        diagnostics: tuple[Diagnostic, ...],
        budgets: tuple[ContainerAccounting, ...],
    ) -> None:
        is_mbox = is_confirmed_mbox(blob.path)
        kind = "mbox" if is_mbox else "message"
        detection = DetectionResult(
            "application/mbox" if is_mbox else "message/rfc822",
            Group.EMAIL,
            ".mbox" if is_mbox else ".eml",
            DetectionMethod.PARSER,
            container=kind,
        )
        container_id = _stable_id(
            "container",
            *self._sort_key(source_path, ancestry, logical_name),
            blob.digest,
        )
        if depth >= self.policy.max_depth:
            self._container_failure(
                journal,
                blob,
                logical_name,
                source_path,
                ancestry,
                detection,
                container_id,
                Reason.DEPTH_LIMIT,
            )
            return
        if blob.digest in ancestor_digests:
            self._container_failure(
                journal,
                blob,
                logical_name,
                source_path,
                ancestry,
                detection,
                container_id,
                Reason.CYCLE,
            )
            return
        container_budget = ContainerAccounting(self.policy, container_id)
        active_budgets = (*budgets, container_budget)
        subtree = _RecordBuffer()
        leaf_count = 0
        self.progress.phase("expand")
        try:
            if is_mbox:
                leaves = iter_mbox(blob.path)
            else:
                root = (*ancestry, AncestryNode("message", "message-000001", logical_name))
                leaves = iter_message_path(blob.path, root, blob.digest)
            for leaf_count, leaf in enumerate(leaves, start=1):
                if leaf_count > self.policy.max_members_per_container:
                    raise ContainerFailureError(
                        Reason.MEMBER_COUNT_LIMIT,
                        owner=container_id,
                    )
                enriched = replace(
                    leaf,
                    metadata={**metadata, **leaf.metadata},
                    diagnostics=(*diagnostics, *leaf.diagnostics),
                )
                self._process_mail_leaf(
                    enriched,
                    subtree,
                    store,
                    source_path=source_path,
                    ancestor_digests=ancestor_digests | {blob.digest},
                    source_ancestry=ancestry if is_mbox else (),
                    budgets=active_budgets,
                )
                self.progress.advance()
        except ContainerFailureError as error:
            self.progress.phase("discovery")
            if error.owner != container_id:
                subtree.close()
                raise
            subtree.close()
            self._container_failure(
                journal,
                blob,
                logical_name,
                source_path,
                ancestry,
                detection,
                container_id,
                error.reason,
            )
            return
        except BaseException:
            subtree.close()
            raise
        if leaf_count == 0:
            self._retain_empty_mail(
                blob,
                subtree,
                logical_name=logical_name,
                source_path=source_path,
                ancestry=ancestry,
                diagnostics=diagnostics,
                metadata=metadata,
                mbox=is_mbox,
            )
        subtree.record_container(
            ContainerRecord(
                container_id=container_id,
                sort_key=self._sort_key(source_path, ancestry, logical_name),
                kind=kind,
                digest=blob.digest,
                source_path=source_path,
                ancestry=ancestry,
                status="expanded",
                member_count=leaf_count,
                expanded_bytes=container_budget.expanded_bytes,
            ),
        )
        self._commit_subtree(subtree, journal)
        self.progress.phase("discovery")

    def _container_failure(
        self,
        journal: _RecordSink,
        blob: Blob,
        logical_name: str,
        source_path: str,
        ancestry: tuple[AncestryNode, ...],
        detection: DetectionResult,
        container_id: str,
        reason: Reason,
    ) -> None:
        failed_detection = replace(
            detection,
            group=Group.ARCHIVES_UNPROCESSED,
            reason=reason,
        )
        journal.record_container(
            ContainerRecord(
                container_id=container_id,
                sort_key=self._sort_key(source_path, ancestry, logical_name),
                kind=detection.container or "unknown",
                digest=blob.digest,
                source_path=source_path,
                ancestry=ancestry,
                status="unprocessed",
                reason=reason,
            ),
        )
        self._record_blob_occurrence(
            journal,
            blob,
            logical_name,
            source_path,
            ancestry,
            failed_detection,
            Status.UNPROCESSED,
            reason,
            (),
            {},
        )

    def _record_blob_occurrence(
        self,
        journal: _RecordSink,
        blob: Blob,
        logical_name: str,
        source_path: str,
        ancestry: tuple[AncestryNode, ...],
        detection: DetectionResult,
        status: Status,
        reason: Reason | None,
        diagnostics: tuple[Diagnostic, ...],
        metadata: dict[str, str],
    ) -> None:
        generated_name, normalization_reasons = _canonical_name(
            logical_name,
            detection.extension,
        )
        occurrence_metadata = dict(metadata)
        if normalization_reasons:
            occurrence_metadata["name_normalization_reasons"] = ",".join(
                normalization_reasons,
            )
        sort_key = self._sort_key(source_path, ancestry, logical_name)
        occurrence_id = _stable_id("occurrence", *sort_key)
        self._record_occurrence(
            journal,
            Occurrence(
                occurrence_id=occurrence_id,
                sort_key=sort_key,
                source_path=source_path,
                source_root=self.source_identity.root_name,
                ancestry=ancestry,
                original_name=logical_name,
                generated_name=generated_name,
                detection=detection,
                status=status,
                digest=blob.digest,
                size=blob.size,
                reason=reason,
                diagnostics=diagnostics,
                metadata=occurrence_metadata,
            ),
        )

    def _record_failure(
        self,
        journal: _RecordSink,
        *,
        source_path: str,
        logical_name: str,
        ancestry: tuple[AncestryNode, ...],
        reason: Reason,
        diagnostics: tuple[Diagnostic, ...] = (),
        metadata: dict[str, str] | None = None,
    ) -> None:
        detection = DetectionResult(
            "application/octet-stream",
            Group.ARCHIVES_UNPROCESSED,
            PurePosixPath(logical_name).suffix or ".bin",
            DetectionMethod.UNKNOWN,
            reason=reason,
        )
        sort_key = self._sort_key(source_path, ancestry, logical_name)
        generated_name, normalization_reasons = _canonical_name(
            logical_name,
            detection.extension,
        )
        occurrence_metadata = dict(metadata or {})
        if normalization_reasons:
            occurrence_metadata["name_normalization_reasons"] = ",".join(
                normalization_reasons,
            )
        self._record_occurrence(
            journal,
            Occurrence(
                occurrence_id=_stable_id("occurrence", *sort_key, reason.value),
                sort_key=sort_key,
                source_path=source_path,
                source_root=self.source_identity.root_name,
                ancestry=ancestry,
                original_name=logical_name,
                generated_name=generated_name,
                detection=detection,
                status=Status.UNPROCESSED,
                reason=reason,
                diagnostics=diagnostics,
                metadata=occurrence_metadata,
            ),
        )

    def _ingest_path(
        self,
        path: Path,
        root: Path,
        store: BlobStore,
        budgets: tuple[ContainerAccounting, ...],
    ) -> Blob:
        with open_source(path, root) as stream:
            # Size from the opened handle, so the budget and the bytes read
            # describe the same file even if the path was swapped meanwhile.
            size = os.fstat(stream.fileno()).st_size
            self._preflight_payload(size, budgets)
            limit, reason, owner = self._payload_bound(budgets)
            blob = store.ingest_stream(
                stream,
                max_bytes=limit,
                limit_reason=reason,
                limit_owner=owner,
            )
        self._charge_payload(blob.size, budgets)
        return blob

    def _ingest_bytes(
        self,
        payload: bytes,
        store: BlobStore,
        budgets: tuple[ContainerAccounting, ...],
    ) -> Blob:
        self._preflight_payload(len(payload), budgets)
        limit, reason, owner = self._payload_bound(budgets)
        blob = store.ingest_bytes(
            payload,
            max_bytes=limit,
            limit_reason=reason,
            limit_owner=owner,
        )
        self._charge_payload(blob.size, budgets)
        return blob

    def _preflight_payload(
        self,
        size: int,
        budgets: tuple[ContainerAccounting, ...],
    ) -> None:
        if size > self.policy.max_member_bytes:
            raise LimitExceededError(Reason.MEMBER_SIZE_LIMIT)
        self.accounting.preflight(members=1, expanded_bytes=size)
        for budget in budgets:
            budget.preflight(size)

    def _payload_bound(
        self,
        budgets: tuple[ContainerAccounting, ...],
    ) -> tuple[int, Reason, str | None]:
        candidates = [
            (self.policy.max_member_bytes, Reason.MEMBER_SIZE_LIMIT, None),
            (self.accounting.remaining_bytes, Reason.GLOBAL_SIZE_LIMIT, None),
            *[
                (budget.remaining_bytes, Reason.CONTAINER_SIZE_LIMIT, budget.identifier)
                for budget in budgets
            ],
        ]
        return min(candidates, key=lambda candidate: candidate[0])

    def _charge_payload(
        self,
        size: int,
        budgets: tuple[ContainerAccounting, ...],
    ) -> None:
        self.accounting.charge(size)
        for budget in budgets:
            budget.charge(size)

    @staticmethod
    def _sort_key(
        source_path: str,
        ancestry: tuple[AncestryNode, ...],
        logical_name: str,
    ) -> tuple[str, ...]:
        values = [source_path]
        values.extend(f"{node.kind}:{node.identifier}" for node in ancestry)
        values.append(logical_name)
        key: list[str] = []
        for value in values:
            folded, raw = portable_text_key(value)
            key.extend((folded, raw.hex()))
        return tuple(key)

    def _publish(
        self,
        journal: Journal,
        store: BlobStore,
        plan: Iterable[dict[str, Any]],
        *,
        count_failures: bool,
    ) -> None:
        for record in plan:
            self.progress.advance()
            if count_failures and is_failure(record):
                self.progress.failed()
            if record.get("canonical_occurrence_id") != record["occurrence_id"]:
                continue
            relative = record.get("canonical_path")
            digest = record.get("digest")
            size = record.get("size")
            if not relative or not digest or size is None:
                continue
            destination = self.destination / str(relative)
            blob_path = store.root / str(digest)[:2] / str(digest)
            if destination.exists():
                if _sha256(destination) != digest:
                    msg = f"planned destination was replaced: {relative}"
                    raise StateConflictError(msg)
            else:
                store.publish(Blob(str(digest), int(size), blob_path), destination)
            journal.mark_published(str(record["occurrence_id"]))
            self.progress.committed()


def fingerprint_source(
    path: Path,
    *,
    on_file: Callable[[], object] | None = None,
) -> SourceIdentity:
    """Hash deterministic source identities and content before journal reuse."""

    if path.is_file():
        digest = hashlib.sha256(b"mbox\0")
        digest.update(path.name.encode("utf-8", "surrogatepass"))
        _update_file_digest(digest, path, path.parent)
        if on_file is not None:
            on_file()
        return SourceIdentity("mbox", path.name, digest.hexdigest())
    digest = hashlib.sha256(b"directory\0")
    for candidate, relative, _ancestry, unsafe_reason in _walk_directory(path):
        digest.update(_entry_record(candidate, relative, unsafe_reason, path, on_file))
    return SourceIdentity("directory", path.name, digest.hexdigest())


def _entry_record(
    candidate: Path,
    relative: str,
    unsafe_reason: Reason | None,
    root: Path,
    on_file: Callable[[], object] | None,
) -> bytes:
    """Describe one entry so that no other list of files gives the same bytes."""

    if unsafe_reason is not None:
        content = unsafe_reason.value
    else:
        digest = hashlib.sha256()
        try:
            _update_file_digest(digest, candidate, root)
            content = f"sha256:{digest.hexdigest()}"
            if on_file is not None:
                on_file()
        except OSError:
            content = Reason.UNREADABLE.value
            with suppress(OSError):
                metadata = candidate.stat(follow_symlinks=False)
                content += f":{metadata.st_size}:{metadata.st_mtime_ns}"
    return json.dumps([relative, content]).encode() + b"\n"


def _walk_directory(
    root: Path,
) -> Iterator[tuple[Path, str, tuple[AncestryNode, ...], Reason | None]]:
    def visit(
        directory: Path,
        relative_parent: PurePosixPath,
    ) -> Iterator[tuple[Path, str, tuple[AncestryNode, ...], Reason | None]]:
        # A single directory can itself contain hundreds of thousands of
        # entries. Keep its deterministic sort index on disk instead of asking
        # ``sorted(os.scandir(...))`` to retain every DirEntry in Python memory.
        index = sqlite3.connect("")
        try:
            index.execute(
                "CREATE TABLE entries ("
                "folded TEXT NOT NULL, normalized BLOB NOT NULL, "
                "original BLOB NOT NULL, name TEXT NOT NULL)"
            )
            try:
                with os.scandir(directory) as scanner:
                    for entry in scanner:
                        folded, normalized = portable_text_key(entry.name)
                        index.execute(
                            "INSERT INTO entries(folded, normalized, original, name) "
                            "VALUES (?, ?, ?, ?)",
                            (
                                folded,
                                normalized,
                                entry.name.encode("utf-8", "surrogatepass"),
                                entry.name,
                            ),
                        )
            except OSError:
                relative_text = relative_parent.as_posix() or "."
                ancestry = tuple(
                    AncestryNode("source_dir", component, component)
                    for component in relative_parent.parent.parts
                    if component not in {"", "."}
                )
                yield (directory, relative_text, ancestry, Reason.UNREADABLE)
                return
            index.commit()
            entries = index.execute(
                "SELECT name FROM entries ORDER BY folded, normalized, original",
            )
            for (entry_name,) in entries:
                candidate = directory / str(entry_name)
                relative = relative_parent / str(entry_name)
                relative_text = relative.as_posix()
                ancestry = tuple(
                    AncestryNode("source_dir", component, component)
                    for component in relative.parent.parts
                    if component not in {"", "."}
                )
                try:
                    entry_stat = candidate.stat(follow_symlinks=False)
                    mode = entry_stat.st_mode
                except OSError:
                    yield (candidate, relative_text, ancestry, Reason.UNREADABLE)
                    continue
                if (
                    stat.S_ISLNK(mode)
                    or bool(getattr(entry_stat, "st_reparse_tag", 0))
                    or not (stat.S_ISREG(mode) or stat.S_ISDIR(mode))
                ):
                    yield (candidate, relative_text, ancestry, Reason.UNSAFE_ENTRY)
                elif stat.S_ISDIR(mode):
                    yield from visit(candidate, relative)
                else:
                    yield (candidate, relative_text, ancestry, None)
        finally:
            index.close()

    yield from visit(root, PurePosixPath())


def _update_file_digest(digest: DigestWriter, path: Path, root: Path) -> None:
    with open_source(path, root) as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)


def _source_identity(path: Path, root: Path) -> os.stat_result:
    """Identity of the confined regular file, for readers that reopen by path."""

    with open_source(path, root) as stream:
        return os.fstat(stream.fileno())


def _stable_id(prefix: str, *values: str) -> str:
    payload = json.dumps(values, ensure_ascii=False, separators=(",", ":"))
    return f"{prefix}-{hashlib.sha256(payload.encode()).hexdigest()[:24]}"


def _canonical_name(name: str, extension: str) -> tuple[str, tuple[str, ...]]:
    normalized, initial_reasons = safe_component(name, fallback="file")
    suffix = PurePosixPath(normalized).suffix
    stem = normalized[: -len(suffix)] if suffix else normalized
    generated, final_reasons = safe_component(
        f"{stem}{extension}",
        fallback=f"file{extension}",
    )
    return generated, tuple(dict.fromkeys((*initial_reasons, *final_reasons)))


def _sha256(path: Path) -> str:
    """Digest of a published destination file, which this run owns."""

    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


class DigestWriter(Protocol):
    """Narrow structural type shared by hashlib digest objects."""

    def update(self, payload: bytes) -> None:
        """Add bytes to the digest."""
