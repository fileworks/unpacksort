"""End-to-end proof that damaged or ambiguous input is never lost silently."""

from __future__ import annotations

import base64
import errno
import gzip
import io
import json
import struct
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import pytest
import zstandard
from typer.testing import CliRunner

from unpacksort.cli import app
from unpacksort.detection import detect
from unpacksort.engine import Processor, fingerprint_source
from unpacksort.journal import Journal, StateConflictError
from unpacksort.mail import iter_mbox, iter_message_path
from unpacksort.models import ExitOutcome, Group, Reason
from unpacksort.policy import Policy
from unpacksort.progress import NullProgress
from unpacksort.storage import BlobStore, PublicationError, StagingError

GOOD = b"unrelated good file"


def _run(
    tmp_path: Path,
    files: dict[str, bytes],
    policy: Policy | None = None,
) -> tuple[ExitOutcome, list[bytes], list[dict[str, Any]]]:
    source = tmp_path / "input"
    source.mkdir()
    for name, payload in files.items():
        (source / name).write_bytes(payload)
    destination = tmp_path / "output"
    manifest, _report, outcome = Processor(source, destination, policy or Policy()).run()
    published = [
        path.read_bytes()
        for path in sorted(destination.rglob("*"))
        if path.is_file()
        and ".unpacksort" not in path.parts
        and path.name not in {"manifest.jsonl", "report.txt"}
    ]
    records = [json.loads(line) for line in manifest.read_text("utf-8").splitlines()]
    return outcome, published, records


def _tar(members: dict[str, bytes], mode: str = "w") -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode=mode) as archive:  # type: ignore[call-overload]
        for name, payload in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


THREE = {"a.txt": b"A" * 10, "b.txt": b"B" * 10, "c.txt": b"C" * 10}


@pytest.mark.parametrize("name", ["disk.img", "notes", "disc.iso"])
def test_leading_zero_bytes_are_not_an_empty_tar(tmp_path: Path, name: str) -> None:
    payload = b"\0" * 1024 + b"real data" * 500
    outcome, published, _records = _run(tmp_path, {name: payload})
    assert outcome is ExitOutcome.SUCCESS
    assert published == [payload]


@pytest.mark.parametrize("name", ["letter.txt", "letter", "m.eml"])
def test_mail_like_text_without_parts_keeps_the_original(tmp_path: Path, name: str) -> None:
    letter = b"Date: 3 May 2019\nSubject: Notice\n\nDear all, important text."
    outcome, published, _records = _run(tmp_path, {name: letter})
    assert outcome is ExitOutcome.SUCCESS
    assert published == [letter]


def test_letter_keeps_its_own_type(tmp_path: Path) -> None:
    letter = b"Date: 3 May 2019\nSubject: Notice\n\nDear all, important text."
    _run(tmp_path, {"letter.txt": letter})
    assert (tmp_path / "output" / "documents" / "input" / "letter.txt").read_bytes() == letter


def test_mbox_with_only_bodies_keeps_the_original(tmp_path: Path) -> None:
    box = b"From a Sat Jan 01 00:00:00 2022\nFrom: a@example.test\nSubject: s\n\nbody\n"
    outcome, published, _records = _run(tmp_path, {"mail.mbox": box})
    assert outcome is ExitOutcome.SUCCESS
    assert published == [box]


@pytest.mark.parametrize("where", ["mail.mbox", "x.tar"])
@pytest.mark.parametrize("body_first", [True, False])
def test_body_only_message_beside_an_attachment_is_kept(
    tmp_path: Path, where: str, body_first: bool
) -> None:
    letter = b"From: a@example.test\nSubject: s\n\nonly a body\n"
    attachment = (
        b"From: b@example.test\nSubject: t\nMIME-Version: 1.0\n"
        b"Content-Type: application/octet-stream\n"
        b"Content-Disposition: attachment; filename=a.bin\n\nDATA\n"
    )
    order = [letter, attachment] if body_first else [attachment, letter]
    box = b"\n".join(b"From a Sat Jan 01 00:00:00 2022\n" + message for message in order)
    payload = box if where == "mail.mbox" else _tar({"mail.mbox": box})
    outcome, published, _records = _run(tmp_path, {where: payload})
    assert outcome is ExitOutcome.SUCCESS
    assert len(published) == 2
    assert any(item.strip() == letter.strip() for item in published)
    assert any(item.strip() == b"DATA" for item in published)


