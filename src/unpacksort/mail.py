"""Deterministic mailbox and RFC 5322 traversal."""

from __future__ import annotations

import binascii
import hashlib
import mailbox
import os
import re
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass
from email import policy
from email.message import Message
from email.parser import BytesHeaderParser, BytesParser
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from mailbox import _GetFileReturn

from unpacksort.models import AncestryNode, Diagnostic, Reason

MAIL_POLICY = policy.default.clone(
    utf8=True,
    refold_source="none",
    raise_on_defect=False,
)
IDENTITY_HEADERS = ("message-id", "date", "from", "to", "subject")
MIN_IDENTITY_HEADERS = 2
RECOGNITION_BYTES = 64 * 1024
_LINE_END = rb"(?:\r\n|\n|\r(?!\n))"
_BODY_START = re.compile(rb"\A" + _LINE_END + rb"|" + _LINE_END + rb"{2}")


@dataclass(frozen=True, slots=True)
class MailLeaf:
    """One emitted or failed non-body MIME leaf."""

    logical_name: str
    ancestry: tuple[AncestryNode, ...]
    metadata: dict[str, str]
    diagnostics: tuple[Diagnostic, ...]
    payload: bytes | None
    reason: Reason | None = None
    attached_message: bool = False


def is_confirmed_mbox(path: Path, *, identity: os.stat_result | None = None) -> bool:
    """Recognize an mbox through delimiter and parseable-message evidence.

    With *identity*, every handle opened by path must be that same file; a
    replacement after confinement was proven is treated as not an mbox.
    """

    try:
        with path.open("rb") as stream:
            _require_identity(stream.fileno(), identity)
            first = stream.readline(4096)
        if not first.startswith(b"From "):
            return False
        # Headers are the whole evidence; not parsing bodies keeps a malformed
        # body from deciding whether the file is recognized at all.
        box = _open_mbox(path, identity, factory=_parse_mailbox_headers)
        try:
            return any(_has_message_evidence(message) for message in box)
        finally:
            box.close()
    except (OSError, mailbox.Error):
        return False


def is_confirmed_message(path: Path) -> bool:
    """Conservatively recognize a standalone RFC 5322 message."""

    try:
        with path.open("rb") as stream:
            payload = stream.read(RECOGNITION_BYTES)
    except OSError:
        return False
    message = BytesHeaderParser(policy=MAIL_POLICY).parsebytes(payload)
    headers = {name.casefold() for name in message}
    identity_count = len(headers.intersection(IDENTITY_HEADERS))
    structural = bool(headers.intersection({"mime-version", "content-type"}))
    return identity_count >= MIN_IDENTITY_HEADERS or (identity_count >= 1 and structural)


def iter_mbox(path: Path, *, identity: os.stat_result | None = None) -> Iterator[MailLeaf]:
    """Yield leaves in physical message and parser MIME order.

    A message with nothing but a display body is yielded whole, so its text is
    not lost beside messages that do have parts. If no message has any part,
    nothing is yielded and the caller keeps the mailbox itself.
    """

    box = _open_mbox(path, identity)
    try:
        found = extracted = False
        body_only: list[tuple[str, tuple[AncestryNode, ...]]] = []
        for message_index, key in enumerate(box.iterkeys(), start=1):
            found = True
            message_id = f"message-{message_index:06d}"
            root = (AncestryNode("message", message_id),)
            empty = True
            for leaf in _iter_contained_message(box, key, root):
                empty = False
                extracted = True
                for waiting in body_only:
                    yield _whole_message(box, *waiting)
                body_only.clear()
                yield leaf
            if empty and extracted:
                yield _whole_message(box, key, root)
            elif empty:
                body_only.append((key, root))
        if not found and path.stat().st_size:
            yield MailLeaf(
                logical_name="unattributable-mail.bin",
                ancestry=(),
                metadata={},
                diagnostics=(Diagnostic(Reason.UNATTRIBUTABLE_MAIL_BYTES.value),),
                payload=None,
                reason=Reason.UNATTRIBUTABLE_MAIL_BYTES,
            )
    finally:
        box.close()


def _iter_contained_message(
    box: mailbox.mbox,
    key: str,
    root: tuple[AncestryNode, ...],
) -> Iterator[MailLeaf]:
    try:
        yield from _iter_mailbox_message(box, key, root)
    except OSError:
        raise
    except Exception as error:  # noqa: BLE001 - one message must not end the mailbox
        yield from _unparsed_message(box, key, root, error)


