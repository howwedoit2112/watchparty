"""
WatchParty — a Discord watch-party bot + synchronized web player.

Architecture:
  * FastAPI app on :8090
      - /                      shared player page (one link, everyone opens it)
      - /api/library           movies + TV shows scanned from the NAS
      - /api/stream/{sid}      direct HTTP range streaming (browser-safe codecs)
      - /api/transcode/{sid}   on-the-fly ffmpeg remux/transcode (HEVC/MKV/etc)
      - /api/poster/{sid}      poster image
      - /ws/{sid}              WebSocket: shared master clock, broadcast to all clients
  * discord.py bot (same process)
      - /play /pause /resume /seek /status /library /end

Resume semantics:
  * The session holds the master position. "Play" with no offset resumes from it.
  * When the last viewer disconnects mid-play, the clock freezes (auto-pause),
    so rejoining later continues exactly where it left off.
  * /end (or the ws "end" message) closes the session; clients show an ended screen.
"""
import asyncio
import collections
import json
import logging
import logging.handlers
import os
import platform
import shutil
import re
import secrets
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Literal
from urllib.parse import unquote

import discord
from discord import app_commands
from discord.ext import commands
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

# ---------------------------------------------------------------- config
BASE = Path(__file__).resolve().parent
CONFIG = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
PORT = int(CONFIG.get("port", 8090))
BIND = CONFIG.get("bind", "0.0.0.0")
# PIN THE TRANSCODER. The ffmpeg that PATH happens to resolve has been the
# source of a real, silent, hours-long defect: the scoop-installed 9.0.1 build
# stops emitting the AUDIO stream after ~7,300s of continuous encoding (video
# keeps going, the PMT's audio entry loses its parameters, nothing is logged).
# The SAME command line on 9.0.2 (gyan/WinGet) and on BtbN n9.0.1 ran the full
# 2h20m with perfect audio, so the binary is the variable, not the file, the
# flags or the settings. Never rely on PATH for this: pin both in config.json.
def _pinned_tool(key: str) -> str:
    """Return the configured binary path; never silently fall back to PATH.

    The ffmpeg that PATH happened to resolve once shipped a build that silently
    stopped emitting audio after ~7,300s of encoding. Requiring an explicit,
    existing binary in config.json is the only way the pin actually protects
    every deployment.
    """
    raw = str(CONFIG.get(key) or "").strip()
    if not raw:
        raise SystemExit(f"config.json: {key!r} is required - pin an absolute path to a known-good binary")
    path = Path(raw)
    if not path.is_absolute():
        raise SystemExit(f"config.json: {key} must be an absolute path: {raw}")
    if not path.is_file():
        raise SystemExit(f"config.json: {key} does not exist: {raw}")
    return raw


FFMPEG_BIN = _pinned_tool("ffmpeg")
FFPROBE_BIN = _pinned_tool("ffprobe")
MOVIES_DIR = Path(CONFIG.get("movies_dir", "X:/Movies"))
TV_DIR = Path(CONFIG.get("tv_dir", "X:/TV Shows"))
BOT_TOKEN = CONFIG.get("bot_token", "") or os.environ.get("WATCHPARTY_BOT_TOKEN", "")
BASE_URL = (CONFIG.get("base_url") or f"http://127.0.0.1:{PORT}").rstrip("/")
AUTH_TOKEN = CONFIG.get("auth_token", "")
# HLS video encoder. "nvenc" (default) uses the GPU; "x264" runs libx264 on
# the CPU, which stays fast when a game is saturating the GPU (NVENC can drop
# to <0.2x realtime under a 96%-busy GPU, leaving clients buffering forever).
HLS_ENCODER = str(CONFIG.get("hls_encoder", "nvenc")).strip().lower()
if HLS_ENCODER not in ("nvenc", "x264"):
    raise SystemExit("config.json: hls_encoder must be 'nvenc' or 'x264'")

def _hls_video_encoder_args() -> list:
    if HLS_ENCODER == "x264":
        return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
                "-maxrate", "10M", "-bufsize", "16M",
                "-pix_fmt", "yuv420p", "-g", "48", "-keyint_min", "48"]
    return ["-c:v", "h264_nvenc", "-preset", "p3", "-rc", "vbr", "-cq", "21",
            "-b:v", "0", "-maxrate", "10M", "-bufsize", "16M",
            "-pix_fmt", "yuv420p", "-g", "48", "-keyint_min", "48"]

# ---------------------------------------------------------------- logging
# This app used to report everything through bare print() and the launcher
# starts python with `start /min` — so every line went into a minimized
# console window that nobody reads. The launcher even advertised
# C:\watchparty\server.log, a file nothing ever wrote (0 bytes since 10/11).
# One rotating file (plus the console, for when it IS watched) fixes that.
LOG_DIR = BASE / "logs"
LOG_FILE = LOG_DIR / "watchparty.log"
LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"


def _setup_logging() -> "logging.Logger":
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter(LOG_FORMAT, "%Y-%m-%d %H:%M:%S")
    fh = logging.handlers.RotatingFileHandler(
        LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt)
    fh.setLevel(logging.INFO)
    handlers: list = [fh]
    stream = sys.stdout or sys.stderr
    if stream is not None:                  # pythonw leaves both None
        sh = logging.StreamHandler(stream)
        sh.setFormatter(fmt)
        sh.setLevel(logging.INFO)
        handlers.append(sh)
    root = logging.getLogger()
    root.handlers[:] = handlers
    root.setLevel(logging.INFO)
    # uvicorn.access fires on EVERY request — including one per HLS segment,
    # i.e. thousands per movie. Third-party chatter stays out of the file.
    for noisy in ("uvicorn.access", "discord", "discord.gateway", "discord.client", "websockets"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return logging.getLogger("watchparty")


log = _setup_logging()
PROCESS_STARTED = time.time()

# ---------------------------------------------------------------- request audit log
# Every meaningful request / control action records WHO did WHAT. Stored as JSONL
# under logs/ (gitignored) and mirrored in a bounded deque for the admin console.
AUDIT_PATH = LOG_DIR / "requests.jsonl"
AUDIT_MAX = 500
AUDIT_LOG: "collections.deque[dict]" = collections.deque(maxlen=AUDIT_MAX)
_AUDIT_LOCK = threading.Lock()


def audit(action: str, actor: str = "system", source: str = "server",
          detail: str = "", ip: str | None = None, ok: bool = True) -> None:
    """Record one request/action. Never pass tokens, URLs with ?t= or secrets."""
    try:
        now = time.time()
        entry = {
            "ts": round(now, 3),
            "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
            "actor": (str(actor) if actor else "unknown")[:80],
            "source": source,
            "action": str(action)[:160],
            "detail": str(detail or "")[:400],
            "ok": bool(ok),
        }
        if ip:
            entry["ip"] = str(ip)[:64]
        with _AUDIT_LOCK:
            AUDIT_LOG.append(entry)
            try:
                LOG_DIR.mkdir(parents=True, exist_ok=True)
                with open(AUDIT_PATH, "a", encoding="utf-8") as f:
                    f.write(json.dumps(entry, ensure_ascii=False) + "\n")
                if AUDIT_PATH.stat().st_size > 400_000:
                    keep = [json.dumps(e, ensure_ascii=False) for e in list(AUDIT_LOG)]
                    tmp = AUDIT_PATH.with_suffix(".jsonl.tmp")
                    tmp.write_text("\n".join(keep) + "\n", encoding="utf-8")
                    os.replace(tmp, AUDIT_PATH)
            except Exception:
                log.exception("audit file write failed")
    except Exception:
        log.exception("audit failed")


def _audit_load() -> None:
    try:
        if not AUDIT_PATH.is_file():
            return
        rows = AUDIT_PATH.read_text(encoding="utf-8", errors="replace").splitlines()[-AUDIT_MAX:]
        for line in rows:
            try:
                entry = json.loads(line)
                if isinstance(entry, dict):
                    AUDIT_LOG.append(entry)
            except Exception:
                continue
    except Exception:
        log.warning("audit log load failed", exc_info=True)


VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".webm", ".m4v", ".mov", ".wmv", ".ts", ".mpg", ".mpeg"}
POSTER_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
SUB_EXTS = {".srt", ".ass", ".vtt"}

# ---------------------------------------------------------------- library scan
def _clean_name(folder: str) -> str:
    return re.sub(r"\s*\{[^}]*\}\s*$", "", folder).strip()

def _parse_episode(fname: str):
    m = re.match(r"^(?P<show>.+?)\s*-\s*S(?P<s>\d{1,3})E(?P<e>\d{1,3})\s*(?:-\s*(?P<t>.*?))?\.[A-Za-z0-9]+$", fname)
    if not m:
        return None
    return int(m.group("s")), int(m.group("e")), (m.group("t") or "").strip()

def scan_library():
    movies, shows = [], {}
    if MOVIES_DIR.is_dir():
        for d in sorted(MOVIES_DIR.iterdir()):
            if not d.is_dir():
                continue
            vids = [f for f in d.iterdir() if f.is_file() and f.suffix.lower() in VIDEO_EXTS]
            if not vids:
                continue
            vid = max(vids, key=lambda f: f.stat().st_size)
            poster = next((f for f in d.iterdir() if f.suffix.lower() in POSTER_EXTS and f.name.lower().startswith("poster")), None)
            movies.append({
                "id": f"m::{d.name}",
                "title": _clean_name(d.name),
                "file": str(vid),
                "poster": str(poster) if poster else None,
                "subs": [str(f) for f in d.iterdir() if f.suffix.lower() in SUB_EXTS],
            })
    if TV_DIR.is_dir():
        for d in sorted(TV_DIR.iterdir()):
            if not d.is_dir():
                continue
            title = _clean_name(d.name)
            seasons = {}
            for sd in d.iterdir():
                if not sd.is_dir() or not re.match(r"^Season\s*\d+$", sd.name, re.I):
                    continue
                sn = int(re.search(r"\d+", sd.name).group())
                for f in sd.iterdir():
                    if not f.is_file() or f.suffix.lower() not in VIDEO_EXTS:
                        continue
                    ep = _parse_episode(f.name)
                    if not ep:
                        continue
                    s, e, etitle = ep
                    seasons.setdefault(s, []).append({
                        "id": f"t::{d.name}::{sn:02d}::{e:02d}",
                        "season": s, "episode": e, "title": etitle,
                        "file": str(f),
                        "subs": [str(x) for x in sd.iterdir() if x.suffix.lower() in SUB_EXTS and x.stem.split(".")[0] == f.stem.split(".")[0]],
                    })
            if seasons:
                poster = next((f for f in d.iterdir() if f.suffix.lower() in POSTER_EXTS and f.name.lower().startswith("poster")), None)
                ep_count = sum(len(v) for v in seasons.values())
                shows[title] = {
                    "id": f"t::{d.name}",
                    "title": title,
                    "poster": str(poster) if poster else None,
                    "seasons": {str(k): sorted(v, key=lambda x: x["episode"]) for k, v in sorted(seasons.items())},
                    "episodes": ep_count,
                }
    return {"movies": movies, "shows": sorted(shows.values(), key=lambda s: s["title"].lower())}

LIB_CACHE_FILE = BASE / "library_cache.json"
LIB_TTL = 300.0          # soft TTL: after this we refresh in the BACKGROUND
LIB_COLD_WAIT = 180.0    # cold cache: max wait for the first scan (run off-loop)

# in-process cache entry: {"data":..., "ts":float}
_LIBRARY = {"data": None, "ts": 0.0}
_LIB_LOCK = threading.Lock()
_LIB_REFRESHING = threading.Event()   # single-flight guard


def _load_library_disk():
    """Load the persisted scan. Instant, even on a cold NAS mount."""
    try:
        with open(LIB_CACHE_FILE, "r", encoding="utf-8") as f:
            blob = json.load(f)
        data = blob.get("data")
        if data and data.get("movies") is not None and data.get("shows") is not None:
            return data, float(blob.get("ts", 0))
    except Exception as e:
        log.warning("library cache load failed: %s", e)
    return None, 0.0


def _save_library_disk(data, ts):
    try:
        tmp = LIB_CACHE_FILE.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"ts": ts, "data": data}, f)
        os.replace(tmp, LIB_CACHE_FILE)
    except Exception as e:
        log.warning("library cache save failed: %s", e)


def _refresh_library_offloop():
    """Run the (slow, NAS-bound) scan in a worker thread and persist it.

    Single-flight: concurrent callers share one scan instead of stacking up
    on the shared drive. Never raises into the caller.
    """
    if _LIB_REFRESHING.is_set():
        return
    _LIB_REFRESHING.set()

    def _work():
        try:
            t0 = time.time()
            data = scan_library()
            with _LIB_LOCK:
                _LIBRARY["data"] = data
                _LIBRARY["ts"] = time.time()
            _save_library_disk(data, time.time())
            log.info("library refreshed in %.1fs (%d movies, %d shows)",
                     time.time() - t0, len(data["movies"]), len(data["shows"]))
        except Exception as e:
            log.exception("library refresh failed")
        finally:
            _LIB_REFRESHING.clear()

    threading.Thread(target=_work, name="lib-refresh", daemon=True).start()


def ensure_library_loaded():
    """Preload the on-disk cache at STARTUP (never blocks on a NAS scan)."""
    with _LIB_LOCK:
        if _LIBRARY["data"] is not None:
            return
    data, ts = _load_library_disk()
    if data is not None:
        with _LIB_LOCK:
            _LIBRARY["data"] = data
            _LIBRARY["ts"] = ts
        age = time.time() - ts
        log.info("library loaded from cache (%d movies, %d shows, %.1fh old)",
                 len(data["movies"]), len(data["shows"]), age / 3600)
    # kick a background refresh if the disk copy is stale (or absent)
    if data is None or time.time() - ts > LIB_TTL:
        _refresh_library_offloop()


async def get_library_async(force=False):
    """Async wrapper for get_library.

    A warm cache returns instantly. On a COLD cache this waits for the scan to
    finish rather than giving up early and returning an empty library (which
    would make /play report "not found" for a title that IS in the library).
    Callers have already deferred, and Discord's deferred follow-up window is
    15 minutes, so blocking a worker thread here is safe and correct.
    """
    with _LIB_LOCK:
        if _LIBRARY["data"] is not None and not force:
            stale = (time.time() - _LIBRARY["ts"]) > LIB_TTL
            if not stale:
                return _LIBRARY["data"]
    return await asyncio.to_thread(get_library, force)


def get_library(force=False):
    """Return the library WITHOUT blocking the event loop on a NAS scan.

    - warm cache  -> instant
    - stale cache -> instant return + background refresh (never a 60s stall)
    - cold cache  -> waits for the (single-flight) scan, then returns it
    """
    with _LIB_LOCK:
        data = _LIBRARY["data"]
        ts = _LIBRARY["ts"]

    stale = force or data is None or (time.time() - ts) > LIB_TTL
    if not stale:
        return data

    # Cold cache: nothing to serve, so waiting is the only way to answer
    # correctly. The old code blocked the EVENT LOOP for the full scan (~60s on
    # a cold NAS) and blew past Discord's 3s interaction deadline.
    if data is None:
        _refresh_library_offloop()
        deadline = time.time() + LIB_COLD_WAIT
        while time.time() < deadline:
            time.sleep(0.05)
            with _LIB_LOCK:
                if _LIBRARY["data"] is not None:
                    return _LIBRARY["data"]
            if not _LIB_REFRESHING.is_set():
                break   # scan finished but produced nothing
        # last resort: the on-disk cache
        disk, dts = _load_library_disk()
        if disk is not None:
            with _LIB_LOCK:
                _LIBRARY["data"] = disk
                _LIBRARY["ts"] = dts
            return disk
        return {"movies": [], "shows": []}

    _refresh_library_offloop()
    return data

# ---------------------------------------------------------------- codec probe
def audio_copy_ok(codec: str | None) -> bool:
    """Can the browser take this audio codec as-is inside fMP4? (aac/mp3 only)"""
    return codec in {"aac", "mp3"}

