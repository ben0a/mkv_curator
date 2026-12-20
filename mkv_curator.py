#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["rich>=13.9.0", "guessit>=4.5.5,<5", "mutagen>=1.48.1,<2"]
# ///

import argparse
import json
import math
import os
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.request
from collections import deque
from datetime import datetime, timezone
from functools import lru_cache
from urllib.parse import urlencode, urlsplit
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

APP_NAME = "mkv_curator"
APP_VERSION = "1.3"
DEFAULT_CONFIG_PATH = Path.home() / ".config" / APP_NAME / "config.toml"
TEXT_SUB_CODECS = {"subrip", "srt", "ass", "ssa", "webvtt", "text", "mov_text"}
BITMAP_SUB_CODECS = {"hdmv_pgs_subtitle", "pgs", "dvd_subtitle", "xsub", "dvb_subtitle"}
MOV_TEXT_MAX_INTERLEAVE_DELTA_US = "100000"
INTERRUPTED = False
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
from rich.markup import escape
from rich.progress import track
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


LANGUAGES = {"fra": "fra", "fre": "fra", "fr": "fra", "eng": "eng", "en": "eng", "vfq": "fra"}


def language_settings(value, section, policy):
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, list):
        raise ValueError(f"{section}.keep_languages must be a list or comma-separated string")
    languages = []
    for item in value:
        alias = norm(str(item))
        if alias not in LANGUAGES:
            raise ValueError(f"unsupported {section} language {item!r}. Accepted values are {', '.join(LANGUAGES)}")
        if alias == "vfq" and policy == "exclude":
            policy = "prefer_non_vfq"
        if LANGUAGES[alias] not in languages:
            languages.append(LANGUAGES[alias])
    return languages, policy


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


def stream_lang_code(stream: Dict[str, Any]) -> Optional[str]:
    lang = norm(tags_of(stream).get("language"))
    if lang not in {"", "und", "unknown"}:
        if lang == "fr-ca":
            return "fra"
        return LANGUAGES.get(lang, lang)
    txt = norm(title_blob(stream))
    if is_vfq(stream) or any(x in txt for x in ["french", "français", "francais", "vff", "vfi"]):
        return "fra"
    if "english" in txt or "original" in txt or re.search(r"\bvo\b", txt):
        return "eng"
    return None


def allowed_lang(stream: Dict[str, Any], keep_langs: List[str]) -> bool:
    return stream_lang_code(stream) in keep_langs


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
        video_mode = "hdr_keep" if is_hdr_video(stream) else "sdr_direct"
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


def identify(src: Path) -> dict:
    from guessit import guessit

    parsed = guessit(src.name)
    title, year = parsed.get("title"), parsed.get("year")
    season, episode = parsed.get("season"), parsed.get("episode")
    episodes = episode if isinstance(episode, list) else [episode]
    if parsed.get("type") == "episode":
        if not isinstance(season, int) or not all(isinstance(n, int) for n in episodes):
            return {}
        numeric = re.match(r"^(\d+(?:\.\d+)+)[ ._-]+s\d+e\d+", src.stem, re.I)
        if numeric:
            title = numeric[1]
        elif not title or re.match(r"^(?:s\d+e\d+|\d+x\d+)(?=[ ._-]|$)", src.stem, re.I):
            parent = src.parent
            if re.fullmatch(r"(?:saison|season|s)[ ._-]*\d+", parent.name, re.I):
                parent = parent.parent
            title = parent.name
            if norm(title) in {"tv", "shows", "series", "séries", "downloads", "episodes"}:
                return {}
            match = re.fullmatch(r"(.+?)\s+\(?((?:19|20)\d{2})\)?", title)
            if match:
                title, year = match[1], int(match[2])
    else:
        season, episodes = None, []
        # GuessIt treats a sequel title such as "Part Two" as a disc number.
        if parsed.get("part"):
            part = re.search(r"\bpart(?:ie)?[ ._-]+(?:\d+|[ivx]+|one|two|three)\b", src.stem, re.I)
            if isinstance(title, str) and part:
                title += " " + re.sub(r"[._-]", " ", part[0])
            else:
                return {}
    if not isinstance(title, str) or not title.strip() or isinstance(year, list):
        return {}
    return {"title": title.strip(), "year": year, "season": season, "episodes": episodes}


