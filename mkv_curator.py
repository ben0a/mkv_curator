#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["rich>=13.9.0"]
# ///

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

APP_NAME = "mkv_curator"
APP_VERSION = "1.1"
DEFAULT_CONFIG_PATH = Path.home() / ".config" / APP_NAME / "config.toml"
TEXT_SUB_CODECS = {"subrip", "srt", "ass", "ssa", "webvtt", "text", "mov_text"}
BITMAP_SUB_CODECS = {"hdmv_pgs_subtitle", "pgs", "dvd_subtitle", "xsub", "dvb_subtitle"}
MOV_TEXT_MAX_INTERLEAVE_DELTA_US = "100000"
INTERRUPTED = False
CURRENT_SRC: Optional[str] = None
CURRENT_DST: Optional[str] = None
CURRENT_PROC: Optional[subprocess.Popen] = None
CURRENT_STATE_PATH: Optional[Path] = None
CURRENT_LOG_PATH: Optional[Path] = None
LIBPLACEBO_CHECK_RESULT: Optional[bool] = None
LIBPLACEBO_CHECK_ERROR: Optional[str] = None
DOVI_PROFILE5_CONVERSION = "libplacebo_apply_dolbyvision"
DOVI_PROFILE5_FILTER = "libplacebo=apply_dolbyvision=1:colorspace=bt2020nc:color_primaries=bt2020:color_trc=smpte2084:range=tv:format=p010le"

# Tolerant token regexes to parse FFmpeg progress lines from stderr.
# FFmpeg output varies across encoders/builds (spacing, N/A values, kB units),
# so we parse fields independently instead of matching a strict full-line pattern.
FF_FRAME_RE = re.compile(r"\bframe=\s*(\d+)")
FF_FPS_RE = re.compile(r"\bfps=\s*([\d.]+)")
FF_SIZE_RE = re.compile(r"\bsize=\s*(\d+)\s*kB\b")
FF_TIME_RE = re.compile(r"\btime=\s*(\d+:\d+:\d+\.\d+)")
FF_BITRATE_RE = re.compile(r"\bbitrate=\s*([\d.]+)\s*kbits/s\b")
FF_SPEED_RE = re.compile(r"\bspeed=\s*([\d.]+)\s*x\b")

# Progress data passed to callbacks
class ConversionProgress:
    def __init__(self):
        self.frame = 0
        self.fps = 0.0
        self.speed = 1.0
        self.size_kib = 0.0
        self.time_str = "0:00:00.0"
        self.bitrate_kbps = 0.0

# File status in the processing queue
class FileState:
    PENDING = "pending"
    QUEUED = "queued"
    RUNNING = "running"
    PAUSED = "paused"
    DONE = "done"
    SKIPPED_EXISTS = "skipped_exists"
    SKIPPED_DOVI = "skipped_dovi_policy"
    FAILED = "failed"

try:
    import tomllib
except Exception:
    tomllib = None

from rich.console import Console
from rich.table import Table
from rich.panel import Panel
from rich.live import Live
from rich.progress import ProgressBar, Progress, SpinnerColumn, TextColumn, BarColumn, TaskProgressColumn, TimeRemainingColumn
from rich.text import Text
from rich.layout import Layout


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def norm(v: Optional[str]) -> str:
    return (v or "").strip().lower()


def as_bool(v: Any, default: bool = False) -> bool:
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        return norm(v) in {"1", "true", "yes", "on"}
    return bool(v)


def as_list(v: Any, default: Optional[List[str]] = None) -> List[str]:
    if v is None:
        return list(default or [])
    if isinstance(v, list):
        return [str(x) for x in v]
    if isinstance(v, str):
        return [x.strip() for x in v.split(",") if x.strip()]
    return list(default or [])


def load_toml(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    if tomllib is None:
        raise RuntimeError("Python tomllib unavailable; use Python 3.11+")
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"Error reading config file {path}: {e}", file=sys.stderr)
        raise SystemExit(2)


def cfg_get(cfg: Dict[str, Any], section: str, key: str, default: Any = None) -> Any:
    return (cfg.get(section, {}) or {}).get(key, default)


def tags_of(stream: Dict[str, Any]) -> Dict[str, str]:
    return stream.get("tags", {}) or {}


def disp_of(stream: Dict[str, Any]) -> Dict[str, Any]:
    return stream.get("disposition", {}) or {}


def title_blob(stream: Dict[str, Any]) -> str:
    tags = tags_of(stream)
    return " ".join(filter(None, [tags.get("title", ""), tags.get("language", ""), tags.get("handler_name", ""), tags.get("HANDLER_NAME", "")]))


def is_default(stream: Dict[str, Any]) -> bool:
    return int(disp_of(stream).get("default", 0) or 0) == 1


def is_forced(stream: Dict[str, Any]) -> bool:
    return int(disp_of(stream).get("forced", 0) or 0) == 1 or "forced" in norm(title_blob(stream))


def is_hi(stream: Dict[str, Any]) -> bool:
    return any(x in norm(title_blob(stream)) for x in ["sdh", "hearing impaired", "malentendant"])


def is_french(stream: Dict[str, Any]) -> bool:
    lang = norm(tags_of(stream).get("language"))
    txt = norm(title_blob(stream))
    return lang in {"fra", "fre", "fr"} or any(x in txt for x in ["french", "français", "francais", "vff", "vfi"])


def is_english(stream: Dict[str, Any]) -> bool:
    lang = norm(tags_of(stream).get("language"))
    txt = norm(title_blob(stream))
    return lang in {"eng", "en"} or any(x in txt for x in ["english", "original", "vo"])


def stream_lang_code(stream: Dict[str, Any]) -> Optional[str]:
    if is_french(stream):
        return "fra"
    if is_english(stream):
        return "eng"
    lang = norm(tags_of(stream).get("language"))
    return lang or None


def allowed_lang(stream: Dict[str, Any], keep_langs: List[str]) -> bool:
    code = stream_lang_code(stream)
    if code is None:
        return False
    keep = {norm(x) for x in keep_langs}
    aliases = {"fra": {"fra", "fre", "fr"}, "eng": {"eng", "en"}}
    for preferred, vals in aliases.items():
        if preferred in keep and code in vals:
            return True
    return code in keep


def is_descriptive(stream: Dict[str, Any]) -> bool:
    txt = norm(title_blob(stream))
    title = norm(tags_of(stream).get("title"))
    return title in {"ad", "vf ad", "vff ad"} or any(x in txt for x in ["visual impaired", "visually impaired", "descriptive", "audio description", "description audio"])


def is_vfq(stream: Dict[str, Any]) -> bool:
    return any(x in norm(title_blob(stream)) for x in ["vfq", "québec", "quebec", "fr-ca", "canadian french"])


def sanitize_vfq_policy(v: Any) -> str:
    policy = norm(str(v or "exclude"))
    if policy not in {"exclude", "allow", "prefer_non_vfq"}:
        return "exclude"
    return policy


def is_text_subtitle(stream: Dict[str, Any]) -> bool:
    return norm(stream.get("codec_name")) in TEXT_SUB_CODECS


def is_bitmap_subtitle(stream: Dict[str, Any]) -> bool:
    return norm(stream.get("codec_name")) in BITMAP_SUB_CODECS


def ffprobe_json(ffprobe_bin: str, path: Path) -> Dict[str, Any]:
    cmd = [ffprobe_bin, "-v", "error", "-print_format", "json", "-show_streams", "-show_chapters", "-show_format", str(path)]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or f"ffprobe failed for {path}")
    return json.loads(res.stdout)


def find_files(inp: Path, recursive: bool) -> List[Path]:
    if inp.is_file():
        return [inp]
    pattern = "**/*.mkv" if recursive else "*.mkv"
    return sorted(inp.glob(pattern))


def has_dovi(stream: Dict[str, Any]) -> bool:
    for sd in stream.get("side_data_list", []) or []:
        if isinstance(sd, dict) and norm(sd.get("side_data_type")) == "dovi configuration record":
            return True
    return False


def dovi_config(stream: Dict[str, Any]) -> Dict[str, Any]:
    for sd in stream.get("side_data_list", []) or []:
        if isinstance(sd, dict) and norm(sd.get("side_data_type")) == "dovi configuration record":
            return sd
    return {}


def dovi_profile(stream: Dict[str, Any]) -> Optional[int]:
    cfg = dovi_config(stream)
    value = cfg.get("dv_profile")
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def dovi_compatibility_id(stream: Dict[str, Any]) -> Optional[int]:
    cfg = dovi_config(stream)
    value = cfg.get("dv_bl_signal_compatibility_id")
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def is_profile5_dovi_without_hdr10_base(stream: Dict[str, Any]) -> bool:
    return dovi_profile(stream) == 5 and dovi_compatibility_id(stream) == 0