def _whole_message(
    box: mailbox.mbox,
    key: str,
    root: tuple[AncestryNode, ...],
) -> MailLeaf:
    with closing(box.get_file(key)) as stream:
        raw = stream.read()
    return MailLeaf(
        logical_name="message.eml",
        ancestry=root,
        metadata={},
        diagnostics=(),
        payload=raw,
        attached_message=True,
    )


def _iter_mailbox_message(
    box: mailbox.mbox,
    key: str,
    root: tuple[AncestryNode, ...],
) -> Iterator[MailLeaf]:
    message = box[key]
    if not _has_message_evidence(message):
        yield MailLeaf(
            logical_name="unattributable-mail.bin",
            ancestry=root,
            metadata={},
            diagnostics=(Diagnostic(Reason.UNATTRIBUTABLE_MAIL_BYTES.value),),
            payload=None,
            reason=Reason.UNATTRIBUTABLE_MAIL_BYTES,
        )
        return
    with closing(box.get_file(key)) as stream:
        raw = stream.read()
    digest = hashlib.sha256(raw).hexdigest()
    yield from _walk_message(message, raw, root, (), frozenset({digest}), ())


def _unparsed_message(
    box: mailbox.mbox,
    key: str,
    root: tuple[AncestryNode, ...],
    error: Exception,
) -> Iterator[MailLeaf]:
    """Keep the raw message and make the run partial when parsing it failed."""

    with closing(box.get_file(key)) as stream:
        raw = stream.read()
    yield MailLeaf(
        logical_name="unparsed-message.eml",
        ancestry=root,
        metadata={},
        diagnostics=(Diagnostic(Reason.PROCESSING_ERROR.value, type(error).__name__),),
        payload=raw,
        attached_message=True,
    )
    yield MailLeaf(
        logical_name="unparsed-message-parts.bin",
        ancestry=root,
        metadata={},
        diagnostics=(Diagnostic(Reason.PROCESSING_ERROR.value, type(error).__name__),),
        payload=None,
        reason=Reason.PROCESSING_ERROR,
    )


def _open_mbox(
    path: Path,
    identity: os.stat_result | None,
    *,
    factory: Callable[[_GetFileReturn], mailbox.mboxMessage] | None = None,
) -> mailbox.mbox:
    box = mailbox.mbox(path, factory=factory or _parse_mailbox_message, create=False)
    try:
        handle = getattr(box, "_file", None)
        if identity is not None and handle is None:
            msg = "mailbox handle is unavailable for identity verification"
            raise OSError(msg)
        if handle is not None:
            _require_identity(handle.fileno(), identity)
    except BaseException:
        box.close()
        raise
    return box


def _require_identity(descriptor: int, identity: os.stat_result | None) -> None:
    if identity is None:
        return
    actual = os.fstat(descriptor)
    if (actual.st_dev, actual.st_ino) != (identity.st_dev, identity.st_ino):
        msg = "mailbox source changed after it was confirmed"
        raise OSError(msg)


def iter_message(payload: bytes, ancestry: tuple[AncestryNode, ...]) -> Iterator[MailLeaf]:
    """Traverse a standalone or attached RFC 5322 message."""

    message = BytesParser(policy=MAIL_POLICY).parsebytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    yield from _walk_message(message, payload, ancestry, (), frozenset({digest}), ())


def iter_message_path(
    path: Path,
    ancestry: tuple[AncestryNode, ...],
    digest: str,
) -> Iterator[MailLeaf]:
    """Traverse a bounded staged RFC 5322 message."""

    # ``parse`` reads through universal newlines and would rewrite CR and CRLF
    # inside 8bit and binary attachments; ``parsebytes`` keeps them exact.
    raw = path.read_bytes()
    message = BytesParser(policy=MAIL_POLICY).parsebytes(raw)
    yield from _walk_message(message, raw, ancestry, (), frozenset({digest}), ())


def _parse_mailbox_message(stream: _GetFileReturn) -> mailbox.mboxMessage:
    # See iter_message_path: only parsebytes preserves attachment line endings.
    parsed = BytesParser(policy=MAIL_POLICY).parsebytes(_stream_bytes(stream))
    return mailbox.mboxMessage(parsed)


