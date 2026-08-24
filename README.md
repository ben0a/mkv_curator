# mkv_curator

A pragmatic, **macOS-first** MKV-to-M4V batch conversion tool built around Apple's VideoToolbox. It curates your media library by ensuring **HEVC-only video output**, enforcing language-aware stream selection, and applying a predictable, policy-based approach for HDR and Dolby Vision titles.

## What it does

`mkv_curator` scans a single MKV file or an entire directory recursively. It curates video to HEVC, using hardware acceleration where possible, converts audio to AAC, converts text subtitles to Apple-compatible `mov_text`, and outputs clean `.m4v` files.

Main goals:
- **macOS / Apple Ecosystem Focus:** Built specifically to leverage macOS `hevc_videotoolbox` for lightning-fast encoding and target Apple-compatible M4V containers.
- **Opinionated Curation:** Automatically prefers French and English streams. Drops descriptive audio, VFQ (Quebec French), and bitmap subtitles (like PGS) that clutter or break MP4/M4V compatibility.
- **Smart HDR/DOVI Handling:** Applies a configurable policy for HDR and Dolby Vision rather than a one-size-fits-all approach.
- **Pragmatic Live Dashboard:** Real-time batch progress, technical strategy display, and live encoding metrics (FPS, speed).
- **Resilient Batch Processing:** State/log files track every file so you can safely interrupt and resume batch runs. Completed files are skipped on resume, and incomplete files are retried from the beginning.

## Current Video Policy

Default encoding policy in `v1.1`:

| Source type | Default action |
|---|---|
| SDR | `videotoolbox_8bit` |
| HDR without Dolby Vision | `videotoolbox_10bit` |
| HDR with Dolby Vision Profile 5, compatibility id 0 | `libplacebo` Dolby Vision reshaping -> `videotoolbox_10bit` |
| Other HDR with Dolby Vision | `videotoolbox_10bit` (Configurable to `libx265_10bit` or `skip`) |

Dolby Vision Profile 5 streams with compatibility id 0 do not contain a normal HDR10-compatible base layer. `mkv_curator` automatically applies FFmpeg `libplacebo=apply_dolbyvision=1` before encoding these files to HDR10-signaled HEVC. You can still set DOVI files to `skip` in the config if you prefer to review them manually.

## Quality Tuning for SDR

If you need better SDR quality while keeping 8-bit direct-play compatibility, you can tune VideoToolbox quality by profile:

- `vt_quality_sdr_1080p`
- `vt_quality_sdr_4k`
- `vt_quality_hdr`

All three fall back to `vt_quality` when omitted, so older configs remain valid.

Optional SDR debanding policy:

- `sdr_deband = "off"` (default): no filter, fastest and most compatible
- `sdr_deband = "auto"`: enables deband only for SDR 8-bit H.264 sources
- `sdr_deband = "on"`: always enable deband on SDR 8-bit path

Note: enabling deband adds a video filter, which can reduce hardware-accelerated throughput.

### Short-Sample Calibration Workflow

Use a short fixed segment to compare settings quickly before full-batch runs:

```bash
# 1) baseline dry-run to inspect planned policy
uv run mkv_curator.py --input "/path/to/movie.mkv" --dry-run --plain

# 2) encode ~10 minutes with profile A
ffmpeg -y -ss 00:20:00 -i "/path/to/movie.mkv" -t 00:10:00 -map 0:v:0 -an \
  -c:v hevc_videotoolbox -profile:v main -pix_fmt yuv420p -q:v 60 -tag:v hvc1 \
  -movflags +faststart "/tmp/sample_q60.m4v"

# 3) encode same segment with profile B
ffmpeg -y -ss 00:20:00 -i "/path/to/movie.mkv" -t 00:10:00 -map 0:v:0 -an \
  -c:v hevc_videotoolbox -profile:v main -pix_fmt yuv420p -q:v 75 -tag:v hvc1 \
  -movflags +faststart "/tmp/sample_q75.m4v"
```

Compare visible banding, output size, and speed, then set `vt_quality_sdr_1080p` accordingly.

## Requirements

This tool is designed specifically for **macOS**.

- **Python 3.11+** (using `uv` is recommended to run the script).
- **FFmpeg & FFprobe**: Must be installed with VideoToolbox support.
- **MoltenVK/Vulkan runtime**: Required only for Dolby Vision Profile 5 conversion via FFmpeg `libplacebo`.
- **Rich**: Handles terminal formatting (installed automatically via `uv`).

```bash
brew install ffmpeg
```

For Dolby Vision Profile 5 conversion on macOS, also install:

```bash
brew install vulkan-loader molten-vk vulkan-tools
```

To verify your FFmpeg supports the required hardware encoder, run:

```
ffmpeg -hide_banner -encoders | grep videotoolbox
```
(If you want to use the optional libx265_10bit fallback policy, ensure libx265 is also listed in your encoders).

