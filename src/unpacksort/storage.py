"""Content-addressed private staging with bounded atomic writes."""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from typing import Protocol

from unpacksort.journal import Journal
from unpacksort.models import Blob, Reason
from unpacksort.policy import LimitExceededError

CHUNK_SIZE = 1024 * 1024


class PublicationError(Exception):
    """A blob could not be published safely, so it was not published at all."""


class StagingError(Exception):
    """Private staging itself failed (for example a full disk).

    Deliberately not an ``OSError``: parsers treat those as damaged input, and a
    full disk must stop the run instead of labelling every archive corrupt.
    """


@contextmanager
def staging_writes() -> Iterator[None]:
    """Turn operating-system failures of private writes into a fatal error."""

    try:
        yield
    except OSError as error:
        msg = f"private staging failed: {error}"
        raise StagingError(msg) from error


class BlobStore:
    """Private content-addressed storage owned by one destination."""

    def __init__(self, journal: Journal) -> None:
        """Create private blob and temporary directories."""
        self.root = journal.state_dir / "blobs"
        self.temp = journal.state_dir / "tmp"
        self.root.mkdir(parents=True, exist_ok=True)
        self.temp.mkdir(parents=True, exist_ok=True)
        self.journal = journal
        self.cleanup_incomplete()

    def cleanup_incomplete(self) -> None:
        """Remove only private, unmistakably incomplete staging files."""

        for candidate in self.temp.glob("blob-*.tmp"):
            if candidate.is_file():
                candidate.unlink()

    def require_no_replace_publication(self) -> None:
        """Find out before a long run, not after it, whether files can be published."""

        source = self.temp / "blob-link-probe.tmp"
        target = self.temp / "blob-link-probe-2.tmp"
        try:
            source.touch()
            _commit_without_clobbering(source, target)
        finally:
            source.unlink(missing_ok=True)
            target.unlink(missing_ok=True)

    def ingest_path(
        self,
        path: Path,
        *,
        max_bytes: int,
        limit_reason: Reason = Reason.MEMBER_SIZE_LIMIT,
        limit_owner: str | None = None,
    ) -> Blob:
        """Stream a regular source path into content-addressed storage."""

        with path.open("rb") as stream:
            return self.ingest_stream(
                stream,
                max_bytes=max_bytes,
                limit_reason=limit_reason,
                limit_owner=limit_owner,
            )

    def ingest_bytes(
        self,
        payload: bytes,
        *,
        max_bytes: int,
        limit_reason: Reason = Reason.MEMBER_SIZE_LIMIT,
        limit_owner: str | None = None,
    ) -> Blob:
        """Stage an in-memory parser payload through the same bounded path."""

        return self.ingest_stream(
            BytesIO(payload),
            max_bytes=max_bytes,
            limit_reason=limit_reason,
            limit_owner=limit_owner,
        )

    def ingest_stream(
        self,
        stream: ReadableStream,
        *,
        max_bytes: int,
        limit_reason: Reason = Reason.MEMBER_SIZE_LIMIT,
        limit_owner: str | None = None,
    ) -> Blob:
        """Hash, bound, fsync, and atomically commit one stream."""

        temporary = self.temp / f"blob-{os.getpid()}-{id(stream):x}.tmp"
        digest = hashlib.sha256()
        size = 0
        try:
            with staging_writes():
                destination = temporary.open("xb")
            try:
                while chunk := stream.read(CHUNK_SIZE):
                    size += len(chunk)
                    if size > max_bytes:
                        raise LimitExceededError(limit_reason, owner=limit_owner)
                    digest.update(chunk)
                    with staging_writes():
                        destination.write(chunk)
                with staging_writes():
                    destination.flush()
                    os.fsync(destination.fileno())
            finally:
                with staging_writes():
                    destination.close()
            hexadecimal = digest.hexdigest()
            final = self.root / hexadecimal[:2] / hexadecimal
            with staging_writes():
                final.parent.mkdir(parents=True, exist_ok=True)
                if final.exists():
                    temporary.unlink()
                else:
                    temporary.replace(final)
                    _fsync_directory(final.parent)
            blob = Blob(digest=hexadecimal, size=size, path=final)
            self.journal.record_blob(blob)
            return blob
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise

    @contextmanager
    def temporary_member(self, identifier: str) -> Iterator[Path]:
        """Provide a bounded private member path and remove it afterward."""

        safe_identifier = hashlib.sha256(identifier.encode()).hexdigest()[:16]
        path = self.temp / f"member-{safe_identifier}-{os.getpid()}.tmp"
        path.unlink(missing_ok=True)
        try:
            yield path
        finally:
            path.unlink(missing_ok=True)

    def publish(self, blob: Blob, destination: Path) -> None:
        """Copy one blob to a public path, refusing to overwrite, proving the copy.

        `C-13`. The engine checks the destination before calling this, and that
        check is a different thing from this one: it can only speak for the
        moment it ran. The final name is created with a same-directory hard link,
        which is conditional: anything that appeared in the window between the
        check and the write makes the link fail without destroying it. A
        filesystem without that primitive is refused rather than weakened to a
        check-then-replace operation.

        The copy is also re-hashed before it is published, for the same reason
        `ingest_stream` hashes what it writes: bytes that have travelled through
        memory, a filesystem cache and a disk are not proven correct by the fact
        that a write call returned.
        """

        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary: Path | None = None
        try:
            descriptor, temporary_name = tempfile.mkstemp(
                prefix=f".{destination.name}.unpacksort-",
                suffix=".tmp",
                dir=destination.parent,
            )
            temporary = Path(temporary_name)
            with os.fdopen(descriptor, "wb") as target, blob.path.open("rb") as source:
                while chunk := source.read(CHUNK_SIZE):
                    target.write(chunk)
                target.flush()
                os.fsync(target.fileno())
            written, written_size = _hash_closed_stage(temporary)
            if written != blob.digest or written_size != blob.size:
                mismatch = (
                    f"published copy does not match its blob: expected "
                    f"{blob.digest} ({blob.size} bytes), wrote "
                    f"{written} ({written_size} bytes)"
                )
                raise PublicationError(mismatch)
            _commit_without_clobbering(temporary, destination)
            _fsync_directory(destination.parent)
        except BaseException:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
            raise


