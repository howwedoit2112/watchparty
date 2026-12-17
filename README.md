# WatchParty

**A self-hosted Discord watch-party bot + synchronized web player for your own media library.**

One FastAPI process serves the player straight from your NAS or media folder and runs a
`discord.py` bot that posts a single link. Everyone opens that link in any browser —
no installs, no accounts, no screen sharing — and the server keeps every player on the
same frame.

![WatchParty player showing a TV episode playing in sync, with the up-next binge queue and host controls](docs/screenshot.png)

> The Discord bot only mints the link. Everything else — play/pause, skip, seek, audio
> tracks, subtitles, chat — lives in the web app, so friends never need to learn a slash
> command to watch.

## Features

- **One link, everyone in sync** — the server holds the master clock and every browser
  corrects its own drift against it. Nobody is "the streamer."
- **Host model** — whoever started the party gets a private host link (`&h=<token>`).
  Host gestures (play, pause, seek, skip) steer the shared clock; viewer control
  messages are denied and dropped server-side. Hosting can be transferred with `/host`
  and is re-evaluated on every message.
- **Smart media delivery** — browser-native files (h264 + aac in mp4/mov/webm) are
  range-streamed directly. HEVC / MKV / multi-audio files are remuxed or transcoded to
  HLS on the fly (NVENC when available), with a fixed playlist origin so seeking back
  and resumed encodes keep the timeline consistent.
- **Binge queue** — `/play` on a TV episode queues the rest of the season, or the host
  can click **Queue Season N** in the Up-next rail. Episodes swap in place: same
  session, same link, same chat.
- **Subtitles** — sidecar `.ass`, `.ssa`, `.srt`, `.vtt` and embedded text tracks are
  converted to WebVTT and rendered client-side. Bitmap subtitles (PGS/DVD) are burned
  into the video server-side. The host's pick applies to everyone; each viewer can
  still override locally.
- **Audio tracks** — host-only selection for multi-audio files (e.g. Japanese vs
  English), re-encoding the shared stream when needed.
- **Library drawer** — `/watch movies` or `/watch shows` opens a browse party: a
  hamburger-toggled drawer with search, show → season → episode drill-down, and
  host-only play. Viewers browse read-only.
- **Play history** — up to the last 100 titles are retained server-side with progress.
  The player shows the newest in a header strip and the last eight in the library drawer;
  the admin console's Recent history and Play history expand with a **See more** button.
  "Play again" restarts a title for the party.
- **Party chat + viewer roster** — cookie-backed nicknames, system messages for
  episode changes, "Watching now" chips in the chat panel.
- **Picture-in-Picture with subtitles** — Document PiP moves the video element (and its
  cue overlay) into a floating window; native PiP is the Safari fallback.
- **Persistence + logging** — sessions, queue, positions and history survive restarts
  (`sessions.json`, `history.json`, written atomically). A rotating `logs/watchparty.log`
  records session lifecycle, joins/leaves, denied host actions and exceptions.
- **Admin console** — `/admin?t=<auth_token>` serves an ops dashboard: live service and
  Discord health, CPU / RAM / disk / GPU telemetry, active sessions with an end-session
  control, library scan status + refresh, play history and a log tail. It also includes
  a **request audit log** of who did what — Discord slash commands attributed to the
  Discord username, player controls attributed to the viewer nickname, API calls and
  admin actions — persisted to `logs/requests.jsonl` (never contains tokens).

![Library drawer open over a browse party, with Recently played and filtered search](docs/screenshot-library.png)

![WatchParty server console — live overview with Discord bot status, system resources, library and encoder health](docs/screenshot-admin.png)

## How it works

```
Browser  ──HTTP──▶  FastAPI on :8090
  │                   ├── /                      player page (static/index.html)
  │                   ├── /api/library           scanned movie/TV catalogue (cached)
  │                   ├── /api/stream/{sid}      direct range streaming (browser-safe)
  │                   ├── /api/hls/{sid}/...     HLS playlist + segments (remux/transcode)
  │                   ├── /api/subvtt/{sid}/...  sidecar + embedded subtitles as WebVTT
  │                   ├── /api/history           recently played (no file paths)
  │                   ├── /admin                 server ops console (auth-gated)
  │                   ├── /api/admin/overview    service / Discord / system / library metrics
  │                   ├── /api/admin/sessions    live sessions + end-session control
  │                   ├── /api/admin/requests    request audit log (who did what)
  │                   └── /ws/{sid}              WebSocket sync + chat + queue + tracks
  │
  └──WebSocket────▶  Sync loop: server holds state / offset / started_wall;
                     clients compute expected = offset + (now - started_wall)
                     and auto-correct drift (with ping/pong clock-skew compensation).

Discord ──▶ discord.py bot in the same process:
            /play /watch mint a session and post a channel viewer link
            + an ephemeral host link.
```