def is_hdr_video(stream: Dict[str, Any]) -> bool:
    cp = norm(stream.get("color_primaries"))
    ct = norm(stream.get("color_transfer"))
    cs = norm(stream.get("color_space")) or norm(stream.get("colorspace"))
    pf = norm(stream.get("pix_fmt"))
    return cp == "bt2020" or ct in {"smpte2084", "arib-std-b67"} or cs.startswith("bt2020") or ("10" in pf and has_dovi(stream))


def is_4k_like(stream: Dict[str, Any]) -> bool:
    return int(stream.get("width", 0) or 0) >= 3000


def classify_source(stream: Dict[str, Any]) -> str:
    hdr = is_hdr_video(stream)
    dovi = has_dovi(stream)
    uhd = is_4k_like(stream)
    if not hdr:
        return "sdr_4k" if uhd else "sdr_1080p"
    if dovi:
        return "hdr_4k_dovi" if uhd else "hdr_hd_dovi"
    return "hdr_4k" if uhd else "hdr_hd"


def decide_video_pipeline(stream: Dict[str, Any], eff: Dict[str, Any]) -> Dict[str, Any]:
    classification = classify_source(stream)
    force = eff.get("force_encoder")
    if force:
        video_mode = "hdr_keep" if "10bit" in force else "sdr_direct"
        return {"classification": classification, "encoder_key": force, "video_mode": video_mode, "reason": "forced encoder override"}
    if classification in {"sdr_1080p", "sdr_4k"}:
        return {"classification": classification, "encoder_key": eff["sdr_encoder"], "video_mode": "sdr_direct", "reason": "SDR source -> SDR HEVC"}
    if classification in {"hdr_4k_dovi", "hdr_hd_dovi"}:
        return {"classification": classification, "encoder_key": eff["dovi_policy"], "video_mode": "hdr_keep", "reason": f"HDR+DOVI source -> {eff['dovi_policy']} policy"}
    return {"classification": classification, "encoder_key": eff["hdr_encoder"], "video_mode": "hdr_keep", "reason": "HDR source without DOVI -> configured HDR path"}