# Subtitle codecs a browser can render as WebVTT once converted from TEXT.
TEXT_SUB_CODECS = {"ass", "ssa", "subrip", "srt", "mov_text", "webvtt", "text"}
# Bitmap subtitle codecs: cannot be converted to text, so they must be BURNED
# into the video (host-only, session-wide — it changes the shared encode).
IMAGE_SUB_CODECS = {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub"}

def _lang_label(lang: str, title: str, codec: str) -> str:
    """Human label for a track, e.g. 'Japanese · Original Broadcast Audio'."""
    names = {"eng": "English", "en": "English", "jpn": "Japanese", "ja": "Japanese",
             "jap": "Japanese", "spa": "Spanish", "fre": "French", "fra": "French",
             "ger": "German", "deu": "German", "por": "Portuguese", "ita": "Italian",
             "rus": "Russian", "kor": "Korean", "chi": "Chinese", "zho": "Chinese",
             "ara": "Arabic", "hin": "Hindi", "und": "", "": ""}
    langname = names.get((lang or "").lower(), (lang or "").upper())
    t = (title or "").strip()
    # Titles from release groups often already repeat the language
    # ("English English-SRT", "Stereo"); don't duplicate it.
    if t and langname and t.lower().startswith(langname.lower()):
        t = t[len(langname):].lstrip(" -_·")
    if langname and t:
        out = f"{langname} · {t}"
    else:
        out = langname or t
    return out or "Unknown"

def probe_media(path: str) -> dict:
    """ffprobe a file -> delivery decision, duration, and selectable tracks."""
    info = {"delivery": "transcode", "copy_video": False, "copy_audio": False,
            "duration": 0.0, "audio_tracks": [], "sub_tracks": []}
    try:
        out = subprocess.run(
            [FFPROBE_BIN, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path],
            capture_output=True, timeout=30,
        )
        d = json.loads(out.stdout.decode("utf-8", "replace"))
        info["duration"] = float(d.get("format", {}).get("duration", 0) or 0)
        vcodec = acodec = None
        audio_tracks, sub_tracks = [], []
        for st in d.get("streams", []):
            ct = st.get("codec_type")
            tags = st.get("tags", {}) or {}
            disp = st.get("disposition", {}) or {}
            if ct == "audio":
                codec = st.get("codec_name")
                if acodec is None:
                    acodec = codec
                audio_tracks.append({
                    "index": st.get("index"),
                    "codec": codec,
                    "channels": st.get("channels"),
                    "lang": (tags.get("language") or "").lower(),
                    "title": tags.get("title") or "",
                    "default": bool(disp.get("default")),
                    "label": _lang_label(tags.get("language") or "", tags.get("title") or "", codec or ""),
                })
            elif ct == "subtitle":
                codec = (st.get("codec_name") or "").lower()
                is_text = codec in TEXT_SUB_CODECS
                sub_tracks.append({
                    "index": st.get("index"),
                    "codec": codec,
                    "lang": (tags.get("language") or "").lower(),
                    "title": tags.get("title") or "",
                    "is_text": is_text,
                    "is_image": codec in IMAGE_SUB_CODECS,
                    "default": bool(disp.get("default")),
                    "label": _lang_label(tags.get("language") or "", tags.get("title") or "", codec),
                })
            elif ct == "video" and vcodec is None:
                vcodec = st.get("codec_name")
        ext = Path(path).suffix.lower()
        # ROUTE BY ACTUAL CONTAINER, NOT EXTENSION — .mp4 files that are
        # really MPEG-TS (stream rips) crash direct delivery.
        fmt_name = (d.get("format", {}).get("format_name") or "").lower()
        container_ok = any(c in fmt_name for c in ("mp4", "m4v", "mov", "webm"))
        if vcodec in {"vp8", "vp9", "av01"} and acodec in {"opus", "vorbis"} and "webm" in fmt_name:
            info.update(delivery="direct", copy_video=True, copy_audio=True)
        else:
            v_ok = vcodec == "h264"
            a_ok = audio_copy_ok(acodec)
            info["copy_video"] = v_ok
            info["copy_audio"] = a_ok
            if v_ok and a_ok:
                info["delivery"] = "direct" if container_ok else "remux"
            elif v_ok:
                info["delivery"] = "transcode"   # audio-only encode, video copy
            else:
                info["delivery"] = "transcode"   # video encode (nvenc)
        # ---- transport upgrade for track switching -------------------------
        # A file the browser plays happily as-is still needs the HLS pipeline
        # when it has MULTIPLE audio tracks: <video> cannot switch audio
        # streams, so direct delivery silently locks everyone to track 0 (the
        # English dub) and no audio switch is possible. Same for bitmap subs,
        # which can only be delivered burned-in. Cheap case is a remux — the
        # h264 video is copied and only audio is re-muxed.
        tracks_need_hls = len(audio_tracks) > 1 or any(x.get("is_image") for x in sub_tracks)
        if info["delivery"] == "direct" and tracks_need_hls:
            info["delivery"] = "remux" if info["copy_video"] else "transcode"
        info["audio_tracks"] = audio_tracks
        info["sub_tracks"] = sub_tracks
    except Exception as e:
        log.warning("probe failed for %s: %s", path, e)
    return info

# ---------------------------------------------------------------- sessions
SESSION_WS: dict[str, set] = {}
SESSION_CHAT: dict[str, list] = {}  # sid -> recent chat messages (max 100)
# sid -> {viewer_id: {"ws": ws, "nickname": str|None}} — the "watching now"
# roster driving the viewers box in the chat panel. Every CONNECTION gets an
# entry, named or not; the id is stable for the connection's life so chat
# attribution and the roster agree.
SESSION_VIEWERS: dict[str, dict[str, dict]] = {}

class Session:
    def __init__(self, item, show_title=None, season=None, episode=None, shelf=None):
        self.id = uuid.uuid4().hex[:8]
        self.item = item
        self.show_title = show_title
        self.season = season
        self.episode = episode
        self.created = time.time()
        self.last_activity = time.time()
        self.state = "waiting"                # waiting | playing | paused | ended
        self.started_at = 0.0
        self.offset = 0.0
        self.duration = 0.0
        self.channel_id = None
        self.shelf = shelf                      # "movies" | "shows" | None (browse session)
        if item is None:
            # Browse session: no media yet. duration 0 keeps the sweeper's
            # auto-end guard (s.duration > 0) from ever firing on an idle shelf.
            self.delivery = "direct"; self.copy_video = False; self.copy_audio = False
            self.duration = 0.0
            self.audio_tracks = []; self.sub_tracks = []
        else:
            p = probe_media(item["file"])
            self.delivery = p["delivery"]         # direct | remux | transcode
            self.copy_video = p["copy_video"]
            self.copy_audio = p["copy_audio"]
            self.duration = p["duration"]
            # ---- track selection (host-controlled, session-wide) ----------------
            self.audio_tracks = p.get("audio_tracks", [])
            self.sub_tracks = p.get("sub_tracks", [])
        self.audio_track = 0                  # ORDINAL within audio_tracks, not stream index
        self.sub_choice = "off"               # "off" | {"kind":"text","ord":n} | {"kind":"burn","ord":n}
        self.track_gen = 0                    # bumped on change -> invalidates HLS
        self.burn_gen = -1                    # track_gen that the live encode was built with
        # HLS engine state (transcode path only)
        self.hls_proc = None
        self.hls_base = 0.0                   # media time of the first segment
        self.hls_gen_at = 0.0
        self.hls_prog: tuple[float, float] | None = None    # (frontier, ts) stall detection
        self.hls_resume: tuple[float, float] | None = None  # (frontier, ts) resume guard
        self.audio_checked: tuple[str, int] | None = None   # (segment, size) audio guard cursor
        self.audio_guard_at: float = 0.0                    # last audio-guard restart
        self.hls_run_from: float = 0.0                      # media time this writer started at
        # Host model: the /play invoker gets a private host link (&h=<token>).
        # Only host connections may broadcast play/pause/seek; viewers sync only.
        self.host_token = uuid.uuid4().hex[:12]
        # remember who the host is (Discord user id) for /host transfer
        self.host_user = None
        # ---- season queue (binge mode) --------------------------------------
        # Items queued to play AFTER this one: [{item, show_title, season,
        # episode}]. On end-of-media the head is swapped in-place (same session
        # id, same link, same chat) so a whole season plays without a new
        # request per episode. media_gen bumps on every swap: clients reload
        # the source when it changes (an HLS URL is identical across episodes,
        # so the counter is the only reliable change signal).
        self.queue: list = []
        self.media_gen = 0
        self.advancing = False
        self.qwd_task = None    # auto-advance watchdog task (per session)

    # ---- track helpers -------------------------------------------------
    def audio_stream_index(self) -> int | None:
        """ffprobe stream index of the chosen audio track (None -> ffmpeg default)."""
        if 0 <= self.audio_track < len(self.audio_tracks):
            return self.audio_tracks[self.audio_track]["index"]
        return None

    def burn_sub_stream_index(self) -> int | None:
        """Stream index to BURN in, or None. Only image/unsupported subs burn."""
        ch = self.sub_choice
        if isinstance(ch, dict) and ch.get("kind") == "burn":
            ordn = ch.get("ord", 0)
            if 0 <= ordn < len(self.sub_tracks):
                return self.sub_tracks[ordn]["index"]
        return None

    def effective_copy_audio(self) -> bool:
        """Per-track audio copy decision (the chosen track may differ in codec)."""
        idx = self.audio_stream_index()
        if idx is None:
            return self.copy_audio
        for tr in self.audio_tracks:
            if tr["index"] == idx:
                return audio_copy_ok(tr.get("codec"))
        return self.copy_audio

    def tracks_payload(self) -> dict:
        """Track info + current selection for the client."""
        return {
            "audio": self.audio_tracks,
            "subs": self.sub_tracks,
            "audio_track": self.audio_track,
            "sub_choice": self.sub_choice,
        }

    def progress(self):
        if self.state == "playing":
            return min(self.offset + (time.time() - self.started_at), self.duration or 1e9)
        return self.offset

    def clients(self):
        return len(SESSION_WS.get(self.id, ()))

    def to_dict(self):
        stream = f"/api/stream/{self.id}" if self.delivery == "direct" else f"/api/hls/{self.id}/index.m3u8"
        return {
            "id": self.id,
            "title": self.item["title"] if self.item else None,
            "show": self.show_title,
            "season": self.season,
            "episode": self.episode,
            # Media presence, NOT the episode title: files named "Show - S01E05.mp4"
            # (no trailing title segment) parse to title="" and the client used
            # !title as its idle-browse gate — a shelf-played episode with no
            # title in the filename rendered as "Browsing the TV library" with
            # no <video> element at all. Tests must check this field.
            "has_media": self.item is not None,
            "shelf": getattr(self, "shelf", None),
            "state": self.state,
            "offset": self.offset,
            "started_wall": self.started_at,
            "progress": self.progress(),
            "duration": self.duration,
            "clients": self.clients(),
            "delivery": self.delivery,
            "hls_base": self.hls_base,
            # Encoded frontier (absolute media seconds). The client waits on THIS
            # before seeking, not on video.buffered: hls.js buffers lazily near
            # the playhead, so buffered.end() never reflects how far the server
            # got and a wait on it deadlocks.
            "encoded_end": (hls_playable_end(self) if self.delivery != "direct" else self.duration),
            "stream": stream,
            "poster": (f"/api/poster/{self.id}" if self.item and self.item.get("poster") else None),
            "subs": self.item.get("subs", []) if self.item else [],
            "tracks": self.tracks_payload(),
            "track_gen": self.track_gen,
            # getattr defaults: to_dict() is the serializer behind EVERY
            # broadcast, so a Session built without __init__ (legacy restore,
            # tests) must not be able to crash the whole party here. Same
            # lesson as host_token.
            "media_gen": getattr(self, "media_gen", 0),
            # Up-next rail: display-only payload (no file paths leave the server)
            "queue": [
                {"title": q["item"].get("title"), "show": q.get("show_title"),
                 "season": q.get("season"), "episode": q.get("episode")}
                for q in getattr(self, "queue", [])
            ],
            "queue_hint": _queue_hint(self),
        }

SESSIONS: dict[str, Session] = {}
PERSIST_PATH = BASE / "sessions.json"

def _session_to_disk(s: Session) -> dict:
    return {
        "id": s.id,
        "item": s.item,
        "show_title": s.show_title,
        "season": s.season,
        "episode": s.episode,
        "state": s.state,
        "offset": s.offset,
        "duration": s.duration,
        "channel_id": s.channel_id,
        "created": s.created,
        "last_activity": s.last_activity,
        "delivery": s.delivery,
        "copy_video": s.copy_video,
        "copy_audio": s.copy_audio,
        "hls_base": s.hls_base,
        # track selection survives restarts
        "audio_track": s.audio_track,
        "sub_choice": s.sub_choice,
        "audio_tracks": s.audio_tracks,
        "sub_tracks": s.sub_tracks,
        "track_gen": s.track_gen,
        # The host capability token MUST persist: a restored session without it
        # crashes every ws connection (host check reads s.host_token), so the
        # host's DM'd link has to keep working across restarts.
        "host_token": s.host_token,
        "host_user": s.host_user,
        # binge queue survives restarts; media_gen rides along so a client
        # that stayed connected across a restart still reloads correctly
        "queue": [
            {"item": q["item"], "show_title": q.get("show_title"),
             "season": q.get("season"), "episode": q.get("episode")}
            for q in s.queue
        ],
        "media_gen": s.media_gen,
        "shelf": getattr(s, "shelf", None),
    }

def save_sessions():
    try:
        data = [_session_to_disk(s) for s in SESSIONS.values()]
        # Atomic write: a kill mid-write (SIGTERM, power loss) used to leave a
        # truncated sessions.json, and the next boot silently started empty.
        tmp = PERSIST_PATH.with_name(PERSIST_PATH.name + ".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, PERSIST_PATH)
    except Exception as e:
        log.error("save_sessions failed: %s", e, exc_info=True)

def load_sessions():
    """Restore sessions from disk (resume across server restarts)."""
    try:
        if not PERSIST_PATH.is_file():
            return
        data = json.loads(PERSIST_PATH.read_text(encoding="utf-8"))
        now = time.time()
        for d in data:
            if not isinstance(d, dict) or "id" not in d or "item" not in d:
                continue
            s = Session.__new__(Session)   # skip probe_media; probe data was saved
            s.id = d["id"]
            s.item = d["item"]
            s.show_title = d.get("show_title")
            s.season = d.get("season")
            s.episode = d.get("episode")
            s.state = d.get("state", "waiting")
            s.offset = float(d.get("offset", 0))
            s.duration = float(d.get("duration", 0))
            s.channel_id = d.get("channel_id")
            s.created = float(d.get("created", now))
            s.last_activity = float(d.get("last_activity", now))
            s.delivery = d.get("delivery", "transcode")
            s.copy_video = d.get("copy_video", False)
            s.copy_audio = d.get("copy_audio", False)
            s.audio_tracks = d.get("audio_tracks", [])
            s.sub_tracks = d.get("sub_tracks", [])
            s.audio_track = int(d.get("audio_track", 0) or 0)
            s.sub_choice = d.get("sub_choice", "off")
            s.track_gen = int(d.get("track_gen", 0) or 0)
            # Restore the host identity; mint one only for legacy rows that
            # predate persistence (a missing attribute used to crash every ws).
            s.host_token = d.get("host_token") or uuid.uuid4().hex[:12]
            s.host_user = d.get("host_user")
            q = d.get("queue")
            s.queue = [x for x in q if isinstance(x, dict) and x.get("item")] if isinstance(q, list) else []
            s.media_gen = int(d.get("media_gen", 0) or 0)
            # Shelf is optional: a sessions.json row from an older build has no
            # such key — None means a normal media session (same defense as
            # host_token above).
            s.shelf = d.get("shelf") or None
            s.advancing = False
            s.qwd_task = None
            s.burn_gen = -1                    # never trust a restored burn encode
            s.hls_proc = None                  # never restore a live process
            s.hls_logfh = None
            # A session can legitimately have a mid-file origin: an encode that
            # starts part-way through a movie (used to resume past a bad stretch
            # without re-encoding hours of video). The client maps media time as
            # hls_base + playlist position, so the base MUST survive a restart or
            # the restored session points the player at the wrong media.
            s.hls_base = max(0.0, float(d.get("hls_base", 0.0) or 0.0))
            s.hls_gen_at = 0.0
            s.started_at = 0.0
            # anything that was "playing" at shutdown resumes as paused
            if s.state == "playing":
                s.state = "paused"
            SESSIONS[s.id] = s
    except Exception as e:
        log.error("load_sessions failed: %s", e, exc_info=True)

# ---------------------------------------------------------------- play history
# "Last played" that OUTLIVES a party. sessions.json dies with the session; this
# is the Plex-ish record of what actually got watched on this box — newest first,
# one row per distinct title/episode (a re-watch bumps the row to the top instead
# of duplicating it), capped at HISTORY_MAX. Written on every media start and
# refreshed with the position when the media ends, the session dies, or the host
# pauses — never on a tick, or the file would be rewritten every second.
HISTORY_PATH = BASE / "history.json"
HISTORY_MAX = 100
HISTORY: list[dict] = []


def _history_key(e: dict) -> tuple:
    return (e.get("kind"), (e.get("show") or "").lower(), e.get("season"),
            e.get("episode"), (e.get("title") or "").lower())


def _hlabel(e: dict) -> str:
    if e.get("kind") == "show" and e.get("season") is not None and e.get("episode") is not None:
        return f"{e.get('show')} \u2014 S{int(e['season']):02d}E{int(e['episode']):02d} {e.get('title') or ''}".strip()
    return e.get("title") or "unknown"


def history_load():
    global HISTORY
    try:
        if HISTORY_PATH.is_file():
            blob = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
            rows = blob.get("items") if isinstance(blob, dict) else blob
            HISTORY = [r for r in (rows or []) if isinstance(r, dict)][:HISTORY_MAX]
    except Exception as e:
        log.error("history load failed: %s", e, exc_info=True)
        HISTORY = []
    log.info("history: %d entries loaded", len(HISTORY))


def _history_save():
    try:
        tmp = HISTORY_PATH.with_name(HISTORY_PATH.name + ".tmp")
        tmp.write_text(json.dumps({"items": HISTORY[:HISTORY_MAX]}, ensure_ascii=False),
                       encoding="utf-8")
        os.replace(tmp, HISTORY_PATH)      # atomic — same lesson as sessions.json
    except Exception as e:
        log.error("history save failed: %s", e, exc_info=True)


def history_touch(s: "Session"):
    """Record (or bump to the top) an entry for the media `s` is NOW on."""
    item = getattr(s, "item", None)
    if not item:
        return                              # browse session: nothing played yet
    kind = "show" if (s.show_title and s.season is not None and s.episode is not None) else "movie"
    entry = {
        "ts": time.time(),
        "kind": kind,
        "title": item.get("title"),
        "show": s.show_title,
        "season": s.season,
        "episode": s.episode,
        "duration": round(float(s.duration or 0), 1),
        "progress": round(float(s.progress()), 1),
        "sid": s.id,
    }
    key = _history_key(entry)
    for i, old in enumerate(HISTORY):
        if _history_key(old) == key:
            HISTORY.pop(i)
            break
    HISTORY.insert(0, entry)
    del HISTORY[HISTORY_MAX:]
    _history_save()
    log.info("history: now playing %s", _hlabel(entry))


def history_progress(s: "Session", finished: bool = False):
    """Update the stored position for the media `s` is on. Never adds a row."""
    item = getattr(s, "item", None)
    if not item:
        return
    kind = "show" if (s.show_title and s.season is not None and s.episode is not None) else "movie"
    key = _history_key({"kind": kind, "show": s.show_title, "season": s.season,
                        "episode": s.episode, "title": item.get("title")})
    for row in HISTORY:
        if _history_key(row) != key:
            continue
        if finished:
            row["progress"] = row.get("duration") or round(float(s.duration or 0), 1)
            row["done"] = True
        else:
            row["progress"] = round(float(s.progress()), 1)
            if s.duration:
                row["duration"] = round(float(s.duration), 1)
        _history_save()
        return


def history_payload(limit: int = HISTORY_MAX) -> list[dict]:
    """Client-safe rows: labels + progress only, no file paths / poster paths."""
    try:
        n = max(1, min(int(limit or HISTORY_MAX), HISTORY_MAX))
    except (TypeError, ValueError):
        n = HISTORY_MAX
    return [{
        "ts": e.get("ts"), "kind": e.get("kind"), "title": e.get("title"),
        "show": e.get("show"), "season": e.get("season"), "episode": e.get("episode"),
        "progress": e.get("progress"), "duration": e.get("duration"),
        "done": bool(e.get("done")), "label": _hlabel(e),
    } for e in HISTORY[:n]]

def _is_local_request(request: Request) -> bool:
    """True only for direct loopback requests, not proxied/tunneled traffic."""
    client = (request.client.host if request.client else "") or ""
    local_ok = client in ("127.0.0.1", "::1")
    if not local_ok and BIND not in ("", "0.0.0.0", "::", "localhost"):
        # A server bound to one specific local address (e.g. 192.168.x.x) is
        # only reachable on that address; allow the same-host client there.
        local_ok = client == BIND
    if not local_ok:
        return False
    # cloudflared / a local reverse proxy also connects from loopback: reject
    # anything carrying forwarding headers so remote callers cannot pose as local.
    for h in ("cf-connecting-ip", "x-forwarded-for", "forwarded", "x-real-ip"):
        if request.headers.get(h):
            return False
    # Browsers attach Origin to cross-site POSTs; control hooks are not browser calls.
    if request.headers.get("origin"):
        return False
    return True


def _auth_ok(token: str | None) -> bool:
    if not AUTH_TOKEN:
        return True
    if token is None:
        return False
    # constant-time compare: a plain == leaks token bytes via timing
    return secrets.compare_digest(token, AUTH_TOKEN)


def _is_host_token(s, h: str | None) -> bool:
    """True when a ws handshake's h= token matches the session's CURRENT host
    token. Called per message (not only at connect) so a /host transfer
    demotes the previous host's still-connected socket on its next message
    instead of leaving them in control until they happen to disconnect."""
    return bool(h) and secrets.compare_digest(h, getattr(s, "host_token", "") or "")


# ---------------------------------------------------------------- nickname cookie
# The nickname lives in a COOKIE (not localStorage) because cookies ride the
# WebSocket handshake automatically: the server can read the viewer's name the
# moment they connect, so it is applied at JOIN time, not after a first pick.
NICK_COOKIE = "wp_nick"
NICK_MAX = 24

def _clean_nick(raw: str | None) -> str | None:
    """Trim, cap, and strip control chars; '' -> None."""
    if not raw:
        return None
    raw = "".join(ch for ch in raw if ch.isprintable()).strip()
    return raw[:NICK_MAX] or None

def _nick_from_ws(ws: WebSocket) -> str | None:
    """Read the viewer's nickname from the ws handshake cookies.

    The client writes the cookie with encodeURIComponent, so a space arrives
    as '%20' — and Starlette hands cookie values back RAW (http.cookies
    .SimpleCookie does not percent-decode). Decode here, once, at the
    boundary: otherwise the literal escape leaks into hello, the viewers
    roster and chat attribution ("John%20Doe"), and the client prefills the
    "Chatting as" box from that hello frame and re-saves the broken value.
    unquote (NOT unquote_plus): encodeURIComponent escapes a literal '+' as
    %2B and never emits '+', so a plus must survive untouched. unquote is
    also lenient — a malformed '100%' stays '100%' instead of raising.
    """
    return _clean_nick(unquote(ws.cookies.get(NICK_COOKIE) or ""))

async def broadcast(s: Session):
    data = {"type": "state", "session": s.to_dict()}
    dead = []
    for ws in list(SESSION_WS.get(s.id, ())):
        try:
            await ws.send_json(data)
        except Exception:
            dead.append(ws)
    for ws in dead:
        SESSION_WS.get(s.id, set()).discard(ws)

def _viewers_payload(s: Session) -> list:
    """Roster for the viewers box: host first, then named, then anonymous."""
    out = []
    for vid, ent in SESSION_VIEWERS.get(s.id, {}).items():
        ws = ent.get("ws")
        is_h = bool(ws) and _is_host_token(s, ws.query_params.get("h"))
        out.append({"id": vid, "nickname": ent.get("nickname") or None, "host": is_h})
    out.sort(key=lambda v: (not v["host"], v["nickname"] is None, v["id"]))
    return out

async def broadcast_viewers(s: Session):
    """Push the current viewer roster to everyone in the session."""
    if s.id not in SESSION_VIEWERS:
        return
    viewers = _viewers_payload(s)
    data = {"type": "viewers", "viewers": viewers, "count": len(viewers)}
    dead = []
    for ws in list(SESSION_WS.get(s.id, ())):
        try:
            await ws.send_json(data)
        except Exception:
            dead.append(ws)
    for ws in dead:
        SESSION_WS.get(s.id, set()).discard(ws)

async def _end_session(s: Session):
    """Close a session: capture position, notify clients, drop state."""
    if s.state == "playing":
        s.offset = s.progress()
    s.state = "ended"
    # Roll the position into history BEFORE the item goes away: a party that
    # was stopped 12 minutes into an episode should remember those 12 minutes.
    history_progress(s, finished=bool(s.duration) and s.offset >= s.duration - 1.0)
    log.info("session %s ended: %s at %.0fs/%s", s.id,
             _label(s.item, s.show_title, s.season, s.episode) if s.item else "(no media)",
             s.offset, f"{s.duration:.0f}s" if s.duration else "?")
    # snapshot peers BEFORE dropping the registry — broadcast() and the close
    # loop both read SESSION_WS, so popping first made them no-ops: nobody's
    # player was ever told the session ended ("everyone's player will close
    # out" silently did nothing).
    peers = list(SESSION_WS.get(s.id, ()))
    # drop from the registry first so no new request can reach a dead session
    SESSIONS.pop(s.id, None)
    SESSION_WS.pop(s.id, None)
    SESSION_CHAT.pop(s.id, None)   # chat for a dead session goes with it
    SESSION_VIEWERS.pop(s.id, None)
    stop_hls_runner(s)   # kill the ffmpeg writer
    # keep hls segments for ~1h in case viewers reload; sweeper purges later
    save_sessions()
    data = {"type": "state", "session": s.to_dict()}
    for ws in peers:
        try:
            await ws.send_json(data)
        except Exception:
            pass
    for ws in peers:
        try:
            await ws.close()
        except Exception:
            pass

# ---------------------------------------------------------------- binge queue
def _label(item, show, sn, ep) -> str:
    if show and sn and ep:
        return f"{show} — S{int(sn):02d}E{int(ep):02d} {item.get('title') or ''}".strip()
    return item.get("title") or "unknown"

def _sys_msg(s: Session, text: str) -> dict:
    """Append a system line to the session chat (returns the message)."""
    msg = {"from": "system", "nickname": None, "client_id": None,
           "text": text, "ts": time.time()}
    chat = SESSION_CHAT.setdefault(s.id, [])
    chat.append(msg)
    if len(chat) > 100:
        chat.pop(0)
    return msg

async def _broadcast_chat(s: Session, msg: dict):
    for w in list(SESSION_WS.get(s.id, ())):
        try:
            await w.send_json({"type": "chat", "message": msg})
        except Exception:
            pass

async def _queue_season(s: Session, show, season, from_episode=None) -> int:
    """Queue the episodes of a show season, in order.

    Episodes <= `from_episode` are skipped (that is the one playing / already
    watched), and anything already in the queue or currently playing is
    skipped by id, so re-clicking is harmless. Returns how many were added.
    """
    show = (show or "").strip()
    if not show or season is None:
        return 0
    try:
        season = int(season)
    except (TypeError, ValueError):
        return 0
    lib = await get_library_async()
    q = show.lower()
    match = (next((sh for sh in lib["shows"] if sh["title"].lower() == q), None)
             or next((sh for sh in lib["shows"] if sh["title"].lower().startswith(q)), None)
             or next((sh for sh in lib["shows"] if q in sh["title"].lower()), None))
    if match is None:
        return 0
    eps = (match.get("seasons", {}) or {}).get(str(season)) or []
    try:
        frm = int(from_episode) if from_episode is not None else None
    except (TypeError, ValueError):
        frm = None
    # s.item is None on an idle shelf-browse session — read it defensively
    # or the first shelf show-play would AttributeError before ever starting.
    have = {(s.item or {}).get("id")} | {x["item"].get("id") for x in s.queue}
    added = 0
    for e in sorted(eps, key=lambda e: e.get("episode", 0)):
        if frm is not None and (e.get("episode") or 0) <= frm:
            continue
        if e.get("id") in have:
            continue
        s.queue.append({"item": e, "show_title": match["title"],
                        "season": e.get("season"), "episode": e.get("episode")})
        have.add(e.get("id"))
        added += 1
    return added

def _carry_selection(s: Session, item, p):
    """Carry the host's audio/subtitle pick into the next queued episode when
    it still resolves there (a sidecar `ext:0` usually does; track ordinals
    may not) — otherwise fall back to defaults."""
    if not (0 <= s.audio_track < len(p.get("audio_tracks", []))):
        s.audio_track = 0
    ch = s.sub_choice
    ok = True
    if isinstance(ch, dict):
        kind = ch.get("kind")
        try:
            if kind == "ext":
                ok = 0 <= int(ch.get("idx", -1)) < len(item.get("subs") or [])
            elif kind == "text":
                n = int(ch.get("ord", -1))
                ok = 0 <= n < len(p.get("sub_tracks", [])) and p["sub_tracks"][n].get("is_text")
            elif kind == "burn":
                n = int(ch.get("ord", -1))
                ok = 0 <= n < len(p.get("sub_tracks", [])) and p["sub_tracks"][n].get("is_image")
            else:
                ok = False
        except (TypeError, ValueError):
            ok = False
    if not ok:
        s.sub_choice = "off"

def _wipe_hls_dir(s: Session):
    d = _hls_session_dir(s.id)
    for old in d.glob("seg*.ts"):
        try:
            old.unlink()
        except Exception:
            pass
    try:
        (d / "index.m3u8").unlink()
    except Exception:
        pass

async def _advance_session(s: Session) -> bool:
    """Play the NEXT queued item IN PLACE (same session id, link and chat).

    This is the binge core: at the end of an episode the head of the queue is
    swapped in without a new /play, so nobody has to re-open a link. Returns
    True when the session moved to a new item.
    """
    if getattr(s, "advancing", False) or not s.queue:
        return False
    s.advancing = True
    prev_state = s.state
    try:
        # Claim the head FIRST: probe_media awaits (to_thread), and a
        # concurrent queue_clear/queue_remove during that window could empty
        # the list out from under us (IndexError) or swap the head.
        nxt = s.queue.pop(0)
        item = nxt["item"]
        if not Path(item.get("file", "")).is_file():
            # file vanished (NAS hiccup / renamed): drop this entry; the
            # watchdog tick will try the next one. Broadcast so viewers see
            # the queue shorten instead of a stale rail.
            save_sessions()
            await broadcast(s)
            return False
        # Snapshot the previous playhead BEFORE the probe await: while a slow
        # ffprobe runs the old session keeps playing, and checking afterwards
        # could mark a manually skipped episode as finished.
        prev_finished = bool(s.duration) and s.progress() >= s.duration - 1.0
        p = await asyncio.to_thread(probe_media, item["file"])   # blocking ffprobe
        # Only mark done when the playhead actually reached the end; a host
        # Skip also comes through here and must keep position as in-progress.
        history_progress(s, finished=prev_finished)
        stop_hls_runner(s)
        _wipe_hls_dir(s)
        s.item = item
        s.show_title = nxt.get("show_title")
        s.season = nxt.get("season")
        s.episode = nxt.get("episode")
        s.delivery = p["delivery"]
        s.copy_video = p["copy_video"]
        s.copy_audio = p["copy_audio"]
        s.duration = p["duration"]
        s.audio_tracks = p.get("audio_tracks", [])
        s.sub_tracks = p.get("sub_tracks", [])
        _carry_selection(s, item, p)
        s.track_gen += 1        # invalidates client track UI + HLS segments
        s.burn_gen = -1
        s.hls_base = 0.0        # fresh encode from THIS file's origin
        s.hls_gen_at = 0.0
        s.hls_proc = None
        # Reset per-encode state: a stale hls_prog timestamp from the previous
        # episode made the first playlist request after advance think the new
        # encode had been stalled for minutes and kill/restart it (black E08).
        s.hls_prog = None
        s.hls_resume = None
        s.hls_run_from = 0.0
        s.media_gen += 1        # the client's "media changed" signal
        s.offset = 0.0
        s.last_activity = time.time()
        if prev_state == "playing" and s.clients() > 0:
            s.state = "playing"     # binge: the next episode continues by itself
            s.started_at = time.time()
        else:
            # Nothing was playing (waiting/paused) or nobody is watching:
            # land on the new episode but let the host hit play.
            s.state = "waiting" if prev_state == "waiting" else "paused"
            s.started_at = 0.0
        if s.delivery != "direct":
            ensure_hls_runner(s, 0.0)
        save_sessions()
        history_touch(s)                        # a binge advance is a new "last played"
        log.info("session %s advanced: %s (state=%s, clients=%d)", s.id,
                 _label(item, s.show_title, s.season, s.episode), s.state, s.clients())
        await broadcast(s)
        await _broadcast_chat(s, _sys_msg(
            s, f"⏭ Now playing: {_label(item, s.show_title, s.season, s.episode)}"))
        if s.delivery != "direct":
            asyncio.create_task(_rebuild_watchdog(s.id, s.track_gen))
        return True
    finally:
        s.advancing = False

def _ensure_queue_watchdog(s: Session):
    """Start the per-session auto-advance task once (idempotent)."""
    t = getattr(s, "qwd_task", None)
    if t is None or t.done():
        s.qwd_task = asyncio.create_task(_queue_watchdog(s.id))

def _queue_hint(s: Session) -> dict | None:
    """What 'queue season' would add right now, for the rail button label.

    Prefers the rest of the CURRENT season; once that is exhausted (or fully
    queued) it offers the NEXT season that has episodes, so seasons can be
    chained back to back. Reads the warm library cache only — never blocks;
    None (button hidden) while the cache is cold or for movies.
    """
    if not getattr(s, "show_title", None):
        return None
    with _LIB_LOCK:
        lib = _LIBRARY["data"]
    if not lib:
        return None
    q = s.show_title.lower()
    show = (next((sh for sh in lib["shows"] if sh["title"].lower() == q), None)
            or next((sh for sh in lib["shows"] if sh["title"].lower().startswith(q)), None)
            or next((sh for sh in lib["shows"] if q in sh["title"].lower()), None))
    if show is None:
        return None
    seasons = show.get("seasons", {}) or {}
    have = {s.item.get("id")} | {x["item"].get("id") for x in getattr(s, "queue", [])}

    def count(season, frm):
        eps = seasons.get(str(season)) or []
        return sum(1 for e in eps
                   if (frm is None or (e.get("episode") or 0) > frm) and e.get("id") not in have)

    if s.season is not None:
        n = count(s.season, s.episode)
        if n:
            return {"season": int(s.season), "count": n, "from_episode": s.episode}
    for sn in sorted(int(k) for k in seasons.keys() if str(k).isdigit()):
        if s.season is not None and sn <= int(s.season):
            continue
        n = count(sn, None)
        if n:
            return {"season": sn, "count": n, "from_episode": None}
    return None

async def _queue_watchdog(sid: str):
    """Binge auto-advance: when the current episode ends, play the next one.

    Runs only while a queue exists; the sweeper acts as a slow fallback (it
    used to auto-END any session reaching its end — that would have killed a
    binge mid-season). Per-iteration try/except: a transient failure (NAS
    hiccup during probe) must not silently kill auto-advance for the session.
    """
    while True:
        await asyncio.sleep(2)
        s = SESSIONS.get(sid)
        if s is None or not s.queue:
            return
        try:
            if s.state == "playing" and s.duration > 0 and s.progress() >= s.duration - 0.5:
                await _advance_session(s)
        except Exception as e:
            log.error("queue watchdog error: %s", e, exc_info=True)

async def _rebuild_watchdog(sid: str, gen: int, max_seconds: float = 900.0):
    """Broadcast state while the encoder catches up to the shared position.

    Clients wait for `encoded_end` to pass their position before seeking (they
    cannot seek past what ffmpeg has written). Nothing else broadcasts while the
    frontier advances — the clock only moves on play/pause/seek — so without
    these pushes a waiting client would never learn the frontier moved and would
    sit on "buffering" forever.

    `gen` is the track_gen at launch; a newer track switch supersedes us, and
    the loop also exits once the encode has passed the session position.
    """
    t0 = time.time()
    try:
        while time.time() - t0 < max_seconds:
            await asyncio.sleep(2)
            s = SESSIONS.get(sid)
            if s is None or s.track_gen != gen:
                return
            await broadcast(s)
            if s.delivery == "direct":
                return
            try:
                if hls_playable_end(s) + 1 >= s.progress():
                    await broadcast(s)
                    return          # frontier reached the playhead
            except Exception:
                pass
            proc = getattr(s, "hls_proc", None)
            if proc is None or proc.poll() is not None:
                return              # encode finished (covers the whole file)
    except Exception as e:
        log.error("frontier watchdog error: %s", e, exc_info=True)

async def sweeper():
    """Background cleanup: auto-end finished media, purge long-idle sessions."""
    while True:
        await asyncio.sleep(60)
        changed = False
        now = time.time()
        for sid in list(SESSIONS.keys()):
            s = SESSIONS.get(sid)
            if s is None:
                continue
            if s.duration > 0 and s.state in ("playing", "paused") and s.progress() >= s.duration - 0.5:
                if s.queue:
                    # binge: the next episode continues the session instead of
                    # ending it (auto-end here would kill a season mid-binge)
                    await _advance_session(s)
                else:
                    await _end_session(s)
                changed = True
            elif not SESSION_WS.get(sid) and now - s.last_activity > 12 * 3600:
                history_progress(s)
                log.info("swept idle session %s (no clients for %.1fh)", sid,
                         (now - s.last_activity) / 3600)
                stop_hls_runner(s)
                SESSIONS.pop(sid, None)
                SESSION_CHAT.pop(sid, None)
                SESSION_VIEWERS.pop(sid, None)
                changed = True
        # HLS disk hygiene: purge segment dirs + encode logs for dead sessions
        if HLS_ROOT.is_dir():
            for d in HLS_ROOT.iterdir():
                if d.is_dir() and d.name not in SESSIONS and now - d.stat().st_mtime > 3600:
                    import shutil
                    shutil.rmtree(d, ignore_errors=True)
            # ffmpeg_<sid>.log files sit NEXT TO the segment dirs (not inside
            # them) and were never purged — one per session, accumulating
            # forever. Same 1h rule; a live session's log keeps its mtime fresh.
            for f in HLS_ROOT.glob("ffmpeg_*.log"):
                try:
                    if f.stem[7:] not in SESSIONS and now - f.stat().st_mtime > 3600:
                        f.unlink()
                except Exception:
                    pass
        if changed:
            save_sessions()

def find_item(query: str, season: int | None, episode: int | None):
    lib = get_library()
    q = query.strip().lower()
    for m in lib["movies"]:
        if m["title"].lower() == q:
            return m, None, None, None
    for m in lib["movies"]:
        if m["title"].lower().startswith(q):
            return m, None, None, None
    show = None
    for s in lib["shows"]:
        if s["title"].lower() == q:
            show = s
            break
    if show is None:
        for s in lib["shows"]:
            if s["title"].lower().startswith(q):
                show = s
                break
    if show is None:
        for s in lib["shows"]:
            if q in s["title"].lower():
                show = s
                break
    if show is None:
        for m in lib["movies"]:
            if q in m["title"].lower():
                return m, None, None, None
        return None, None, None, None
    if season is None or episode is None:
        first = None
        for sn, eps in sorted(show["seasons"].items(), key=lambda kv: int(kv[0])):
            if eps:
                first = eps[0]
                break
        if first is None:
            return None, None, None, None
        return first, show["title"], first["season"], first["episode"]
    for e in show["seasons"].get(str(season), []):
        if e["episode"] == episode:
            return e, show["title"], season, episode
    return None, None, None, None


# ---------------------------------------------------------------- HLS engine
HLS_ROOT = BASE / "hls"
HLS_SEG_SECONDS = 4.0
# A live encoder that has not advanced the playlist for this long is hung
# (SMB stall / wedged NVENC), not slow: a healthy one writes a 4s segment in
# well under a second. Only then is it safe to kill and resume it.
HLS_STALL_SECONDS = 180.0

def _ffmpeg_src_args(s: Session, start: float, keep_ts: bool = False) -> list:
    args = [FFMPEG_BIN, "-hide_banner", "-loglevel", "warning", "-y"]
    # warning, not error: ffmpeg reports muxer/interleave trouble at WARNING,
    # and an `error`-only log is how a silent audio-stream loss went unseen for
    # two evenings. The per-session log is ffmpeg_<sid>.log.
    if start > 0.5:
        args += ["-ss", f"{start:.3f}"]
    args += ["-i", str(Path(s.item["file"]))]

    # ---- track selection ------------------------------------------------
    # audio: map the host's chosen track explicitly (0:a:0 was hardcoded, which
    # made the Japanese track unreachable on dual-audio anime releases)
    a_idx = s.audio_stream_index()
    burn_idx = s.burn_sub_stream_index()
    args += ["-map", "0:v:0", "-map", f"0:a:{s.audio_track}?" if a_idx is not None else "0:a:0?"]
    if burn_idx is not None:
        args += ["-map", f"0:{burn_idx}"]
    args += ["-sn", "-dn"]

    # ---- video: burn bitmap subs when requested -------------------------
    if burn_idx is not None:
        # PGS/DVD subs are bitmaps: no text conversion exists, so overlay them
        # onto the video. This re-encodes video even when the codec is h264.
        args += ["-filter_complex", f"[0:v:0][0:{burn_idx}]overlay[vout]",
                 "-map", "[vout]"]
        args += _hls_video_encoder_args()
    elif s.copy_video:
        args += ["-c:v", "copy"]
    else:
        args += _hls_video_encoder_args()

    # ---- audio: per-TRACK copy decision (a Japanese DTS track must encode
    # even when the English AAC default could be copied) ------------------
    if s.effective_copy_audio():
        args += ["-c:a", "copy"]
    else:
        args += ["-c:a", "aac", "-b:a", "192k", "-ac", "2"]
    if keep_ts and start > 0.5:
        # A RESUMED encode must line up with the segments already on disk: they
        # carry absolute media PTS, and a resumed run restarts them at 0, which
        # would put the new segments at the wrong place on the playlist
        # timeline (measured: pts 0.0 vs playlist 144.1 — hls.js then jumps or
        # stalls at the join). Shifting the output keeps the timeline monotonic.
        # (-copyts was tried: with -ss it produced one segment and stopped.)
        args += ["-output_ts_offset", f"{start:.3f}"]
    return args

def _hls_session_dir(sid: str) -> Path:
    d = HLS_ROOT / sid
    d.mkdir(parents=True, exist_ok=True)
    return d

def ensure_hls_runner(s: Session, start: float):
    """Ensure the session has an HLS writer serving the whole file.

    THE ENCODE ALWAYS RUNS FROM `s.hls_base`, THE SESSION ORIGIN, WHICH NEVER
    MOVES. Letting the origin follow the current position caused two bugs:
    every segment behind the switch was deleted (you could not scrub back), and
    the client's media<->stream mapping re-zeroed at the new origin (media 4:20
    displayed as 0:00). A fixed origin also keeps segment indices meaningful
    across restarts.

    Because it runs from the origin and covers the whole file, a request for a
    position AHEAD of the encoder simply means "wait" — it is NOT a reason to
    restart. (Restarting on every playlist request killed the encode before it
    could progress: ffmpeg got wiped every couple of seconds and crawled.)
    A restart is needed only when the encode is gone/finished early, or when a
    track switch invalidated what is on disk.
    """
    d = _hls_session_dir(s.id)
    track_switched = getattr(s, "burn_gen", None) != s.track_gen
    if track_switched:
        stop_hls_runner(s)
        s.burn_gen = s.track_gen
    end = hls_playable_end(s)
    if track_switched:
        end = s.hls_base - 1            # nothing on disk is playable any more
    proc = getattr(s, "hls_proc", None)
    proc_alive = proc is not None and proc.poll() is None
    if proc_alive and not track_switched:
        # A LIVE process is not proof of progress: an SMB stall or a wedged GPU
        # session leaves ffmpeg running forever without writing a segment, and
        # every client then sits on "buffering…" with a frozen frontier. Only a
        # frontier that has not moved for a long time proves it is stuck.
        prev = getattr(s, "hls_prog", None)
        if prev is None or end > prev[0] + 0.5:
            s.hls_prog = (end, time.time())
            return          # running and still producing: it will reach `start`
        if time.time() - prev[1] < HLS_STALL_SECONDS:
            return
        log.warning("hls encode sid=%s stalled at %.0fs for %.0fs — restarting "
                    "from the frontier", s.id, end, time.time() - prev[1])
        stop_hls_runner(s)
        s.hls_prog = None
        proc, proc_alive = None, False
    resume_from = None
    if track_switched:
        pass                            # rebuild from the fixed origin
    elif s.duration > 0 and end >= s.duration - 3:
        return          # the encode covers the whole file: nothing to run
    elif end > s.hls_base + 1:
        # The writer died part-way through (SMB hiccup, CUDA/NVENC reset, a
        # crash). Two live bugs came from mishandling this, do not regress:
        #   * returning "segments suffice" when the party sat at the frontier
        #     left every client on "buffering…" FOREVER — no path back;
        #   * rebuilding from the origin wiped hours of segments and re-encoded
        #     from 0, so a party 2h into a 4K movie waited ~20 minutes.
        # Keep what is on disk and continue from the encoded frontier instead.
        resume_from = max(s.hls_base, end)
        last = getattr(s, "hls_resume", None)
        now = time.time()
        if last and abs(last[0] - resume_from) < 2 and now - last[1] < 120:
            return      # a resume at this frontier just died: don't thrash
        s.hls_resume = (resume_from, now)
        log.info("hls encode sid=%s resuming at %.0fs (frontier %.0fs of %.0fs)",
                 s.id, resume_from, end, s.duration)
    if proc is not None:
        stop_hls_runner(s)
    next_seg = 0
    if resume_from is None:
        # nothing usable on disk: wipe stale segments and rebuild from the origin
        for old in d.glob("seg*.ts"):
            try:
                old.unlink()
            except Exception:
                pass
        try:
            (d / "index.m3u8").unlink()
        except Exception:
            pass
    # NOTE: do NOT pass -start_number when appending. With -hls_flags
    # append_list ffmpeg already continues the numbering from the playlist, and
    # an explicit -start_number is applied ON TOP of that (measured: playlist
    # ending at seg000032 kept appending at seg000066, so the playlist timeline
    # and the media timeline drifted apart by the skipped segments).
    args = _ffmpeg_src_args(s, s.hls_base if resume_from is None else resume_from,
                            keep_ts=resume_from is not None)
    # PLAYLIST-TYPE EVENT tells hls.js segments are append-only: it must NOT
    # sync to the live edge (that caused start-at-frontier + constant buffering)
    args += ["-f", "hls",
             "-hls_time", "4", "-hls_list_size", "0",
             "-hls_playlist_type", "event",
             "-hls_flags", "temp_file+append_list",
             "-hls_segment_filename", str(d / "seg%06d.ts"),
             str(d / "index.m3u8")]
    err_log = HLS_ROOT / f"ffmpeg_{s.id}.log"
    s.hls_logfh = open(err_log, "wb")
    try:
        s.hls_proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=s.hls_logfh)
        # where this process started encoding: the recycle guard measures a run
        # from here, so a resumed writer gets a full window of its own
        s.hls_run_from = s.hls_base if resume_from is None else resume_from
        # Start stall detection from this new process, never from the old one.
        s.hls_prog = None
    except Exception:
        # ffmpeg missing / bad args: don't leak the log handle we just opened
        s.hls_logfh.close()
        s.hls_logfh = None
        raise
    s.hls_gen_at = time.time()
    s.last_activity = time.time()

def stop_hls_runner(s: Session):
    if getattr(s, "hls_proc", None):
        try:
            s.hls_proc.kill()
            s.hls_proc.wait(timeout=5)
        except Exception:
            pass
        s.hls_proc = None
    s.hls_prog = None
    # close the stderr log handle. It used to be opened inline and never
    # closed: every track switch leaked a file handle, and on Windows an open
    # handle BLOCKS the sweeper from deleting the old ffmpeg log.
    fh = getattr(s, "hls_logfh", None)
    if fh:
        try:
            fh.close()
        except Exception:
            pass
        s.hls_logfh = None

def hls_playable_end(s: Session) -> float:
    """Last media timestamp encoded so far (from the playlist)."""
    d = _hls_session_dir(s.id)
    pl = d / "index.m3u8"
    if not pl.is_file():
        return s.hls_base
    try:
        total = 0.0
        for m in re.finditer(r"#EXTINF:([\d.]+)", pl.read_text(encoding="utf-8", errors="replace")):
            total += float(m.group(1))
        return s.hls_base + total
    except Exception:
        return s.hls_base


# --------------------------------------------------- silent audio-death guard
# ffmpeg 9.0.x occasionally stops emitting the AUDIO stream part-way through a
# long transcode: the video stays perfect, the segment's PMT keeps the audio PID
# but with sample_rate=0 / channels=0, and NOTHING is logged at error, warning
# or info level (so `-loglevel error` in this app could never have seen it).
# Measured on a 4K HEVC/EAC3 remux: audio stopped at 7,313s in one run and at
# ~7,990s in another — wall-clock/load dependent, not a bad frame (the source
# decodes clean, and `-c:v copy` keeps audio for the whole film). The only way
# back is to restart the encoder from its frontier; the guard does that while
# the playhead is still minutes behind it, so nobody hears the dead stretch.
AUDIO_GUARD_SECONDS = 45.0
AUDIO_GUARD_COOLDOWN = 180.0
# The silent audio death has only ever appeared after ~7,300s of CONTINUOUS
# encoding in one process (measured: 7,313s, 7,990s, 7,6xx s across runs; a
# 5,598s run never hit it). Recycling the writer well before that costs ~2s of
# encoder catch-up — invisible, because the encoder runs ~10x realtime and the
# frontier is minutes ahead of the playhead — and it keeps the encoder inside
# the window where it is known to behave. The audio guard below is the backstop.
HLS_RECYCLE_SECONDS = 4000.0


def _seg_has_audio(path: Path) -> bool:
    """True when this segment carries at least one audio packet."""
    try:
        out = subprocess.run(
            [FFPROBE_BIN, "-v", "error", "-select_streams", "a",
             "-show_entries", "packet=pts_time", "-of", "csv=p=0", str(path)],
            capture_output=True, timeout=30)
        if out.returncode != 0:
            return True      # a failed probe is indeterminate — never kill an encode over it
        return any(ln.strip() for ln in out.stdout.decode("utf-8", "replace").splitlines())
    except Exception:
        return True          # a failed probe must never kill a healthy encode


async def _audio_guard_one(s: Session) -> None:
    if not s.item or s.delivery == "direct" or not s.audio_tracks:
        return               # video-only files have no audio to lose
    proc = getattr(s, "hls_proc", None)
    if proc is None or proc.poll() is not None:
        return               # nothing running: the frontier logic owns the restart
    # 1. proactive recycle: never let one writer run long enough to lose audio
    ran = hls_playable_end(s) - float(getattr(s, "hls_run_from", 0.0) or 0.0)
    if HLS_RECYCLE_SECONDS and ran > HLS_RECYCLE_SECONDS:
        log.info("hls encode sid=%s has run %.0fs in one process — recycling the "
                 "writer at the frontier (audio-death window starts ~7,300s)",
                 s.id, ran)
        stop_hls_runner(s)   # the next playlist request resumes from the frontier
        s.audio_checked = None
        return
    # 2. backstop: catch a writer that lost its audio anyway
    d = _hls_session_dir(s.id)
    segs = sorted(d.glob("seg*.ts"))
    if len(segs) < 4:
        return
    target = segs[-2]        # newest COMPLETE segment (the last one is being written)
    try:
        size = target.stat().st_size
    except Exception:
        return
    seen = getattr(s, "audio_checked", None)
    if seen == (target.name, size):
        return               # already examined this exact segment
    has = await asyncio.to_thread(_seg_has_audio, target)
    s.audio_checked = (target.name, size)
    if has:
        return
    if hls_playable_end(s) < s.hls_base + 30:
        return               # too early in a fresh encode to judge
    now = time.time()
    if now - float(getattr(s, "audio_guard_at", 0.0) or 0.0) < AUDIO_GUARD_COOLDOWN:
        return
    s.audio_guard_at = now
    log.warning("audio guard: sid=%s segment %s has NO audio packets — restarting "
                "the encode from the frontier (%.0fs encoded)",
                s.id, target.name, hls_playable_end(s) - s.hls_base)
    stop_hls_runner(s)       # the next playlist request resumes from the frontier
    s.audio_checked = None


async def audio_guard():
    """Periodic sweep for the silent audio death across live transcodes."""
    while True:
        await asyncio.sleep(AUDIO_GUARD_SECONDS)
        for s in list(SESSIONS.values()):
            try:
                await _audio_guard_one(s)
            except Exception:
                log.exception("audio guard failed for sid=%s", s.id)

# ---------------------------------------------------------------- fastapi app
app = FastAPI(title="WatchParty", docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=str(BASE / "static")), name="static")

