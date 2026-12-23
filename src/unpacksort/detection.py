"""Versioned portable type detection without a host libmagic database."""

from __future__ import annotations

import json
import tarfile
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal

import pikepdf

from unpacksort.models import DetectionMethod, DetectionResult, Group, Reason

REGISTRY_VERSION = 2
MARKER_LIMIT = 64 * 1024
MIN_FTYP_HEADER = 12
COMPRESSED_TAR_SUFFIXES = frozenset(
    {".tgz", ".tbz", ".tbz2", ".txz", ".tzst", ".gz", ".bz2", ".xz", ".zst"}
)
TAR_SUFFIXES = (
    ".tar",
    ".tgz",
    ".tbz",
    ".tbz2",
    ".txz",
    ".tzst",
    ".tar.gz",
    ".tar.bz2",
    ".tar.xz",
    ".tar.zst",
)

# Camera RAW formats that share the TIFF signature. Their structure rarely names
# the format, so a RAW extension on TIFF-structured content is kept.
TIFF_RAW: dict[str, str] = {
    ".3fr": "image/x-hasselblad-3fr",
    ".arw": "image/x-sony-arw",
    ".cr2": "image/x-canon-cr2",
    ".dcr": "image/x-kodak-dcr",
    ".dng": "image/x-adobe-dng",
    ".erf": "image/x-epson-erf",
    ".iiq": "image/x-phaseone-iiq",
    ".kdc": "image/x-kodak-kdc",
    ".mef": "image/x-mamiya-mef",
    ".mos": "image/x-leaf-mos",
    ".nef": "image/x-nikon-nef",
    ".nrw": "image/x-nikon-nrw",
    ".pef": "image/x-pentax-pef",
    ".rwl": "image/x-leica-rwl",
    ".sr2": "image/x-sony-sr2",
    ".srf": "image/x-sony-srf",
    ".srw": "image/x-samsung-srw",
}
DNG_VERSION_TAG = 0xC612