def title_key(title: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", title.casefold()) if c.isalnum())


def clean_stem(identity: dict, data: dict) -> str:
    series = identity["season"] is not None
    title = data.get("show" if series else "title") or identity["title"]
    title = re.sub(r'[/\\:*?"<>|\x00-\x1f]+', " ", title)
    title = " ".join(title.split()).strip(" .")
    if not title:
        raise ValueError("empty title")
    year = identity["year"]
    if series:
        if year and not re.search(rf"\b{year}\)?$", title):
            title += f" {year}"
        return f"{title} S{identity['season']:02d}" + "".join(f"E{n:02d}" for n in identity["episodes"])
    year = year or str(data.get("date") or "")[:4]
    return f"{title} ({year})" if re.fullmatch(r"[0-9]{4}", str(year)) else title


def choose_match(rows, identity, names, date):
    target = title_key(identity["title"])
    year = identity["year"]
    matches = {}
    for row in rows:
        if year and str(row.get(date) or "")[:4] != str(year):
            continue
        if target and any(title_key(n) == target for n in names(row) if isinstance(n, str)):
            key = row.get("tvdb_id") or row.get("id")
            if str(key).isdigit():
                matches[int(key)] = row
    if len(matches) != 1:
        raise LookupError("ambiguous or missing title")
    return next(iter(matches))


def unique_episode(episodes, season, number):
    found = [ep for ep in episodes if ep.get("seasonNumber") == season and ep.get("number") == number]
    if len(found) != 1:
        raise LookupError("episode mismatch")
    return int(found[0]["id"])


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def download(url, token=None, body=None, *, image=False):
    headers = {"User-Agent": f"{APP_NAME}/{APP_VERSION}", "Accept": "image/*" if image else "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, json.dumps(body).encode() if body else None, headers)
    with urllib.request.build_opener(NoRedirect).open(req, timeout=10) as response:
        limit = (10 if image else 5) * 1024 * 1024
        raw = response.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("provider response too large")
    return raw if image else json.loads(raw)


def preferred_rating(ratings):
    for country in ("fr", "fra", "us", "usa", "gb", "gbr"):
        for code, name in ratings:
            if name and norm(code) == country:
                return country[:2], name
    return None


def apple_rating(country, name, series):
    if country == "fr":
        system = "fr-movie"
        name = {"U": "Tout public", "TP": "Tout public", "Tous publics": "Tout public"}.get(name, name)
        if name in {"10", "12", "16", "18"}:
            name = "-" + name
        values = {"Tout public": 0, "-10": 100, "-12": 300, "-16": 375, "-18": 400}
    elif country == "us":
        system = "us-tv" if series else "mpaa"
        labels = ("TV-Y", "TV-Y7", "TV-G", "TV-PG", "TV-14", "TV-MA") if series else ("G", "PG", "PG-13", "R", "NC-17")
        values = {label: i * 100 for i, label in enumerate(labels, 1)}
    else:
        system = "uk-tv" if series else "uk-movie"
        values = {"Caution": 500} if series else {"U": 100, "PG": 200, "12": 300, "12A": 325, "15": 350, "18": 400}
    if name in values:
        return f"{system}|{name}|{values[name]:03d}|".encode()


def tv_text(record, field):
    translations = (record.get("translations") or {}).get(field + "Translations") or []
    for lang in ("fra", "eng"):
        for tr in translations:
            if tr.get("language") == lang and tr.get(field):
                return tr[field], lang[:2]
    return record.get(field), None


class Catalog:
    """One batch. Keep credentials and shared series records out of report settings."""

    def __init__(self, config):
        self.tmdb_token = os.getenv("TMDB_TOKEN") or config.get("tmdb_token")
        self.tvdb_key = os.getenv("TVDB_API_KEY") or config.get("tvdb_key")
        self.pin = os.getenv("TVDB_PIN") or config.get("tvdb_pin")
        self.tvdb_token = None
        self.cache = {}

    def fetch(self, service, path, **params):
        if INTERRUPTED:
            raise InterruptedError()
        if service == "tvdb":
            if not self.tvdb_token:
                body = {"apikey": self.tvdb_key}
                if self.pin:
                    body["pin"] = self.pin
                self.tvdb_token = download("https://api4.thetvdb.com/v4/login", body=body)["data"]["token"]
            base, token = "https://api4.thetvdb.com/v4/", self.tvdb_token
        else:
            base, token = "https://api.themoviedb.org/3/", self.tmdb_token
        url = base + path + "?" + urlencode(params)
        if url in self.cache:
            return self.cache[url]
        result = download(url, token)
        if service == "tvdb":
            result = result["data"]
        if (path.startswith("search") or (path.startswith("series/") and path.endswith("/extended"))
                or re.fullmatch(r"tv/\d+", path)):
            self.cache[url] = result
        return result

    def tmdb(self, identity):
        series = bool(identity["episodes"])
        kind, field, date = ("tv", "name", "first_air_date") if series else ("movie", "title", "release_date")
        languages = ("fr-FR", "en-US")
        query = {"query": identity["title"]}
        if identity["year"]:
            query["first_air_date_year" if series else "year"] = identity["year"]
        rows = []
        for lang in languages:
            rows.extend(self.fetch("tmdb", f"search/{kind}", language=lang, **query)["results"])
            if any(title_key(identity["title"]) in (title_key(r.get(field) or ""), title_key(r.get("original_" + field) or ""))
                   for r in rows):
                break
        key = choose_match(rows, identity, lambda r: [r.get(field), r.get("original_" + field)], date)
        path = f"{kind}/{key}"
        extras = "credits,images," + ("content_ratings" if series else "release_dates")
        fr = self.fetch("tmdb", path, language=languages[0], append_to_response=extras,
                        include_image_language="fr,null,en")
        en = {}
        if not all(fr.get(k) for k in (field, date, "overview", "genres")):
            try:
                en = self.fetch("tmdb", path, language=languages[1])
            except OSError:
                if not fr.get(field):
                    raise
        title = fr.get(field) or en.get(field) or identity["title"]
        posters = (fr.get("images") or {}).get("posters") or []
        poster = next((p["file_path"] for lang in ("fr", None, "en") for p in posters
                       if p.get("iso_639_1") == lang and p.get("file_path")), fr.get("poster_path") or en.get("poster_path"))
        if series:
            ratings = [(r["iso_3166_1"], r.get("rating")) for r in (fr.get("content_ratings") or {}).get("results", [])]
        else:
            ratings = [(r["iso_3166_1"], d.get("certification")) for r in (fr.get("release_dates") or {}).get("results", [])
                       for d in r.get("release_dates", [])]
        credits = fr.get("credits") or {}
        companies = fr.get("networks" if series else "production_companies") or []
        data = dict(provider="TMDB", language="fr" if fr.get(field) else "en", title=title,
                    date=fr.get(date) or en.get(date), overview=fr.get("overview") or en.get("overview"),
                    genres=[g["name"] for g in fr.get("genres") or en.get("genres") or []],
                    cast=[p["name"] for p in (credits.get("cast") or [])[:15]],
                    directors=[p["name"] for p in credits.get("crew") or [] if p.get("job") == "Director"],
                    company=companies[0]["name"] if companies else None, rating=preferred_rating(ratings),
                    poster="https://image.tmdb.org/t/p/w500/" + poster.lstrip("/") if poster else None)
        if series:
            season, number = identity["season"], identity["episodes"][0]
            endpoint = f"{path}/season/{season}/episode/{number}"
            ep = self.fetch("tmdb", endpoint, language=languages[0])
            if (ep.get("season_number"), ep.get("episode_number")) != (season, number):
                raise LookupError("episode mismatch")
            english = self.fetch("tmdb", endpoint, language=languages[1]) if not ep.get("overview") or not ep.get("name") else {}
            data.update(show=title, title=ep.get("name") or english.get("name"), date=ep.get("air_date"),
                        overview=ep.get("overview") or english.get("overview"),
                        language="fr" if ep.get("name") else "en")
        return data

    def tvdb(self, identity):
        query = {"type": "series", "query": identity["title"]}
        if identity["year"]:
            query["year"] = identity["year"]
        rows = self.fetch("tvdb", "search", **query)
        def names(row):
            return [row.get("name"), *(row.get("aliases") or []), *(row.get("translations") or {}).values()]
        key = choose_match(rows, identity, names, "year")
        show = self.fetch("tvdb", f"series/{key}/extended", meta="translations")
        season, number = identity["season"], identity["episodes"][0]
        page = self.fetch("tvdb", f"series/{key}/episodes/official", season=season, episodeNumber=number, page=0)
        ep_id = unique_episode(page["episodes"], season, number)
        ep = self.fetch("tvdb", f"episodes/{ep_id}/extended", meta="translations")
        if ep.get("seriesId") != key or ep.get("id") != ep_id:
            raise LookupError("series mismatch")
        title, lang = tv_text(ep, "name")
        series, show_lang = tv_text(show, "name")
        art = [a for a in show.get("artworks") or [] if a.get("type") == 2 and a.get("image")]
        poster = next((a["image"] for code in ("fra", "fr", None, "eng", "en") for a in art
                       if a.get("language") == code), show.get("image"))
        ratings = ep.get("contentRatings") or show.get("contentRatings") or []
        return dict(provider="TheTVDB", language=lang or show_lang or "original", show=series or identity["title"],
                    title=title, date=ep.get("aired"), overview=tv_text(ep, "overview")[0],
                    genres=[g["name"] for g in show.get("genres") or []],
                    cast=[p["personName"] for p in show.get("characters") or [] if p.get("personName")][:15],
                    company=(show.get("originalNetwork") or {}).get("name"), poster=poster,
                    rating=preferred_rating([(r.get("country"), r.get("name")) for r in ratings]))

    def lookup(self, identity):
        if not identity or len(identity["episodes"]) > 1:
            return {}, "review filename or multi-episode file"
        providers = []
        if identity["episodes"] and self.tvdb_key:
            providers.append(self.tvdb)
        if self.tmdb_token:
            providers.append(self.tmdb)
        if not providers:
            return {}, "no catalog credentials configured"
        reasons = []
        for provider in providers:
            try:
                data = provider(identity)
                if isinstance(data.get("title"), str) and data["title"].strip():
                    clean_stem(identity, data)
                    return data, None
                reasons.append("missing title")
            except urllib.error.HTTPError as exc:
                reasons.append(f"{provider.__name__} HTTP {exc.code}")
            except LookupError:
                reasons.append("no unique match")
            except Exception:
                # Provider exceptions can contain request details. Never serialize them.
                reasons.append(f"{provider.__name__} unavailable")
        return {}, "review metadata: " + ", ".join(reasons)


@lru_cache(maxsize=2)
def poster_bytes(url):
    if urlsplit(url).scheme != "https" or urlsplit(url).hostname not in {
        "image.tmdb.org", "artworks.thetvdb.com", "www.thetvdb.com", "thetvdb.com"
    }:
        raise ValueError("unexpected poster host")
    raw = download(url, image=True)
    if not (raw.startswith(b"\xff\xd8\xff") and raw.endswith(b"\xff\xd9") or raw.startswith(b"\x89PNG\r\n\x1a\n")):
        raise ValueError("expected JPEG or PNG")
    return raw


def write_tags(path, identity, data, video):
    from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm

    media = MP4(path)
    if media.tags is None:
        media.add_tags()
    else:
        media.tags.clear()
    series = bool(identity["episodes"])
    media["stik"] = [10 if series else 9]
    media["hdvd"] = [2 if video.get("width", 0) >= 1800 else int(video.get("width", 0) >= 1200)]
    media["©nam"] = [data["title"]]
    if data.get("date"):
        media["©day"] = [data["date"]]
    if data.get("overview"):
        media["desc"] = [data["overview"][:255]]
        media["ldes"] = [data["overview"]]
    if data.get("genres"):
        media["©gen"] = [", ".join(data["genres"])]
    if series:
        season, number = identity["season"], identity["episodes"][0]
        media["tvsh"] = [data["show"]]
        media["tvsn"], media["tves"] = [season], [number]
        media["tven"] = [f"S{season:02d}E{number:02d}"]
        if data.get("company"):
            media["tvnn"] = [data["company"]]
    credits = {role: [{"name": name} for name in data[role]] for role in ("cast", "directors") if data.get(role)}
    if data.get("company") and not series:
        credits["studio"] = data["company"]
    if credits:
        media["----:com.apple.iTunes:iTunMOVI"] = [MP4FreeForm(plistlib.dumps(credits))]
    if data.get("rating"):
        code = apple_rating(*data["rating"], series)
        if code:
            media["----:com.apple.iTunes:iTunEXTC"] = [MP4FreeForm(code)]
    if data.get("poster"):
        try:
            raw = poster_bytes(data["poster"])
            fmt = MP4Cover.FORMAT_JPEG if raw.startswith(b"\xff") else MP4Cover.FORMAT_PNG
            media["covr"] = [MP4Cover(raw, imageformat=fmt)]
        except Exception:
            # Missing artwork must not discard otherwise valid catalog tags.
            pass
    media.save()
    saved = MP4(path).tags
    for key in media.tags:
        if saved.get(key) != media.tags[key]:
            raise ValueError(f"tag verification failed for {key}")
    return "covr" in saved


def analyze(job, eff):
    if "error" in job:
        raise ValueError(job["error"])
    if "plan" not in job:
        meta = ffprobe_json(eff["ffprobe_bin"], job["src"])
        job.update(meta=meta, plan=apply_quality_policy(build_plan(meta, eff), eff))
    return job["meta"], job["plan"]


def prepare_batch(files, inp, output_dir, eff, previous, catalog):
    jobs = []
    uhd = set()
    if (eff["rename"] or eff["metadata"]) and eff["use_tui"] and sys.stdout.isatty():
        files = track(files, description="Identifying files…", transient=True)
    for src in files:
        if INTERRUPTED:
            break
        dst = output_path_for(src, inp, output_dir)
        job = {"src": src, "dst": dst}
        jobs.append(job)
        if not (eff["rename"] or eff["metadata"]):
            continue
        entry = previous.get(str(src), {})
        if eff["resume"] and eff["rename"] and entry.get("renamed") and isinstance(entry.get("dst"), str):
            saved = Path(entry["dst"])
            if saved.parent == dst.parent and saved.suffix == ".m4v" and saved.is_file():
                if skip_existing(src, saved, True, previous):
                    job["dst"] = saved
                    if saved.stem.endswith(" 4k"):
                        uhd.add(title_key(saved.stem[:-3]))
                    continue
        if not eff["rename"] and skip_existing(src, dst, eff["resume"], previous):
            continue
        try:
            _, plan = analyze(job, eff)
            if plan["encoder_key"] == "skip":
                continue
            try:
                identity = identify(src)
            except (ValueError, TypeError, IndexError):
                identity = {}
            data, warning = {}, None
            if eff["metadata"] and not eff["dry_run"]:
                data, warning = catalog.lookup(identity)
            if not identity:
                warning = "unrecognized filename, keeping original name"
            plan.update(identity=identity, catalog=data, review=warning)
            if eff["rename"] and identity:
                stem = clean_stem(identity, data)
                if len(stem.encode()) > 240:
                    plan["review"] = "title too long, keeping original name"
                    continue
                job["stem"] = stem
                if identity["season"] is None and plan["is_4k"]:
                    uhd.add(title_key(stem))
        except Exception as exc:
            job["error"] = str(exc)

    destinations = {}
    for job in jobs:
        if "stem" in job:
            stem, plan, parent = job["stem"], job["plan"], job["dst"].parent
            if plan["identity"]["season"] is None:
                if plan["is_4k"]:
                    stem += " 4k"
                elif ((plan["video"].get("width") or 0) >= 1800 or plan["video"].get("height") == 1080) and (
                        title_key(stem) in uhd or (parent / f"{stem} 4k.m4v").is_file()):
                    stem += " 1080p"
            job["dst"] = parent / f"{stem}.m4v"
        if eff["rename"] and "error" not in job and job.get("plan", {}).get("encoder_key") != "skip":
            key = unicodedata.normalize("NFC", str(job["dst"])).casefold()
            other = destinations.setdefault(key, job)
            if other is not job:
                other["error"] = job["error"] = f"destination collision: {job['dst']}"
    return jobs


def skip_job(job, eff, previous):
    return "error" not in job and skip_existing(job["src"], job["dst"], eff["resume"], previous)


def preview_note(job, eff):
    note = job.get("plan", {}).get("review")
    if eff["metadata"]:
        note = (note + " · " if note else "") + "catalog lookup deferred"
    return note or ""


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


def destination_id(dst: Path):
    try:
        info = dst.lstat()
        return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]
    except FileNotFoundError:
        return None


def skip_existing(src: Path, dst: Path, resume: bool, previous: dict) -> bool:
    if dst.is_symlink():
        return True
    if not dst.exists():
        return False
    entry = previous.get(str(src), {})
    retryable = {FileState.RUNNING, FileState.PAUSED, FileState.FAILED, "interrupted"}
    return not (resume and entry.get("dst") == str(dst) and entry.get("status") in retryable
                and dst.is_file() and not dst.samefile(src)
                and ("previous_output" not in entry or entry["previous_output"] == destination_id(dst)))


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


def video_colors(plan: dict):
    video = plan.get("video", {})
    if plan.get("is_hdr") or needs_libplacebo_dovi_conversion(plan):
        hlg = video.get("color_transfer") == "arib-std-b67" and not needs_libplacebo_dovi_conversion(plan)
        primaries, transfer, matrix = "bt2020", "arib-std-b67" if hlg else "smpte2084", "bt2020nc"
    else:
        primaries, transfer, matrix = [
            video.get(key) if video.get(key) not in (None, "unknown", "unspecified") else "bt709"
            for key in ("color_primaries", "color_transfer", "color_space")
        ]
    return primaries, transfer, matrix


def build_video_args(plan: Dict[str, Any], eff: Dict[str, Any]) -> List[str]:
    encoder = plan["encoder_key"]
    vt_quality = plan.get("vt_quality", eff["vt_quality"])
    primaries, transfer, matrix = video_colors(plan)
    common = ["-tag:v", "hvc1", "-movflags", "+faststart", "-color_primaries", primaries,
              "-color_trc", transfer, "-colorspace", matrix]
    if encoder in ("videotoolbox_8bit", "videotoolbox_10bit"):
        profile, pixel_format = ("main10", "p010le") if encoder == "videotoolbox_10bit" else ("main", "yuv420p")
        return ["-c:v", "hevc_videotoolbox", "-profile:v", profile, "-pix_fmt", pixel_format,
                "-allow_sw", "1", "-q:v", str(vt_quality)] + common
    if encoder == "libx265_10bit":
        params = "repeat-headers=1"
        if transfer == "smpte2084":
            params += ":hdr10=1:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc"
        return ["-c:v", "libx265", "-preset", eff["x265_preset"], "-crf", str(eff["x265_crf_hdr"]),
                "-pix_fmt", "yuv420p10le", "-x265-params", params] + common
    raise RuntimeError(f"Unknown encoder key: {encoder}")


def build_video_filter_args(plan: Dict[str, Any]) -> List[str]:
    filters = []
    if needs_libplacebo_dovi_conversion(plan):
        filters.append(DOVI_PROFILE5_FILTER)
    if plan.get("apply_sdr_deband"):
        filters.append("deband=1thr=0.02:2thr=0.02:3thr=0.02:range=16")
    # FFmpeg 9 can drop primaries and transfer unless the frames carry them too.
    primaries, transfer, matrix = video_colors(plan)
    filters.append(f"setparams=color_primaries={primaries}:color_trc={transfer}:colorspace={matrix}")
    return ["-vf", ",".join(filters)]


def has_output_subtitles(plan: Dict[str, Any]) -> bool:
    return any(plan["subs"][lang] for lang in ["fra", "eng"])


def planned_audio(plan: dict, eff: dict):
    for lang in ("fra", "eng"):
        stream = plan["audio"][lang]
        if stream:
            yield lang, stream, 2
            channels = int(stream.get("channels") or 0)
            if eff["audio_mode"] == "stereo_plus_multichannel" and channels >= 6:
                yield lang, stream, 8 if channels >= 8 else 6


def append_audio_metadata_args(cmd: List[str], plan: Dict[str, Any], eff: Dict[str, Any]) -> None:
    for i, (lang, _, channels) in enumerate(planned_audio(plan, eff)):
        title = audio_title(lang, channels == 2, channels)
        if eff.get("metadata"):
            language = "Français" if lang == "fra" else "English"
            layout = {2: "Stéréo" if lang == "fra" else "Stereo", 6: "5.1", 8: "7.1"}[channels]
            title = f"{language} · {layout}"
            cmd += [f"-metadata:s:a:{i}", f"handler_name={title}"]
        cmd += [
            f"-metadata:s:a:{i}", f"language={lang}",
            f"-metadata:s:a:{i}", f"title={title}",
            f"-disposition:a:{i}", "default" if i == 0 else "0",
        ]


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
    for i, (_, stream, channels) in enumerate(planned_audio(plan, eff)):
        bitrate = {2: "160k", 6: "384k", 8: "640k"}[channels]
        cmd += ["-map", f"0:{int(stream['index'])}", f"-c:a:{i}", audio_codec,
                f"-ac:a:{i}", str(channels), f"-ar:a:{i}", "48000", f"-b:a:{i}", bitrate]
    append_audio_metadata_args(cmd, plan, eff)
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

def _run_ffmpeg_command(cmd: List[str], progress: ConversionProgress, on_progress: Optional[Callable]):
    diagnostics = deque(maxlen=20)

    def drain(stderr):
        for line in stderr:
            if "frame=" in line and "time=" in line:
                try:
                    parse_progress_line(line, progress)
                    if on_progress:
                        on_progress(progress)
                except Exception as exc:
                    # Keep draining even when the terminal renderer fails.
                    diagnostics.append(f"progress: {exc}"[-500:])
            elif line.strip():
                diagnostics.append(line.strip()[-500:])

    with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.PIPE, text=True, errors="replace") as proc:
        reader = threading.Thread(target=drain, args=(proc.stderr,))
        reader.start()
        while proc.poll() is None:
            if INTERRUPTED:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                break
            time.sleep(0.1)
        reader.join()
        return proc.returncode, "\n".join(diagnostics)