def test_letter_inside_an_archive_keeps_the_original(tmp_path: Path) -> None:
    letter = b"Date: 3 May 2019\nSubject: Notice\n\nDear all, important text."
    _outcome, published, _records = _run(tmp_path, {"x.tar": _tar({"letter.txt": letter})})
    assert published == [letter]


def _damaged_second_header() -> bytes:
    damaged = bytearray(_tar(THREE))
    damaged[1024 + 10] ^= 0xFF
    return bytes(damaged)


@pytest.mark.parametrize(
    "payload",
    [
        _damaged_second_header(),
        _tar(THREE)[:1024],  # cut exactly between two members
        _tar(THREE)[: 1024 + 100],  # cut inside a header
        _tar({"a.txt": b"A"}) + _tar({"b.txt": b"B"}),  # second archive appended
    ],
    ids=["damaged-header", "cut-between", "cut-header", "concatenated"],
)
@pytest.mark.parametrize("wrap", ["plain", "gzip", "zstd"])
def test_incomplete_tar_is_partial_and_keeps_the_original(
    tmp_path: Path, payload: bytes, wrap: str
) -> None:
    name = {"plain": "x.tar", "gzip": "x.tar.gz", "zstd": "x.tar.zst"}[wrap]
    if wrap == "gzip":
        payload = gzip.compress(payload)
    elif wrap == "zstd":
        payload = zstandard.compress(payload)
    outcome, published, records = _run(tmp_path, {name: payload})
    assert outcome is ExitOutcome.PARTIAL
    assert published == [payload]
    assert [r["reason"] for r in records if r["record_type"] == "occurrence"] == ["corrupt_archive"]
    assert (tmp_path / "output/archives/unprocessed/input" / name).is_file()


def test_gzip_checksum_is_verified(tmp_path: Path) -> None:
    payload = bytearray(_tar(THREE, "w:gz"))
    payload[-8] ^= 0xFF
    outcome, published, _records = _run(tmp_path, {"x.tar.gz": bytes(payload)})
    assert outcome is ExitOutcome.PARTIAL
    assert published == [bytes(payload)]


def test_multi_frame_zstd_tar_is_read_completely(tmp_path: Path) -> None:
    raw = _tar(THREE)
    payload = zstandard.compress(raw[:1500]) + zstandard.compress(raw[1500:])
    outcome, published, _records = _run(tmp_path, {"x.tar.zst": payload})
    assert outcome is ExitOutcome.SUCCESS
    assert sorted(published) == sorted(THREE.values())


def test_truncated_zstd_is_partial(tmp_path: Path) -> None:
    payload = zstandard.compress(_tar(THREE) + b"\0" * 500_000)[:-3]
    outcome, published, _records = _run(tmp_path, {"x.tar.zst": payload})
    assert outcome is ExitOutcome.PARTIAL
    assert published == [payload]


def test_valid_empty_archives_are_kept_and_complete(tmp_path: Path) -> None:
    empty_tar = _tar({})
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("folder/", b"")
    outcome, published, _records = _run(tmp_path, {"e.tar": empty_tar, "e.zip": buffer.getvalue()})
    assert outcome is ExitOutcome.SUCCESS
    assert sorted(published) == sorted([empty_tar, buffer.getvalue()])


def _damaged_zip() -> bytes:
    text = " ".join(str(index * 7919) for index in range(20_000)).encode()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("d.txt", text)
    damaged = bytearray(buffer.getvalue())
    middle = len(damaged) // 2
    damaged[middle : middle + 40] = b"\xff" * 40
    return bytes(damaged)


