# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [2.1.0] - 2026-10-21

### Added
- **Multi-Tenant Path-Hashing**: 6-character directory hash (`[basename].[hash].T[tier].[ts].bak`)
  prevents vault collisions between identical filenames across different project trees.
- **Explicit Restore Verification**: Restore confirmation dialog displaying full source backup and
  target path details before overwriting files.

### Fixed
- **Immutable Backup IDs**: Frozen catalog IDs prevent index shifting when new writes arrive while
  inspecting or restoring revisions.
- **Isolated Per-Directory Tier Pruning**: Cascade rotation strictly isolated by directory and path
  hash so identically named files in separate projects never prune each other.
- **ANSI-Decoupled Column Alignment**: Stripped ANSI escape sequences from width calculations for
  pixel-perfect terminal table alignment.
- **Strict SemVer Update Check**: Update banner only triggers when the remote PyPI release is
  strictly newer than the installed local version.

## [2.0.1] - 2026-10-21

### Added
- **Interactive Live-Filter Explorer (TUI)**: As-you-type wildcard and full-text content search
  with ergonomic 2-line status prompt and automatic terminal height detection.
- **Direct Nano Viewer**: Read-only revision inspection via `sentinel nano <ID>` and `view <ID>`.
- **Tiered Retention & Diff Twins**: Scaled retention (14d / 60d / 365d) and 1:1 `.diff` lifecycle.
- **Self-Healing Lifecycle**: Ghost-entry catalog cleanup, orphan daemon reaper, marker migration
  assistant, and `sentinel whatsnew` patch inspector.

## [1.0.2] - 2026-10-21

### Added
- **Decade-Tier Cascade Buffers**: Geometric progression (3 * 10^(k-1) seconds) scaling up to
  Tier 128.
- **Hierarchical Tier-Range Markers**: Marker syntax `<max_size_mb> [start_tier] [end_tier]`
  (e.g. `5 3 6`).
- **Deepest-Marker Override**: Nested subdirectories can override parent policies using
  longest-prefix resolution.
- **Enhanced CLI**: `sentinel init [MB] [start_tier] [end_tier]` and tier tag filtering
  (`sentinel T6`).

## [1.0.1] - 2026-10-16

### Added
- **Full-History Display**: Removed artificial 30-entry cutoff; shows complete history with
  terminal scroll support.
- **Autonomous Legacy Reindex**: Automatically indexes existing `.bak` files on daemon startup.
- **Search Filtering**: Filter revisions by filename or tier tag (`sentinel <term>`).
- **SPDX Metadata**: Formalized CC-BY-SA-3.0 licensing in source headers.

## [1.0.0] - 2026-10-16

### Added
- **Initial Release**: Kernel-level inotify file revision daemon using raw `libc.so.6` bindings
  via Python `ctypes`.
- **Decentralized Marker Control**: Autonomous discovery via `sentinel_marker` files.
- **Dynamic Size Ceiling**: Self-pruning vault ejection for files exceeding threshold.
- **Loop-Coupled Restores**: Safe 1-command rollback preserving the overwritten state.
- **Automated 4-Tier Hygiene**: Version capping, 14-day pruning, 30-day log expiration, and
  500 MB hard ceiling.