def _duration_seconds(value: Any) -> Optional[float]:
    try:
        duration = parse_time_str(value) if isinstance(value, str) and ":" in value else float(value)
        return duration if math.isfinite(duration) and duration > 0 else None
    except (TypeError, ValueError):
        return None


def output_duration_error(src_meta: dict, out_meta: dict, plan=None, eff=None) -> Optional[str]:
    fallback = _duration_seconds((src_meta.get("format") or {}).get("duration"))
    streams = out_meta.get("streams", [])
    video = [s for s in streams if s.get("codec_type") == "video" and not disp_of(s).get("attached_pic")]
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    if len(video) != 1:
        return f"expected one video stream, found {len(video)}"
    pairs = [(video[0], plan["video"] if plan else {})]
    if plan is not None:
        expected = list(planned_audio(plan, eff))
        if len(audio) != len(expected):
            return f"expected {len(expected)} audio streams, found {len(audio)}"
        for i, (out, (lang, source, channels)) in enumerate(zip(audio, expected)):
            if tags_of(out).get("language") != lang or out.get("channels") != channels:
                return f"audio {i} expected {lang} {channels}ch, found {tags_of(out).get('language')} {out.get('channels')}ch"
            pairs.append((out, source))
        expected_subs = [lang for lang in ("fra", "eng") for _ in plan["subs"][lang]]
        subs = [s for s in streams if s.get("codec_type") == "subtitle"]
        if [tags_of(s).get("language") for s in subs] != expected_subs or any(
                s.get("codec_name") != "mov_text" for s in subs):
            return f"expected mov_text subtitle tracks {expected_subs}, found {[tags_of(s).get('language') for s in subs]}"
    else:
        pairs.extend((out, {}) for out in audio)

    for i, (out, source) in enumerate(pairs):
        target = (_duration_seconds(source.get("duration"))
                  or _duration_seconds(tags_of(source).get("DURATION")) or fallback)
        actual = _duration_seconds(out.get("duration"))
        if actual is None:
            return f"missing output {out['codec_type']} duration for stream {i}"
        if target and target > 60 and target - actual > 30 and actual < target * 0.95:
            return f"output {out['codec_type']} duration {actual:.2f}s for stream {i} is shorter than source {target:.2f}s"
    return None