def _damaged_targz(mode: str) -> bytes:
    text = " ".join(str(index * 7919) for index in range(20_000)).encode()
    damaged = bytearray(_tar({"a.txt": text}, mode))
    middle = len(damaged) // 2
    damaged[middle : middle + 40] = b"\xff" * 40
    return bytes(damaged)


def _deep_mail() -> bytes:
    body = b"Content-Type: text/plain\r\n\r\nhi\r\n"
    for index in range(1500):
        marker = b"b%d" % index
        body = (
            b"Content-Type: multipart/mixed; boundary=%s\r\n\r\n--%s\r\n" % (marker, marker)
            + body
            + b"\r\n--%s--\r\n" % marker
        )
    return b"From: a@example.test\r\nTo: b@example.test\r\n" + body


@pytest.mark.parametrize(
    ("name", "payload", "expected"),
    [
        ("a.zip", _damaged_zip(), ExitOutcome.PARTIAL),
        ("a.tar.gz", _damaged_targz("w:gz"), ExitOutcome.PARTIAL),
        ("a.tar.xz", _damaged_targz("w:xz"), ExitOutcome.PARTIAL),
        ("a.tar.bz2", _damaged_targz("w:bz2"), ExitOutcome.PARTIAL),
        ("a.eml", _deep_mail(), ExitOutcome.PARTIAL),
        ("a.json", b"[" * 200_000, ExitOutcome.SUCCESS),
        ("b.json", b"[" + b"9" * 5000 + b"]", ExitOutcome.SUCCESS),
    ],
    ids=["zip", "gz", "xz", "bz2", "deep-mail", "deep-json", "huge-integer"],
)
def test_one_damaged_file_does_not_stop_the_run(
    tmp_path: Path, name: str, payload: bytes, expected: ExitOutcome
) -> None:
    outcome, published, _records = _run(tmp_path, {name: payload, "zz-good.txt": GOOD})
    assert outcome is expected
    assert sorted(published) == sorted([payload, GOOD])


def test_unexpected_parser_error_is_contained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(path: Path, name: str) -> object:
        if name == "bad.bin":
            msg = "parser bug"
            raise AssertionError(msg)
        return detect(path, name)

    monkeypatch.setattr("unpacksort.engine.detect", explode)
    outcome, published, records = _run(tmp_path, {"bad.bin": b"bad", "good.txt": GOOD})
    assert outcome is ExitOutcome.PARTIAL
    assert sorted(published) == sorted([b"bad", GOOD])
    assert "processing_error" in {record.get("reason") for record in records}


def test_full_disk_stays_fatal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def full(_descriptor: int) -> None:
        raise OSError(errno.ENOSPC, "no space left")

    monkeypatch.setattr("unpacksort.storage.os.fsync", full)
    with pytest.raises(StagingError):
        _run(tmp_path, {"x.tar": _tar(THREE)})


def test_one_unparsable_message_does_not_end_the_mailbox(tmp_path: Path) -> None:
    deep = _deep_mail().replace(b"\r\n", b"\n")
    path = tmp_path / "m.mbox"
    good = _mail(b"good.bin", b"7bit", b"abc")
    path.write_bytes(
        b"From a Sat Jan 01 00:00:00 2022\n"
        + deep
        + b"\n\nFrom a Sat Jan 01 00:00:00 2022\n"
        + good
    )
    leaves = list(iter_mbox(path))
    assert [leaf.logical_name for leaf in leaves] == [
        "unparsed-message.eml",
        "unparsed-message-parts.bin",
        "good.bin",
    ]
    assert leaves[0].payload is not None
    assert leaves[0].payload.startswith(deep)
    assert leaves[1].payload is None