_AUDIT_SKIP_PREFIXES = ("/api/health", "/api/logs", "/api/stream/", "/api/hls/",
                        "/api/subvtt/", "/api/sub/", "/api/poster/", "/api/admin/",
                        "/static/")


def _request_nick(request: Request) -> str | None:
    try:
        raw = request.cookies.get(NICK_COOKIE)
        return _clean_nick(unquote(raw)) if raw else None
    except Exception:
        return None


_AUDIT_SAFE_QUERY_VALUES = {"title", "season", "episode", "binge", "shelf",
                            "lines", "limit", "cat"}
_AUDIT_DROP_QUERY = {"t", "h", "token", "auth", "access_token", "api_key",
                     "apikey", "key", "secret", "code", "password"}


def _audit_query_detail(request: Request) -> str:
    """Query summary for the audit log: only allowlisted values, never secrets."""
    parts = []
    for k, v in request.query_params.items():
        kl = k.lower()
        if kl in _AUDIT_DROP_QUERY:
            continue
        if kl in _AUDIT_SAFE_QUERY_VALUES:
            val = str(v)[:80]
            if "://" in val or "t=" in val.lower():
                parts.append(k)
            else:
                parts.append(f"{k}={val}")
        else:
            parts.append(k)        # name only — an unknown param may be a credential
        if len(parts) >= 5:
            break
    return " ".join(parts)