def convert_one(src: Path, dst: Path, eff: Dict[str, Any], audio_codec: str,
                sfile: Path, lfile: Path,
                on_progress: Optional[Callable] = None,
                meta: Optional[Dict[str, Any]] = None,
                plan: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Process single MKV file. Returns result dict."""
    started = time.time()
    row: Dict[str, Any] = {"src": str(src), "ts_start": now_iso(), "dst": str(dst)}
    if eff.get("rename"):
        row["renamed"] = True
    progress = ConversionProgress()
    previous_output = destination_id(dst)
    stage = "planning"
    if previous_output and skip_existing(src, dst, eff["resume"], read_state(sfile)["files"]):
        return {**row, "status": FileState.SKIPPED_EXISTS}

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

        with tempfile.TemporaryDirectory(dir=dst.parent, prefix=".mkv_curator-") as work:
            commands = build_conversion_commands(eff["ffmpeg_bin"], src, Path(work) / "output.m4v",
                                                 plan, audio_codec, eff)
            row["commands"] = [{"stage": c["stage"], "argv": c["argv"]} for c in commands]
            append_log(lfile, {"event": "planned", **row})
            update_file_state(sfile, src, dst, FileState.RUNNING,
                              {"previous_output": previous_output, "renamed": bool(eff.get("rename"))})
            append_log(lfile, {"event": "running", "src": str(src), "dst": str(dst),
                               "command_count": len(commands)})

            for i, command in enumerate(commands):
                stage = command["stage"]
                if INTERRUPTED:
                    raise InterruptedError("Interrupted")
                append_log(lfile, {"event": "stage_running", "stage": stage, "src": str(src),
                                   "dst": str(command["output"]), "argv": command["argv"]})
                rc, detail = _run_ffmpeg_command(command["argv"], ConversionProgress() if i else progress,
                                                 None if i else on_progress)
                if INTERRUPTED:
                    raise InterruptedError("Interrupted")
                if rc:
                    row["returncode"] = rc
                    raise RuntimeError(f"{stage} failed (exit {rc}): {detail}")

            stage = "validation"
            candidate = commands[-1]["output"]
            probe_out = ffprobe_json(eff["ffprobe_bin"], candidate)
            error = output_duration_error(meta, probe_out, plan, eff)
            if error:
                raise RuntimeError(error)
            warnings = [plan["review"]] if plan.get("review") else []
            if eff.get("metadata"):
                data = plan.get("catalog")
                row.update(metadata_status="review", artwork=False)
                if data:
                    stage = "metadata"
                    tagged = Path(work) / "tagged.m4v"
                    try:
                        # Keep a verified fallback even if tagging or revalidation fails.
                        if len(commands) > 1:
                            commands[0]["output"].unlink(missing_ok=True)
                        shutil.copyfile(candidate, tagged)
                        artwork = write_tags(tagged, plan["identity"], data, plan["video"])
                        checked = ffprobe_json(eff["ffprobe_bin"], tagged)
                        if output_duration_error(meta, checked, plan, eff):
                            raise ValueError("tagged stream validation failed")
                        if artwork and not any(disp_of(s).get("attached_pic") for s in checked["streams"]):
                            raise ValueError("poster missing")
                        row.update(metadata_status="tagged", provider=data["provider"],
                                   metadata_language=data["language"], artwork=artwork)
                        candidate = tagged
                        if not artwork:
                            warnings.append("poster unavailable, review artwork")
                    except Exception:
                        warnings.append("tagging failed, kept verified untagged media")
            if not any(plan["audio"].values()):
                warnings.append("no selected audio streams, output is silent")
            if any(s.get("codec_type") == "data" for s in probe_out.get("streams", [])):
                warnings.append("output still has data stream")
            if warnings:
                row["warning"] = ", ".join(warnings)

            stage = "publish"
            if INTERRUPTED:
                raise InterruptedError("Interrupted")
            if destination_id(dst) != previous_output:
                raise RuntimeError("destination changed during conversion")
            os.replace(candidate, dst)
            row.update(status=FileState.DONE, output_size_mb=sizeof_mb(dst),
                       frames_encoded=progress.frame, avg_speed=round(progress.speed, 2))

    except Exception as exc:
        status = "interrupted" if INTERRUPTED else FileState.FAILED
        row.update(status=status, error=str(exc), failed_stage=stage)

    row.update(elapsed_sec=round(time.time() - started, 2), ts_end=now_iso())
    extra = {key: row[key] for key in ("error", "failed_stage", "returncode", "renamed", "metadata_status",
                                      "provider", "metadata_language", "artwork", "warning") if key in row}
    if row["status"] != FileState.DONE:
        extra["previous_output"] = previous_output
    update_file_state(sfile, src, dst, row["status"], extra)
    event = "validation_failed" if row.get("failed_stage") == "validation" and not INTERRUPTED else row["status"]
    append_log(lfile, {"event": event, "src": str(src), "dst": str(dst), "warning": row.get("warning"),
                       "dovi_conversion": plan.get("dovi_conversion") if plan else None, **extra})
    return row


def handle_interrupt(signum, frame):
    global INTERRUPTED
    INTERRUPTED = True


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
    ffmpeg_bin = args.ffmpeg_bin if args.ffmpeg_bin is not None else cfg_get(cfg, "paths", "ffmpeg_bin", "ffmpeg")
    ffprobe_bin = args.ffprobe_bin if args.ffprobe_bin is not None else cfg_get(cfg, "paths", "ffprobe_bin", "ffprobe")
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
    keep_audio_langs, audio_vfq_policy = language_settings(
        args.keep_audio_langs if args.keep_audio_langs is not None else cfg_get(cfg, "audio", "keep_languages", ["fra", "eng"]),
        "audio", sanitize_vfq_policy(cfg_get(cfg, "audio", "vfq_policy", "exclude")))
    keep_sub_langs, sub_vfq_policy = language_settings(
        args.keep_sub_langs if args.keep_sub_langs is not None else cfg_get(cfg, "subtitles", "keep_languages", ["fra", "eng"]),
        "subtitles", sanitize_vfq_policy(cfg_get(cfg, "subtitles", "vfq_policy", "exclude")))
    allow_sdh_fallback = args.allow_sdh_fallback or as_bool(cfg_get(cfg, "subtitles", "allow_sdh_fallback", False))
    console_style = args.console_style if args.console_style is not None else cfg_get(cfg, "report", "console_style", "rich")
    write_json = as_bool(args.write_json if args.write_json is not None else cfg_get(cfg, "report", "write_json", True), True)
    write_jsonl = as_bool(args.write_jsonl if args.write_jsonl is not None else cfg_get(cfg, "report", "write_jsonl", True), True)
    report_filename = args.report_filename if args.report_filename is not None else cfg_get(cfg, "report", "report_filename", f"{APP_NAME}_report.json")
    mp4_chapters = args.mp4_chapters if args.mp4_chapters is not None else cfg_get(cfg, "behavior", "mp4_chapters", "drop")
    map_metadata = as_bool(args.map_metadata if args.map_metadata is not None else cfg_get(cfg, "behavior", "map_metadata", False), False)
    use_tui = not args.plain and as_bool(cfg_get(cfg, "report", "tui", True), True)
    rename = args.rename or as_bool(cfg_get(cfg, "behavior", "rename", False))
    metadata = args.metadata or as_bool(cfg_get(cfg, "behavior", "metadata", False))
    if metadata:
        map_metadata = False
    return {"rename": rename, "metadata": metadata, "output_dir": output_dir, "ffmpeg_bin": ffmpeg_bin, "ffprobe_bin": ffprobe_bin, "recursive": recursive, "resume": resume, "dry_run": args.dry_run, "vt_quality": vt_quality, "vt_quality_sdr_1080p": vt_quality_sdr_1080p, "vt_quality_sdr_4k": vt_quality_sdr_4k, "vt_quality_hdr": vt_quality_hdr, "sdr_deband": sdr_deband, "x265_preset": x265_preset, "x265_crf_hdr": x265_crf_hdr, "sdr_encoder": sdr_encoder, "hdr_encoder": hdr_encoder, "dovi_policy": dovi_policy, "force_encoder": force_encoder, "audio_mode": audio_mode, "subtitle_mode": subtitle_mode, "keep_audio_langs": keep_audio_langs, "keep_sub_langs": keep_sub_langs, "audio_vfq_policy": audio_vfq_policy, "sub_vfq_policy": sub_vfq_policy, "allow_sdh_fallback": allow_sdh_fallback, "console_style": console_style, "write_json": write_json, "write_jsonl": write_jsonl, "report_filename": report_filename, "mp4_chapters": mp4_chapters, "map_metadata": map_metadata, "use_tui": use_tui}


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
            c.print(Panel(Text(text), title="Warnings", border_style="red"))
        if report_path:
            c.print(Panel(str(report_path), title="JSON report written", border_style="green"))
    else:
        print(f"{APP_NAME} v{APP_VERSION} summary")
        print(f"Files scanned: {total}")
        print(f"Converted: {converted} | Skipped: {skipped} | Failed: {failed}")
        print(f"DOVI files: {len(dovi)} | DOVI -> VT10: {len(dovi_vt)}")
        for row in warnings:
            print(f"WARNING: {row['src']}: {row['warning']}")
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

def run_dry_run_recap(jobs, eff, prev_files):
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
        task = progress.add_task("Analyzing files...", total=len(jobs))
        for job in jobs:
            if INTERRUPTED:
                return 130
            src, dst = job["src"], job["dst"]
            try:
                if skip_job(job, eff, prev_files):
                    results.append({"src": src, "dst": dst, "status": FileState.SKIPPED_EXISTS})
                else:
                    _, plan = analyze(job, eff)
                    status = FileState.SKIPPED_DOVI if plan["encoder_key"] == "skip" else "planned"
                    results.append({"src": src, "dst": dst, "plan": plan, "status": status, "note": preview_note(job, eff)})
            except Exception as e:
                results.append({"src": src, "dst": dst, "error": str(e), "status": "failed"})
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
        base = escape(r["src"].name)
        if eff["rename"]:
            base += f" → {escape(r['dst'].name)}"
        if r["status"] == "failed":
            table.add_row(base, "[red]FAILED[/]", "-", "-", Text(r["error"]))
        elif r["status"] == "skipped_exists":
            table.add_row(base, "-", "-", "-", "[yellow]SKIP: Exists[/]")
        elif r["status"] == FileState.SKIPPED_DOVI:
            table.add_row(base, r["plan"]["classification"], "-", "-", "[yellow]SKIP: DOVI policy[/]")
        else:
            p = r["plan"]
            notes = [r["note"]] if r["note"] else []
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

def run_conversion_dashboard(jobs, root, sfile, lfile, eff, audio_codec, prev_files):
    """Live dashboard showing per-file progress, speed, and status."""
    console = Console()
    failures = 0
    results = []
    
    # Pre-filter files based on resume/exists logic to get accurate total
    queue = []
    for job in jobs:
        src, dst = job["src"], job["dst"]
        if skip_job(job, eff, prev_files):
            results.append({"src": str(src), "dst": str(dst), "status": FileState.SKIPPED_EXISTS})
            continue
        queue.append(job)

    if not queue:
        console.print("[yellow]All files already processed or skipped.[/]")
        return 0

    total_files = len(queue)
    
    with Live(console=console, refresh_per_second=4, vertical_overflow="visible") as live:
        for i, job in enumerate(queue, 1):
            if INTERRUPTED: break
            src, dst = job["src"], job["dst"]
            
            # Setup initial display for this file
            current_status = {
                "file": escape(src.name),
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
                meta, plan = analyze(job, eff)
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
                    live.console.print(f"FAILED: {src.name}: {row['error']}", style="red", markup=False)
                elif row.get("status") == FileState.DONE:
                    live.console.print(f"DONE: {src.name} -> {dst.name}", style="green", markup=False)

            except Exception as exc:
                failures += 1
                results.append({"src": str(src), "dst": str(dst), "status": FileState.FAILED, "error": str(exc)})
                live.console.print(f"FAILED: {src.name}: {exc}", style="red", markup=False)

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
    parser.add_argument("--rename", action="store_true", help="Clean movie and episode filenames without moving folders")
    parser.add_argument("--metadata", action="store_true", help="Fetch French-first metadata, embed posters and simplify audio labels")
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
    try:
        eff = effective_settings(args, cfg)
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    if args.print_effective_config:
        print_effective_config(eff, config_path)
        return 0

    for tool in ("ffmpeg_bin", "ffprobe_bin"):
        binary = eff[tool]
        if not isinstance(binary, str) or not shutil.which(binary):
            print(f"{tool} not found or not executable: {binary}. Check your config or PATH.", file=sys.stderr)
            return 2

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

    providers = cfg.get("providers", {})
    if eff["metadata"] and not isinstance(providers, dict):
        print("Configuration error: use a [providers] table", file=sys.stderr)
        return 2
    catalog = Catalog(providers) if eff["metadata"] and not eff["dry_run"] else None
    jobs = prepare_batch(files, inp, output_dir, eff, prev_files, catalog)
    if INTERRUPTED:
        return 130
    if eff["dry_run"] and eff["use_tui"]:
        return run_dry_run_recap(jobs, eff, prev_files)

    if eff["use_tui"]:
        return run_conversion_dashboard(jobs, root, sfile, lfile, eff, args.audio_codec, prev_files)

    # 3. PLAIN MODE (Legacy / Automation)
    failures = 0
    results = []
    for job in jobs:
        if INTERRUPTED: break
        src, dst = job["src"], job["dst"]
        if skip_job(job, eff, prev_files):
            results.append({"src": str(src), "dst": str(dst), "status": FileState.SKIPPED_EXISTS})
            print(f"SKIP existing: {dst}")
            continue

        try:
            meta, plan = analyze(job, eff)
            for line in report_lines(src, dst, plan, eff): print(line)

            if eff["dry_run"]:
                if preview_note(job, eff):
                    print("  " + preview_note(job, eff))
                if plan["encoder_key"] == "skip":
                    print("  SKIP: DOVI policy")
                    results.append({"src": str(src), "dst": str(dst), "status": FileState.SKIPPED_DOVI})
                    continue
                commands = build_conversion_commands(eff["ffmpeg_bin"], src, dst.parent / "<temporary>" / "output.m4v", plan, args.audio_codec, eff)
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