def _mail(name: bytes, encoding: bytes, payload: bytes) -> bytes:
    return (
        b"From: a@example.test\r\nTo: b@example.test\r\nMIME-Version: 1.0\r\n"
        b"Content-Type: multipart/mixed; boundary=B\r\n\r\n--B\r\n"
        b"Content-Type: application/octet-stream\r\n"
        b'Content-Disposition: attachment; filename="' + name + b'"\r\n'
        b"Content-Transfer-Encoding: " + encoding + b"\r\n\r\n" + payload + b"\r\n--B--\r\n"
    )


@pytest.mark.parametrize("encoding", [b"binary", b"8bit"])
@pytest.mark.parametrize("payload", [b"A\rB\r\nC\nD\x00\xff", b"a;b\r\n1;2"])
def test_raw_attachment_bytes_are_exact(tmp_path: Path, encoding: bytes, payload: bytes) -> None:
    mail = _mail(b"d.bin", encoding, payload)
    message = tmp_path / "m.eml"
    message.write_bytes(mail)
    box = tmp_path / "m.mbox"
    box.write_bytes(b"From a Sat Jan 01 00:00:00 2022\r\n" + mail)
    assert [leaf.payload for leaf in iter_message_path(message, (), "digest")] == [payload]
    assert [leaf.payload for leaf in iter_mbox(box)] == [payload]


def test_tar_member_limit_stops_the_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    listed = 0
    original = tarfile.TarFile.next

    def counting(self: tarfile.TarFile) -> tarfile.TarInfo | None:
        nonlocal listed
        listed += 1
        return original(self)

    payload = _tar({f"m{index}": b"" for index in range(500)})
    monkeypatch.setattr(tarfile.TarFile, "next", counting)
    outcome, _published, records = _run(
        tmp_path, {"x.tar": payload}, Policy(max_members_per_container=10)
    )
    assert outcome is ExitOutcome.PARTIAL
    assert "member_count_limit" in {record.get("reason") for record in records}
    assert listed < 20


def _ftyp(major: bytes, *compatible: bytes) -> bytes:
    box = b"ftyp" + major + b"\0\0\0\0" + b"".join(compatible)
    return struct.pack(">I", len(box) + 4) + box + b"x" * 40


@pytest.mark.parametrize(
    ("payload", "name", "group", "extension"),
    [
        (_ftyp(b"heic", b"mif1"), "p.heic", Group.IMAGES, ".heic"),
        (_ftyp(b"mif1", b"heic"), "p.bin", Group.IMAGES, ".heic"),
        (_ftyp(b"mif1", b"avif"), "p.avif", Group.IMAGES, ".avif"),
        (_ftyp(b"heic"), "p.mp4", Group.IMAGES, ".heic"),
        (_ftyp(b"M4A ", b"isom"), "s.m4a", Group.AUDIO, ".m4a"),
        (_ftyp(b"mp42", b"isom"), "s.m4a", Group.AUDIO, ".m4a"),
        (_ftyp(b"qt  "), "c.mov", Group.VIDEO, ".mov"),
        (_ftyp(b"qt  "), "c.bin", Group.VIDEO, ".mov"),
        (_ftyp(b"mp42"), "c.mov", Group.VIDEO, ".mov"),
        (_ftyp(b"crx "), "r.cr3", Group.IMAGES, ".cr3"),
        (_ftyp(b"isom"), "c.dat", Group.VIDEO, ".mp4"),
        (b"MM\0*" + b"n" * 100, "r.nef", Group.IMAGES, ".nef"),
        (b"II*\0" + b"n" * 100, "r.dng", Group.IMAGES, ".dng"),
        (b"II*\0\x10\0\0\0CR\x02\0" + b"n" * 100, "r.bin", Group.IMAGES, ".cr2"),
        (
            b"II*\0\x08\0\0\0\x01\0\x12\xc6\x01\0\x04\0\0\0\x01\x04\0\0\0\0\0\0",
            "r.bin",
            Group.IMAGES,
            ".dng",
        ),
        (b"II*\0" + b"n" * 100, "scan.tiff", Group.IMAGES, ".tif"),
    ],
)
def test_specific_media_formats_keep_their_type(
    tmp_path: Path, payload: bytes, name: str, group: Group, extension: str
) -> None:
    path = tmp_path / "blob"
    path.write_bytes(payload)
    result = detect(path, name)
    assert (result.group, result.extension) == (group, extension)


