# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed

- Space AcoustID request starts to respect the public service's documented request rate when the scanner runs concurrent workers.
- Keep Whisper transcription dependencies optional instead of installing them in every base deployment.

### Fixed

- Review UI: non-ASCII credentials caused a 500 instead of a normal 401 (and a
  non-ASCII configured password could never log in).
- Review UI: refuse to run with the `CHANGE_ME` placeholder credentials from
  `secrets.env.example`; the installer now generates a random password and
  signing key instead.
- Scanner: a library of more than ~32,000 files made every scan cycle fail
  with "too many SQL variables"; queue lookups are now a single query, and a
  file that disappears mid-scan no longer aborts the cycle.
- Scanner: skip AcoustID results that carry no artist/title instead of letting
  them hide a usable later result.
- Approve/reject/delete/restore: cross-filesystem moves are staged under a
  hidden temporary name and renamed into place, so beets can no longer import
  a half-copied file.
- Staging names: artists/titles starting with `.` (e.g. ".38 Special") were
  staged as hidden paths that beets ignores; reserved SMB characters,
  trailing dots/spaces and over-long names are now handled.
- ETA in the scan bar was skewed by the browser's UTC offset.
- `/api/duplicates/<id>` returned 500 for rows without a file hash.
- `/api/approve-batch` validates its payload and no longer returns exception text.
- `migrate.py`: each migration and its version record are applied atomically,
  and the database is backed up before pending migrations run.
- Update script runs migrations as the service user.

### Added

- `MUSIC_INTAKE_ROOT` / `MUSIC_INTAKE_NAS` environment overrides (default to the
  production paths) so the app and tests can run against a scratch directory.
- Regression tests for auth/CSRF, filename safety, safe moves, migrations and
  scanner queries; GitHub Actions CI (tests, ruff, shellcheck); `.gitattributes`
  to keep line endings LF.

### Changed

- Delete confirmations now say files are moved to quarantine, not erased.
- Reduce the risk of AcoustID throttling during concurrent scans.
- Avoid installing the heavyweight `faster-whisper` dependency when the lyrics fallback is not needed.