# ISO base media: one container signature, many formats. Each entry is the
# canonical type followed by other extensions that are correct for the family.
_HEIF = ("image/heic", Group.IMAGES, ".heic", frozenset({".heic", ".heif", ".hif"}))
_AVIF = ("image/avif", Group.IMAGES, ".avif", frozenset({".avif"}))
_CR3 = ("image/x-canon-cr3", Group.IMAGES, ".cr3", frozenset({".cr3"}))
_VIDEO_EXTENSIONS = frozenset({".mp4", ".m4v", ".mov", ".qt", ".3gp", ".3g2"})
_AUDIO_EXTENSIONS = frozenset({".m4a", ".m4b", ".m4p", ".m4r"})
_M4A = ("audio/mp4", Group.AUDIO, ".m4a", _AUDIO_EXTENSIONS)
_MOV = ("video/quicktime", Group.VIDEO, ".mov", _VIDEO_EXTENSIONS)
_M4V = ("video/x-m4v", Group.VIDEO, ".m4v", _VIDEO_EXTENSIONS)
_3GP = ("video/3gpp", Group.VIDEO, ".3gp", _VIDEO_EXTENSIONS)
FTYP_BRANDS: dict[bytes, tuple[str, Group, str, frozenset[str]]] = {
    **dict.fromkeys(
        (b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx", b"hevm", b"hevs"), _HEIF
    ),
    **dict.fromkeys((b"avif", b"avis"), _AVIF),
    b"crx ": _CR3,
    b"M4A ": _M4A,
    b"M4B ": ("audio/mp4", Group.AUDIO, ".m4b", _AUDIO_EXTENSIONS),
    b"M4P ": ("audio/mp4", Group.AUDIO, ".m4p", _AUDIO_EXTENSIONS),
    b"qt  ": _MOV,
    b"M4V ": _M4V,
    b"M4VH": _M4V,
    b"M4VP": _M4V,
}
# Brands that only say "HEIF structure"; the compatible brands name the codec.
GENERIC_HEIF_BRANDS = frozenset({b"mif1", b"msf1", b"mif2", b"miaf"})


@dataclass(frozen=True, slots=True)
class PackageProfile:
    """A bounded ZIP application-package profile."""

    name: str
    group: Group
    extension: str
    matches: Callable[[set[str], Callable[[str], bytes]], bool]


def _has_prefix(names: set[str], prefix: str) -> bool:
    return any(name.startswith(prefix) for name in names)


PACKAGE_PROFILES = (
    PackageProfile(
        "ooxml-word",
        Group.DOCUMENTS,
        ".docx",
        lambda names, _read: "[Content_Types].xml" in names and _has_prefix(names, "word/"),
    ),
    PackageProfile(
        "ooxml-sheet",
        Group.SPREADSHEETS,
        ".xlsx",
        lambda names, _read: "[Content_Types].xml" in names and _has_prefix(names, "xl/"),
    ),
    PackageProfile(
        "ooxml-presentation",
        Group.PRESENTATIONS,
        ".pptx",
        lambda names, _read: "[Content_Types].xml" in names and _has_prefix(names, "ppt/"),
    ),
    PackageProfile(
        "odf-text",
        Group.DOCUMENTS,
        ".odt",
        lambda names, read: (
            "mimetype" in names
            and read("mimetype").strip() == b"application/vnd.oasis.opendocument.text"
        ),
    ),
    PackageProfile(
        "odf-sheet",
        Group.SPREADSHEETS,
        ".ods",
        lambda names, read: (
            "mimetype" in names
            and read("mimetype").strip() == b"application/vnd.oasis.opendocument.spreadsheet"
        ),
    ),
    PackageProfile(
        "odf-presentation",
        Group.PRESENTATIONS,
        ".odp",
        lambda names, read: (
            "mimetype" in names
            and read("mimetype").strip() == b"application/vnd.oasis.opendocument.presentation"
        ),
    ),
    PackageProfile(
        "epub",
        Group.EBOOKS,
        ".epub",
        lambda names, read: (
            "mimetype" in names and read("mimetype").strip() == b"application/epub+zip"
        ),
    ),
    PackageProfile(
        "java-war",
        Group.PACKAGES,
        ".war",
        lambda names, _read: "WEB-INF/web.xml" in names,
    ),
    PackageProfile(
        "java-ear",
        Group.PACKAGES,
        ".ear",
        lambda names, _read: "META-INF/application.xml" in names,
    ),
    PackageProfile(
        "jar",
        Group.PACKAGES,
        ".jar",
        lambda names, _read: "META-INF/MANIFEST.MF" in names,
    ),
    PackageProfile(
        "android-apk",
        Group.PACKAGES,
        ".apk",
        lambda names, _read: "AndroidManifest.xml" in names and "classes.dex" in names,
    ),
    PackageProfile(
        "android-bundle",
        Group.PACKAGES,
        ".aab",
        lambda names, _read: (
            "BundleConfig.pb" in names and "base/manifest/AndroidManifest.xml" in names
        ),
    ),
    PackageProfile(
        "python-wheel",
        Group.PACKAGES,
        ".whl",
        lambda names, _read: any(name.endswith(".dist-info/WHEEL") for name in names),
    ),
    PackageProfile(
        "nuget",
        Group.PACKAGES,
        ".nupkg",
        lambda names, _read: any(name.endswith(".nuspec") for name in names),
    ),
    PackageProfile(
        "vsix",
        Group.PACKAGES,
        ".vsix",
        lambda names, _read: "extension.vsixmanifest" in names,
    ),
)

EXTENSIONS: dict[str, tuple[str, Group, str]] = {
    ".png": ("image/png", Group.IMAGES, ".png"),
    ".jpg": ("image/jpeg", Group.IMAGES, ".jpg"),
    ".jpeg": ("image/jpeg", Group.IMAGES, ".jpg"),
    ".gif": ("image/gif", Group.IMAGES, ".gif"),
    ".tif": ("image/tiff", Group.IMAGES, ".tif"),
    ".tiff": ("image/tiff", Group.IMAGES, ".tif"),
    ".webp": ("image/webp", Group.IMAGES, ".webp"),
    ".mp4": ("video/mp4", Group.VIDEO, ".mp4"),
    ".mov": ("video/quicktime", Group.VIDEO, ".mov"),
    ".mkv": ("video/x-matroska", Group.VIDEO, ".mkv"),
    ".mp3": ("audio/mpeg", Group.AUDIO, ".mp3"),
    ".wav": ("audio/wav", Group.AUDIO, ".wav"),
    ".flac": ("audio/flac", Group.AUDIO, ".flac"),
    ".doc": ("application/msword", Group.DOCUMENTS, ".doc"),
    ".rtf": ("application/rtf", Group.DOCUMENTS, ".rtf"),
    ".txt": ("text/plain", Group.DOCUMENTS, ".txt"),
    ".csv": ("text/csv", Group.SPREADSHEETS, ".csv"),
    ".xls": ("application/vnd.ms-excel", Group.SPREADSHEETS, ".xls"),
    ".ppt": ("application/vnd.ms-powerpoint", Group.PRESENTATIONS, ".ppt"),
    ".mobi": ("application/x-mobipocket-ebook", Group.EBOOKS, ".mobi"),
    ".ttf": ("font/ttf", Group.FONTS, ".ttf"),
    ".otf": ("font/otf", Group.FONTS, ".otf"),
    ".json": ("application/json", Group.DATA, ".json"),
    ".xml": ("application/xml", Group.DATA, ".xml"),
    ".yaml": ("application/yaml", Group.DATA, ".yaml"),
    ".yml": ("application/yaml", Group.DATA, ".yaml"),
    ".sqlite": ("application/vnd.sqlite3", Group.DATA, ".sqlite"),
    ".db": ("application/vnd.sqlite3", Group.DATA, ".sqlite"),
    ".eml": ("message/rfc822", Group.EMAIL, ".eml"),
}


def detect(path: Path, logical_name: str) -> DetectionResult:
    """Detect one complete staged blob using portable evidence precedence."""

    with path.open("rb") as stream:
        head = stream.read(MARKER_LIMIT)
    suffix = PurePosixPath(logical_name).suffix.casefold()
    if head.startswith((b"Rar!\x1a\x07\x00", b"Rar!\x1a\x07\x01\x00")):
        return DetectionResult(
            "application/vnd.rar",
            Group.ARCHIVES_UNPROCESSED,
            ".rar",
            DetectionMethod.SIGNATURE,
            container="rar",
            reason=Reason.UNSUPPORTED_RAR,
        )
    if head.startswith(b"7z\xbc\xaf'\x1c"):
        return DetectionResult(
            "application/x-7z-compressed",
            Group.OTHER,
            ".7z",
            DetectionMethod.SIGNATURE,
            container="7z",
        )
    if head.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        package = _detect_zip_package(path)
        if package is not None:
            return package
        return DetectionResult(
            "application/zip",
            Group.OTHER,
            ".zip",
            DetectionMethod.STRUCTURE,
            container="zip",
        )
    if _is_tar(path, logical_name):
        return DetectionResult(
            "application/x-tar",
            Group.OTHER,
            suffix if suffix in COMPRESSED_TAR_SUFFIXES else ".tar",
            DetectionMethod.STRUCTURE,
            container="tar",
        )
    if head.startswith(b"%PDF-") or suffix == ".pdf":
        return _detect_pdf(path)
    if head.startswith((b"II*\x00", b"MM\x00*")):
        return _detect_tiff(head, suffix)
    signatures: tuple[tuple[bytes, str, Group, str], ...] = (
        (b"\x89PNG\r\n\x1a\n", "image/png", Group.IMAGES, ".png"),
        (b"\xff\xd8\xff", "image/jpeg", Group.IMAGES, ".jpg"),
        (b"GIF8", "image/gif", Group.IMAGES, ".gif"),
        (b"ID3", "audio/mpeg", Group.AUDIO, ".mp3"),
        (b"fLaC", "audio/flac", Group.AUDIO, ".flac"),
        (b"SQLite format 3\x00", "application/vnd.sqlite3", Group.DATA, ".sqlite"),
        (b"{", "application/json", Group.DATA, ".json"),
        (b"[", "application/json", Group.DATA, ".json"),
    )
    for signature, media_type, group, extension in signatures:
        if head.startswith(signature):
            if media_type == "application/json" and not _is_json(path):
                continue
            return DetectionResult(
                media_type,
                group,
                extension,
                DetectionMethod.SIGNATURE,
            )
    if len(head) >= MIN_FTYP_HEADER and head[4:8] == b"ftyp":
        return _detect_iso_media(head, suffix)
    if head.startswith(b"RIFF") and head[8:12] == b"WAVE":
        return DetectionResult("audio/wav", Group.AUDIO, ".wav", DetectionMethod.SIGNATURE)
    fallback = EXTENSIONS.get(suffix)
    if fallback is not None:
        media_type, group, extension = fallback
        return DetectionResult(media_type, group, extension, DetectionMethod.EXTENSION)
    return DetectionResult(
        "application/octet-stream",
        Group.OTHER,
        suffix or ".bin",
        DetectionMethod.UNKNOWN,
    )


def _is_json(path: Path) -> bool:
    try:
        json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, RecursionError, MemoryError):
        # ValueError covers bad UTF-8, bad JSON and integers beyond Python's
        # digit limit. All of them only mean "not provably JSON".
        return False
    return True


