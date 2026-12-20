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

Default encoding policy in `v1.3`

| Source type | Default action |
|---|---|
| SDR | `videotoolbox_8bit` |
| HDR without Dolby Vision | `videotoolbox_10bit` |
| HDR with Dolby Vision Profile 5, compatibility id 0 | `libplacebo` Dolby Vision reshaping -> `videotoolbox_10bit` |
| Other HDR with Dolby Vision | `videotoolbox_10bit` (Configurable to `libx265_10bit` or `skip`) |

Dolby Vision Profile 5 streams with compatibility id 0 do not contain a normal HDR10-compatible base layer. `mkv_curator` automatically applies FFmpeg `libplacebo=apply_dolbyvision=1` before encoding these files to HDR10-signaled HEVC. You can still set DOVI files to `skip` in the config if you prefer to review them manually.

Selecting a 10-bit encoder for SDR keeps SDR signaling. Missing SDR color fields default to BT.709. HDR10 uses BT.2020 and PQ.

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
- **Python packages**: uv installs Rich, GuessIt and Mutagen from the script header.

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

# Create a private copy without replacing an existing configuration
mkdir -p ~/.config/mkv_curator
if [ ! -e ~/.config/mkv_curator/config.toml ]; then
  cp config.example.toml ~/.config/mkv_curator/config.toml