To verify the Profile 5 conversion runtime, run:

```
vulkaninfo --summary
ffmpeg -hide_banner -f lavfi -i nullsrc=s=16x16:d=0.1 -vf libplacebo=format=yuv420p10le -frames:v 1 -f null -
```

## Installation

Clone the repository and set up your configuration:

```
git clone https://github.com/ben0a/mkv_curator.git
cd mkv_curator

# Recommended: setup the default config folder
mkdir -p ~/.config/mkv_curator
cp config.example.toml ~/.config/mkv_curator/config.toml
```
If you prefer not to use the default config location, pass a custom file using the --config flag.

## Quick start

Convert a single file:
```
uv run mkv_curator.py --input "/path/to/movie.mkv"
```

Dry-run a single file (shows planned FFmpeg commands without executing):
```
uv run mkv_curator.py --input "/path/to/movie.mkv" --dry-run
```

Convert a directory recursively:
```
uv run mkv_curator.py --input "/path/to/library" --recursive
```

Print the effective config:
```
uv run mkv_curator.py --input "/path/to/movie.mkv" --print-effective-config
```

Use legacy plain output (instead of the TUI):
```
uv run mkv_curator.py --input "/path/to/library" --recursive --plain
```

Resume a previous interrupted run:
```
uv run mkv_curator.py --input "/path/to/library" --recursive --resume
```

## Live Dashboard (Default)

By default, `mkv_curator` launches a clean, single-pane dashboard that focuses on the health of your conversion batch:

### Progress & Metrics
Displays real-time encoding information for the current file:
- **Batch Progress** — Current file number vs total queue.
- **Technical Strategy** — Source classification and chosen hardware encoder (e.g. `sdr_1080p -> videotoolbox_8bit`).
- **FPS** — Actual encoding frame rate.
- **Speed** — Encode multiplier vs. real-time (e.g., `15.4x`).

As each file completes, a clean success line is printed to your terminal history, providing a permanent record of the batch progress.

## Dry-Run Mode

When launched with `--dry-run`, `mkv_curator` performs a complete technical analysis of your input without modifying any files. This mode is the best way to verify your configuration before starting a long batch:

1. **Synchronous Analysis**: The script scans all files using `ffprobe` to determine the correct encoding strategy.
2. **Grouped Summary**: Totals are displayed at the top, grouped by classification (SDR, HDR, Dolby Vision).
3. **Detailed Recap Table**: A comprehensive table is rendered showing:
    - **File Name**
    - **Classification** (e.g. `hdr_4k_dovi`)
    - **Encoder** (e.g. `videotoolbox_10bit`)
    - **Quality Settings** (Effective `vt_quality` and profile)
    - **Notes** (DOVI/HDR detection, Profile 5 libplacebo conversion, debanding status, or skip reasons)

The resulting table is natively scrollable using your terminal's normal scrollback history.

## Interrupt & Resume

Long-running batches can be safely interrupted at any time using `Ctrl+C`. 

To pick up where you left off, simply run the same command with the `--resume` flag. The script will:
- Skip files that were successfully completed.
- Retry incomplete files from the beginning, overwriting any incomplete output.
- Continue with the rest of the queue.

## Stream Selection Rules (Default)

By default, `mkv_curator` is highly opinionated:
- **Audio**: Keeps only French and English. Drops descriptive audio and VFQ (Quebec) tracks. Converts to AAC (Stereo, with fallback to 5.1/7.1 if multichannel).
- **Subtitles**: Keeps only French and English text subtitles (SRT, ASS). Drops bitmap subtitles (PGS, VobSub) to avoid burn-in. Excludes SDH/HI unless enabled. When subtitles are converted to MP4/M4V `mov_text`, `mkv_curator` encodes video/audio first, then does a fast subtitle remux with FFmpeg `-max_interleave_delta 100000` to preserve curated stream metadata while avoiding sparse forced-subtitle gaps truncating audio streams.
- **Chapters**: MP4 chapters are dropped by default to prevent unwanted `bin_data` streams.

### VFQ Policy

For French content with regional labels, you can configure the VFQ policy:
- `vfq_policy = "exclude"` (default): strict exclusion.
- `vfq_policy = "allow"`: VFQ-labeled French tracks are accepted.
- `vfq_policy = "prefer_non_vfq"`: prefer clean French; fallback to VFQ only if needed.

If `keep_languages` contains `vfq`, the policy auto-upgrades to `prefer_non_vfq`. 
## Output & Reporting

A typical run generates:
- The converted .m4v video files.
- mkv_curator.state.json (tracks progress so you can resume interrupted runs).
- mkv_curator.log.jsonl (detailed event log).
- mkv_curator_report.json & mkv_curator_report.jsonl (final summary of the batch).

The JSON reports contain per-file metadata (source, output, detected class like hdr_4k_dovi, chosen policy, conversion status, output size, elapsed time, and warnings) making it easy to parse the results later with other tools.