def select_audio(cands: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not cands:
        return None
    def score(s: Dict[str, Any]):
        codec = norm(s.get("codec_name"))
        codec_rank = {"truehd": 6, "eac3": 5, "dts": 4, "ac3": 3, "aac": 2}.get(codec, 0)
        ch = int(s.get("channels", 0) or 0)
        return (is_default(s), ch, codec_rank, -int(s.get("index", 0)))
    return sorted(cands, key=score, reverse=True)[0]


def select_subs(cands: List[Dict[str, Any]], subtitle_mode: str, allow_sdh_fallback: bool) -> List[Dict[str, Any]]:
    if subtitle_mode == "none":
        return []
    forced = [s for s in cands if is_forced(s)]
    regular = [s for s in cands if not is_forced(s) and not is_hi(s)]
    hi = [s for s in cands if is_hi(s)]
    out = []
    if forced:
        out.append(sorted(forced, key=lambda s: (is_default(s), -int(s.get("index", 0))), reverse=True)[0])
    if subtitle_mode == "forced_only":
        return out
    if regular:
        out.append(sorted(regular, key=lambda s: (is_default(s), -int(s.get("index", 0))), reverse=True)[0])
    elif allow_sdh_fallback and hi:
        out.append(sorted(hi, key=lambda s: (is_default(s), -int(s.get("index", 0))), reverse=True)[0])
    seen = set(); uniq = []
    for s in out:
        if s["index"] not in seen:
            uniq.append(s); seen.add(s["index"])
    return uniq


def build_plan(meta: Dict[str, Any], eff: Dict[str, Any]) -> Dict[str, Any]:
    streams = meta.get("streams", [])
    videos = [s for s in streams if s.get("codec_type") == "video"]
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    subs = [s for s in streams if s.get("codec_type") == "subtitle"]
    if not videos:
        raise RuntimeError("No video stream found")
    video = videos[0]
    pipeline = decide_video_pipeline(video, eff)

    excluded_subs = []
    kept_sub_candidates = []
    for s in subs:
        if is_bitmap_subtitle(s):
            excluded_subs.append((s, "bitmap subtitle not compatible with MP4/M4V; dropping instead of burning"))
            continue
        if not is_text_subtitle(s):
            excluded_subs.append((s, "unsupported subtitle codec for mov_text conversion"))
            continue
        kept_sub_candidates.append(s)

    audio_vfq_policy = eff.get("audio_vfq_policy", "exclude")
    sub_vfq_policy = eff.get("sub_vfq_policy", "exclude")

    fr_audio_all = [s for s in audios if allowed_lang(s, eff["keep_audio_langs"]) and stream_lang_code(s) == "fra" and not is_descriptive(s)]
    if audio_vfq_policy == "exclude":
        fr_audio = [s for s in fr_audio_all if not is_vfq(s)]
    elif audio_vfq_policy == "prefer_non_vfq":
        non_vfq = [s for s in fr_audio_all if not is_vfq(s)]
        fr_audio = non_vfq if non_vfq else fr_audio_all
    else:
        fr_audio = fr_audio_all
    en_audio = [s for s in audios if allowed_lang(s, eff["keep_audio_langs"]) and stream_lang_code(s) == "eng" and not is_descriptive(s) and not is_vfq(s)]
    rejected_audio = []
    for s in audios:
        if is_descriptive(s):
            rejected_audio.append((s, "descriptive audio excluded"))
        elif is_vfq(s) and audio_vfq_policy == "exclude":
            rejected_audio.append((s, "VFQ/Quebec track excluded"))
        elif not allowed_lang(s, eff["keep_audio_langs"]):
            rejected_audio.append((s, "language not allowed"))

    fr_sub_all = [s for s in kept_sub_candidates if allowed_lang(s, eff["keep_sub_langs"]) and stream_lang_code(s) == "fra"]
    if sub_vfq_policy == "exclude":
        fr_sub_candidates = [s for s in fr_sub_all if not is_vfq(s)]
    elif sub_vfq_policy == "prefer_non_vfq":
        non_vfq = [s for s in fr_sub_all if not is_vfq(s)]
        fr_sub_candidates = non_vfq if non_vfq else fr_sub_all
    else:
        fr_sub_candidates = fr_sub_all
    en_sub_candidates = [s for s in kept_sub_candidates if allowed_lang(s, eff["keep_sub_langs"]) and stream_lang_code(s) == "eng" and not is_vfq(s)]
    for s in kept_sub_candidates:
        if is_vfq(s) and sub_vfq_policy == "exclude":
            excluded_subs.append((s, "VFQ/Quebec subtitle excluded"))
        elif not allowed_lang(s, eff["keep_sub_langs"]):
            excluded_subs.append((s, "subtitle language not allowed"))
        elif is_hi(s) and not eff["allow_sdh_fallback"]:
            excluded_subs.append((s, "SDH/HI subtitle excluded by default"))

    if not eff["allow_sdh_fallback"]:
        fr_sub_candidates = [s for s in fr_sub_candidates if not is_hi(s)]
        en_sub_candidates = [s for s in en_sub_candidates if not is_hi(s)]

    dovi_prof = dovi_profile(video)
    dovi_compat = dovi_compatibility_id(video)
    dovi_conversion = None
    decision_reason = pipeline["reason"]
    if is_profile5_dovi_without_hdr10_base(video) and pipeline["encoder_key"] != "skip":
        dovi_conversion = DOVI_PROFILE5_CONVERSION
        decision_reason = f"{decision_reason}; Profile 5 DOVI base reshaped with libplacebo"

    return {
        "video": video,
        "video_mode": pipeline["video_mode"],
        "classification": pipeline["classification"],
        "encoder_key": pipeline["encoder_key"],
        "decision_reason": decision_reason,
        "has_dovi": has_dovi(video),
        "dovi_profile": dovi_prof,
        "dovi_compatibility_id": dovi_compat,
        "dovi_conversion": dovi_conversion,
        "is_hdr": is_hdr_video(video),
        "is_4k": is_4k_like(video),
        "audio": {"fra": select_audio(fr_audio), "eng": select_audio(en_audio)},
        "subs": {"fra": select_subs(fr_sub_candidates, eff["subtitle_mode"], eff["allow_sdh_fallback"]), "eng": select_subs(en_sub_candidates, eff["subtitle_mode"], eff["allow_sdh_fallback"])},
        "excluded_audio": rejected_audio,
        "excluded_subs": excluded_subs,
        "audio_vfq_policy": audio_vfq_policy,
        "sub_vfq_policy": sub_vfq_policy,
    }


def audio_title(lang: str, stereo: bool, ch: int) -> str:
    base = "French" if lang == "fra" else "English"
    return f"{base} Stereo" if stereo else f"{base} {ch}ch"


def sub_title(lang: str, forced: bool, hi: bool) -> str:
    base = "French" if lang == "fra" else "English"
    if forced:
        return f"{base} Forced"
    if hi:
        return f"{base} SDH"
    return f"{base} Full"


def output_root_for(inp: Path, output_dir: Optional[Path]) -> Path:
    return output_dir if output_dir is not None else (inp.parent if inp.is_file() else inp)


def output_path_for(src: Path, input_root: Path, output_dir: Optional[Path]) -> Path:
    if output_dir is None:
        return src.with_suffix(".m4v")
    if input_root.is_file():
        return output_dir / f"{src.stem}.m4v"
    rel_parent = src.parent.relative_to(input_root)
    return output_dir / rel_parent / f"{src.stem}.m4v"


def state_file(root: Path) -> Path:
    return root / f"{APP_NAME}.state.json"


def log_file(root: Path) -> Path:
    return root / f"{APP_NAME}.log.jsonl"


def report_json_file(root: Path, filename: str) -> Path:
    return root / filename


def read_state(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {"app": APP_NAME, "version": APP_VERSION, "updated_at": now_iso(), "files": {}}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(state, dict) or not isinstance(state.get("files"), dict):
            raise ValueError("invalid state")
        if not all(isinstance(entry, dict) for entry in state["files"].values()):
            raise ValueError("invalid file state")
        return state
    except (ValueError, OSError):
        print(f"Warning: could not read state file {path}; starting fresh", file=sys.stderr)
        return {"app": APP_NAME, "version": APP_VERSION, "updated_at": now_iso(), "files": {}}


def write_state(path: Path, state: Dict[str, Any]) -> None:
    state["updated_at"] = now_iso()
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as tmp:
        pending = Path(tmp.name)
        try:
            json.dump(state, tmp, indent=2, ensure_ascii=False)
            tmp.close()
            os.replace(pending, path)
        finally:
            pending.unlink(missing_ok=True)


def skip_existing(src: Path, dst: Path, resume: bool, previous: dict) -> bool:
    if dst.is_symlink():
        return True
    if not dst.exists():
        return False
    entry = previous.get(str(src), {})
    retryable = {FileState.RUNNING, FileState.PAUSED, FileState.FAILED, "interrupted"}
    return not (resume and entry.get("dst") == str(dst) and entry.get("status") in retryable
                and entry.get("retry_existing", True) and dst.is_file() and not dst.samefile(src))


def append_log(path: Path, event: Dict[str, Any]) -> None:
    event = dict(event); event["ts"] = now_iso()
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")


def update_file_state(path: Path, src: Path, dst: Path, status: str, extra: Optional[Dict[str, Any]] = None) -> None:
    state = read_state(path)
    key = str(src)
    entry = {"src": key, "dst": str(dst), "status": status, "updated_at": now_iso()}
    if extra:
        entry.update(extra)
    state["files"][key] = entry
    write_state(path, state)


def needs_libplacebo_dovi_conversion(plan: Dict[str, Any]) -> bool:
    return plan.get("dovi_conversion") == DOVI_PROFILE5_CONVERSION


def ensure_libplacebo_available(ffmpeg_bin: str) -> None:
    global LIBPLACEBO_CHECK_RESULT, LIBPLACEBO_CHECK_ERROR
    if LIBPLACEBO_CHECK_RESULT is True:
        return
    if LIBPLACEBO_CHECK_RESULT is False:
        raise RuntimeError(LIBPLACEBO_CHECK_ERROR or "FFmpeg libplacebo capability check failed")

    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-f",
        "lavfi",
        "-i",
        "nullsrc=s=16x16:d=0.1",
        "-vf",
        "libplacebo=format=yuv420p10le",
        "-frames:v",
        "1",
        "-f",
        "null",
        "-",
    ]
    res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    if res.returncode == 0:
        LIBPLACEBO_CHECK_RESULT = True
        LIBPLACEBO_CHECK_ERROR = None
        return

    detail = (res.stderr or "").strip()
    LIBPLACEBO_CHECK_RESULT = False
    LIBPLACEBO_CHECK_ERROR = (
        "Profile 5 Dolby Vision conversion requires FFmpeg libplacebo with a working "
        "Vulkan/MoltenVK runtime. Install/repair vulkan-loader, molten-vk, and vulkan-tools, "
        "then verify `vulkaninfo --summary` and FFmpeg libplacebo. "
        f"FFmpeg check failed: {detail}"
    )
    raise RuntimeError(LIBPLACEBO_CHECK_ERROR)


def build_video_args(plan: Dict[str, Any], eff: Dict[str, Any]) -> List[str]:
    encoder = plan["encoder_key"]
    vt_quality = plan.get("vt_quality", eff["vt_quality"])
    if encoder == "skip":
        raise RuntimeError("skip encoder should not build video args")
    if encoder == "videotoolbox_8bit":
        return ["-c:v", "hevc_videotoolbox", "-profile:v", "main", "-pix_fmt", "yuv420p", "-tag:v", "hvc1", "-allow_sw", "1", "-q:v", str(vt_quality), "-movflags", "+faststart", "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"]
    if encoder == "videotoolbox_10bit":
        return ["-c:v", "hevc_videotoolbox", "-profile:v", "main10", "-pix_fmt", "p010le", "-tag:v", "hvc1", "-allow_sw", "1", "-q:v", str(vt_quality), "-movflags", "+faststart", "-color_primaries", "bt2020", "-color_trc", "smpte2084", "-colorspace", "bt2020nc"]
    if encoder == "libx265_10bit":
        params = "repeat-headers=1:hdr10=1:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc"
        return ["-c:v", "libx265", "-preset", eff["x265_preset"], "-crf", str(eff["x265_crf_hdr"]), "-pix_fmt", "yuv420p10le", "-tag:v", "hvc1", "-movflags", "+faststart", "-x265-params", params, "-color_primaries", "bt2020", "-color_trc", "smpte2084", "-colorspace", "bt2020nc"]
    raise RuntimeError(f"Unknown encoder key: {encoder}")


def build_video_filter_args(plan: Dict[str, Any]) -> List[str]:
    filters = []
    if needs_libplacebo_dovi_conversion(plan):
        filters.append(DOVI_PROFILE5_FILTER)
    if plan.get("apply_sdr_deband"):
        filters.append("deband=1thr=0.02:2thr=0.02:3thr=0.02:range=16")
    if not filters:
        return []
    return ["-vf", ",".join(filters)]


def has_output_subtitles(plan: Dict[str, Any]) -> bool:
    return any(plan["subs"][lang] for lang in ["fra", "eng"])


def append_audio_metadata_args(cmd: List[str], plan: Dict[str, Any], eff: Dict[str, Any]) -> None:
    out_a = 0
    for lang in ["fra", "eng"]:
        s = plan["audio"][lang]
        if not s:
            continue
        ch = int(s.get("channels", 0) or 0)
        cmd += [
            f"-metadata:s:a:{out_a}", f"language={lang}",
            f"-metadata:s:a:{out_a}", f"title={audio_title(lang, True, 2)}",
            f"-disposition:a:{out_a}", "default" if out_a == 0 else "0",
        ]
        out_a += 1
        if eff["audio_mode"] == "stereo_plus_multichannel" and ch >= 6:
            out_ch = "8" if ch >= 8 else "6"
            cmd += [
                f"-metadata:s:a:{out_a}", f"language={lang}",
                f"-metadata:s:a:{out_a}", f"title={audio_title(lang, False, int(out_ch))}",
                f"-disposition:a:{out_a}", "0",
            ]
            out_a += 1


def build_cmd(ffmpeg_bin: str, src: Path, dst: Path, plan: Dict[str, Any], audio_codec: str, eff: Dict[str, Any],
              include_subtitles: bool = True) -> List[str]:
    has_mov_text_subtitles = include_subtitles and has_output_subtitles(plan)
    cmd = [ffmpeg_bin, "-y", "-i", str(src)]
    if has_mov_text_subtitles:
        cmd += ["-max_interleave_delta", MOV_TEXT_MAX_INTERLEAVE_DELTA_US]
    cmd += ["-map", "0:v:0", "-map", "-0:d", "-dn"]
    if eff["mp4_chapters"] == "keep":
        cmd += ["-map_chapters", "0"]
    else:
        cmd += ["-map_chapters", "-1"]
    if eff["map_metadata"]:
        cmd += ["-map_metadata", "0"]
    else:
        cmd += ["-map_metadata", "-1"]
    out_a = 0
    for lang in ["fra", "eng"]:
        s = plan["audio"][lang]
        if not s:
            continue
        idx = int(s["index"]); ch = int(s.get("channels", 0) or 0)
        cmd += ["-map", f"0:{idx}"]
        cmd += [f"-c:a:{out_a}", audio_codec, f"-ac:a:{out_a}", "2", f"-ar:a:{out_a}", "48000", f"-b:a:{out_a}", "160k"]
        cmd += [f"-metadata:s:a:{out_a}", f"language={lang}", f"-metadata:s:a:{out_a}", f"title={audio_title(lang, True, 2)}"]
        cmd += [f"-disposition:a:{out_a}", "default" if out_a == 0 else "0"]
        out_a += 1
        if eff["audio_mode"] == "stereo_plus_multichannel" and ch >= 6:
            out_ch = "8" if ch >= 8 else "6"; bitrate = "640k" if out_ch == "8" else "384k"
            cmd += ["-map", f"0:{idx}"]
            cmd += [f"-c:a:{out_a}", audio_codec, f"-ac:a:{out_a}", out_ch, f"-ar:a:{out_a}", "48000", f"-b:a:{out_a}", bitrate]
            cmd += [f"-metadata:s:a:{out_a}", f"language={lang}", f"-metadata:s:a:{out_a}", f"title={audio_title(lang, False, int(out_ch))}"]
            cmd += [f"-disposition:a:{out_a}", "0"]
            out_a += 1
    if include_subtitles:
        out_s = 0
        for lang in ["fra", "eng"]:
            for s in plan["subs"][lang]:
                idx = int(s["index"])
                cmd += ["-map", f"0:{idx}"]
                cmd += [f"-c:s:{out_s}", "mov_text"]
                cmd += [f"-metadata:s:s:{out_s}", f"language={lang}"]
                cmd += [f"-metadata:s:s:{out_s}", f"title={sub_title(lang, is_forced(s), is_hi(s))}"]
                cmd += [f"-disposition:s:{out_s}", "default+forced" if is_forced(s) else "0"]
                out_s += 1
    cmd += build_video_filter_args(plan)
    cmd += build_video_args(plan, eff)
    cmd += ["-f", "mp4", str(dst)]
    return cmd


def build_subtitle_mux_cmd(ffmpeg_bin: str, src: Path, encoded: Path, dst: Path, plan: Dict[str, Any], eff: Dict[str, Any]) -> List[str]:
    cmd = [ffmpeg_bin, "-y", "-i", str(encoded), "-i", str(src), "-max_interleave_delta", MOV_TEXT_MAX_INTERLEAVE_DELTA_US]
    cmd += ["-map", "0:v:0", "-map", "0:a?", "-map", "-0:d", "-dn"]
    if eff["mp4_chapters"] == "keep":
        cmd += ["-map_chapters", "1"]
    else:
        cmd += ["-map_chapters", "-1"]
    if eff["map_metadata"]:
        cmd += ["-map_metadata", "1"]
    else:
        cmd += ["-map_metadata", "-1"]
    append_audio_metadata_args(cmd, plan, eff)
    out_s = 0
    for lang in ["fra", "eng"]:
        for s in plan["subs"][lang]:
            idx = int(s["index"])
            cmd += ["-map", f"1:{idx}"]
            cmd += [f"-c:s:{out_s}", "mov_text"]
            cmd += [f"-metadata:s:s:{out_s}", f"language={lang}"]
            cmd += [f"-metadata:s:s:{out_s}", f"title={sub_title(lang, is_forced(s), is_hi(s))}"]
            cmd += [f"-disposition:s:{out_s}", "default+forced" if is_forced(s) else "0"]
            out_s += 1
    cmd += ["-c:v", "copy", "-c:a", "copy", "-tag:v", "hvc1", "-movflags", "+faststart", "-f", "mp4", str(dst)]
    return cmd


def temp_output_paths(dst: Path) -> List[Path]:
    return [
        dst.with_name(f".{dst.stem}.mkv_curator_av{dst.suffix}"),
        dst.with_name(f".{dst.stem}.mkv_curator_mux{dst.suffix}"),
    ]


def build_conversion_commands(ffmpeg_bin: str, src: Path, dst: Path, plan: Dict[str, Any],
                              audio_codec: str, eff: Dict[str, Any]) -> List[Dict[str, Any]]:
    if has_output_subtitles(plan):
        av_tmp, mux_tmp = temp_output_paths(dst)
        return [
            {
                "stage": "encode_av",
                "argv": build_cmd(ffmpeg_bin, src, av_tmp, plan, audio_codec, eff, include_subtitles=False),
                "output": av_tmp,
            },
            {
                "stage": "mux_subtitles",
                "argv": build_subtitle_mux_cmd(ffmpeg_bin, src, av_tmp, mux_tmp, plan, eff),
                "output": mux_tmp,
            },
        ]
    return [
        {
            "stage": "encode",
            "argv": build_cmd(ffmpeg_bin, src, dst, plan, audio_codec, eff),
            "output": dst,
        }
    ]


def report_lines(src: Path, dst: Path, plan: Dict[str, Any], eff: Dict[str, Any]) -> List[str]:
    v = plan["video"]
    lines = [f"File: {src}", f"  Output: {dst}", f"  Video: stream {v['index']} | {v.get('codec_name')} | {v.get('width')}x{v.get('height')} | hdr={plan['is_hdr']} | dovi={plan['has_dovi']} | class={plan['classification']} | encoder={plan['encoder_key']}", f"  Decision: {plan['decision_reason']}"]
    if plan.get("has_dovi"):
        lines.append(
            f"  DOVI: profile={plan.get('dovi_profile', 'unknown')} | "
            f"compatibility_id={plan.get('dovi_compatibility_id', 'unknown')} | "
            f"conversion={plan.get('dovi_conversion') or 'none'}"
        )
    for lang in ["fra", "eng"]:
        a = plan['audio'][lang]
        lines.append(f"  Audio {lang}: keep stream {a['index']} | {a.get('codec_name')} | {a.get('channels', '?')} ch | {tags_of(a).get('title','')}" if a else f"  Audio {lang}: none kept")
    for lang in ["fra", "eng"]:
        subs = plan['subs'][lang]
        if subs:
            for s in subs:
                lines.append(f"  Sub {lang}: keep stream {s['index']} | {s.get('codec_name')} | {tags_of(s).get('title','')}")
        else:
            lines.append(f"  Sub {lang}: none kept")
    if plan['excluded_audio']:
        lines.append("  Excluded audio:")
        for s, why in plan['excluded_audio']:
            lines.append(f"    - stream {s['index']} | {s.get('codec_name')} | {tags_of(s).get('title','')} | {why}")
    if plan['excluded_subs']:
        lines.append("  Excluded subtitles:")
        for s, why in plan['excluded_subs']:
            lines.append(f"    - stream {s['index']} | {s.get('codec_name')} | {tags_of(s).get('title','')} | {why}")
    lines.append(
        f"  Quality policy: vt_quality={plan.get('vt_quality', eff['vt_quality'])} "
        f"(profile={plan.get('vt_quality_profile', 'legacy')}) | "
        f"sdr_deband={plan.get('sdr_deband_applied', 'off')}"
    )
    lines.append(
        f"  VFQ policy: audio={plan.get('audio_vfq_policy', 'exclude')} | "
        f"subtitles={plan.get('sub_vfq_policy', 'exclude')}"
    )
    lines.append(f"  Effective config: sdr_encoder={eff['sdr_encoder']} hdr_encoder={eff['hdr_encoder']} dovi_policy={eff['dovi_policy']} vt_quality={eff['vt_quality']} x265_preset={eff['x265_preset']} x265_crf_hdr={eff['x265_crf_hdr']} mp4_chapters={eff['mp4_chapters']}")
    return lines


def apply_quality_policy(plan: Dict[str, Any], eff: Dict[str, Any]) -> Dict[str, Any]:
    plan = dict(plan)
    classification = plan.get("classification", "")
    encoder = plan.get("encoder_key", "")
    if encoder in {"videotoolbox_8bit", "videotoolbox_10bit"}:
        if classification == "sdr_1080p":
            plan["vt_quality"] = eff.get("vt_quality_sdr_1080p", eff["vt_quality"])
            plan["vt_quality_profile"] = "sdr_1080p"
        elif classification == "sdr_4k":
            plan["vt_quality"] = eff.get("vt_quality_sdr_4k", eff["vt_quality"])
            plan["vt_quality_profile"] = "sdr_4k"
        else:
            plan["vt_quality"] = eff.get("vt_quality_hdr", eff["vt_quality"])
            plan["vt_quality_profile"] = "hdr"
    else:
        plan["vt_quality"] = eff["vt_quality"]
        plan["vt_quality_profile"] = "legacy"

    deband_mode = norm(eff.get("sdr_deband", "off"))
    apply_deband = False
    if encoder == "videotoolbox_8bit" and classification in {"sdr_1080p", "sdr_4k"}:
        if deband_mode == "on":
            apply_deband = True
        elif deband_mode == "auto":
            is_web_h264 = norm(plan.get("video", {}).get("codec_name")) == "h264"
            apply_deband = is_web_h264
    plan["apply_sdr_deband"] = apply_deband
    plan["sdr_deband_applied"] = "on" if apply_deband else "off"
    return plan


def parse_progress_line(line: str, progress: ConversionProgress) -> None:
    text = line.strip()

    m = FF_FRAME_RE.search(text)
    if m:
        progress.frame = int(m.group(1))

    m = FF_FPS_RE.search(text)
    if m:
        progress.fps = float(m.group(1))

    m = FF_SIZE_RE.search(text)
    if m:
        progress.size_kib = int(m.group(1))

    m = FF_TIME_RE.search(text)
    if m:
        progress.time_str = m.group(1)

    m = FF_BITRATE_RE.search(text)
    if m:
        progress.bitrate_kbps = float(m.group(1))

    m = FF_SPEED_RE.search(text)
    if m:
        progress.speed = float(m.group(1))

def _read_ffmpeg_stderr(rd_fd: int, progress: ConversionProgress,
                         on_progress: Optional[Callable], pause_event: threading.Event) -> None:
    """Background thread that reads FFmpeg stderr and fires progress callbacks."""
    import os
    buf = b""
    try:
        while True:
            chunk = os.read(rd_fd, 65536)
            if not chunk:
                break
            buf += chunk.replace(b"\r", b"\n")
            while b"\n" in buf:
                line_bytes, buf = buf.split(b"\n", 1)
                try:
                    line = line_bytes.decode("utf-8", errors="replace")
                except Exception:
                    continue
                if "frame=" in line and "fps=" in line and "time=" in line:
                    parse_progress_line(line, progress)
                    if on_progress:
                        while pause_event.is_set():
                            time.sleep(0.1)
                        on_progress(progress)

                # Still write line to /dev/null (we don't want it cluttering the TUI)
    except OSError:
        pass
    except Exception:
        import traceback
        traceback.print_exc(file=sys.stderr)

def _run_ffmpeg_command(cmd: List[str], progress: ConversionProgress, on_progress: Optional[Callable],
                        pause_event: Optional[threading.Event], sfile: Path, src: Path, dst: Path) -> int:
    global CURRENT_PROC

    stderr_target = subprocess.PIPE if on_progress else subprocess.DEVNULL
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=stderr_target)
    CURRENT_PROC = proc

    reader_thread = None
    if on_progress:
        pipe_fd = proc.stderr.fileno() if proc.stderr else -1
        reader_thread = threading.Thread(
            target=_read_ffmpeg_stderr,
            args=(pipe_fd, progress, on_progress, pause_event or threading.Event()),
            daemon=True)
        reader_thread.start()

    check_interval = 0.25
    while proc.poll() is None:
        time.sleep(check_interval)
        if pause_event and pause_event.is_set():
            if proc.poll() is None:
                try:
                    os.kill(proc.pid, signal.SIGSTOP)
                except Exception:
                    pass
                update_file_state(sfile, src, dst, FileState.PAUSED)
        else:
            if proc.poll() is None:
                try:
                    os.kill(proc.pid, signal.SIGCONT)
                except Exception:
                    pass

    rc = proc.returncode or 0
    CURRENT_PROC = None

    if reader_thread:
        reader_thread.join(timeout=2)

    return rc