def _hash_closed_stage(path: Path) -> tuple[str, int]:
    """Hash a private stage through a descriptor that does not follow links."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        message = f"cannot safely reopen staged copy: {exc}"
        raise PublicationError(message) from exc

    with os.fdopen(descriptor, "rb") as source:
        opened = os.fstat(source.fileno())
        try:
            named = path.lstat()
        except OSError as exc:
            message = "staged copy pathname changed before verification"
            raise PublicationError(message) from exc
        if (
            not stat.S_ISREG(opened.st_mode)
            or stat.S_ISLNK(named.st_mode)
            or named.st_dev != opened.st_dev
            or named.st_ino != opened.st_ino
        ):
            message = "staged copy is not the owned regular file"
            raise PublicationError(message)
        digest = hashlib.sha256()
        size = 0
        while chunk := source.read(CHUNK_SIZE):
            digest.update(chunk)
            size += len(chunk)
        if os.fstat(source.fileno()).st_size != size:
            message = "staged copy changed while it was verified"
            raise PublicationError(message)
        return digest.hexdigest(), size


def _commit_without_clobbering(temporary: Path, destination: Path) -> None:
    """Create *destination* as a second name for *temporary*, or fail closed.

    `os.link` is the only publication primitive used here: it creates the name
    or fails, with no window in between. Filesystems that cannot hard-link
    (exFAT, some network mounts) are refused because a check followed by
    replacement could destroy another writer's file.
    """
    occupied = f"refusing to overwrite an existing file: {destination}"
    try:
        os.link(temporary, destination)
    except FileExistsError:
        raise PublicationError(occupied) from None
    except OSError as exc:
        unavailable = f"atomic no-replace publication is unavailable on this filesystem: {exc}"
        raise PublicationError(unavailable) from exc
    temporary.unlink()


def _fsync_directory(path: Path) -> None:
    if os.name == "nt":
        return
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


class ReadableStream(Protocol):
    """The narrow third-party parser stream boundary."""

    def read(self, size: int = -1) -> bytes:
        """Read at most ``size`` bytes."""
