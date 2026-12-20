# Changelog

All notable changes to this project will be documented in this file.

## [1.3] - 2026-12-20

### Added

- Optional offline `--rename` for movie years, UHD and companion HD versions, and season and episode numbers (#47).
- Optional `--metadata` with French-first TMDB and TheTVDB lookup, embedded artwork and Apple-compatible tags without Subler (#48, #49).
- Localized audio labels for selected stereo, 5.1 and 7.1 tracks during encoding and subtitle remuxing (#50).
- Localized destination tracking, collision checks and review warnings. Failed tagging keeps the verified conversion (#51).
- A guide to obtaining provider access and saving credentials in a private configuration. The distributed template contains only empty provider fields.

## [1.2] - 2026-12-20

### Changed

- Resolve FFmpeg and FFprobe through CLI overrides, configuration and PATH, in that order (#45).
- Normalize French and English aliases, preserve VFQ policies and reject unsupported language settings (#44).
- Include failed stages and bounded FFmpeg diagnostics in reports and stop active encodes on interruption (#43).

### Fixed

- Preserve completed state, protect unknown destinations and rebuild missing files on resume (#38).
- Validate individual audio tracks and selected subtitles before atomically publishing converted media (#39, #40).
- Preserve SDR colors when selecting 10-bit HEVC and carry color tags on frames for FFmpeg 9 (#41).
- Keep both dry-run interfaces read-only and treat intentional Dolby Vision skips consistently (#42).
- Convert MP4/M4V `mov_text` subtitles in a fast remux stage after video/audio encoding, with an FFmpeg interleave guard, so sparse forced-subtitle gaps do not truncate audio streams (#37).

## [1.1] - 2026-07-26

### Added
- Automatic Dolby Vision Profile 5 conversion for streams with compatibility id 0 using FFmpeg `libplacebo=apply_dolbyvision=1` before HDR10 HEVC encoding.
- Runtime FFmpeg/libplacebo capability check with an actionable MoltenVK/Vulkan error before long Profile 5 conversions start.
- DOVI profile, compatibility id, and conversion-path fields in reports, logs, and dry-run output.

### Changed
- Default Dolby Vision Profile 5 handling now produces HDR10-signaled HEVC through the libplacebo path instead of treating the base layer as plain HDR10.
- Documentation now calls out the MoltenVK/Vulkan dependency required for Profile 5 conversion on macOS.
- App version is now `1.1`.

## [1.0] - 2026-07-09

### Added
- Rich-based live dashboard with batch progress, selected strategy, FPS, and speed.
- Dry-run recap table grouped by SDR, HDR, and Dolby Vision classification.
- Resume support through `mkv_curator.state.json`, skipping files already marked done.
- Per-profile VideoToolbox quality settings for SDR 1080p, SDR 4K, and HDR.
- Optional SDR debanding policy.
- VFQ policy controls for audio and subtitles.

### Changed
- TUI dashboard is the default output mode; use `--plain` or `[report] tui = false` for legacy terminal output.
- Per-file conversion is handled through `convert_one()` with progress callbacks.

### Fixed
- FFmpeg progress parsing now tolerates common spacing and `N/A` variations.
- MP4 chapter and metadata defaults avoid unwanted extra data streams.

## [0.8] - 2026-04-12

### Added
- Policy-based Dolby Vision handling with configurable `dovi_policy`.
- Rich terminal summary output.
- JSON and JSONL reporting for later reuse by other tools.
- State and JSONL log files for restart-safe processing.

### Changed
- Default Dolby Vision handling used `videotoolbox_10bit`.
- README was prepared for public GitHub publishing and Homebrew-friendly FFmpeg usage.
- Public config example used `ffmpeg` / `ffprobe` instead of a private local binary path.

### Fixed
- Default MP4 behavior dropped chapters and metadata to avoid the extra `bin_data` stream seen in earlier outputs.
