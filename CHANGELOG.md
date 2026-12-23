# Changelog

## [Unreleased]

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
- The TAR member limit stops the listing instead of being checked afterwards.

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