@app.middleware("http")
async def _audit_http(request: Request, call_next):
    response = await call_next(request)
    try:
        path = request.url.path
        poll_session = request.method == "GET" and path.startswith("/api/session/")
        if (path.startswith("/api/") and not path.startswith(_AUDIT_SKIP_PREFIXES)
                and not poll_session):
            actor = _request_nick(request) or "web"
            if request.method != "GET" and _is_local_request(request):
                actor = "local-hook"
            ip = request.client.host if request.client else None
            audit(f"{request.method} {path}", actor=actor, source="api",
                  detail=_audit_query_detail(request), ip=ip,
                  ok=response.status_code < 400)
    except Exception:
        log.exception("http audit failed")
    return response


@app.get("/")
async def index(t: str | None = None):
    if not _auth_ok(t):
        return PlainTextResponse("unauthorized", status_code=403)
    return FileResponse(str(BASE / "static" / "index.html"))

@app.get("/api/library")
async def api_library(t: str | None = None, cat: str | None = None):
    if not _auth_ok(t):
        raise HTTPException(403, "unauthorized")
    # never block the web loop on a NAS scan either
    lib = await get_library_async()
    if cat == "movies":
        lib = {"movies": lib.get("movies", []), "shows": []}
    elif cat == "shows":
        lib = {"movies": [], "shows": lib.get("shows", [])}
    return JSONResponse(lib)

