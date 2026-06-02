# Changelog

All notable changes to this project will be documented in this file.

## [0.9] - 2026-05-25

### Added
- **Interactive TUI dashboard** via `textual` — real-time file queue, live encoding metrics (FPS, speed, bitrate), progress bar with ETA.
- **Pause / Resume** during conversion — pressing `Space` sends SIGSTOP/SIGCONT to FFmpeg, halting or resuming encoding mid-stream with no quality loss.
- **Auto-discovered files** — new `.mkv` files added to the source directory during a batch are automatically detected and queued.
- **Real FFmpeg progress parsing** — reads `frame=`, `fps=`, `speed=`, `bitrate=` from FFmpeg's stderr in real time and feeds it to the TUI.
- **Restart current file** — pressing `r` in the TUI deletes the partial output and re-encodes the current file.

### Changed
- **TUI is now the default output mode.** Use `--plain` or set `[report] tui = false` in config for the legacy inline print output.
- **Resume logic fully implemented.** State file is now read on `--resume`: done files are skipped, crashed files have their corrupt output deleted and re-encoded.
- Per-file processing extracted into reusable `convert_one()` function with progress callback support.

### Fixed
- **Crash recovery.** If FFmpeg crashes mid-conversion, the corrupt `.m4v` output is detected and deleted on resume instead of being silently skipped.

## [0.8] - 2026-04-12

### Added
- Policy-based Dolby Vision handling with configurable `dovi_policy`.
- Rich terminal summary output.
- JSON and JSONL reporting for later reuse by other tools.
- State and JSONL log files for restart-safe processing.

### Changed
- Default Dolby Vision handling now uses `videotoolbox_10bit`.
- README updated for public GitHub publishing and Homebrew-friendly FFmpeg usage.
- Public config example now uses `ffmpeg` / `ffprobe` instead of a private local binary path.

### Fixed
- Default MP4 behavior now drops chapters and metadata to avoid the extra `bin_data` stream seen in earlier outputs.