def _detect_tiff(head: bytes, suffix: str) -> DetectionResult:
    extension = ".tif"
    if suffix in TIFF_RAW:
        extension = suffix
    elif head[8:10] == b"CR":
        extension = ".cr2"
    elif _has_dng_version(head):
        extension = ".dng"
    return DetectionResult(
        TIFF_RAW.get(extension, "image/tiff"),
        Group.IMAGES,
        extension,
        DetectionMethod.SIGNATURE,
    )


def _has_dng_version(head: bytes) -> bool:
    """Look for DNGVersion in the first image directory, if it is in *head*."""

    order: Literal["little", "big"] = "little" if head.startswith(b"II") else "big"
    directory = int.from_bytes(head[4:8], order)
    count = int.from_bytes(head[directory : directory + 2], order)
    entries = head[directory + 2 : directory + 2 + count * 12]
    return any(
        int.from_bytes(entries[index : index + 2], order) == DNG_VERSION_TAG
        for index in range(0, len(entries), 12)
    )


def _detect_iso_media(head: bytes, suffix: str) -> DetectionResult:
    """Name the format behind an ``ftyp`` box from its brands.

    The extension is replaced only when it contradicts the brands. A generic
    brand such as ``isom`` cannot tell the formats apart, so any ISO media
    extension is kept there.
    """

    box = head[: max(MIN_FTYP_HEADER, int.from_bytes(head[:4], "big"))]
    major = box[8:12]
    compatible = [box[index : index + 4] for index in range(16, len(box) - 3, 4)]
    known = FTYP_BRANDS.get(major)
    if known is None and major.startswith((b"3gp", b"3g2")):
        known = _3GP
    if known is None and major in GENERIC_HEIF_BRANDS:
        images = (FTYP_BRANDS.get(brand) for brand in compatible)
        known = next(
            (item for item in images if item is not None and item[1] is Group.IMAGES),
            ("image/heif", Group.IMAGES, ".heif", _HEIF[3] | _AVIF[3]),
        )
    if known is None:
        if suffix in _AUDIO_EXTENSIONS:
            known = _M4A
        elif suffix in _HEIF[3]:
            known = _HEIF
        else:
            known = {
                ".avif": _AVIF,
                ".cr3": _CR3,
                ".mov": _MOV,
                ".qt": _MOV,
                ".m4v": _M4V,
                ".3gp": _3GP,
                ".3g2": _3GP,
            }.get(suffix, ("video/mp4", Group.VIDEO, ".mp4", _VIDEO_EXTENSIONS))
    media_type, group, extension, accepted = known
    return DetectionResult(
        media_type,
        group,
        suffix if suffix in accepted else extension,
        DetectionMethod.SIGNATURE,
    )