@app.post("/api/refresh")
async def api_refresh(request: Request):
    # Force a library rescan, ignoring the soft TTL. Local-only: the systemd
    # start hook and the nightly timer call this; LAN/tunnel callers cannot.
    if not _is_local_request(request):
        raise HTTPException(403, "local only")
    _refresh_library_offloop()
    return JSONResponse({"ok": True, "refreshing": True})


def checkpoint_sessions() -> None:
    """Snapshot live playback positions and persist them (graceful restart)."""
    for s in list(SESSIONS.values()):
        if s.state == "playing":
            s.offset = s.progress()
            s.state = "paused"
            history_progress(s)
    # Always persist: a session paused via Discord may have a newer in-memory
    # offset than sessions.json even though nothing is "playing".
    save_sessions()


@app.post("/api/checkpoint")
async def api_checkpoint(request: Request):
    # Local-only graceful-shutdown hook: a hard kill would restore the last
    # persisted offset instead of where the room actually was.
    if not _is_local_request(request):
        raise HTTPException(403, "local only")
    # Custom header forces a CORS preflight for browser callers (we send no CORS
    # headers), so a random page cannot pause every session on the host.
    if request.headers.get("x-watchparty-local") != "1":
        raise HTTPException(403, "local only")
    checkpoint_sessions()
    return JSONResponse({"ok": True})


# ---------------------------------------------------------------- admin console
_METRIC_CACHE: dict = {}
_GPU_CACHE: dict = {"ts": 0.0, "data": None}


def _cpu_percent() -> float | None:
    try:
        if os.name == "nt":
            import ctypes

            class _FT(ctypes.Structure):
                _fields_ = [("lo", ctypes.c_ulong), ("hi", ctypes.c_ulong)]

            def sample():
                i, k, u = _FT(), _FT(), _FT()
                if not ctypes.windll.kernel32.GetSystemTimes(
                        ctypes.byref(i), ctypes.byref(k), ctypes.byref(u)):
                    return None
                return ((i.hi << 32) | i.lo, (k.hi << 32) | k.lo, (u.hi << 32) | u.lo)
            a = sample()
            if a is None:
                return None
            prev = _METRIC_CACHE.get("cpu_win")
            if prev is None:
                time.sleep(0.05)
                b = sample()
                prev, a = a, b
            _METRIC_CACHE["cpu_win"] = a
            d_idle = a[0] - prev[0]
            d_total = (a[1] - prev[1]) + (a[2] - prev[2])
            if d_total <= 0:
                return None
            return round(max(0.0, min(100.0, 100.0 * (1.0 - d_idle / d_total))), 1)
        if Path("/proc/stat").is_file():
            def sample_posix():
                with open("/proc/stat", "r", encoding="utf-8") as f:
                    vals = [int(x) for x in f.readline().split()[1:9]]
                idle = (vals[3] + vals[4]) if len(vals) > 4 else vals[3]
                return idle, sum(vals)
            a = sample_posix()
            prev = _METRIC_CACHE.get("cpu_posix")
            if prev is None:
                time.sleep(0.05)
                b = sample_posix()
                prev, a = a, b
            _METRIC_CACHE["cpu_posix"] = a
            di, dt = a[0] - prev[0], a[1] - prev[1]
            if dt <= 0:
                return None
            return round(max(0.0, min(100.0, 100.0 * (1.0 - di / dt))), 1)
    except Exception:
        pass
    return None


