# Changelog

## [1.1.0] (2026-12-25)

### Changed

- Use a new destination after updating. A destination of an earlier version is refused
  with `source_fingerprint changed`, also when the source is the same.
- Some runs that ended with exit code 0 although content was missing now end with 1.

### Fixed

- Content no longer disappears from a result reported as complete: files that
  start with zero bytes, letters with `Date:`/`Subject:` lines, body-only mail and
  archives without files are published as they are; damaged, truncated or
  concatenated TARs and bad gzip/bzip2/xz/zstd streams make the result partial
  and keep the original. Multi-frame zstd TARs are read completely.
- A body-only message is kept as `message.eml` when other messages in the same
  mailbox have attachments.
- One damaged archive, deeply nested mail or unusual JSON file no longer aborts
  the run. The file is kept with the new reason `processing_error` where no more
  specific reason applies. A full disk is reported as fatal, not as a corrupt archive.
- HEIC, AVIF, M4A, MOV, CR3 and TIFF-based RAW files keep their type and extension.
- `8bit` and `binary` mail attachments keep their exact line endings.
- The TAR member limit stops the listing instead of being checked afterwards, and
  the expansion limit applies to compressed TARs.
- A changed source is always recognised, so an old result is never reused for it.
- `report.txt` and `manifest.jsonl` from elsewhere, or edited by you, are never
  replaced. The logfile cannot be placed in the source or the destination.
- A ZIP that starts with another ZIP, or has a folder entry with contents, makes the
  result partial.
- Attached messages keep their original bytes; those sent as base64 or
  quoted-printable are decoded, with their own attachments.
- A damaged file with the bytes of another file still makes the result partial.
- A file and a folder of the same name are both published.
- A drive without hard links, such as exFAT, is reported before the run.
- Finish normally when a Windows console cannot show a character of the output.

## [1.0.2] (2026-11-03)

### Fixed

- Refresh pinned dependencies and portable dependency auditing.
- Correct release asset validation for hidden build metadata and clarify native installation routes.

## [1.0.1] (2026-10-17)

### Security

- Source reads are confined to the inspected source tree: fingerprinting,
  ingestion and mailbox parsing refuse a file or ancestor replaced by a link
  after the scan (POSIX `O_NOFOLLOW` walk; Windows handle identity and final
  path, failing closed when the final path cannot be resolved).

### Fixed

- A rejected invocation no longer creates the default logfile beside a
  mistyped destination.

### Removed

- Retired PyInstaller, portable-ZIP, WinGet and semantic-release tooling;
  releases ship exactly one wheel and one sdist.

## [1.0.0] (2026-10-02)

Initial Fileworks baseline, preserving the reviewed working implementation.
Generated AI-first. Earlier beta history is retained in private recovery archives.