def _duration_seconds(value: Any) -> Optional[float]:
    try:
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def output_duration_error(src_meta: Dict[str, Any], out_meta: Dict[str, Any]) -> Optional[str]:
    source_duration = _duration_seconds((src_meta.get("format") or {}).get("duration"))
    if not source_duration or source_duration <= 60:
        return None

    streams = out_meta.get("streams", [])
    for codec_type in ["video", "audio"]:
        durations = [
            d for d in (_duration_seconds(s.get("duration")) for s in streams if s.get("codec_type") == codec_type)
            if d is not None
        ]
        if not durations:
            continue
        longest = max(durations)
        if source_duration - longest > 30 and longest < source_duration * 0.95:
            return f"output {codec_type} duration {longest:.2f}s is shorter than source {source_duration:.2f}s"
    return None


def convert_one(src: Path, dst: Path, eff: Dict[str, Any], audio_codec: str,
                sfile: Path, lfile: Path,
                on_progress: Optional[Callable] = None,
                pause_event: Optional[threading.Event] = None,
                meta: Optional[Dict[str, Any]] = None,
                plan: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Process single MKV file. Returns result dict."""
    started = time.time()
    row: Dict[str, Any] = {"src": str(src), "ts_start": now_iso(), "dst": str(dst)}
    progress = ConversionProgress()
    temp_paths: List[Path] = []

    try:
        dst.parent.mkdir(parents=True, exist_ok=True)

        if meta is None:
            meta = ffprobe_json(eff["ffprobe_bin"], src)
        if plan is None:
            plan = build_plan(meta, eff)
        plan = apply_quality_policy(plan, eff)
        row.update({"classification": plan["classification"], "encoder_key": plan["encoder_key"],
                    "has_dovi": plan["has_dovi"], "is_hdr": plan["is_hdr"],
                    "dovi_profile": plan.get("dovi_profile"),
                    "dovi_compatibility_id": plan.get("dovi_compatibility_id"),
                    "dovi_conversion": plan.get("dovi_conversion"),
                    "vt_quality": plan.get("vt_quality"), "vt_quality_profile": plan.get("vt_quality_profile"),
                    "sdr_deband": plan.get("sdr_deband_applied", "off")})

        if plan["encoder_key"] == "skip":
            row.update({"status": FileState.SKIPPED_DOVI, "warning": "DOVI file skipped by policy"})
            update_file_state(sfile, src, dst, FileState.SKIPPED_DOVI,
                              {"classification": plan["classification"], "encoder_key": plan["encoder_key"],
                               "dovi_profile": plan.get("dovi_profile"),
                               "dovi_compatibility_id": plan.get("dovi_compatibility_id")})
            append_log(lfile, {"event": FileState.SKIPPED_DOVI, "src": str(src), "dst": str(dst),
                               "classification": plan["classification"],
                               "dovi_profile": plan.get("dovi_profile"),
                               "dovi_compatibility_id": plan.get("dovi_compatibility_id")})
            row["elapsed_sec"] = round(time.time() - started, 2)
            row["ts_end"] = now_iso()
            return row

        if needs_libplacebo_dovi_conversion(plan):
            ensure_libplacebo_available(eff["ffmpeg_bin"])

        commands = build_conversion_commands(eff["ffmpeg_bin"], src, dst, plan, audio_codec, eff)
        if has_output_subtitles(plan):
            temp_paths = temp_output_paths(dst)
            for tmp in temp_paths:
                if tmp.exists():
                    tmp.unlink()

        row["commands"] = [{"stage": c["stage"], "argv": c["argv"]} for c in commands]
        append_log(lfile, {"event": "planned", "src": str(src), "dst": str(dst),
                           "classification": plan["classification"], "encoder_key": plan["encoder_key"],
                           "dovi_profile": plan.get("dovi_profile"),
                           "dovi_compatibility_id": plan.get("dovi_compatibility_id"),
                           "dovi_conversion": plan.get("dovi_conversion"),
                           "commands": row["commands"]})
        update_file_state(sfile, src, dst, FileState.RUNNING)
        append_log(lfile, {"event": "running", "src": str(src), "dst": str(dst),
                           "command_count": len(commands)})

        global CURRENT_SRC, CURRENT_DST, CURRENT_PROC, CURRENT_STATE_PATH, CURRENT_LOG_PATH
        CURRENT_SRC = str(src); CURRENT_DST = str(dst)
        CURRENT_STATE_PATH = sfile; CURRENT_LOG_PATH = lfile

        for index, command in enumerate(commands):
            stage_progress = progress if index == 0 else ConversionProgress()
            stage_on_progress = on_progress if index == 0 else None
            append_log(lfile, {"event": "stage_running", "stage": command["stage"],
                               "src": str(src), "dst": str(command["output"]),
                               "argv": command["argv"]})
            rc = _run_ffmpeg_command(command["argv"], stage_progress, stage_on_progress,
                                     pause_event if index == 0 else None, sfile, src, dst)

            if INTERRUPTED:
                row["status"] = "interrupted"
                update_file_state(sfile, src, dst, "interrupted")
                return row

            if rc != 0:
                row.update({"status": FileState.FAILED, "returncode": rc, "failed_stage": command["stage"]})
                update_file_state(sfile, src, dst, FileState.FAILED,
                                  {"returncode": rc, "failed_stage": command["stage"]})
                append_log(lfile, {"event": "failed", "src": str(src), "dst": str(dst),
                                   "returncode": rc, "failed_stage": command["stage"]})
                row["elapsed_sec"] = round(time.time() - started, 2)
                row["ts_end"] = now_iso()
                return row

        if has_output_subtitles(plan):
            os.replace(temp_paths[-1], dst)

        probe_out = ffprobe_json(eff["ffprobe_bin"], dst)
        duration_error = output_duration_error(meta, probe_out)
        if duration_error:
            row.update({"status": FileState.FAILED, "error": duration_error,
                        "output_size_mb": sizeof_mb(dst),
                        "frames_encoded": progress.frame, "avg_speed": round(progress.speed, 2)})
            update_file_state(sfile, src, dst, FileState.FAILED, {"error": duration_error})
            append_log(lfile, {"event": "validation_failed", "src": str(src), "dst": str(dst),
                               "error": duration_error})
        else:
            row.update({"status": FileState.DONE, "output_size_mb": sizeof_mb(dst),
                        "frames_encoded": progress.frame, "avg_speed": round(progress.speed, 2)})
            has_data_stream = any(s.get("codec_type") == "data" for s in probe_out.get("streams", []))
            if has_data_stream:
                row["warning"] = "output still has data stream"
            update_file_state(sfile, src, dst, FileState.DONE)
            append_log(lfile, {"event": "done", "src": str(src), "dst": str(dst),
                               "warning": row.get("warning"),
                               "dovi_conversion": plan.get("dovi_conversion")})

        for tmp in temp_paths[:-1]:
            if tmp.exists():
                tmp.unlink()

        row["elapsed_sec"] = round(time.time() - started, 2)
        row["ts_end"] = now_iso()
        return row

    except Exception as exc:
        for tmp in temp_paths:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
        row.update({"status": FileState.FAILED, "error": str(exc),
                    "elapsed_sec": round(time.time() - started, 2), "ts_end": now_iso()})
        append_log(lfile, {"event": "error", "src": str(src), "error": str(exc)})
        raise

def handle_interrupt(signum, frame):
    global INTERRUPTED, CURRENT_PROC, CURRENT_SRC, CURRENT_DST, CURRENT_STATE_PATH, CURRENT_LOG_PATH
    INTERRUPTED = True
    if CURRENT_STATE_PATH and CURRENT_SRC and CURRENT_DST:
        update_file_state(CURRENT_STATE_PATH, Path(CURRENT_SRC), Path(CURRENT_DST), "interrupted")
    if CURRENT_LOG_PATH and CURRENT_SRC and CURRENT_DST:
        append_log(CURRENT_LOG_PATH, {"event": "interrupted", "src": CURRENT_SRC, "dst": CURRENT_DST})
    if CURRENT_PROC and CURRENT_PROC.poll() is None:
        try:
            os.kill(CURRENT_PROC.pid, signal.SIGSTOP)
        except Exception:
            pass

def sizeof_mb(path: Path) -> Optional[float]:
    return round(path.stat().st_size / (1024 * 1024), 2) if path.exists() else None

def format_time(s: float) -> str:
    m, s2 = divmod(int(s), 60)
    h, m2 = divmod(m, 60)
    if h:
        return f"{h}:{m2:02d}:{s2:02d}"
    return f"{m2:02d}:{s2:02d}"

def parse_time_str(t: str) -> float:
    parts = t.split(":")
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    return 0.0

def progress_pct(progress: ConversionProgress, total_frames: int) -> float:
    if not total_frames or not progress.frame:
        return 0.0
    return min(100.0, (progress.frame / total_frames) * 100.0)

def estimate_total_time(elapsed_sec: float, progress: ConversionProgress, total_duration_sec: float) -> Optional[str]:
    """Estimate remaining wall-clock time at current encoding speed."""
    if not progress.speed or progress.speed < 0.1:
        return "?"
    processed = parse_time_str(progress.time_str)
    remaining_video = max(0, total_duration_sec - processed)
    if remaining_video <= 0 or progress.speed <= 0:
        return "?"
    remaining_wall = remaining_video / progress.speed
    if remaining_wall > 99999:
        return "?"
    return format_time(remaining_wall)


def effective_settings(args, cfg: Dict[str, Any]) -> Dict[str, Any]:
    output_dir = args.output_dir if args.output_dir is not None else cfg_get(cfg, "paths", "output_dir")
    ffmpeg_bin = args.ffmpeg_bin if args.ffmpeg_bin is not None else cfg_get(cfg, "paths", "ffmpeg_bin", "/opt/ffmpeg-zimg/bin/ffmpeg")
    ffprobe_bin = args.ffprobe_bin if args.ffprobe_bin is not None else cfg_get(cfg, "paths", "ffprobe_bin", "/opt/ffmpeg-zimg/bin/ffprobe")
    recursive = args.recursive or as_bool(cfg_get(cfg, "behavior", "recursive", False))
    resume = args.resume or as_bool(cfg_get(cfg, "behavior", "resume", False))
    vt_quality = args.vt_quality if args.vt_quality is not None else int(cfg_get(cfg, "video", "vt_quality", 60))
    vt_quality_sdr_1080p = int(cfg_get(cfg, "video", "vt_quality_sdr_1080p", vt_quality))
    vt_quality_sdr_4k = int(cfg_get(cfg, "video", "vt_quality_sdr_4k", vt_quality))
    vt_quality_hdr = int(cfg_get(cfg, "video", "vt_quality_hdr", vt_quality))
    sdr_deband = norm(cfg_get(cfg, "video", "sdr_deband", "off")) or "off"
    if sdr_deband not in {"off", "auto", "on"}:
        sdr_deband = "off"
    x265_preset = args.x265_preset if args.x265_preset is not None else cfg_get(cfg, "video", "x265_preset", "slow")
    x265_crf_hdr = args.x265_crf_hdr if args.x265_crf_hdr is not None else int(cfg_get(cfg, "video", "x265_crf_hdr", 20))
    sdr_encoder = args.sdr_encoder if args.sdr_encoder is not None else cfg_get(cfg, "video", "sdr_encoder", "videotoolbox_8bit")
    hdr_encoder = args.hdr_encoder if args.hdr_encoder is not None else cfg_get(cfg, "video", "hdr_encoder", "videotoolbox_10bit")
    dovi_policy = args.dovi_policy if args.dovi_policy is not None else cfg_get(cfg, "video", "dovi_policy", "videotoolbox_10bit")
    force_encoder = args.force_encoder if args.force_encoder is not None else cfg_get(cfg, "video", "force_encoder")
    audio_mode = args.audio_mode if args.audio_mode is not None else cfg_get(cfg, "audio", "mode", "stereo_plus_multichannel")
    subtitle_mode = args.subtitle_mode if args.subtitle_mode is not None else cfg_get(cfg, "subtitles", "mode", "forced_and_full")
    keep_audio_langs = as_list(args.keep_audio_langs if args.keep_audio_langs is not None else cfg_get(cfg, "audio", "keep_languages", ["fra", "eng"]), ["fra", "eng"])
    keep_sub_langs = as_list(args.keep_sub_langs if args.keep_sub_langs is not None else cfg_get(cfg, "subtitles", "keep_languages", ["fra", "eng"]), ["fra", "eng"])
    audio_vfq_policy = sanitize_vfq_policy(cfg_get(cfg, "audio", "vfq_policy", "exclude"))
    sub_vfq_policy = sanitize_vfq_policy(cfg_get(cfg, "subtitles", "vfq_policy", "exclude"))
    keep_audio_norm = {norm(x) for x in keep_audio_langs}
    keep_sub_norm = {norm(x) for x in keep_sub_langs}
    if "vfq" in keep_audio_norm and audio_vfq_policy == "exclude":
        audio_vfq_policy = "prefer_non_vfq"
    if "vfq" in keep_sub_norm and sub_vfq_policy == "exclude":
        sub_vfq_policy = "prefer_non_vfq"
    allow_sdh_fallback = args.allow_sdh_fallback or as_bool(cfg_get(cfg, "subtitles", "allow_sdh_fallback", False))
    console_style = args.console_style if args.console_style is not None else cfg_get(cfg, "report", "console_style", "rich")
    write_json = as_bool(args.write_json if args.write_json is not None else cfg_get(cfg, "report", "write_json", True), True)
    write_jsonl = as_bool(args.write_jsonl if args.write_jsonl is not None else cfg_get(cfg, "report", "write_jsonl", True), True)
    report_filename = args.report_filename if args.report_filename is not None else cfg_get(cfg, "report", "report_filename", f"{APP_NAME}_report.json")
    mp4_chapters = args.mp4_chapters if args.mp4_chapters is not None else cfg_get(cfg, "behavior", "mp4_chapters", "drop")
    map_metadata = as_bool(args.map_metadata if args.map_metadata is not None else cfg_get(cfg, "behavior", "map_metadata", False), False)
    use_tui = not args.plain and as_bool(cfg_get(cfg, "report", "tui", True), True)
    return {"output_dir": output_dir, "ffmpeg_bin": ffmpeg_bin, "ffprobe_bin": ffprobe_bin, "recursive": recursive, "resume": resume, "dry_run": args.dry_run, "vt_quality": vt_quality, "vt_quality_sdr_1080p": vt_quality_sdr_1080p, "vt_quality_sdr_4k": vt_quality_sdr_4k, "vt_quality_hdr": vt_quality_hdr, "sdr_deband": sdr_deband, "x265_preset": x265_preset, "x265_crf_hdr": x265_crf_hdr, "sdr_encoder": sdr_encoder, "hdr_encoder": hdr_encoder, "dovi_policy": dovi_policy, "force_encoder": force_encoder, "audio_mode": audio_mode, "subtitle_mode": subtitle_mode, "keep_audio_langs": keep_audio_langs, "keep_sub_langs": keep_sub_langs, "audio_vfq_policy": audio_vfq_policy, "sub_vfq_policy": sub_vfq_policy, "allow_sdh_fallback": allow_sdh_fallback, "console_style": console_style, "write_json": write_json, "write_jsonl": write_jsonl, "report_filename": report_filename, "mp4_chapters": mp4_chapters, "map_metadata": map_metadata, "use_tui": use_tui}


def print_effective_config(eff: Dict[str, Any], config_path: Path) -> None:
    print(json.dumps({"config_path": str(config_path), **eff}, indent=2, ensure_ascii=False))


def summarize(results: List[Dict[str, Any]], report_path: Optional[Path], console_style: str) -> None:
    total = len(results)
    converted = sum(1 for r in results if r.get("status") == FileState.DONE)
    failed = sum(1 for r in results if r.get("status") == FileState.FAILED)
    skipped = sum(1 for r in results if (r.get("status") or "").startswith("skipped"))
    dovi = [r for r in results if r.get("has_dovi")]
    dovi_vt = [r for r in dovi if r.get("encoder_key") == "videotoolbox_10bit"]
    warnings = [r for r in results if r.get("warning")]

    if console_style == "rich" and Console and Table and Panel:
        c = Console()
        table = Table(title=f"{APP_NAME} v{APP_VERSION} summary")
        table.add_column("Metric", style="cyan")
        table.add_column("Value", style="bold white")
        table.add_row("Files scanned", str(total))
        table.add_row("Converted", str(converted))
        table.add_row("Skipped", str(skipped))
        table.add_row("Failed", str(failed))
        table.add_row("DOVI files", str(len(dovi)))
        table.add_row("DOVI -> VT10", str(len(dovi_vt)))
        c.print(table)
        if dovi:
            dt = Table(title="Dolby Vision files")
            dt.add_column("Source", style="magenta")
            dt.add_column("Class", style="cyan")
            dt.add_column("Policy", style="green")
            dt.add_column("Status", style="yellow")
            for r in dovi:
                dt.add_row(Path(r['src']).name, r.get('classification',''), r.get('encoder_key',''), r.get('status',''))
            c.print(dt)
        if warnings:
            text = "\n".join(f"- {Path(r['src']).name}: {r['warning']}" for r in warnings)
            c.print(Panel(text, title="Warnings", border_style="red"))
        if report_path:
            c.print(Panel(str(report_path), title="JSON report written", border_style="green"))
    else:
        print(f"{APP_NAME} v{APP_VERSION} summary")
        print(f"Files scanned: {total}")
        print(f"Converted: {converted} | Skipped: {skipped} | Failed: {failed}")
        print(f"DOVI files: {len(dovi)} | DOVI -> VT10: {len(dovi_vt)}")
        if report_path:
            print(f"JSON report written: {report_path}")


def write_reports(root: Path, results: List[Dict[str, Any]], eff: Dict[str, Any]) -> Optional[Path]:
    report_path = report_json_file(root, eff["report_filename"])
    payload = {"app": APP_NAME, "version": APP_VERSION, "generated_at": now_iso(), "effective_config": eff, "results": results}
    if eff["write_json"]:
        report_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False))
    if eff["write_jsonl"]:
        with (root / f"{APP_NAME}_report.jsonl").open("w", encoding="utf-8") as f:
            for row in results:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
    return report_path if eff["write_json"] else None


# ──────────────────────── TUI (Textual) ────────────────────────



# ──────────────────────── Dashboards (Rich-based) ────────────────────────

def run_dry_run_recap(inp_root: Path, files: List[Path], output_dir: Optional[Path], eff: Dict[str, Any], prev_files: dict):
    """Synchronous analysis of all files followed by a detailed Rich Table recap."""
    console = Console()
    results = []
    
    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TaskProgressColumn(),
        console=console,
        transient=True,
    ) as progress:
        task = progress.add_task("Analyzing files...", total=len(files))
        for src in files:
            if INTERRUPTED:
                return 130
            dst = output_path_for(src, inp_root, output_dir)
            try:
                if skip_existing(src, dst, eff["resume"], prev_files):
                    results.append({"src": src, "status": FileState.SKIPPED_EXISTS})
                else:
                    meta = ffprobe_json(eff["ffprobe_bin"], src)
                    plan = apply_quality_policy(build_plan(meta, eff), eff)
                    status = FileState.SKIPPED_DOVI if plan["encoder_key"] == "skip" else "planned"
                    results.append({"src": src, "plan": plan, "status": status})
            except Exception as e:
                results.append({"src": src, "error": str(e), "status": "failed"})
            progress.advance(task)

    # Build Grouped Summary
    summary = {}
    dovi_count = 0
    for r in results:
        if r["status"] == "planned":
            cls = r["plan"]["classification"]
            summary[cls] = summary.get(cls, 0) + 1
            if r["plan"].get("has_dovi"):
                dovi_count += 1
                
    console.print(Panel("[bold cyan]DRY-RUN ANALYSIS COMPLETE[/]", expand=False))
    
    if summary:
        table_sum = Table(title="Grouped Summary", box=None)
        table_sum.add_column("Classification", style="cyan")
        table_sum.add_column("Action", style="white")
        table_sum.add_column("Count", justify="right", style="green")
        
        strat_labels = {
            "sdr_1080p":    "HEVC 8-bit",
            "sdr_4k":       "HEVC 8-bit",
            "hdr_4k":       "HEVC 10-bit",
            "hdr_hd":       "HEVC 10-bit",
            "hdr_4k_dovi":  "Policy choice",
            "hdr_hd_dovi":  "Policy choice",
        }
        for cls, count in summary.items():
            table_sum.add_row(cls.upper(), strat_labels.get(cls, "?"), str(count))
        if dovi_count:
            table_sum.add_row("DOLBY VISION", "Total found", str(dovi_count), style="magenta")
        console.print(table_sum)
        console.print()

    # Detailed Table
    table = Table(title="Detailed Planned Actions", header_style="bold magenta", expand=True)
    table.add_column("File", ratio=3)
    table.add_column("Classification", ratio=1)
    table.add_column("Encoder", ratio=1)
    table.add_column("Quality", ratio=1)
    table.add_column("Notes", ratio=1)

    for r in results:
        base = r["src"].name
        if r["status"] == "failed":
            table.add_row(base, "[red]PROBE FAILED[/]", "-", "-", r["error"])
        elif r["status"] == "skipped_exists":
            table.add_row(base, "-", "-", "-", "[yellow]SKIP: Exists[/]")
        elif r["status"] == FileState.SKIPPED_DOVI:
            table.add_row(base, r["plan"]["classification"], "-", "-", "[yellow]SKIP: DOVI policy[/]")
        else:
            p = r["plan"]
            notes = []
            if p.get("has_dovi"): notes.append("DOVI")
            if p.get("dovi_profile") == 5: notes.append("Profile 5")
            if p.get("dovi_conversion"): notes.append("libplacebo")
            if p.get("is_hdr"): notes.append("HDR")
            if p.get("apply_sdr_deband"): notes.append("DEBAND")
            table.add_row(
                base, 
                p["classification"], 
                p["encoder_key"], 
                f"{p['vt_quality']} ({p['vt_quality_profile']})",
                " | ".join(notes)
            )
    
    console.print(table)
    console.print("\n[bold green]DRY-RUN FINISHED.[/] Re-run without --dry-run to start conversion.\n")
    return 1 if any(r["status"] == FileState.FAILED for r in results) else 0

def run_conversion_dashboard(inp_root: Path, files: List[Path], output_dir: Optional[Path],
                             root: Path, sfile: Path, lfile: Path, eff: Dict[str, Any],
                             audio_codec: str, prev_files: Dict[str, Any]) -> int:
    """Live dashboard showing per-file progress, speed, and status."""
    console = Console()
    failures = 0
    results = []
    
    # Pre-filter files based on resume/exists logic to get accurate total
    queue = []
    for src in files:
        dst = output_path_for(src, inp_root, output_dir)
        if skip_existing(src, dst, eff["resume"], prev_files):
            results.append({"src": str(src), "dst": str(dst), "status": FileState.SKIPPED_EXISTS})
            continue
            
        queue.append((src, dst))

    if not queue:
        console.print("[yellow]All files already processed or skipped.[/]")
        return 0

    total_files = len(queue)
    
    with Live(console=console, refresh_per_second=4, vertical_overflow="visible") as live:
        for i, (src, dst) in enumerate(queue, 1):
            if INTERRUPTED: break
            
            # Setup initial display for this file
            current_status = {
                "file": src.name, 
                "fps": 0.0, 
                "speed": 0.0, 
                "strategy": "Analyzing...", 
                "batch": f"{i}/{total_files}"
            }
            
            def render_layout():
                lines = [
                    f"[bold blue]Batch Progress:[/] {current_status['batch']}",
                    f"[bold cyan]Current File:[/]  {current_status['file']}",
                    f"[bold cyan]Strategy:[/]      {current_status['strategy']}",
                    "-" * 60,
                    f"FPS: [green]{current_status['fps']:.1f}[/] | Speed: [green]{current_status['speed']:.2f}x[/]",
                    ""
                ]
                return Panel("\n".join(lines), title=f"[bold]mkv_curator v{APP_VERSION}[/]", border_style="blue", expand=False)

            live.update(render_layout())
            
            try:
                meta = ffprobe_json(eff["ffprobe_bin"], src)
                plan = apply_quality_policy(build_plan(meta, eff), eff)
                conversion = " via libplacebo" if plan.get("dovi_conversion") else ""
                current_status["strategy"] = f"{plan['classification']} -> {plan['encoder_key']}{conversion}"
                live.update(render_layout())

                def on_progress(prog: ConversionProgress):
                    current_status["fps"] = prog.fps
                    current_status["speed"] = prog.speed
                    live.update(render_layout())

                row = convert_one(src, dst, eff, audio_codec, sfile, lfile, on_progress=on_progress, meta=meta, plan=plan)
                results.append(row)
                
                if row.get("status") == FileState.FAILED:
                    failures += 1
                elif row.get("status") == FileState.DONE:
                    live.console.print(f"[green]DONE:[/] {src.name} -> {Path(dst).name}")

            except Exception as exc:
                failures += 1
                results.append({"src": str(src), "dst": str(dst), "status": FileState.FAILED, "error": str(exc)})
                live.console.print(f"[red]FAILED:[/] {src.name}: {exc}")

    # Final Summary
    report_path = write_reports(root, results, eff)
    summarize(results, report_path, eff["console_style"])
    
    if INTERRUPTED:
        console.print("\n[bold red]Interrupted by user.[/] Use --resume to continue.\n")
        return 130
    return 1 if failures else 0


def main() -> int:
    signal.signal(signal.SIGINT, handle_interrupt)
    parser = argparse.ArgumentParser(prog=f"{APP_NAME} {APP_VERSION}", description="Curate MKV files into HEVC-only M4V outputs with configurable DOVI policy and terminal/JSON reports.")
    parser.add_argument("--input", required=True)
    parser.add_argument("--config")
    parser.add_argument("--print-effective-config", action="store_true")
    parser.add_argument("--output-dir", default=None)
    parser.add_argument("--recursive", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--plain", action="store_true", help="Use plain terminal output instead of TUI")
    parser.add_argument("--ffmpeg-bin", default=None)
    parser.add_argument("--ffprobe-bin", default=None)
    parser.add_argument("--vt-quality", type=int, default=None)
    parser.add_argument("--x265-preset", default=None, choices=["medium", "slow", "slower", "veryslow"])
    parser.add_argument("--x265-crf-hdr", type=int, default=None)
    parser.add_argument("--sdr-encoder", default=None, choices=["videotoolbox_8bit", "videotoolbox_10bit", "libx265_10bit"])
    parser.add_argument("--hdr-encoder", default=None, choices=["videotoolbox_10bit", "libx265_10bit"])
    parser.add_argument("--dovi-policy", default=None, choices=["videotoolbox_10bit", "libx265_10bit", "skip"])
    parser.add_argument("--force-encoder", default=None, choices=["videotoolbox_8bit", "videotoolbox_10bit", "libx265_10bit"])
    parser.add_argument("--audio-mode", choices=["stereo_only", "stereo_plus_multichannel"], default=None)
    parser.add_argument("--subtitle-mode", choices=["none", "forced_only", "forced_and_full"], default=None)
    parser.add_argument("--keep-audio-langs", default=None)
    parser.add_argument("--keep-sub-langs", default=None)
    parser.add_argument("--allow-sdh-fallback", action="store_true")
    parser.add_argument("--audio-codec", default="aac", choices=["aac"])
    parser.add_argument("--console-style", default=None, choices=["rich", "plain"])
    parser.add_argument("--write-json", default=None)
    parser.add_argument("--write-jsonl", default=None)
    parser.add_argument("--report-filename", default=None)
    parser.add_argument("--mp4-chapters", default=None, choices=["keep", "drop"])
    parser.add_argument("--map-metadata", default=None)
    args = parser.parse_args()

    config_path = Path(args.config) if args.config else DEFAULT_CONFIG_PATH
    cfg = load_toml(config_path) if config_path.exists() else {}
    eff = effective_settings(args, cfg)
    if args.print_effective_config:
        print_effective_config(eff, config_path)
        return 0

    ffmpeg_ok = shutil.which(eff["ffmpeg_bin"]) is not None or Path(eff["ffmpeg_bin"]).exists()
    ffprobe_ok = shutil.which(eff["ffprobe_bin"]) is not None or Path(eff["ffprobe_bin"]).exists()
    if not ffmpeg_ok:
        print(f"ffmpeg not found: {eff['ffmpeg_bin']}", file=sys.stderr); return 2
    if not ffprobe_ok:
        print(f"ffprobe_bin not found: {eff['ffprobe_bin']}", file=sys.stderr); return 2

    inp = Path(args.input)
    output_dir = Path(eff["output_dir"]) if eff["output_dir"] else None
    root = output_root_for(inp, output_dir)
    if not inp.exists():
        print(f"Input not found: {inp}", file=sys.stderr)
        return 2
    if not eff["dry_run"]:
        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            print(f"Error: cannot create output directory {root}: {e}", file=sys.stderr)
            return 2
    sfile = state_file(root); lfile = log_file(root)

    # Read existing state for resume
    prev_state = read_state(sfile) if eff["resume"] else {"files": {}}
    prev_files: Dict[str, Any] = prev_state.get("files", {})

    files = find_files(inp, eff["recursive"])
    if not files:
        print("No MKV files found", file=sys.stderr); return 1

    # 1. DRY-RUN RECAP (Beautiful Table)
    if eff["dry_run"] and eff["use_tui"]:
        return run_dry_run_recap(inp, files, output_dir, eff, prev_files)

    # 2. TUI DASHBOARD (Live Progress)
    if eff["use_tui"] and not args.plain:
        return run_conversion_dashboard(inp, files, output_dir, root, sfile, lfile, eff, args.audio_codec, prev_files)

    # 3. PLAIN MODE (Legacy / Automation)
    failures = 0
    results = []
    for src in files:
        if INTERRUPTED: break
        dst = output_path_for(src, inp, output_dir)
        if skip_existing(src, dst, eff["resume"], prev_files):
            results.append({"src": str(src), "dst": str(dst), "status": FileState.SKIPPED_EXISTS})
            print(f"SKIP existing: {dst}")
            continue

        try:
            meta = ffprobe_json(eff["ffprobe_bin"], src)
            plan = apply_quality_policy(build_plan(meta, eff), eff)
            for line in report_lines(src, dst, plan, eff): print(line)

            if eff["dry_run"]:
                if plan["encoder_key"] == "skip":
                    print("  SKIP: DOVI policy")
                    results.append({"src": str(src), "dst": str(dst), "status": FileState.SKIPPED_DOVI})
                    continue
                commands = build_conversion_commands(eff["ffmpeg_bin"], src, dst, plan, args.audio_codec, eff)
                print("  Planned commands:")
                for command in commands:
                    print(f"   [{command['stage']}]", " ".join(command["argv"]))
                print()
                results.append({"src": str(src), "dst": str(dst), "status": "planned",
                               "classification": plan["classification"], "encoder_key": plan["encoder_key"],
                               "has_dovi": plan["has_dovi"], "is_hdr": plan["is_hdr"],
                               "dovi_profile": plan.get("dovi_profile"),
                               "dovi_compatibility_id": plan.get("dovi_compatibility_id"),
                               "dovi_conversion": plan.get("dovi_conversion"),
                               "vt_quality": plan.get("vt_quality"), "vt_quality_profile": plan.get("vt_quality_profile"),
                               "sdr_deband": plan.get("sdr_deband_applied", "off")})
                continue

            row = convert_one(src, dst, eff, args.audio_codec, sfile, lfile, meta=meta, plan=plan)
            if row.get("status") == FileState.DONE: print(f"WROTE: {dst}\n")
            elif row.get("status") == FileState.SKIPPED_DOVI:
                print(f"SKIP (DOVI policy): {src}")
            elif row.get("status") == FileState.FAILED:
                failures += 1
                print(f"FAILED: {src}: {row.get('error', 'conversion failed')}", file=sys.stderr)
            results.append(row)
        except Exception as exc:
            failures += 1
            results.append({"src": str(src), "dst": str(dst), "status": FileState.FAILED, "error": str(exc)})
            print(f"FAILED: {src}: {exc}", file=sys.stderr)

    report_path = None if eff["dry_run"] else write_reports(root, results, eff)
    summarize(results, report_path, eff["console_style"])
    if INTERRUPTED: return 130
    return 1 if failures else 0

if __name__ == "__main__":
    raise SystemExit(main())