def test_stage_read_errors_are_not_fatal_staging_errors(tmp_path: Path) -> None:
    from unpacksort.journal import Journal  # noqa: PLC0415

    class Broken:
        def read(self, size: int = -1) -> bytes:
            del size
            msg = "damaged source"
            raise OSError(msg)

    with Journal(tmp_path / "d") as journal, pytest.raises(OSError, match="damaged source"):
        BlobStore(journal).ingest_stream(Broken(), max_bytes=10)


# Resume, reports and logfile -----------------------------------------------


@pytest.mark.parametrize("scan", ["inventory", "function"])
def test_two_file_lists_never_share_a_fingerprint(tmp_path: Path, scan: str) -> None:
    two, one = tmp_path / "two/input", tmp_path / "one/input"
    for folder in (two, one):
        folder.mkdir(parents=True)
    (two / "a.txt").write_bytes(b"first")
    (two / "b.txt").write_bytes(b"second")
    # The former serialization put name and content behind each other.
    (one / "a.txt").write_bytes(b"firstb.txt\0second")
    if scan == "function":
        assert fingerprint_source(two) != fingerprint_source(one)
        return
    Processor(two, tmp_path / "output", Policy()).run()
    with pytest.raises(StateConflictError):
        Processor(one, tmp_path / "output", Policy()).run()


@pytest.mark.parametrize("name", ["report.txt", "manifest.jsonl"])
def test_reports_of_someone_else_are_never_replaced(tmp_path: Path, name: str) -> None:
    source, destination = tmp_path / "input", tmp_path / "output"
    source.mkdir()
    destination.mkdir()
    (source / "a.txt").write_bytes(GOOD)
    (destination / name).write_text("mine")
    with pytest.raises(StateConflictError, match="is not from this run"):
        Processor(source, destination, Policy()).run()
    assert (destination / name).read_text() == "mine"
    (destination / name).unlink()
    assert Processor(source, destination, Policy()).run()[2] is ExitOutcome.SUCCESS
    # Its own reports are replaced when the same command runs again, but not an edited one.
    assert Processor(source, destination, Policy()).run()[2] is ExitOutcome.SUCCESS
    (destination / name).write_text("my notes")
    with pytest.raises(StateConflictError, match="is not from this run"):
        Processor(source, destination, Policy()).run()
    assert (destination / name).read_text() == "my notes"


@pytest.mark.parametrize("name", ["report.txt", "manifest.jsonl"])
def test_notes_saved_at_the_last_moment_survive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    source, destination = tmp_path / "input", tmp_path / "output"
    source.mkdir()
    (source / "a.txt").write_bytes(GOOD)
    Processor(source, destination, Policy()).run()
    Processor(source, destination, Policy()).run()
    assert (destination / ".unpacksort" / "tmp" / f"previous-{name}").is_file()
    move = Path.rename

    def save_first(self: Path, target: Path) -> Path:
        if self == destination / name:
            self.write_text("my notes")
        return move(self, target)

    monkeypatch.setattr(Path, "rename", save_first)
    with pytest.raises(StateConflictError, match="is not from this run"):
        Processor(source, destination, Policy()).run()
    assert (destination / name).read_text() == "my notes"


@pytest.mark.parametrize("name", ["report.txt", "manifest.jsonl"])
def test_an_older_report_put_back_by_hand_is_not_ours_any_more(tmp_path: Path, name: str) -> None:
    source, destination = tmp_path / "input", tmp_path / "output"
    source.mkdir()
    (source / "a.txt").write_bytes(GOOD)
    Processor(source, destination, Policy()).run()
    with Journal(destination) as journal:
        journal.expect_report(name, "older")
        journal.record_report(name, "current")
        assert journal.report_digests(name) == ["current"]