- **One HLS encode per session**, origin fixed at `0`. `encoded_end` (the summed
  `#EXTINF` of the playlist) is the frontier the client waits on before seeking —
  never `video.buffered`, which under-reports with lazy hls.js buffering.
- **Resume-safe encoding** — if the encoder dies, the existing segments are kept and
  ffmpeg resumes from the frontier with `append_list` + `output_ts_offset`, instead of
  wiping hours of segments or dead-ending the room at the frontier.
- **Pinned transcoder** — config can point at specific `ffmpeg` / `ffprobe` binaries.
  Some builds silently lose the audio stream during multi-hour continuous encodes;
  pinning a known-good build avoids that whole failure class.
- **Event playlist** — segments are append-only `.ts` files with
  `-hls_playlist_type event`, so hls.js does not live-sync to the encode edge.

## Quick start

### Requirements

- Python 3.11+
- `ffmpeg` and `ffprobe` — **required**: pin absolute paths to known-good binaries in
  `config.json` (the app refuses to start without them; some builds silently lose audio
  on long encodes)
- A media folder with `Movies/` and `TV Shows/` (local path, network share, or mount)
- Optional: a Discord bot token (the web player works without Discord in dev mode)

TV episodes are discovered as `Show - S01E02 - Episode Title.ext` inside `Season NN`
folders. A `poster.*` image in a show or movie folder is used for artwork where
available; sidecar subtitles must share the video's full stem
(`Show - S01E02 - Title.eng.srt`).

### Install

```bash
git clone https://github.com/howwedoit2112/watchparty.git
cd watchparty

python -m venv .venv
# Windows
.venv\Scripts\python.exe -m pip install -r requirements.txt
# macOS / Linux
.venv/bin/pip install -r requirements.txt

cp config.example.json config.json
```

Edit `config.json` — at minimum set `movies_dir`, `tv_dir`, `base_url`, `ffmpeg`,
`ffprobe` and a strong `auth_token`
(`python -c "import secrets; print(secrets.token_urlsafe(24))"`). Set `bot_token` if
you want the Discord bot.

### Run

```bash
# Windows (or use run.bat / Start-WatchParty.bat):
.venv\Scripts\python.exe watchparty.py

# macOS / Linux:
.venv/bin/python watchparty.py
```

Health check: `curl http://127.0.0.1:8090/api/health` → `{"ok": true, ...}`.

Admin console: `http://127.0.0.1:8090/admin?t=<auth_token>` (same auth token as the player).

### Try it without Discord

Start with `WATCHPARTY_DEV=1` (Windows: `set WATCHPARTY_DEV=1`), then mint a session:

```bash
curl -X POST "http://127.0.0.1:8090/api/dev/session?title=Big%20Buck%20Bunny&t=<auth_token>"
```

The JSON response includes `id` and `host_token`; open
`http://127.0.0.1:8090/?s=<id>&t=<auth_token>&h=<host_token>` as the host (drop `&h=` for
a viewer link). For a browse party pass `title=x&shelf=movies` or `title=x&shelf=shows`
(the endpoint still requires `title=`; it is ignored when `shelf` is set).

### Discord bot

1. Create an application at <https://discord.com/developers/applications> → **Bot** →
   reset token. Invite it with the `bot` and `applications.commands` scopes. The
   Message Content intent is **not** required (slash commands only).
2. Put the token in `config.json` as `bot_token` (or `WATCHPARTY_BOT_TOKEN`). Use the
   bot's own token — two processes sharing one token get disconnected by Discord.
3. Restart. Slash commands register on startup (`logged in as ... — N commands synced`).

### Put it on the internet

Links use `base_url` from `config.json`. Friends outside your LAN need a public path:

- **Reverse proxy / Cloudflare Tunnel** (recommended — gives you HTTPS), or
- **Port-forward + DDNS**.

The `auth_token` is embedded in every link as `?t=`; treat links as secrets and serve
over HTTPS. `POST /api/refresh` is local-only (loopback allowlist).

## Configuration

`config.json` (see `config.example.json`):

| key | meaning |
|---|---|
| `port` | HTTP port (default `8090`) |
| `bind` | listen address (default `0.0.0.0`) |
| `base_url` | public address embedded in links — include the port |
| `movies_dir` | movie library root |
| `tv_dir` | TV library root |
| `auth_token` | secret required by every endpoint/WebSocket (`?t=`) |
| `bot_token` | the bot's own Discord token; empty disables Discord (web-only) |
| `ffmpeg` | **required** — absolute path to a pinned `ffmpeg` binary |
| `ffprobe` | **required** — absolute path to a pinned `ffprobe` binary |
| `hls_encoder` | HLS video encoder: `nvenc` (default, GPU) or `x264` (CPU; use when the GPU is busy with a game) |