def _parse_mailbox_headers(stream: _GetFileReturn) -> mailbox.mboxMessage:
    parsed = BytesHeaderParser(policy=MAIL_POLICY).parsebytes(_stream_bytes(stream))
    return mailbox.mboxMessage(parsed)


def _stream_bytes(stream: _GetFileReturn) -> bytes:
    # mailbox's proxy is a binary reader, which typeshed cannot express here.
    return cast("bytes", cast("Any", stream).read())


def _has_message_evidence(message: Message) -> bool:
    headers = {name.casefold() for name in message}
    identity_count = len(headers.intersection(IDENTITY_HEADERS))
    structural = bool(headers.intersection({"mime-version", "content-type"}))
    return identity_count >= MIN_IDENTITY_HEADERS or (identity_count >= 1 and structural)


def _body(raw: bytes) -> bytes | None:
    start = _BODY_START.search(raw)
    return None if start is None else raw[start.end() :]


def _raw_parts(message: Message, raw: bytes | None, count: int) -> list[bytes | None]:
    """Cut the original bytes of every part out of a multipart message.

    The parser does not keep them, and writing a parsed message again changes
    line ends. Parts are only cut where an attached message needs them.
    """

    unknown: list[bytes | None] = [None] * count
    boundary = message.get_boundary()
    if (
        raw is None
        or not boundary
        or not any(part.get_content_type() == "message/rfc822" for part in message.walk())
        or (body := _body(raw)) is None
    ):
        return unknown
    separator = re.compile(
        rb"(?:\A|(?<=\n)|(?<=\r)(?!\n))--"
        + re.escape(boundary.encode("utf-8", "surrogateescape"))
        + rb"(--)?[ \t]*(?:\r\n|\r|\n|\Z)"
    )
    parts: list[bytes | None] = []
    start: int | None = None
    for match in separator.finditer(body):
        if start is not None:
            parts.append(re.sub(rb"(?:\r\n|\r|\n)\Z", b"", body[start : match.start()]))
        start = None if match[1] else match.end()
        if match[1]:
            break
    if start is not None:
        parts.append(body[start:])
    return parts if len(parts) == count else unknown


def _attached_message(
    part: Message, child: Message, raw: bytes | None
) -> tuple[Message, bytes] | None:
    """Return an attached message with its bytes, or None if they cannot be decoded."""

    written = child.as_bytes(policy=MAIL_POLICY)
    body = None if raw is None else _body(raw)
    if body is not None:
        # The cut is only trusted when it holds the same message as the parser's.
        parsed = BytesParser(policy=MAIL_POLICY).parsebytes(body)
        # It can leave a line end from before the boundary in a damaged message.
        if parsed.as_bytes(policy=MAIL_POLICY).rstrip(b"\r\n") != written.rstrip(b"\r\n"):
            body = None
    payload = written if body is None else body
    encoding = str(part.get("Content-Transfer-Encoding", "")).strip().casefold()
    if encoding == "base64" and not _has_message_evidence(child):
        try:
            payload = binascii.a2b_base64(re.sub(rb"\s", b"", payload), strict_mode=True)
        except binascii.Error:
            return None
    elif encoding == "quoted-printable":
        payload = binascii.a2b_qp(payload)
    else:
        return child, payload
    return BytesParser(policy=MAIL_POLICY).parsebytes(payload), payload