@pytest.mark.parametrize("name", ["report.txt", "manifest.jsonl"])
def test_an_interruption_before_the_reports_does_not_make_a_foreign_one_ours(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    source, destination = tmp_path / "input", tmp_path / "output"
    source.mkdir()
    (source / "a.txt").write_bytes(GOOD)

    def interrupt(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patched:
        patched.setattr("unpacksort.reporting.commit_without_clobbering", interrupt)
        with pytest.raises(KeyboardInterrupt):
            Processor(source, destination, Policy()).run()
    (destination / name).write_text("mine")
    with pytest.raises(StateConflictError, match="is not from this run"):
        Processor(source, destination, Policy()).run()
    assert (destination / name).read_text() == "mine"
    (destination / name).unlink()
    assert Processor(source, destination, Policy()).run()[2] is ExitOutcome.SUCCESS


@pytest.mark.parametrize("log", ["input/a.txt", "input/new.log", "output/report.txt", "linked"])
def test_logfile_never_touches_source_or_result(tmp_path: Path, log: str) -> None:
    source = tmp_path / "input"
    source.mkdir()
    (source / "a.txt").write_bytes(GOOD)
    (tmp_path / "linked").hardlink_to(source / "a.txt")
    result = CliRunner().invoke(
        app, [str(source), str(tmp_path / "output"), "--log-file", str(tmp_path / log)]
    )
    assert result.exit_code == ExitOutcome.USAGE
    assert (source / "a.txt").read_bytes() == GOOD
    assert [path.name for path in source.iterdir()] == ["a.txt"]
    assert not (tmp_path / "output").exists()


def test_missing_hard_links_are_reported_before_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def link(*_args: object) -> None:
        raise OSError(errno.ENOTSUP, "not supported")

    monkeypatch.setattr("os.link", link)
    monkeypatch.setattr(Processor, "_discover", lambda *_args: pytest.fail("started"))
    source = tmp_path / "input"
    source.mkdir()
    with pytest.raises(PublicationError, match="unavailable on this filesystem"):
        Processor(source, tmp_path / "output", Policy()).run()


# Ambiguous containers -------------------------------------------------------


def _zip(members: dict[str, bytes], compression: int = zipfile.ZIP_STORED) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression) as archive:
        for name, payload in members.items():
            archive.writestr(name, payload)
    return buffer.getvalue()


@pytest.mark.parametrize(
    "payload",
    [
        _zip({"a.txt": b"first"}) + _zip({"b.txt": b"second"}),
        _zip({"a.txt": b"first"}) + _zip({}),
        _zip({"a.txt": b"first", "lost/": b"bytes in a folder"}),
    ],
    ids=["two archives", "empty second archive", "folder with bytes"],
)
def test_zip_with_unlisted_bytes_is_partial_and_kept(tmp_path: Path, payload: bytes) -> None:
    outcome, published, _records = _run(tmp_path, {"x.zip": payload})
    assert outcome is ExitOutcome.PARTIAL
    assert published == [payload]


def test_damaged_zip_member_is_found_while_it_is_read(tmp_path: Path) -> None:
    payload = _zip({"a.txt": b"first content", "b.txt": GOOD})
    damaged = payload.replace(b"first content", b"first c0ntent")
    outcome, published, records = _run(tmp_path, {"x.zip": damaged})
    assert outcome is ExitOutcome.PARTIAL
    assert published == [damaged]
    assert Reason.CORRUPT_ARCHIVE.value in {record.get("reason") for record in records}


@pytest.mark.parametrize("mode", ["gz", "bz2", "xz", "zst"])
def test_tar_expansion_ratio_is_limited(tmp_path: Path, mode: str) -> None:
    members = {"zeros.bin": b"\0" * 100_000}
    payload = (
        zstandard.ZstdCompressor().compress(_tar(members))
        if mode == "zst"
        else _tar(members, f"w:{mode}")
    )
    outcome, published, records = _run(tmp_path, {"x.tar": payload}, Policy(max_expansion_ratio=10))
    assert outcome is ExitOutcome.PARTIAL
    assert published == [payload]
    assert Reason.EXPANSION_RATIO_LIMIT.value in {record.get("reason") for record in records}


def test_file_and_folder_of_one_name_are_both_published(tmp_path: Path) -> None:
    payload = _zip({"letter.txt": b"a file", "letter.txt/b.txt": b"in a folder"})
    outcome, published, _records = _run(tmp_path, {"x.zip": payload})
    assert outcome is ExitOutcome.SUCCESS
    assert sorted(published) == [b"a file", b"in a folder"]


def test_damaged_duplicate_still_makes_the_result_partial(tmp_path: Path) -> None:
    broken = b"these bytes are not a PDF"
    outcome, published, records = _run(tmp_path, {"a.txt": broken, "b.pdf": broken})
    assert outcome is ExitOutcome.PARTIAL
    assert published == [broken]
    assert Reason.CORRUPT_PDF.value in {record.get("reason") for record in records}


class _CountedFailures(NullProgress):
    total = 0

    def failed(self, count: int = 1) -> None:
        self.total += count


@pytest.mark.parametrize("nested", [False, True])
def test_progress_counts_every_unprocessed_file(tmp_path: Path, nested: bool) -> None:
    source = tmp_path / "input"
    source.mkdir()
    rar = b"Rar!\x1a\x07\x01\x00 rest"
    (source / ("x.zip" if nested else "x.rar")).write_bytes(_zip({"x.rar": rar}) if nested else rar)
    for _attempt in range(2):  # the second run resumes from the journal
        progress = _CountedFailures()
        Processor(source, tmp_path / "output", Policy(), progress=progress).run()
        assert progress.total == 1


# Attached messages ----------------------------------------------------------


@pytest.mark.parametrize("line", [b"\r\n", b"\n"])
@pytest.mark.parametrize("encoding", ["7bit", "base64", "quoted-printable"])
def test_attached_message_keeps_its_bytes_and_its_attachments(
    tmp_path: Path, encoding: str, line: bytes
) -> None:
    inner = line.join(
        [
            b"From: a@example.test",
            b"To:  b@example.test",
            b"Subject: inner",
            b"MIME-Version: 1.0",
            b'Content-Type: multipart/mixed; boundary="in"',
            b"",
            b"--in",
            b'Content-Disposition: attachment; filename="note.txt"',
            b"",
            b"inner attachment",
            b"--in--",
            b"",
        ]
    )
    body = {
        "7bit": inner,
        "base64": line.join(base64.encodebytes(inner).split(b"\n")),
        "quoted-printable": inner.replace(b"=", b"=3D"),
    }[encoding]
    outer = line.join(
        [
            b"From: c@example.test",
            b"To: d@example.test",
            b"MIME-Version: 1.0",
            b'Content-Type: multipart/mixed; boundary="out"',
            b"",
            b"--out",
            b"Content-Type: message/rfc822",
            b"Content-Transfer-Encoding: " + encoding.encode(),
            b"",
            body,
            b"--out--",
            b"",
        ]
    )
    outcome, published, _records = _run(tmp_path, {"m.eml": outer})
    assert outcome is ExitOutcome.SUCCESS
    assert sorted(published) == sorted([inner, b"inner attachment"])


def test_attached_message_that_cannot_be_decoded_is_partial(tmp_path: Path) -> None:
    outer = (
        b"From: c@example.test\nTo: d@example.test\nMIME-Version: 1.0\n"
        b"Content-Type: message/rfc822\nContent-Transfer-Encoding: base64\n\n%%% no\n"
    )
    outcome, _published, records = _run(tmp_path, {"m.eml": outer})
    assert outcome is ExitOutcome.PARTIAL
    assert Reason.TRANSFER_DECODE_FAILED.value in {record.get("reason") for record in records}
