"""End-to-end proof that damaged or ambiguous input is never lost silently."""

from __future__ import annotations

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

from unpacksort.detection import detect
from unpacksort.engine import Processor
from unpacksort.mail import iter_mbox, iter_message_path
from unpacksort.models import ExitOutcome, Group
from unpacksort.policy import Policy
from unpacksort.storage import BlobStore, StagingError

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