fi
chmod 600 ~/.config/mkv_curator/config.toml
```

You can also pass a custom file with `--config`. The app checks `--ffmpeg-bin` and `--ffprobe-bin` first, then the matching `[paths]` settings, then `ffmpeg` and `ffprobe` on PATH. When upgrading, remove obsolete binary paths or replace them with working executables. Existing state files remain readable.

## Library naming and embedded metadata

Both options are off by default. Try a read-only preview first. It shows local names and defers all online lookups, so the final French titles can differ. [Set up a provider](#one-time-provider-setup) before your first conversion with `--metadata`.

```sh
uv run mkv_curator.py --input "/path/to/library" --recursive --rename --metadata --dry-run
uv run mkv_curator.py --input "/path/to/library" --recursive --rename --metadata
```

| Flags | Output |
|---|---|
| `--rename` | Clean filenames from the source name and video dimensions. Works offline. |
| `--metadata` | Keep the original stem. Look up catalog tags and artwork, and label selected tracks such as `Français · 5.1` and `English · Stereo`. |
| Both | Prefer the matched French title, then English, then the cleaned source title. |

Set `rename = true` or `metadata = true` under `[behavior]` to enable either option by default. Existing folders are preserved. For example, a release folder remains a release folder even when its output filename changes.

- `Example.Movie.2026.MULTi.1080p.WEB-DL.mkv` becomes `Example Movie (2026).m4v`. UHD movies get `4k`. A Full HD companion gets `1080p` if the UHD edition is in the batch or a matching `4k.m4v` exists beside the output. Existing files are never renamed.
- `Example.Show.2025.S02E04.2160p.mkv` becomes `Example Show 2025 S02E04.m4v`. Episode titles live in the tags. Multi-episode files keep all episode numbers and are flagged for manual metadata review.
- A batch that produces duplicate destination names in the same folder flags both files before encoding. Use the same flags and `--resume` to skip existing localized outputs, even offline.

### One-time provider setup

**Start with TMDB alone for both movies and episodes.** MKV Curator ships without credentials. Conversion, local renaming and dry runs need no provider account.

#### Get a TMDB read token

1. Sign in to [The Movie Database](https://www.themoviedb.org/) and open [Settings → API](https://www.themoviedb.org/settings/api).
2. If you have no API access yet, request it, accept the terms and complete the application for your use case.
3. On the API settings page, copy the **API Read Access Token**. The shorter v3 API key will not work here. Paste only the token into `tmdb_token` below. The script adds the Bearer prefix.

#### Optional TheTVDB access for episodes

TheTVDB issues v4 keys **per project**. A subscription PIN alone cannot authorize MKV Curator. If you are an individual user without an authorized project key, leave both TVDB fields empty. The script will use TMDB for episodes.

1. Developers can review [TheTVDB API access options](https://thetvdb.com/api-information) and apply for v4 access for their project.
2. Once approved, open [Dashboard → Account → API Keys](https://www.thetvdb.com/dashboard/account/apikey) and copy the authorized **v4 API key** into `tvdb_key`.
3. For a [subscriber-supported key](https://github.com/thetvdb/v4-api), sign in to TheTVDB and get your subscriber PIN from your account's Subscription page. Put it in `tvdb_pin`. Leave it blank for a key that does not require a PIN.

When configured, TheTVDB is tried first for episodes in aired order. TMDB is the fallback if available.

#### Save credentials privately

After [installation](#installation), open your own configuration in a local editor.

```sh
nano ~/.config/mkv_curator/config.toml
```

Find the existing `[providers]` section, or append it once if upgrading from an older version. Replace the empty strings only in your private copy. Keep the quotes and leave unused fields empty.

```toml
[providers]
tmdb_token = ""
tvdb_key = ""
tvdb_pin = ""
```

Keep the file outside the repository. Never put credentials in `config.example.toml`, source code, issues, screenshots or pull requests. If a credential is exposed, revoke it with the provider and replace it locally. You can also supply `TMDB_TOKEN`, `TVDB_API_KEY` and `TVDB_PIN` through the environment. Nonempty environment values override the corresponding TOML fields.

#### Check a real lookup

Use one identifiable MKV and a fresh output directory so an existing output does not cause a skip.

```sh
uv run mkv_curator.py --input "/path/to/movie.mkv" --output-dir "$HOME/Movies/Curator-test" --rename --metadata
```

Open `mkv_curator_report.json` in that output directory. Look for `"metadata_status": "tagged"`, the provider name and `"artwork": true`. If the status is `review`, check the warning. HTTP 401 or 403 usually means the credential or its permissions need attention. Neither `--dry-run` nor `--print-effective-config` authenticates with a provider.

The script runs without Subler. Catalog requests use the parsed title, year and episode identifiers. Media files are processed locally. Provider settings are excluded from effective configuration, state, logs and reports.

Movie and series matches require a unique normalized title and the source year when known. The script prefers French data and fills gaps from English. It embeds available titles, summaries, dates, genres, credits, ratings, show information and posters. `--metadata` overrides `map_metadata` to discard release tags. It labels the existing tracks without changing the configured track selection.

An uncertain match, missing token or service failure keeps the conversion and adds a review warning. If tagging or the second media check fails, the verified untagged file is published. Allow temporary space for a second copy. Reports include `metadata_status`, `provider`, `metadata_language` and `artwork` as applicable. Existing outputs are skipped, so a later run will not retag an existing file in place.

### Credits

This product uses the [TMDB API](https://www.themoviedb.org/) but is not endorsed or certified by TMDB. Metadata provided by [TheTVDB](https://thetvdb.com/). Follow each provider's terms for your use of data and images.

The project source remains MIT licensed. uv installs [GuessIt](https://github.com/guessit-io/guessit) (LGPL-3.0-or-later) and [Mutagen](https://github.com/quodlibet/mutagen) (GPL-2.0-or-later) separately. Their licenses apply to those packages. Review redistribution obligations before bundling dependencies.

## Quick start

Convert a single file:
```
uv run mkv_curator.py --input "/path/to/movie.mkv"
```

Preview a single file. Add `--plain` to see the planned FFmpeg commands.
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

Both dashboard and plain dry-runs leave output directories, state, logs and reports untouched. Add `--resume` to preview a retry. The plain preview uses `<temporary>` for the working directory that a real conversion creates.

1. **Synchronous analysis** uses `ffprobe` for files that need conversion.
2. **Grouped Summary**: Totals are displayed at the top, grouped by classification (SDR, HDR, Dolby Vision).
3. **Detailed Recap Table**: A comprehensive table is rendered showing:
    - **File Name**
    - **Classification** (e.g. `hdr_4k_dovi`)
    - **Encoder** (e.g. `videotoolbox_10bit`)
    - **Quality Settings** (Effective `vt_quality` and profile)
    - **Notes** (DOVI/HDR detection, Profile 5 libplacebo conversion, debanding status, or skip reasons)

The resulting table is natively scrollable using your terminal's normal scrollback history.

## Interrupt & Resume

Press `Ctrl+C` to stop the active encoder and exit with code 130. Rerun the same command with `--resume` to restart incomplete files from the beginning.

- Normal runs skip existing outputs without changing their saved completion status.
- Resume recreates missing files. It protects completed and untracked outputs and only replaces an existing file for a matching incomplete job. Version 1.2 also checks whether that file changed since the failed attempt. Older state records only identify the source, destination and job status.
- Encoding and subtitle remuxing use a temporary directory beside the destination. Allow space for both intermediate files when keeping subtitles. The final file replaces the destination only after verification.

The app checks for one video stream, the selected audio languages and channel counts, and the planned `mov_text` tracks. Each video and audio stream must have a positive duration. For source tracks over 60 seconds, a shortfall exceeding both 30 seconds and 5% fails validation. The source container duration is used when track timing is unavailable. A file with no selected audio is allowed with a warning.

## Stream Selection Rules (Default)

By default, `mkv_curator` is highly opinionated:
- **Audio**: Keeps only French and English. Drops descriptive audio and VFQ (Quebec) tracks. Converts to AAC (Stereo, with fallback to 5.1/7.1 if multichannel).
- **Subtitles**: Keeps only French and English text subtitles (SRT, ASS). Drops bitmap subtitles (PGS, VobSub) to avoid burn-in. Excludes SDH/HI unless enabled. When subtitles are converted to MP4/M4V `mov_text`, `mkv_curator` encodes video/audio first, then does a fast subtitle remux with FFmpeg `-max_interleave_delta 100000` to preserve curated stream metadata while avoiding sparse forced-subtitle gaps truncating audio streams.
- **Chapters**: MP4 chapters are dropped by default to prevent unwanted `bin_data` streams.

### Language settings

Use `keep_languages` in the audio and subtitle sections, or pass comma-separated values to `--keep-audio-langs` and `--keep-sub-langs`. The app accepts French (`fr`, `fre`, `fra`) and English (`en`, `eng`) regardless of case, removes duplicates and writes `fra` or `eng`. Unsupported settings exit with code 2 before conversion. Unselected source languages are ignored.

### VFQ Policy

For French content with regional labels, you can configure the VFQ policy:
- `vfq_policy = "exclude"` (default): strict exclusion.
- `vfq_policy = "allow"`: VFQ-labeled French tracks are accepted.
- `vfq_policy = "prefer_non_vfq"`: prefer clean French; fallback to VFQ only if needed.

The `vfq` alias selects French and changes the default exclusion to `prefer_non_vfq`. An explicit `allow` remains in effect.

## Output & Reporting

A typical run generates:
- The converted .m4v video files.
- mkv_curator.state.json (tracks progress so you can resume interrupted runs).
- mkv_curator.log.jsonl (detailed event log).
- mkv_curator_report.json & mkv_curator_report.jsonl (final summary of the batch).

The JSON reports contain per-file metadata (source, output, detected class like hdr_4k_dovi, chosen policy, conversion status, output size, elapsed time, and warnings) making it easy to parse the results later with other tools.

Failure reports include the stage and a bounded tail of FFmpeg diagnostics. Intentional skips succeed. Conversion or probe failures exit with code 1.

## Testing

Run the fast tests in `tests/` from the repository root with Python 3.11 or newer and uv.

```sh
uv run --no-project --with 'rich>=13.9.0' --with 'guessit>=4.5.5,<5' --with 'mutagen>=1.48.1,<2' python -m unittest
```

The optional macOS checks generate disposable media and exercise VideoToolbox, x265, sparse subtitles, failed remuxes, Ctrl+C and the libplacebo runtime. They need FFmpeg with libx264, libx265 and libplacebo, FFprobe, MoltenVK and `pgrep`. They do not measure the visual fidelity of Dolby Vision footage. Catalog responses in tests are simulated. Tests generate real tagged files, check embedded posters, and compare decoded frames and audio before and after tagging.

```sh
uv run --no-project --with 'rich>=13.9.0' --with 'guessit>=4.5.5,<5' --with 'mutagen>=1.48.1,<2' python -m unittest -v tests.media_checks
```