def _mem_info() -> dict | None:
    try:
        if os.name == "nt":
            import ctypes

            class _MS(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            m = _MS()
            m.dwLength = ctypes.sizeof(_MS)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
                return {"total": int(m.ullTotalPhys), "used": int(m.ullTotalPhys - m.ullAvailPhys)}
            return None
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            info = {}
            for line in f:
                k, v = line.split(":", 1)
                info[k] = int(v.strip().split()[0]) * 1024
        total = info.get("MemTotal")
        avail = info.get("MemAvailable", info.get("MemFree", 0))
        if total:
            return {"total": total, "used": max(0, total - avail)}
    except Exception:
        pass
    return None


def _gpu_info() -> dict | None:
    now = time.time()
    if now - float(_GPU_CACHE.get("ts") or 0) < 3.0:
        return _GPU_CACHE.get("data")
    data = None
    try:
        exe = shutil.which("nvidia-smi")
        if not exe and os.name == "nt":
            cand = Path(r"C:\Windows\System32\nvidia-smi.exe")
            if cand.is_file():
                exe = str(cand)
        if exe:
            out = subprocess.run(
                [exe, "--query-gpu=name,utilization.gpu,memory.used,memory.total,"
                 "temperature.gpu,power.draw", "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=3).stdout.strip()
            if out:
                parts = [x.strip() for x in out.splitlines()[0].split(",")]

                def num(x):
                    try:
                        return float(x)
                    except Exception:
                        return None
                if len(parts) >= 5:
                    data = {"name": parts[0], "util": num(parts[1]),
                            "mem_used_mb": num(parts[2]), "mem_total_mb": num(parts[3]),
                            "temp_c": num(parts[4]), "power_w": num(parts[5]) if len(parts) > 5 else None}
    except Exception:
        data = None
    _GPU_CACHE.update({"ts": now, "data": data})
    return data


def _dir_size(path: Path) -> int:
    total = 0
    try:
        for root, _dirs, files in os.walk(path):
            for fn in files:
                try:
                    total += os.path.getsize(os.path.join(root, fn))
                except OSError:
                    pass
    except Exception:
        pass
    return total


def _collect_overview() -> dict:
    now = time.time()
    with _LIB_LOCK:
        lib_data = _LIBRARY.get("data")
        lib_ts = float(_LIBRARY.get("ts") or 0.0)
    if lib_data is None:
        lib_data, lib_ts = _load_library_disk()
        lib_ts = float(lib_ts or 0.0)
    movies = len(lib_data.get("movies", [])) if lib_data else 0
    shows_list = lib_data.get("shows", []) if lib_data else []
    episodes = sum(int(s.get("episodes") or 0) for s in shows_list)
    try:
        du = shutil.disk_usage(str(BASE))
        disk = {"total": du.total, "used": du.used, "free": du.free}
    except Exception:
        disk = None
    ready = False
    try:
        ready = bool(bot.is_ready())
    except Exception:
        pass
    discord_info = {
        "enabled": bool(BOT_TOKEN), "ready": ready,
        "user": str(bot.user) if getattr(bot, "user", None) else None,
        "commands": len(bot.tree.get_commands()),
        "guilds": len(bot.guilds) if ready else 0,
        "latency_ms": round(bot.latency * 1000, 1) if ready and bot.latency else None,
    }
    return {
        "now": now,
        "service": {
            "ok": True, "uptime_sec": round(now - PROCESS_STARTED, 1),
            "started_at": PROCESS_STARTED, "pid": os.getpid(),
            "python": platform.python_version(), "platform": platform.system(),
            "bind": BIND, "port": PORT,
        },
        "discord": discord_info,
        "library": {
            "movies": movies, "shows": len(shows_list), "episodes": episodes,
            "cached_ts": lib_ts, "age_sec": round(now - lib_ts, 1) if lib_ts else None,
            "refreshing": _LIB_REFRESHING.is_set(), "loading": lib_data is None,
        },
        "sessions": {
            "count": len(SESSIONS),
            "playing": sum(1 for s in SESSIONS.values() if s.state == "playing"),
            "viewers": sum(s.clients() for s in SESSIONS.values()),
        },
        "system": {
            "cpu_percent": _cpu_percent(), "memory": _mem_info(), "disk": disk,
            "gpu": _gpu_info(), "hls_bytes": _dir_size(HLS_ROOT),
        },
        "encoder": {
            "ffmpeg": FFMPEG_BIN, "ffprobe": FFPROBE_BIN,
            "active": sum(1 for s in SESSIONS.values()
                          if s.delivery != "direct" and s.state == "playing"),
        },
        "paths": {"movies": str(MOVIES_DIR), "tv": str(TV_DIR)},
        "requests": {"logged": len(AUDIT_LOG)},
    }


def _admin_session_row(s: "Session") -> dict:
    viewers = SESSION_VIEWERS.get(s.id, {})
    names = [ent.get("nickname") or vid for vid, ent in viewers.items()]
    if s.item:
        label = _label(s.item, s.show_title, s.season, s.episode)
    elif getattr(s, "shelf", None):
        label = f"Browsing {s.shelf}"
    else:
        label = "(no media)"
    return {
        "id": s.id, "label": label,
        "title": s.item.get("title") if s.item else None,
        "show": s.show_title, "season": s.season, "episode": s.episode,
        "shelf": getattr(s, "shelf", None),
        "state": s.state, "delivery": s.delivery,
        "clients": s.clients(), "viewers": names,
        "progress": round(s.progress(), 1), "duration": round(s.duration or 0.0, 1),
        "queue": len(s.queue), "media_gen": getattr(s, "media_gen", 0),
        "created": s.created, "last_activity": s.last_activity,
        "channel_id": s.channel_id, "host_user": s.host_user,
    }


def _admin_auth(t: str | None) -> None:
    if not _auth_ok(t):
        raise HTTPException(403, "unauthorized")


@app.get("/admin")
async def admin_page(request: Request, t: str | None = None):
    if not _auth_ok(t):
        return PlainTextResponse("unauthorized", status_code=403)
    try:
        audit("open admin", actor="admin", source="web",
              ip=(request.client.host if request.client else None))
    except Exception:
        pass
    return FileResponse(str(BASE / "static" / "admin.html"))


@app.get("/api/admin/overview")
async def api_admin_overview(t: str | None = None):
    _admin_auth(t)
    return JSONResponse(await asyncio.to_thread(_collect_overview))


@app.get("/api/admin/sessions")
async def api_admin_sessions(t: str | None = None):
    _admin_auth(t)
    rows = [_admin_session_row(s) for s in SESSIONS.values()]
    rows.sort(key=lambda r: r.get("created") or 0, reverse=True)
    return JSONResponse({"sessions": rows})


@app.post("/api/admin/session/{sid}/end")
async def api_admin_end_session(sid: str, request: Request, t: str | None = None):
    _admin_auth(t)
    s = SESSIONS.get(sid)
    if not s:
        raise HTTPException(404, "no such session")
    label = _label(s.item, s.show_title, s.season, s.episode) if s.item else (s.shelf or s.id)
    await _end_session(s)
    audit("end session", actor="admin", source="admin", detail=f"{label} ({sid})",
          ip=(request.client.host if request.client else None))
    return JSONResponse({"ok": True})


@app.post("/api/admin/refresh")
async def api_admin_refresh(request: Request, t: str | None = None):
    _admin_auth(t)
    was = _LIB_REFRESHING.is_set()
    _refresh_library_offloop()
    audit("refresh library", actor="admin", source="admin",
          detail="already running" if was else "started",
          ip=(request.client.host if request.client else None))
    return JSONResponse({"ok": True, "already_running": was})


@app.post("/api/admin/checkpoint")
async def api_admin_checkpoint(request: Request, t: str | None = None):
    _admin_auth(t)
    checkpoint_sessions()
    audit("checkpoint sessions", actor="admin", source="admin",
          ip=(request.client.host if request.client else None))
    return JSONResponse({"ok": True})


@app.get("/api/admin/requests")
async def api_admin_requests(limit: int = 100, t: str | None = None):
    _admin_auth(t)
    try:
        n = max(1, min(int(limit or 100), AUDIT_MAX))
    except (TypeError, ValueError):
        n = 100
    items = list(AUDIT_LOG)[-n:]
    items.reverse()
    return JSONResponse({"items": items, "total": len(AUDIT_LOG)})


@app.get("/api/admin/history")
async def api_admin_history(limit: int = HISTORY_MAX, t: str | None = None):
    _admin_auth(t)
    return JSONResponse({"items": history_payload(limit)})


@app.get("/api/sessions")
async def api_sessions(t: str | None = None):
    if not _auth_ok(t):
        raise HTTPException(403, "unauthorized")
    return JSONResponse([s.to_dict() for s in SESSIONS.values()])

@app.get("/api/session/{sid}")
async def api_session(sid: str, t: str | None = None):
    if not _auth_ok(t):
        raise HTTPException(403, "unauthorized")
    s = SESSIONS.get(sid)
    if not s:
        raise HTTPException(404, "no such session")
    return JSONResponse(s.to_dict())

@app.get("/api/stream/{sid}")
async def stream(sid: str, t: str | None = None):
    if not _auth_ok(t):
        raise HTTPException(403, "unauthorized")
    s = SESSIONS.get(sid)
    if not s:
        raise HTTPException(404, "no such session")
    if not s.item:
        # Idle shelf-browse session: no media resolved yet. The client must
        # get a clean 404, not a TypeError on s.item["file"] -> 500.
        raise HTTPException(404, "no media loaded")
    path = Path(s.item["file"])
    if not path.is_file():
        raise HTTPException(404, "media file missing")
    return FileResponse(str(path))

@app.get("/api/hls/{sid}/index.m3u8")
async def hls_playlist(sid: str, t: str | None = None):
    """Serve the session's HLS playlist, starting the encode on demand."""
    if not _auth_ok(t):
        raise HTTPException(403, "unauthorized")
    s = SESSIONS.get(sid)
    if not s:
        raise HTTPException(404, "no such session")
    ensure_hls_runner(s, s.progress())
    pl = _hls_session_dir(s.id) / "index.m3u8"
    # brief wait for the very first segment, but NEVER hold the request long:
    # hls.js's manifest timeout (~10s) races this — a late joiner during an
    # encode restart got a hung request and sat on "sync: connecting" forever.
    for _ in range(8):
        if pl.is_file():
            break
        await asyncio.sleep(0.25)
    if not pl.is_file():
        # hls.js retries the manifest with its own backoff (we raised retries)
        return PlainTextResponse("#EXTM3U\n", status_code=503,
                                 media_type="application/vnd.apple.mpegurl")
    return PlainTextResponse(pl.read_text(encoding="utf-8", errors="replace"),
                             media_type="application/vnd.apple.mpegurl")

@app.get("/api/hls/{sid}/{seg}")
async def hls_segment(sid: str, seg: str, t: str | None = None):
    """Serve a single HLS segment (.ts)."""
    if not _auth_ok(t):
        raise HTTPException(403, "unauthorized")
    s = SESSIONS.get(sid)
    if not s:
        raise HTTPException(404, "no such session")
    if not re.fullmatch(r"seg\d{6}\.ts", seg):
        raise HTTPException(404, "no such segment")
    f = _hls_session_dir(s.id) / seg
    if not f.is_file():
        raise HTTPException(404, "no such segment")
    return FileResponse(str(f), media_type="video/mp2t")


@app.get("/api/poster/{sid}")
async def poster(sid: str, t: str | None = None):
    if not _auth_ok(t):
        raise HTTPException(403, "unauthorized")
    s = SESSIONS.get(sid)
    if not s or not s.item.get("poster") or not Path(s.item["poster"]).is_file():
        raise HTTPException(404, "no poster")
    return FileResponse(str(s.item["poster"]))

@app.get("/api/sub/{sid}/{idx}")
async def sub(sid: str, idx: int, t: str | None = None):
    if not _auth_ok(t):
        raise HTTPException(403, "unauthorized")
    s = SESSIONS.get(sid)
    if not s:
        raise HTTPException(404, "no such session")
    subs = s.item.get("subs", [])
    if idx < 0 or idx >= len(subs):
        raise HTTPException(404, "no such subtitle")
    return FileResponse(str(subs[idx]))

@app.get("/api/subvtt/{sid}/{idx}")
async def subvtt(sid: str, idx: int, t: str | None = None, base: float = 0.0,
                 stream: int | None = None):
    """Serve WebVTT for a subtitle.

    `stream` = ffprobe stream index for an EMBEDDED subtitle; when omitted, `idx`
    indexes the sidecar subtitle FILES that sit next to the media on the NAS.
    """
    if not _auth_ok(t):
        raise HTTPException(403, "unauthorized")
    s = SESSIONS.get(sid)
    if not s:
        raise HTTPException(404, "no such session")
    shift = 0.0
    if s.delivery != "direct" and base > 0.5:
        # HLS timeline restarts at 0 after -ss; shift subs back to match
        shift = -(s.hls_base if s.hls_base else base)

    if stream is not None:
        # embedded track: extract with ffmpeg (ASS/SubRip/mov_text -> SRT)
        text = await asyncio.to_thread(_extract_embedded_subs, s, stream)
        if text is None:
            raise HTTPException(404, "no such embedded subtitle")
        return PlainTextResponse(_to_vtt(text, ".srt", shift), media_type="text/vtt")

    subs = s.item.get("subs", [])
    if idx < 0 or idx >= len(subs):
        raise HTTPException(404, "no such subtitle")
    path = Path(subs[idx])
    text = await asyncio.to_thread(path.read_text, encoding="utf-8", errors="replace")
    vtt = _to_vtt(text, path.suffix.lower(), shift)
    return PlainTextResponse(vtt, media_type="text/vtt")

# Cache extracted embedded subs per (file, stream) — a re-read costs ~1s+ over SMB
_EMB_SUB_CACHE: dict[tuple, str] = {}

def _extract_embedded_subs(s: Session, stream_idx: int) -> str | None:
    """ffmpeg-extract an embedded TEXT subtitle stream to SRT text (or None)."""
    track = next((x for x in s.sub_tracks if x["index"] == stream_idx), None)
    if track is None or not track.get("is_text"):
        return None      # bitmap subs cannot be converted to text
    key = (s.item["file"], stream_idx)
    if key in _EMB_SUB_CACHE:
        return _EMB_SUB_CACHE[key]
    # Bound the cache: every (file, stream) pair ever watched would otherwise
    # stay resident for the life of the process (tens of KB each).
    if len(_EMB_SUB_CACHE) > 128:
        _EMB_SUB_CACHE.clear()
    try:
        r = subprocess.run(
            [FFMPEG_BIN, "-hide_banner", "-loglevel", "error", "-i", str(Path(s.item["file"])),
             "-map", f"0:{stream_idx}", "-f", "srt", "-"],
            capture_output=True, timeout=120,
        )
        if r.returncode != 0:
            log.warning("sub extract failed (stream %s): %s", stream_idx,
                        r.stderr.decode("utf-8", "replace")[-200:])
            return None
        text = r.stdout.decode("utf-8", "replace")
        if text.strip():
            _EMB_SUB_CACHE[key] = text
            return text
    except Exception as e:
        log.error("sub extract error: %s", e, exc_info=True)
    return None

def _ts_shift(ts: str, shift: float) -> str:
    """Shift a VTT timestamp by `shift` seconds, clamped at 0.

    Accepts both `hh:mm:ss.mmm` and the shorter `mm:ss.mmm` form (WEBVTT allows
    omitting hours); the old regex silently returned no-hour timestamps
    UNSHIFTED, so a shifted cue could drift out of sync with its video.
    """
    m = re.match(r"(?:(\d+):)?(\d+):(\d+)\.(\d+)", ts)
    if not m:
        return ts
    h = int(m.group(1) or 0)
    mi, se = int(m.group(2)), int(m.group(3))
    # fraction: '.4' is 400 ms and '.45' is 450 ms, not 4/45 ms — pad right
    ms = int((m.group(4) + "00")[:3])
    total = h * 3600 + mi * 60 + se + ms / 1000 + shift
    if total < 0:
        total = 0
    h, rem = divmod(int(total), 3600)
    mi, se = divmod(rem, 60)
    ms = int(round((total - int(total)) * 1000))
    if ms >= 1000:
        se += 1; ms = 0
    return f"{h:02d}:{mi:02d}:{se:02d}.{ms:03d}"

def _to_vtt(text: str, ext: str, shift: float = 0.0) -> str:
    if ext == ".vtt" and shift == 0:
        return text
    lines = text.splitlines()
    out = ["WEBVTT", ""]
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if not line:
            i += 1
            continue
        if ext == ".vtt" and "-->" in line:
            # .vtt WITH a shift: shift both cue timestamps and preserve the cue
            # settings after them. (Regression: without this branch a shifted
            # .vtt matched no case below and returned a bare "WEBVTT" stub —
            # every cue silently dropped, i.e. "subtitles do nothing".)
            left, right = line.split("-->", 1)
            right = right.strip()
            m = re.match(r"(\S+)(.*)$", right)
            end_ts, settings = (m.group(1), m.group(2)) if m else (right, "")
            out.append(f"{_ts_shift(left.strip(), shift)} --> {_ts_shift(end_ts, shift)}{settings}")
            i += 1
            buf = []
            while i < len(lines) and lines[i].strip():
                buf.append(lines[i].rstrip())
                i += 1
            out.extend(buf)
            out.append("")
            continue
        if ext == ".srt" and "-->" in line:
            ts = _ts_shift(line.split("-->")[0].strip().replace(",", "."), shift)
            end = _ts_shift(line.split("-->")[1].strip().split()[0].replace(",", "."), shift)
            out.append(f"{ts} --> {end}")
            i += 1
            buf = []
            while i < len(lines) and lines[i].strip():
                buf.append(lines[i].strip())
                i += 1
            out.extend(buf)
            out.append("")
            continue
        if ext == ".ass" and line.startswith("Dialogue:"):
            # split ONLY at the first 9 commas — the Text field may contain
            # commas itself ("Hello, world"), and splitting naively truncated
            # every such cue to its first word.
            parts = [p.strip() for p in line.split(":", 1)[1].split(",", 9)]
            if len(parts) >= 10:
                raw = parts[9]
                # Drawing commands ({\p1}) render as coordinate soup in VTT — skip.
                if not re.search(r"\\p[1-9]", raw):
                    ts = _ass_ts(parts[1])
                    end = _ass_ts(parts[2])
                    body = _ass_clean(raw)
                    if ts and end and body:
                        if shift:
                            ts = _ts_shift(ts, shift)
                            end = _ts_shift(end, shift)
                        out.append(f"{ts} --> {end}")
                        out.append(body)
                        out.append("")
            i += 1
            continue
        i += 1
    return "\n".join(out)

def _ass_ts(t: str) -> str | None:
    """ASS/SSA timestamp -> WebVTT timestamp (hh:mm:ss.mmm).

    Modern ASS writes `h:mm:ss.cc` (DOT before the centiseconds); only ancient
    SSA used a colon there. Requiring the colon dropped EVERY dialogue line of
    an .ass sidecar and the client received an empty VTT — the "subtitles do
    nothing" bug. Accept both forms, and 2-digit (centiseconds) or 3-digit
    (milliseconds) fractions.
    """
    m = re.match(r"(\d+):(\d+):(\d+)[.:](\d{1,3})", t)
    if not m:
        return None
    h, mi, s, frac = m.groups()
    ms = int((frac + "00")[:3])
    return f"{int(h):02d}:{int(mi):02d}:{int(s):02d}.{ms:03d}"

_ASS_TAG_RE = re.compile(r"\{[^}]*\}")

def _ass_clean(text: str) -> str:
    """ASS dialogue text -> plain VTT: strip override/drawing tags, unescape
    \\N / \\n (line breaks) and \\h (hard space)."""
    text = _ASS_TAG_RE.sub("", text)
    text = text.replace("\\N", "\n").replace("\\n", "\n").replace("\\h", " ")
    return text.strip()

@app.get("/api/history")
async def api_history(limit: int = HISTORY_MAX, t: str | None = None):
    """Recently played, newest first. Auth-gated like every other data route."""
    if not _auth_ok(t):
        raise HTTPException(403, "unauthorized")
    return JSONResponse({"items": history_payload(limit)})


@app.get("/api/logs")
async def api_logs(lines: int = 200, t: str | None = None):
    """Tail the server log from a phone — this app had NO readable log at all."""
    if not _auth_ok(t):
        raise HTTPException(403, "unauthorized")
    try:
        n = max(1, min(int(lines or 200), 2000))
    except (TypeError, ValueError):
        n = 200
    try:
        with open(LOG_FILE, "r", encoding="utf-8", errors="replace") as f:
            tail = f.readlines()[-n:]
    except FileNotFoundError:
        return PlainTextResponse("(no log file yet: %s)" % LOG_FILE, status_code=200)
    except Exception as e:
        raise HTTPException(500, f"log read failed: {e}")
    return PlainTextResponse("".join(tail))


@app.get("/api/health")
async def health():
    return {"ok": True, "sessions": len(SESSIONS), "time": time.time()}

@app.get("/api/chat/{sid}")
async def api_chat(sid: str, t: str | None = None):
    """Get chat history for a session (last 50 messages)."""
    if not _auth_ok(t):
        raise HTTPException(403, "unauthorized")
    s = SESSIONS.get(sid)
    if not s:
        raise HTTPException(404, "no such session")
    chat = SESSION_CHAT.get(sid, [])[-50:]
    return JSONResponse({"messages": chat})

@app.post("/api/dev/session")
async def dev_session(title: str, season: int | None = None, episode: int | None = None,
                      binge: bool = False, shelf: str | None = None, t: str | None = None):
    # belt & suspenders: env gate for accidental prod runs, token gate so even
    # a misconfigured instance can't be used to mint sessions by strangers
    if os.environ.get("WATCHPARTY_DEV") != "1" or not _auth_ok(t):
        raise HTTPException(403, "dev endpoint disabled")
    if shelf is not None and shelf not in ("movies", "shows"):
        raise HTTPException(400, "shelf must be 'movies' or 'shows'")
    if shelf is not None:
        # Idle browse session: title/season/episode/binge are IGNORED — no
        # media is resolved; playback happens later via the shelf UI.
        s = Session(None, shelf=shelf)
    else:
        item, show, sn, ep = await asyncio.to_thread(find_item, title, season, episode)
        if item is None:
            raise HTTPException(404, f"not found: {title}")
        s = await asyncio.to_thread(Session, item, show, sn, ep)
        if show and binge and sn is not None and ep is not None:
            if await _queue_season(s, show, sn, ep):
                _ensure_queue_watchdog(s)
    SESSIONS[s.id] = s
    save_sessions()
    history_touch(s)                   # dev/test sessions show up in history too
    log.info("dev session %s created (%s)", s.id, s.to_dict().get("title") or f"shelf={shelf}")
    out = s.to_dict()
    out["host_token"] = s.host_token   # dev-only: lets tests build host links
    return JSONResponse(out)

# ---------------------------------------------------------------- websocket sync
@app.websocket("/ws/{sid}")
async def ws_endpoint(ws: WebSocket, sid: str):
    # accept FIRST so close codes reach the client (codes sent pre-accept
    # collapse to 1006 in browsers, losing the reason)
    await ws.accept()
    if not _auth_ok(ws.query_params.get("t")):
        log.warning("ws rejected: bad auth token (sid=%s)", sid)
        await ws.close(code=4403)
        return
    s = SESSIONS.get(sid)
    if not s:
        log.info("ws connect for unknown/expired session %s", sid)
        await ws.close(code=4004)   # session gone/expired
        return
    is_host = _is_host_token(s, ws.query_params.get("h"))

    def _host_now() -> bool:
        """Host identity re-evaluated per message: /host rotates host_token,
        and a connect-time snapshot let an ex-host keep full control until
        they disconnected."""
        return _is_host_token(s, ws.query_params.get("h"))

    # Nickname is auto-applied from the visitor cookie at JOIN time, so early
    # chat messages already carry the right name even before they type it.
    nick = _nick_from_ws(ws)
    viewer_id = str(uuid.uuid4())[:6]   # stable for this connection's life
    ws_ip = ws.client.host if ws.client else None

    def _who_now() -> str:
        """Current display name for this connection (roster nickname, then cookie)."""
        ent_now = SESSION_VIEWERS.get(s.id, {}).get(viewer_id) or {}
        return ent_now.get("nickname") or nick or ("host" if _host_now() else viewer_id)

    def _audit_ws(action: str, bits: str = "", ok: bool = True) -> None:
        audit(action, actor=_who_now(), source="web",
              detail=f"{s.id[:8]} {bits}".rstrip(), ip=ws_ip, ok=ok)
    # Register AFTER hello succeeds: a dead socket that fails the very first
    # write must not leave a ghost entry in the roster (it would never reach
    # the try/finally that cleans entries up).
    await ws.send_json({"type": "hello", "session": s.to_dict(), "host": is_host, "nickname": nick, "viewer_id": viewer_id})
    SESSION_VIEWERS.setdefault(s.id, {})[viewer_id] = {"ws": ws, "nickname": nick}
    if is_host:
        s.host_ws = ws
    SESSION_WS.setdefault(s.id, set()).add(ws)
    log.info("ws join sid=%s viewer=%s host=%s nick=%r clients=%d",
             s.id, viewer_id, is_host, nick, len(SESSION_WS[s.id]))
    audit("join session", actor=nick or viewer_id, source="web",
          detail=f"{s.id[:8]} {'host' if is_host else 'viewer'}", ip=ws_ip)
    asyncio.create_task(broadcast_viewers(s))   # everyone sees who's here now
    chat_times: list[float] = []   # per-connection chat rate limiter
    try:
        while True:
            msg = await ws.receive_text()
            # protocol messages are tiny; cap them so a hostile client cannot
            # make the server parse/allocate megabytes per frame
            if len(msg) > 8192:
                await ws.send_json({"type": "denied", "why": "too_large"})
                continue
            s.last_activity = time.time()
            try:
                data = json.loads(msg)
            except json.JSONDecodeError:
                continue
            if not isinstance(data, dict):
                # a JSON string/list/number is not a protocol message
                continue
            t = data.get("t")
            # HOST-ONLY control: viewers may ping/pong and report duration but
            # never move the shared clock (join storms bounced everyone before).
            # CRITICAL: the message must be DROPPED here (continue), not merely
            # marked unchanged. Setting changed=False and falling through ran
            # the real handler anyway — a viewer could pause/seek EVERYONE, and
            # {"t":"end"} closed the whole party while showing only a "denied".
            if not _host_now() and t in ("play", "pause", "seek", "end", "track",
                                          "queue_add", "queue_clear", "queue_next", "queue_remove",
                                          "shelf_play"):
                log.debug("ws deny sid=%s viewer=%s: %s is host-only", s.id, viewer_id, t)
                _audit_ws(f"denied {t}", "host-only", ok=False)
                await ws.send_json({"type": "denied", "why": "viewer"})
                continue
            audit_pending = None
            audit_ok = True
            if t in ("play", "pause", "seek", "track", "queue_add", "queue_clear",
                     "queue_next", "queue_remove", "shelf_play", "end"):
                bits = []
                if t == "seek":
                    bits.append(f"offset={data.get('offset')}")
                elif t == "shelf_play":
                    bits.append(f"{data.get('kind')}: {str(data.get('title'))[:80]}")
                    if data.get("season") is not None:
                        bits.append(f"S{data.get('season')}E{data.get('episode')}")
                elif t == "queue_add":
                    bits.append(f"{str(data.get('show'))[:80]} S{data.get('season')}")
                audit_pending = (t, " ".join(bits))
            changed = True
            if t == "track":
                # Host switches audio track and/or subtitles for EVERYONE.
                # Viewers never reach this branch (dropped as host-only above);
                # the inner re-check below stays as defense in depth.
                if not _host_now():
                    changed = False
                else:
                    a = data.get("audio_track")
                    sc = data.get("sub_choice")
                    touched = False
                    needs_rebuild = False
                    if a is not None:
                        try:
                            a = int(a)
                        except (TypeError, ValueError):
                            a = -1
                        if 0 <= a < len(s.audio_tracks) and a != s.audio_track:
                            s.audio_track = a
                            touched = True
                            needs_rebuild = True
                    if sc is not None:
                        # normalise: "off" | {"kind":"text","ord":n}
                        #            | {"kind":"burn","ord":n} | {"kind":"ext","idx":n}
                        was_burn = isinstance(s.sub_choice, dict) and s.sub_choice.get("kind") == "burn"
                        now_burn = isinstance(sc, dict) and sc.get("kind") == "burn"
                        norm = None
                        if sc == "off":
                            norm = "off"
                        elif isinstance(sc, dict) and sc.get("kind") in ("text", "burn", "ext"):
                            try:
                                if sc["kind"] == "ext":
                                    n = int(sc.get("idx", 0))
                                    if 0 <= n < len(s.item.get("subs", [])):
                                        norm = {"kind": "ext", "idx": n}
                                else:
                                    n = int(sc.get("ord", 0))
                                    if 0 <= n < len(s.sub_tracks):
                                        tr = s.sub_tracks[n]
                                        # text tracks render via <track>; image tracks burn in
                                        if sc["kind"] == "text" and tr.get("is_text"):
                                            norm = {"kind": "text", "ord": n}
                                        elif sc["kind"] == "burn" and tr.get("is_image"):
                                            norm = {"kind": "burn", "ord": n}
                            except (TypeError, ValueError):
                                norm = None
                        if norm is not None and norm != s.sub_choice:
                            s.sub_choice = norm
                            touched = True
                            # Only a BURN change invalidates the encode (pixels
                            # are baked into the video). Text/ext subs render
                            # client-side per viewer — rebuilding for them
                            # restarted ffmpeg and reloaded every client for
                            # nothing.
                            needs_rebuild = needs_rebuild or was_burn or now_burn
                    if touched:
                        if needs_rebuild:
                            # segments built with the old streams are now wrong.
                            # Rebuild immediately (don't wait for a client to
                            # re-request the playlist) so the switch is instant.
                            s.track_gen += 1
                            if s.delivery != "direct":
                                ensure_hls_runner(s, s.progress())
                                # a rebuild from the origin can take a while; push
                                # frontier updates so waiting clients release as soon
                                # as the encode passes their position
                                asyncio.create_task(_rebuild_watchdog(s.id, s.track_gen))
                        await broadcast(s)
                        save_sessions()
                    changed = False
            elif t == "queue_add":
                # Host queues a whole season (binge). Episodes after
                # `from_episode` only when given; the currently-playing
                # episode and anything already queued are skipped.
                if not _host_now():
                    changed = False
                else:
                    added = await _queue_season(s, data.get("show") or "",
                                                data.get("season"), data.get("from_episode"))
                    if added:
                        _ensure_queue_watchdog(s)
                        await broadcast(s)
                        save_sessions()
                        first = s.queue[0] if s.queue else None
                        tail = f", next up S{int(first['season']):02d}E{int(first['episode']):02d}" if first and first.get("episode") else ""
                        await _broadcast_chat(s, _sys_msg(
                            s, f"📺 Host queued {added} episode(s) of {data.get('show')} — they'll play back-to-back{tail}."))
                    else:
                        audit_ok = False
                        await ws.send_json({"type": "denied", "why": "queue"})
                    changed = False
            elif t == "queue_remove":
                if not _host_now():
                    changed = False
                else:
                    try:
                        idx = int(data.get("idx", -1))
                    except (TypeError, ValueError):
                        idx = -1
                    if 0 <= idx < len(s.queue):
                        s.queue.pop(idx)
                        changed = True
                    else:
                        audit_ok = False
                        changed = False
            elif t == "queue_clear":
                if _host_now() and s.queue:
                    s.queue.clear()
                    changed = True
                else:
                    changed = False
            elif t == "queue_next":
                # Host jumps to the next queued episode now (skip button).
                if _host_now() and s.queue:
                    await _advance_session(s)   # broadcasts + saves itself
                else:
                    audit_ok = False
                    await ws.send_json({"type": "denied", "why": "queue"})
                changed = False
            elif t == "shelf_play":
                # Host starts a title from the session's library shelf. Resolved
                # ONLY through find_item against the server's library cache —
                # client strings never touch the filesystem directly.
                if not _host_now():
                    await ws.send_json({"type": "denied", "why": "viewer"})
                    continue
                kind = data.get("kind")
                title = str(data.get("title") or "")[:200]
                try:
                    season = int(data["season"]) if data.get("season") is not None else None
                except (TypeError, ValueError):
                    season = None
                try:
                    episode = int(data["episode"]) if data.get("episode") is not None else None
                except (TypeError, ValueError):
                    episode = None
                item, show, sn, ep = await asyncio.to_thread(
                    find_item, title, season, episode)
                log.info("shelf_play sid=%s kind=%s title=%r s=%s e=%s -> %s",
                         s.id, kind, title[:80], season, episode,
                         "ok" if item else "gone")
                if item is None:
                    audit_ok = False
                    await ws.send_json({"type": "denied", "why": "gone"})
                    await _broadcast_chat(s, _sys_msg(s, f"😕 {title[:80]} is no longer available."))
                    changed = False
                else:
                    # The same title already on this session's player: a shelf
                    # Play click is a PLAY gesture, never a restart. Rapid
                    # double-clicks must leave the party undisturbed — paused
                    # resumes from the shared position, playing is a silent
                    # no-op. Library items are cache dicts, so compare by the
                    # item's library id, not object identity (identity does
                    # not survive persistence reloads).
                    same_item = bool(s.item) and bool(item) and s.item.get("id") == item.get("id")
                    if same_item and s.state == "playing":
                        changed = False
                    elif same_item and s.state in ("waiting", "paused"):
                        s.state = "playing"; s.started_at = time.time()
                        if s.delivery != "direct":
                            ensure_hls_runner(s, s.progress())
                        _ensure_queue_watchdog(s)
                        await broadcast(s)
                        save_sessions()
                        changed = False
                    else:
                        # Queue the picked title at the HEAD (same {item, show_title,
                        # season, episode} shape as binge entries) and swap it in
                        # place: media_gen bump, HLS wipe+re-encode, sub/audio carry,
                        # system chat line — all existing machinery.
                        s.queue.insert(0, {"item": item, "show_title": show,
                                           "season": sn, "episode": ep})
                        if show and sn is not None and ep is not None:
                            await _queue_season(s, show, sn, ep)   # rest of the season binges
                        await _advance_session(s)                  # broadcasts + saves
                        # A shelf pick is a deliberate start: waiting -> playing.
                        # (_advance_session lands 'waiting' from an idle session on
                        # purpose; the click is the play gesture.)
                        if s.state == "waiting" and s.item is item:
                            s.state = "playing"; s.started_at = time.time()
                            _ensure_queue_watchdog(s)
                            await broadcast(s)
                            save_sessions()
                        elif s.queue and s.queue[0].get("item") is item:
                            s.queue.pop(0)   # advance refused (advancing guard): undo
                        changed = False
            elif t == "play":
                off = data.get("offset")
                if off is not None:
                    try:
                        s.offset = max(0.0, float(off))
                    except (TypeError, ValueError):
                        await ws.send_json({"type": "denied", "why": "bad_offset"})
                        _audit_ws("play", "invalid offset", ok=False)
                        changed = False
                        continue
                # no offset = resume from the session's shared position
                s.started_at = time.time()
                s.state = "playing"
                if s.delivery != "direct":
                    ensure_hls_runner(s, s.progress())
                    asyncio.create_task(_rebuild_watchdog(s.id, s.track_gen))
            elif t == "pause":
                if s.state == "playing":
                    s.offset = s.progress()
                s.state = "paused"
                history_progress(s)      # the paused position is the resume point
                # keep the runner alive: segments keep growing so any viewer
                # can resume/seek instantly; the sweeper stops it when idle
            elif t == "seek":
                try:
                    s.offset = max(0.0, float(data.get("offset", 0)))
                except (TypeError, ValueError):
                    await ws.send_json({"type": "denied", "why": "bad_offset"})
                    _audit_ws("seek", "invalid offset", ok=False)
                    changed = False
                    continue
                if s.state == "playing":
                    s.started_at = time.time()
                if s.delivery != "direct":
                    ensure_hls_runner(s, s.offset)
                    asyncio.create_task(_rebuild_watchdog(s.id, s.track_gen))
            elif t == "duration":
                # HLS clients report playlist-derived durations that shrink
                # mid-encode and grow past the file on re-encode; the server
                # already knows the true duration from ffprobe. Ignore.
                changed = False
            elif t == "ping":
                await ws.send_json({"type": "pong", "server": time.time(), "_t": data.get("_t")})
                changed = False
            elif t == "chat":
                # Chat messages are broadcast to everyone, not just host.
                # Rate limit: 6 messages per 5s per connection — the token is
                # shared with every friend, so one client must not be able to
                # flood the room / the broadcast loop.
                now = time.time()
                chat_times[:] = [x for x in chat_times if now - x < 5.0]
                if len(chat_times) >= 6:
                    await ws.send_json({"type": "denied", "why": "rate"})
                    continue
                chat_times.append(now)
                text = (data.get("text") or "")[:200].strip()
                if text:
                    # Prefer the message's own nickname (it may be fresher than
                    # the handshake cookie) and fall back to the join-time cookie
                    # so a viewer who already set a name is always attributed.
                    nick = _clean_nick(data.get("nickname")) or _nick_from_ws(ws)
                    # keep the roster in step: a message carrying a name also
                    # (re)names this connection in the viewers box
                    ent = SESSION_VIEWERS.get(s.id, {}).get(viewer_id)
                    if ent is not None:
                        newnick = _clean_nick(data.get("nickname")) or nick
                        if newnick and ent.get("nickname") != newnick:
                            ent["nickname"] = newnick
                            asyncio.create_task(broadcast_viewers(s))
                    msg = {
                        "from": "host" if _host_now() else None,
                        "nickname": nick,
                        "client_id": viewer_id,   # same id the roster shows
                        "text": text,
                        "ts": time.time(),
                    }
                    chat = SESSION_CHAT.setdefault(s.id, [])
                    chat.append(msg)
                    if len(chat) > 100:
                        chat.pop(0)
                    # Broadcast to all clients in session
                    for w in list(SESSION_WS.get(s.id, ())):
                        try:
                            await w.send_json({"type": "chat", "message": msg})
                        except Exception:
                            pass
                changed = False
            elif t == "nick":
                # Live nickname update (the Set button / first chat). The cookie
                # already rides future handshakes; this refreshes the CURRENT
                # connection's roster entry so the viewers box updates at once.
                # An empty name clears it back to "Viewer <id>" for everyone.
                n = _clean_nick(data.get("nickname"))
                ent = SESSION_VIEWERS.get(s.id, {}).get(viewer_id)
                if ent is not None and ent.get("nickname") != n:
                    ent["nickname"] = n
                    asyncio.create_task(broadcast_viewers(s))
                changed = False
            elif t == "end":
                actor_end = _who_now()
                await _end_session(s)
                if audit_pending is not None:
                    audit("end", actor=actor_end, source="web",
                          detail=f"{s.id[:8]}", ip=ws_ip, ok=True)
                return
            else:
                changed = False
            if audit_pending is not None:
                _audit_ws(audit_pending[0], audit_pending[1], ok=audit_ok)
            if changed:
                await broadcast(s)
                save_sessions()
    except WebSocketDisconnect:
        pass
    finally:
        SESSION_WS.get(s.id, set()).discard(ws)
        log.info("ws leave sid=%s viewer=%s (%d left)", s.id, viewer_id,
                 len(SESSION_WS.get(s.id, ())))
        try:
            leave_actor = (((SESSION_VIEWERS.get(s.id, {}).get(viewer_id) or {}).get("nickname"))
                           or nick or viewer_id)
            audit("leave session", actor=leave_actor, source="web",
                  detail=s.id[:8], ip=ws_ip)
        except Exception:
            pass
        # drop this connection from the viewers roster (only if it's still the
        # registered socket for that id — a reconnect with the same id can't
        # happen, but be defensive)
        ent = SESSION_VIEWERS.get(s.id, {}).get(viewer_id)
        if ent is not None and ent.get("ws") is ws:
            SESSION_VIEWERS.get(s.id, {}).pop(viewer_id, None)
            if not SESSION_VIEWERS.get(s.id):
                SESSION_VIEWERS.pop(s.id, None)
            asyncio.create_task(broadcast_viewers(s))
        if getattr(s, "host_ws", None) is ws:
            s.host_ws = None
        # Freeze when the LAST connection leaves: the resume-where-you-left-off
        # promise depends on it. This used to require is_host, so when the host
        # dropped first and the last VIEWER left afterwards, the clock kept
        # running with nobody watching — rejoining 20 minutes later found the
        # movie 20 minutes in. (Viewers leaving while others remain still never
        # touch the clock.)
        if s.state == "playing" and not SESSION_WS.get(s.id):
            s.offset = s.progress()
            s.state = "paused"
            history_progress(s)      # freeze point is the resume point
            save_sessions()

# ---------------------------------------------------------------- discord bot
intents = discord.Intents.default()
bot = commands.Bot(command_prefix="!", intents=intents)


async def _audit_slash_command(interaction: discord.Interaction) -> bool:
    """Global tree check: record who ran which slash command, then allow it."""
    try:
        data = interaction.data if isinstance(interaction.data, dict) else {}
        name = data.get("name")
        if name and interaction.type == discord.InteractionType.application_command:
            opts = []
            for o in (data.get("options") or []):
                if isinstance(o, dict):
                    val = o.get("value", o.get("options"))
                    opts.append(f"{o.get('name')}={str(val)[:60]}")
            chan = getattr(interaction.channel, "name", None) or "dm"
            actor = (getattr(interaction.user, "name", None)
                     or str(interaction.user))
            audit(f"discord /{name}", actor=actor, source="discord",
                  detail=f"#{chan}" + ((" " + " ".join(opts)) if opts else ""))
    except Exception:
        pass
    return True


bot.tree.interaction_check = _audit_slash_command


@bot.event
async def on_ready():
    try:
        synced = await bot.tree.sync()
        log.info("logged in as %s — %d commands synced", bot.user, len(synced))
        audit("bot online", actor=str(bot.user), source="discord",
              detail=f"{len(synced)} commands synced")
    except Exception as e:
        log.warning("tree sync failed: %s", e, exc_info=True)

def _fmt_ts(sec: float) -> str:
    sec = max(0, int(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"

@bot.tree.command(name="play", description="Start a watch party for a movie or TV episode")
@app_commands.describe(title="Movie title, or show title", season="Season number (TV shows)",
                       episode="Episode number (TV shows)",
                       binge="Queue the rest of the season so episodes play back-to-back (default: on for TV)")
async def play(interaction: discord.Interaction, title: str, season: int | None = None,
               episode: int | None = None, binge: bool = True):
    # Acknowledge IMMEDIATELY — Discord kills an un-acked interaction at 3s, and
    # library lookup + ffprobe were both running synchronously on the event loop.
    await interaction.response.defer(ephemeral=False)
    item, show, sn, ep = await asyncio.to_thread(find_item, title, season, episode)
    if item is None:
        await interaction.followup.send(f"😕 Couldn't find **{title}** in the library. Try `/library` to see what's available.", ephemeral=True)
        return
    # one party per channel: end any previous session in this channel
    for old in [x for x in SESSIONS.values() if x.channel_id == interaction.channel_id]:
        await _end_session(old)
    # Session.__init__ runs ffprobe (blocking, up to 30s on a bad NAS read)
    s = await asyncio.to_thread(Session, item, show, sn, ep)
    SESSIONS[s.id] = s
    s.channel_id = interaction.channel_id
    s.host_user = interaction.user.id
    log.info("session %s created from /play: %s (delivery=%s, %.0fs, ch=%s)",
             s.id, _label(item, show, sn, ep), s.delivery, s.duration, s.channel_id)
    history_touch(s)
    # Binge mode: queue the rest of the season so the party auto-continues
    # into the next episode (same link, same chat — no new request needed).
    queued = 0
    if show and binge and sn is not None and ep is not None:
        queued = await _queue_season(s, show, sn, ep)
        if queued:
            _ensure_queue_watchdog(s)
    save_sessions()
    label = item["title"]
    if show:
        label = f"{show} — S{sn:02d}E{ep:02d} {item['title']}"
    viewer_link = f"{BASE_URL}/?s={s.id}" + (f"&t={AUTH_TOKEN}" if AUTH_TOKEN else "")
    host_link = f"{BASE_URL}/?s={s.id}" + (f"&t={AUTH_TOKEN}" if AUTH_TOKEN else "") + f"&h={s.host_token}"
    desc = (
        f"Everyone opens the link below in a browser — playback follows the **host**.\n"
        f"Only the host can play/pause/seek (or use `/pause` `/resume` `/seek`).\n\n"
        f"🔗 [Open the watch party (viewer)]({viewer_link})"
    )
    if queued:
        desc += f"\n\n📺 **Binge mode:** {queued} more episode(s) queued — they play automatically."
    embed = discord.Embed(
        title=f"🎬 {label}",
        description=desc,
        color=0x5865F2,
    )
    if item.get("poster"):
        try:
            embed.set_thumbnail(url=f"{BASE_URL}/api/poster/{s.id}" + (f"?t={AUTH_TOKEN}" if AUTH_TOKEN else ""))
        except Exception:
            pass
    transcode_note = "transcoding (x264)" if HLS_ENCODER == "x264" else "transcoding (NVENC)"
    mode_note = {"direct": "native", "remux": "remuxing", "transcode": transcode_note}[s.delivery]
    embed.set_footer(text=f"Session {s.id} · {mode_note} · host: {interaction.user}")
    await interaction.followup.send(embed=embed)
    # host link goes ONLY to the invoker as an ephemeral message
    await interaction.followup.send(
        f"🎬 You're the **host** of **{label}**.\n"
        f"Open this link to control playback (play/pause/seek + skip buttons):\n{host_link}\n\n"
        f"Share nothing — viewers use the link in the channel. If you want to hand over hosting: `/host @person`.",
        ephemeral=True,
    )

@bot.tree.command(name="watch", description="Start a browse party: pick any movie or show live from the player page")
@app_commands.describe(category="Which shelf the party can browse")
async def watch(interaction: discord.Interaction, category: Literal["movies", "shows"]):
    await interaction.response.defer(ephemeral=False)
    for old in [x for x in SESSIONS.values() if x.channel_id == interaction.channel_id]:
        await _end_session(old)
    s = Session(None, shelf=category)          # no ffprobe on the idle path
    SESSIONS[s.id] = s
    log.info("session %s created from /watch: shelf=%s (ch=%s)", s.id, category, s.channel_id)
    s.channel_id = interaction.channel_id
    s.host_user = interaction.user.id
    save_sessions()
    viewer_link = f"{BASE_URL}/?s={s.id}" + (f"&t={AUTH_TOKEN}" if AUTH_TOKEN else "")
    host_link = viewer_link + f"&h={s.host_token}"
    shelf_label = "🎬 every movie" if category == "movies" else "📺 every show"
    embed = discord.Embed(
        title="🍿 Browse party is open",
        description=(f"The host picks {shelf_label} live from the player page (☰ Library).\n\n"
                     f"🔗 [Open the watch party (viewer)]({viewer_link})"),
        color=0x5865F2)
    embed.set_footer(text=f"Session {s.id} · host: {interaction.user}")
    await interaction.followup.send(embed=embed)
    await interaction.followup.send(
        f"🎬 You're the **host** of a **{category}** browse party.\n"
        f"Open your host link, hit ☰ Library, search, press Play — everyone follows:\n{host_link}",
        ephemeral=True)

def _session_for(interaction: discord.Interaction) -> Session | None:
    for s in SESSIONS.values():
        if s.channel_id == interaction.channel_id:
            return s
    return None

@bot.tree.command(name="pause", description="Pause the current watch party")
async def pause(interaction: discord.Interaction):
    s = _session_for(interaction)
    if not s:
        await interaction.response.send_message("No active watch party in this channel.", ephemeral=True)
        return
    if s.state == "playing":
        s.offset = s.progress()
    s.state = "paused"
    history_progress(s)          # keep the saved resume point current
    save_sessions()              # Discord pauses bypass the ws save path
    await broadcast(s)
    await interaction.response.send_message(f"⏸️ Paused at {_fmt_ts(s.offset)}")

@bot.tree.command(name="resume", description="Resume the current watch party")
async def resume(interaction: discord.Interaction):
    s = _session_for(interaction)
    if not s:
        await interaction.response.send_message("No active watch party in this channel.", ephemeral=True)
        return
    if s.state != "playing":
        s.started_at = time.time()
        s.state = "playing"
        await broadcast(s)
    await interaction.response.send_message(f"▶️ Resumed at {_fmt_ts(s.offset)}")

@bot.tree.command(name="seek", description="Seek the watch party to a timestamp (e.g. 1h20m, 90m, 5400)")
@app_commands.describe(ts="Timestamp: 5400, 90m, 1h20m, 01:20:00")
async def seek(interaction: discord.Interaction, ts: str):
    s = _session_for(interaction)
    if not s:
        await interaction.response.send_message("No active watch party in this channel.", ephemeral=True)
        return
    sec = _parse_ts(ts)
    if sec is None:
        await interaction.response.send_message("Couldn't parse that timestamp. Try `1h20m`, `90m`, or `01:20:00`.", ephemeral=True)
        return
    s.offset = max(0.0, min(sec, s.duration or sec))
    if s.state == "playing":
        s.started_at = time.time()
    await broadcast(s)
    await interaction.response.send_message(f"⏩ Seeking to {_fmt_ts(s.offset)}")

@bot.tree.command(name="end", description="End the current watch party in this channel")
async def end(interaction: discord.Interaction):
    s = _session_for(interaction)
    if not s:
        await interaction.response.send_message("No active watch party in this channel.", ephemeral=True)
        return
    if s.item:
        label = s.item["title"]
        if s.show_title:
            label = f"{s.show_title} — S{s.season:02d}E{s.episode:02d}"
    elif getattr(s, "shelf", None):
        label = f"{s.shelf.title()} browse"
    else:
        label = "Watch party"
    await _end_session(s)
    await interaction.response.send_message(f"🏁 **{label}** watch party ended. Everyone's player will close out.")

@bot.tree.command(name="host", description="Transfer hosting of the watch party to another user")
@app_commands.describe(user="The person who should take over as host")
async def host(interaction: discord.Interaction, user: discord.User):
    s = _session_for(interaction)
    if not s:
        await interaction.response.send_message("No active watch party in this channel.", ephemeral=True)
        return
    if s.host_user != interaction.user.id:
        await interaction.response.send_message("Only the current host can transfer hosting.", ephemeral=True)
        return
    old_token = s.host_token
    s.host_token = uuid.uuid4().hex[:12]   # invalidate the old host link
    s.host_user = user.id
    save_sessions()
    # Demote the old host's LIVE socket immediately: the ws loop re-checks the
    # handshake token per message, but tell it now so its UI flips to viewer
    # mode (and it stops showing "You are the HOST").
    try:
        if getattr(s, "host_ws", None):
            await s.host_ws.send_json({"type": "demoted"})
    except Exception:
        pass
    s.host_ws = None   # the new host's socket claims it when they connect
    host_link = f"{BASE_URL}/?s={s.id}" + (f"&t={AUTH_TOKEN}" if AUTH_TOKEN else "") + f"&h={s.host_token}"
    await interaction.response.send_message(
        f"🎬 **{user.display_name}** is now the host. Their control link has been sent to them privately.",
        ephemeral=False,
    )
    try:
        await user.send(f"🎬 You're now the **host** of the watch party in **{interaction.guild.name}#{interaction.channel.name if interaction.guild else 'DM'}**.\nOpen this link to control playback:\n{host_link}")
    except Exception:
        # DMs closed: post the link in-channel but hide the token so only the
        # new host can reconstruct... simplest honest fallback: tell them to
        # ask the bot via /hostlink (below) in DM.
        await interaction.channel.send(
            f"{user.mention} — you're now the host! I couldn't DM you your control link. "
            f"Open your DMs to me and type `/hostlink`, or have the previous host run `/host` on you again.",
            delete_after=120,
        )

@bot.tree.command(name="hostlink", description="Get your host link (if you're the host) — sent privately")
async def hostlink(interaction: discord.Interaction):
    s = _session_for(interaction)
    if not s:
        await interaction.response.send_message("No active watch party in this channel.", ephemeral=True)
        return
    if s.host_user != interaction.user.id:
        await interaction.response.send_message("You're not the host of this watch party.", ephemeral=True)
        return
    host_link = f"{BASE_URL}/?s={s.id}" + (f"&t={AUTH_TOKEN}" if AUTH_TOKEN else "") + f"&h={s.host_token}"
    await interaction.response.send_message(f"🎬 Your host link:\n{host_link}", ephemeral=True)

@bot.tree.command(name="audio", description="Switch the audio track for everyone (host only)")
@app_commands.describe(track="Track number from /tracks, or a language like jpn / eng / japanese")
async def audio(interaction: discord.Interaction, track: str):
    s = _session_for(interaction)
    if not s:
        await interaction.response.send_message("No active watch party in this channel.", ephemeral=True)
        return
    if s.host_user != interaction.user.id:
        await interaction.response.send_message("Only the host can change tracks.", ephemeral=True)
        return
    if not s.audio_tracks:
        await interaction.response.send_message("This file has no selectable audio tracks.", ephemeral=True)
        return
    idx = _resolve_audio(s, track)
    if idx is None:
        opts = ", ".join(f"{i}={t['label']}" for i, t in enumerate(s.audio_tracks))
        await interaction.response.send_message(f"Couldn't match `{track}`. Options: {opts}", ephemeral=True)
        return
    s.audio_track = idx
    s.track_gen += 1
    if s.delivery != "direct":
        ensure_hls_runner(s, s.progress())
    await interaction.response.send_message(
        f"🔊 Audio switched to **{s.audio_tracks[idx]['label']}** for everyone.")
    await broadcast(s)
    save_sessions()

@bot.tree.command(name="tracks", description="List the audio and subtitle tracks in the current media")
async def tracks(interaction: discord.Interaction):
    s = _session_for(interaction)
    if not s:
        await interaction.response.send_message("No active watch party in this channel.", ephemeral=True)
        return
    if not s.audio_tracks and not s.sub_tracks:
        await interaction.response.send_message("This file has no selectable tracks (single audio, no embedded subs).", ephemeral=True)
        return
    lines = []
    lines.append("**Audio**" + (" · current: " + s.audio_tracks[s.audio_track]["label"] if s.audio_tracks else ""))
    for i, t in enumerate(s.audio_tracks):
        mark = "▶" if i == s.audio_track else " "
        lines.append(f"{mark} `{i}` {t['label']} ({t['codec']}{' ' + str(t['channels']) + 'ch' if t.get('channels') else ''})")
    if s.sub_tracks:
        cur = s.sub_choice
        curdesc = "off" if cur == "off" else (f"{s.sub_tracks[cur['ord']]['label']}" if isinstance(cur, dict) else "off")
        lines.append(f"\n**Subtitles** · current: {curdesc}")
        for i, t in enumerate(s.sub_tracks):
            kind = "burned in" if t.get("is_image") else ("text" if t.get("is_text") else "unsupported")
            lines.append(f"  `{i}` {t['label']} ({t['codec']}, {kind})")
    if s.item.get("subs"):
        lines.append(f"\n{len(s.item['subs'])} sidecar subtitle file(s) also available")
    lines.append("\nSubtitles: your pick applies to EVERYONE (dropdown or `/subs`); viewers can still override locally in the player.")
    await interaction.response.send_message("\n".join(lines), ephemeral=True)

@bot.tree.command(name="subs", description="Turn subtitles on/off or pick a track (host only)")
@app_commands.describe(track="Track number from /tracks, a language like eng / spanish, or 'off'")
async def subs(interaction: discord.Interaction, track: str):
    s = _session_for(interaction)
    if not s:
        await interaction.response.send_message("No active watch party in this channel.", ephemeral=True)
        return
    if s.host_user != interaction.user.id:
        await interaction.response.send_message("Only the host can change subtitles.", ephemeral=True)
        return
    if track.strip().lower() in ("off", "none", "no"):
        was_burn = isinstance(s.sub_choice, dict) and s.sub_choice.get("kind") == "burn"
        s.sub_choice = "off"
        if was_burn:
            s.track_gen += 1
            if s.delivery != "direct":
                ensure_hls_runner(s, s.progress())
        await interaction.response.send_message("💬 Subtitles off.")
        await broadcast(s)
        save_sessions()
        return
    choice, desc = _resolve_sub(s, track)
    if choice is None:
        opts = ", ".join(f"{i}={t['label']}" for i, t in enumerate(s.sub_tracks)) or "(none)"
        await interaction.response.send_message(
            f"Couldn't match `{track}`. Embedded options: {opts}. Use `/tracks` for detail.", ephemeral=True)
        return
    was_burn = isinstance(s.sub_choice, dict) and s.sub_choice.get("kind") == "burn"
    s.sub_choice = choice
    # text/ext choices are client-side per viewer; only BURN changes re-encode
    now_burn = isinstance(choice, dict) and choice.get("kind") == "burn"
    if was_burn or now_burn:
        s.track_gen += 1
        if s.delivery != "direct":
            ensure_hls_runner(s, s.progress())
    note = " (burned into the video — everyone sees it)" if choice.get("kind") == "burn" else ""
    await interaction.response.send_message(f"💬 Subtitles: **{desc}**{note}")
    await broadcast(s)
    save_sessions()

def _resolve_audio(s: Session, token: str):
    """Match an audio track by ordinal or language/name."""
    t = token.strip().lower()
    if t.isdigit() and 0 <= int(t) < len(s.audio_tracks):
        return int(t)
    for i, tr in enumerate(s.audio_tracks):
        if t and (t == (tr.get("lang") or "").lower() or t in (tr.get("label") or "").lower()
                  or t in (tr.get("title") or "").lower()):
            return i
    return None

def _resolve_sub(s: Session, token: str):
    """Match a subtitle track (or a sidecar file) by ordinal or language."""
    t = token.strip().lower()
    if t.isdigit() and 0 <= int(t) < len(s.sub_tracks):
        tr = s.sub_tracks[int(t)]
        if tr.get("is_text"):
            return {"kind": "text", "ord": int(t)}, tr["label"]
        if tr.get("is_image"):
            return {"kind": "burn", "ord": int(t)}, tr["label"]
        return None, None
    for i, tr in enumerate(s.sub_tracks):
        if t and (t == (tr.get("lang") or "").lower() or t in (tr.get("label") or "").lower()):
            if tr.get("is_text"):
                return {"kind": "text", "ord": i}, tr["label"]
            if tr.get("is_image"):
                return {"kind": "burn", "ord": i}, tr["label"]
    # sidecar files (.ass/.srt next to the media): match by their language token
    # e.g. "... - S01E04 - The Threat.eng.ass" -> "eng"
    for i, p in enumerate(s.item.get("subs", [])):
        name = str(p).replace("/", "\\").split("\\")[-1]
        m = re.search(r"\.([a-z]{2,3})\.(ass|ssa|srt|vtt)$", name, re.I)
        lang = (m.group(1) if m else "").lower()
        if t and (t == lang or t in name.lower()):
            return {"kind": "ext", "idx": i}, (lang.upper() if lang else f"File {i+1}")
    return None, None

@bot.tree.command(name="status", description="Show the current watch party status")
async def status(interaction: discord.Interaction):
    s = _session_for(interaction)
    if not s:
        await interaction.response.send_message("No active watch party in this channel.", ephemeral=True)
        return
    state_icon = {"playing": "▶️", "paused": "⏸️", "waiting": "⏳"}[s.state]
    mode = {"direct": "", "remux": " (remux)", "transcode": " (transcoding)"}[s.delivery]
    extra = ""
    if s.audio_tracks:
        extra += f"\n🔊 {s.audio_tracks[s.audio_track]['label']}"
    if isinstance(s.sub_choice, dict):
        ordn = s.sub_choice.get("ord")
        if ordn is not None and ordn < len(s.sub_tracks):
            burn = " (burned in)" if s.sub_choice.get("kind") == "burn" else ""
            extra += f"\n💬 {s.sub_tracks[ordn]['label']}{burn}"
    if s.queue:
        nxt = s.queue[0]
        extra += f"\n📺 up next: {len(s.queue)} episode(s) queued"
        if nxt.get("episode"):
            extra += f" (S{int(nxt['season']):02d}E{int(nxt['episode']):02d})"
    if s.item:
        head = f"{state_icon} **{s.item['title']}**{mode} — {_fmt_ts(s.progress())} / {_fmt_ts(s.duration)} · {s.clients()} watching · end with /end"
    else:
        what = f"Browsing the {s.shelf} library" if getattr(s, "shelf", None) else "No media yet"
        head = f"{state_icon} **{what}** — {s.clients()} watching · end with /end"
    await interaction.response.send_message(head + extra)

@bot.tree.command(name="library", description="Browse the media library")
@app_commands.describe(kind="movies or shows", query="Search term (optional)")
async def library(interaction: discord.Interaction, kind: Literal["movies", "shows"], query: str | None = None):
    await interaction.response.defer(ephemeral=True)
    lib = await get_library_async()
    src = lib["movies"] if kind == "movies" else lib["shows"]
    q = (query or "").lower()
    if q:
        src = [x for x in src if q in x["title"].lower()]
    lines = [f"• {x['title']}" + (f"  ({x['episodes']} eps)" if kind == "shows" else "") for x in src[:25]]
    if not lines:
        lines = ["(nothing found)"]
    await interaction.followup.send(f"**{kind.title()}** ({len(src)} total)\n" + "\n".join(lines), ephemeral=True)

def _parse_ts(ts: str) -> float | None:
    ts = ts.strip().lower().replace(" ", "")
    if re.fullmatch(r"\d+", ts):
        return float(ts)
    if re.fullmatch(r"\d+m", ts):
        return float(ts[:-1]) * 60
    if re.fullmatch(r"\d+h", ts):
        return float(ts[:-1]) * 3600
    if re.fullmatch(r"\d+h\d+m", ts):
        h, m = ts.split("h")
        return float(h) * 3600 + float(m) * 60
    m = re.fullmatch(r"(\d+):(\d{1,2}):(\d{1,2})", ts)
    if m:
        return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
    m = re.fullmatch(r"(\d+):(\d{1,2})", ts)
    if m:
        return int(m.group(1)) * 60 + int(m.group(2))
    return None

# ---------------------------------------------------------------- main
async def main():
    import uvicorn
    log.info("ffmpeg=%s ffprobe=%s", FFMPEG_BIN, FFPROBE_BIN)
    _audit_load()
    audit("server start", actor="system", source="server",
          detail=f"port {PORT} bind {BIND}")
    load_sessions()
    history_load()
    # Restored binges must keep auto-advancing after a restart.
    for s in SESSIONS.values():
        if s.queue:
            _ensure_queue_watchdog(s)
    # Preload the persisted library cache so the FIRST /play is instant.
    # Runs in a thread: a cold NAS must never delay the web/bot coming up.
    asyncio.create_task(asyncio.to_thread(ensure_library_loaded))
    # log_config=None -> uvicorn keeps OUR handlers (its default dict would
    # install fresh stream handlers and the file log would go silent)
    cfg = uvicorn.Config(app, host=BIND, port=PORT, log_level="warning", log_config=None)
    server = uvicorn.Server(cfg)
    tasks = [asyncio.create_task(server.serve(), name="web"),
             asyncio.create_task(sweeper(), name="sweeper"),
             asyncio.create_task(audio_guard(), name="audio-guard")]
    if BOT_TOKEN:
        tasks.append(asyncio.create_task(bot.start(BOT_TOKEN), name="discord"))
    else:
        log.info("no bot token — running web server only (Discord commands disabled)")
    await asyncio.gather(*tasks)

if __name__ == "__main__":
    asyncio.run(main())