## Discord commands

Secondary interface for quick ops and scripting — viewing needs none of them.

| command | what it does |
|---|---|
| `/play <title> [season] [episode] [binge]` | Start a movie/episode party; TV queues the rest of the season by default |
| `/watch <movies\|shows>` | Start a browse party; host picks from the library drawer |
| `/pause` / `/resume` | Pause / resume the party |
| `/seek <timestamp>` | Jump the party (`1h20m`, `90m`, `5400`) |
| `/status` | Show what is playing and who is watching |
| `/end` | End the party |
| `/host <user>` | Transfer hosting (rotates the host token) |
| `/hostlink` | Privately get your host link |
| `/audio` / `/tracks` / `/subs` | Audio track, track list, subtitles — host picks apply to everyone |
| `/library` | Browse the scanned library |

## Project layout

```
watchparty.py        FastAPI app + WebSocket sync + HLS pipeline + discord.py bot
static/index.html    single-file player UI (no build step)
static/admin.html    server ops console UI (single file, no build step)
static/hls.min.js    vendored hls.js
config.example.json  config template
run.bat              Windows launcher
Start-WatchParty.bat Windows minimized launcher (double-start guard)
restart.ps1          Windows restart helper
tests/               protocol, sandbox, security and headless-Chrome UI checks
scripts/sync_test.py protocol-level sync test
scripts/open-admin.*  Windows admin-console launcher (starts server if needed, opens app window)
docs/                screenshots
THIRD_PARTY_NOTICES.md  hls.js Apache-2.0 notice + license text
```

## Tests

The suites in `tests/` were written against a live dev sandbox (usually `127.0.0.1:8091`
with `WATCHPARTY_DEV=1`) and a real media library, so most need a populated
`library_cache.json` and a matching `config.json`. Browser tests use local Chrome over
CDP (headless) and are Windows-oriented.

- `tests/test_subvtt.py` — offline ASS/SRT/VTT → WebVTT conversion checks
- `tests/sandbox_ctl.py` — PID-matched sandbox restart helpers
- `tests/security_check.py` — viewer privilege escalation, malformed frames, flood limits
- `tests/stability_check.py` — clock/freeze invariants, demotion, subtitle edge cases
- `tests/shelf_check.py` — browse sessions and host-only `shelf_play`
- `tests/queue_check.py` — season queue, viewer deny, auto-advance, persistence
- `tests/history_check.py` — recently-played storage and payload privacy
- `tests/viewers_check.py` — viewers roster broadcasts
- `tests/nick_cookie_check.py` — cookie nickname decoding and chat attribution
- `tests/player_smoke.py` — headless-Chrome subtitle playback smoke test
- `tests/subsync_e2e.py` — two-browser host/viewer subtitle synchronization
- `tests/rail_browser.py` — up-next rail and queue UX
- `tests/drawer_browser_check.py` — library drawer host/viewer behavior
- `tests/drawer_ui_check.py` — drawer visibility, close paths, phone sheet layout
- `tests/resume_after_kill_check.py` — encoder kill and frontier resume
- `tests/pinned_ffmpeg_check.py` — pinned ffmpeg binary and per-segment audio
- `tests/admin_check.py` — admin console auth, overview data, session controls and audit attribution

## Security notes

- Most API endpoints and WebSocket connections require `auth_token`; `/api/health`
  and the static player assets are public. Host actions additionally require the
  session's rotating `host_token`. Token comparisons are constant-time.
- `/api/refresh` and `/api/checkpoint` are local-only: direct loopback requests without
  proxy/tunnel forwarding headers are accepted, everything else is rejected.
- Viewer control messages are denied **and dropped** before any handler runs.
- Interactive API docs (`/docs`, `/redoc`, `/openapi.json`) are disabled.
- `WATCHPARTY_DEV=1` gates the dev session endpoint, which also requires `auth_token`.
- `/admin` and every `/api/admin/*` endpoint require `auth_token`; the request audit log
  stores actor names and client IPs in `logs/requests.jsonl` (no tokens or query secrets).
- `config.json`, `sessions.json`, `library_cache.json`, `history.json`, `hls/`, logs
  and `.venv/` are git-ignored — never commit them.

## License

Project code is MIT — see [LICENSE](LICENSE). The vendored `static/hls.min.js` is
hls.js under Apache-2.0 — see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md); the
same notice is served to browser clients at `/static/hls.js.LICENSE.txt`.