def _detect_pdf(path: Path) -> DetectionResult:
    try:
        with pikepdf.open(path):
            pass
    except pikepdf.PasswordError:
        return DetectionResult(
            "application/pdf",
            Group.ARCHIVES_UNPROCESSED,
            ".pdf",
            DetectionMethod.PARSER,
            reason=Reason.ENCRYPTED_PDF,
        )
    except pikepdf.PdfError:
        return DetectionResult(
            "application/pdf",
            Group.ARCHIVES_UNPROCESSED,
            ".pdf",
            DetectionMethod.PARSER,
            reason=Reason.CORRUPT_PDF,
        )
    return DetectionResult("application/pdf", Group.PDF, ".pdf", DetectionMethod.PARSER)


def _is_tar(path: Path, logical_name: str) -> bool:
    if logical_name.casefold().endswith(TAR_SUFFIXES):
        return True
    try:
        with tarfile.open(path) as archive:
            # ``is_tarfile`` also accepts a file that merely starts with 512 zero
            # bytes (disk images, sparse data) as an archive without members.
            return archive.next() is not None
    except Exception:  # noqa: BLE001 - damaged gzip/xz raises zlib and lzma errors here
        return False


def _detect_zip_package(path: Path) -> DetectionResult | None:
    try:
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            names = {info.filename.replace("\\", "/") for info in infos}

            def bounded_read(name: str) -> bytes:
                info = archive.getinfo(name)
                if info.file_size > MARKER_LIMIT:
                    return b""
                with archive.open(info) as marker:
                    return marker.read(MARKER_LIMIT + 1)[:MARKER_LIMIT]

            for profile in PACKAGE_PROFILES:
                if profile.matches(names, bounded_read):
                    return DetectionResult(
                        f"application/x-{profile.name}",
                        profile.group,
                        profile.extension,
                        DetectionMethod.PACKAGE_PROFILE,
                    )
    except Exception:  # noqa: BLE001 - the ZIP adapter reports the damage with a reason
        return None
    return None