def _walk_message(
    message: Message,
    raw: bytes | None,
    ancestry: tuple[AncestryNode, ...],
    part_path: tuple[int, ...],
    ancestor_digests: frozenset[str],
    ancestor_diagnostics: tuple[Diagnostic, ...],
) -> Iterator[MailLeaf]:
    node_diagnostics = (*ancestor_diagnostics, *_defects(message))
    headers = {
        name: str(message.get(name, ""))
        for name in IDENTITY_HEADERS
        if message.get(name) is not None
    }
    children = message.get_payload()
    if message.get_content_type() == "message/rfc822":
        attached = children if isinstance(children, list) else []
        for child_index, child in enumerate(attached, start=1):
            if not isinstance(child, Message):
                continue
            child_path = (*part_path, child_index)
            part_identifier = _part_identifier(child_path)
            node = AncestryNode("mime_part", part_identifier, "attached-message.eml")
            metadata = _part_metadata(message, headers, part_identifier)
            decoded_message = _attached_message(message, child, raw)
            if decoded_message is None:
                yield MailLeaf(
                    logical_name="attached-message.eml",
                    ancestry=(*ancestry, node),
                    metadata=metadata,
                    diagnostics=(
                        *node_diagnostics,
                        Diagnostic(Reason.TRANSFER_DECODE_FAILED.value),
                    ),
                    payload=None,
                    reason=Reason.TRANSFER_DECODE_FAILED,
                )
                continue
            attached_message, payload = decoded_message
            digest = hashlib.sha256(payload).hexdigest()
            yield MailLeaf(
                logical_name="attached-message.eml",
                ancestry=(*ancestry, node),
                metadata=metadata,
                diagnostics=node_diagnostics,
                payload=payload,
                attached_message=True,
            )
            if digest in ancestor_digests:
                yield MailLeaf(
                    logical_name="attached-message.eml",
                    ancestry=(*ancestry, node, AncestryNode("message", "cycle")),
                    metadata=metadata,
                    diagnostics=(*node_diagnostics, Diagnostic(Reason.CYCLE.value)),
                    payload=None,
                    reason=Reason.CYCLE,
                )
                continue
            nested = AncestryNode("message", f"{part_identifier}-message")
            yield from _walk_message(
                attached_message,
                payload,
                (*ancestry, node, nested),
                (),
                ancestor_digests | {digest},
                node_diagnostics,
            )
        return
    if message.is_multipart():
        payloads = children if isinstance(children, list) else []
        raw_parts = _raw_parts(message, raw, len(payloads))
        for child_index, child in enumerate(payloads, start=1):
            if isinstance(child, Message):
                yield from _walk_message(
                    child,
                    raw_parts[child_index - 1],
                    ancestry,
                    (*part_path, child_index),
                    ancestor_digests,
                    node_diagnostics,
                )
        return
    if _is_display_body(message):
        return
    identifier = _part_identifier(part_path or (1,))
    filename = message.get_filename()
    logical_name = filename or f"part-{(part_path or (1,))[-1]:04d}.bin"
    metadata = _part_metadata(message, headers, identifier)
    decoded = message.get_payload(decode=True)
    diagnostics = (*ancestor_diagnostics, *_defects(message))
    transfer_failed = any("base64" in item.code.casefold() for item in diagnostics)
    if transfer_failed or not isinstance(decoded, bytes):
        yield MailLeaf(
            logical_name=logical_name,
            ancestry=(*ancestry, AncestryNode("mime_part", identifier, filename)),
            metadata=metadata,
            diagnostics=(*diagnostics, Diagnostic(Reason.TRANSFER_DECODE_FAILED.value)),
            payload=None,
            reason=Reason.TRANSFER_DECODE_FAILED,
        )
        return
    yield MailLeaf(
        logical_name=logical_name,
        ancestry=(*ancestry, AncestryNode("mime_part", identifier, filename)),
        metadata=metadata,
        diagnostics=diagnostics,
        payload=decoded,
    )


def _is_display_body(message: Message) -> bool:
    content_type = message.get_content_type().casefold()
    disposition = message.get_content_disposition()
    name_parameter = message.get_param("name")
    content_id = message.get("Content-ID")
    return (
        content_type in {"text/plain", "text/html"}
        and disposition != "attachment"
        and message.get_filename() is None
        and name_parameter is None
        and content_id is None
    )


def _part_identifier(path: tuple[int, ...]) -> str:
    return "part-" + ".".join(f"{index:04d}" for index in path)


def _defects(message: Message) -> tuple[Diagnostic, ...]:
    return tuple(Diagnostic(type(defect).__name__, str(defect)) for defect in message.defects)


def _part_metadata(
    message: Message,
    headers: dict[str, str],
    identifier: str,
) -> dict[str, str]:
    result = dict(headers)
    result.update(
        {
            "mime_part_path": identifier,
            "content_type": message.get_content_type(),
            "content_disposition": message.get_content_disposition() or "",
            "content_id": str(message.get("Content-ID", "")),
            "filename": message.get_filename() or "",
            "name_parameter": str(message.get_param("name") or ""),
            "content_transfer_encoding": str(message.get("Content-Transfer-Encoding", "")),
        },
    )
    return result
