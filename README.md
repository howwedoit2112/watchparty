# WatchParty

A self-hosted Discord watch-party bot + synchronized web player for your NAS media
library. The bot **only mints the link** — everything else (play/pause, skip,
audio, subtitles, chat) is baked into the web app so friends just click and watch.
No installs, no slash commands needed to watch.

Everyone opens ONE link in their browser. The server is the master clock — it
holds the timeline and every player syncs to it, so everyone is on the same frame.
No one is "the streamer."

## Philosophy: app-first

The Discord bot exists to post the link (`/play`). **All viewing features live in
the web app** and must work for a friend who has never typed a slash command:

- **Play / pause / skip / seek** — host controls the shared clock; everyone follows
- **Audio track selection** — host-only (changing it re-encodes the shared stream)
- **Subtitles** — the host's pick (dropdown in the player, no slash commands)
  applies to **everyone**; each viewer can still override locally
- **Binge queue** — a right-hand "Now playing / Up next" rail; the host can line
  up a whole season with one click, and episodes play back-to-back (no new
  request per episode — the session, link and chat stay put)
- **Party chat** — below the player
- **Re-sync** — one click when a device drifts

Discord commands are a *secondary* interface (useful for scripting/quick ops),
never a requirement for watching.

## Architecture

- FastAPI on `:8090` serves media off the NAS (`X:` mount) — direct range
  streaming for browser-native files (h264+aac in mp4/mov/webm), HLS for
  everything else (HEVC/MKV dominate the anime library → NVENC transcode, or a
  cheap remux when only the container is the problem).
- `/ws/{sid}` WebSocket: server holds `state` / `offset` / `started_wall`;
  clients compute `expected = offset + (now - started_wall)` and auto-correct
  drift. Client wall-clock skew is measured via ws ping/pong and compensated.
- **One HLS encode per session**, fixed origin (`hls_base` never moves).
  Viewers wait for the server's `encoded_end` frontier before seeking — never
  on `video.buffered` (hls.js buffers lazily; that wait deadlocks).
- Segments are `.ts` files + an EVENT playlist (`-hls_playlist_type event`) so
  hls.js treats them as append-only instead of live-syncing to the encode edge.
- Sessions persist to `sessions.json` (resume positions survive restarts).
- **Host model**: whoever ran `/play` gets a private link with `&h=<token>`;
  the channel embed is a viewer link. Host gestures steer the party clock;
  viewer gestures are local-only (server sends `{type:'denied'}` on ws moves).

## Binge queue (season queue + auto-advance)

- The rail on the right shows **Now playing** (episode, progress, state) and
  **Up next** (the numbered queue). It is read-only for viewers; the host gets
  the controls: **➕ Queue Season N**, **⏭ Skip to next**, **✕ Clear queue**,
  plus a per-item ✕ to remove one entry.
- `/play` on a TV episode queues the **rest of the season automatically**
  (`binge:false` opts out). `POST /api/dev/session?...&binge=1` does the same
  in dev. The in-app button (`queue_add`) fills either the remainder of the
  current season or the NEXT season once this one is exhausted, so seasons can
  be chained back to back.
- When the current episode reaches its end the server swaps the next queued
  item **in place**: same session id, same link, same chat, `media_gen` bumps
  (the client's "media changed" signal — the HLS URL is identical across
  episodes, so the counter is what makes the reload happen; the manifest URL
  is also busted with `mg=`). A system chat line announces each episode change.
- If nobody is connected the queue still advances (session parks on the new
  episode as `paused`); if the session was `waiting` it stays `waiting`.
  The audio/subtitle pick carries over when it still resolves on the next
  episode, else falls back to defaults.
- The queue + `media_gen` persist in `sessions.json`; a restart re-arms the
  auto-advance watchdog, and a host `play` resumes the binge.
- All queue mutations are **host-only** (`queue_add`/`queue_remove`/
  `queue_clear`/`queue_next` are in the viewer-deny list).

## Subtitles (host-set, viewer-overridable)

- Sidecar files next to the media (`.ass` / `.ssa` / `.srt` / `.vtt`) and
  embedded text tracks are all converted to WebVTT by `/api/subvtt/...` and
  rendered as client-side `<track>` elements.
- **The host's dropdown pick (or `/subs`) is broadcast as the party's
  `sub_choice` and applies to EVERY client** — it drops any earlier local
  pick. Viewers can still re-pick locally for themselves; the next host
  change wins over them again. (Regression note: the host's dropdown used to
  apply *only in his own browser* — nothing was sent to the server, so
  "set it for everyone" silently did nothing.)
- Bitmap subs (PGS/DVD) can't become text: they are **burned into the video**
  server-side (host-only, session-wide). The picker shows them as
  "(burned in — always on)".
- ASS conversion notes (each of these was a real bug):
  - modern ASS timestamps are `h:mm:ss.cc` (dot) — legacy SSA used a colon;
    support both or every cue silently vanishes
  - split the Dialogue line at the **first 9 commas only** — the text field may
    contain commas
  - strip `{...}` override tags and unescape `\N` / `\n` / `\h`
  - skip `{\p1}` drawing-command lines (coordinate soup in VTT)

## Quick reference

```
# run (dev, no Discord):  WATCHPARTY_DEV=1 .venv/Scripts/python.exe watchparty.py
# run (production):       run.bat  (or WatchParty-Start.bat on the desktop)
# health:                 curl -s http://127.0.0.1:8090/api/health
# sessions:               curl -s "http://127.0.0.1:8090/api/sessions?t=<auth_token>"
# subtitles as served:    curl -s "http://127.0.0.1:8090/api/subvtt/<sid>/0?t=<auth_token>"
# recently played:        curl -s "http://127.0.0.1:8090/api/history?t=<auth_token>"
# server log (tail):      curl -s "http://127.0.0.1:8090/api/logs?lines=200&t=<auth_token>"
```

## Logging

The server logs to **`logs/watchparty.log`** (rotating: 5 MB × 5 files) and to its
console. Every session lifecycle event, websocket join/leave, host-only denial,
shelf pick, binge advance, track change and exception goes there. `tail -f` it, or
`GET /api/logs?lines=N` (auth-gated) from a phone — the point of the logger is that a
party failing at 11 pm is diagnosable without a debugger. `uvicorn.access` is muted
deliberately: one log line per HLS segment would be thousands per movie.

Config (`config.json`, template in `config.example.json`):

| key | meaning |
|---|---|
| `port` / `bind` | 8090 / 0.0.0.0 |
| `base_url` | public address embedded in links (DDNS hostname or LAN IP) |
| `movies_dir` / `tv_dir` | NAS library roots |
| `bot_token` | the bot's OWN Discord token (never the Hermes bot's) |
| `auth_token` | secret in every link; gates every endpoint via `?t=` |

## Tests

- `tests/test_subvtt.py` — offline: converts a real `.ass` from the library and
  asserts cue counts / comma preservation / tag stripping / shift math.
  Needs no server.
- `tests/player_smoke.py` — real-browser (headless Chrome over CDP) end-to-end:
  loads the player, picks a subtitle track, asserts cues load in the browser,
  that a broadcast re-apply does not clobber the pick, and that native-CC flips
  are captured. Needs a running server + an existing session.
- `scripts/sync_test.py` — protocol-level: resume-from-shared-position,
  multi-client counts, pause offset capture, seek. No browser needed.
- `tests/queue_check.py` — binge queue protocol: season queue order/idempotence,
  viewer deny, host add/remove/clear/skip, in-place swap on skip, **auto-advance
  at end-of-episode**, disk persistence. (Pass the sandbox's `sessions.json`
  path as the 4th arg when running against a non-default base.)
- `tests/rail_browser.py` — real browser: the up-next rail layout (right
  column), now-playing card, queue rows + NEXT tag, host controls, skip →
  header update, system chat line, progress bar.
- `tests/subsync_e2e.py` — two real browsers (host + viewer) proving host-set
  subtitles reach everyone and viewer overrides stay local.

## Recently played

`history.json` (next to `sessions.json`) keeps the last 20 titles played on this box,
newest first, one row per distinct title/episode — a re-watch bumps the row instead of
duplicating it. It is written when media starts, when a binge advances, when the host
pauses, and when a session ends (a party stopped 12 minutes in remembers those 12
minutes); it is **not** written per tick. `GET /api/history?t=<auth_token>` returns
labels + progress only — no file paths. In the app it shows as the 🕘 strip under the
header (every session kind) and as "Recently played" inside the ☰ library drawer
(browse parties); hosts get ▶ to start any row again for the party.


## Setup (one-time)

1. Create a Discord bot app (https://discord.com/developers/applications):
   New Application → Bot → Reset Token. Invite with
   `scope=bot applications.commands`.
   - Message Content Intent is NOT needed (slash commands only).
2. `cp config.example.json config.json` and fill in `bot_token` + `auth_token`
   (generate: `python -c "import secrets; print(secrets.token_urlsafe(24))"`).
3. `py -3.13 -m venv .venv && .venv/Scripts/python.exe -m pip install -r requirements.txt`
4. `run.bat`

## Friends outside your LAN

The player link uses `base_url` in `config.json`.
- **Port-forward + DDNS** (in use): `http://trihardgaming.ddns.net:8090` —
  friends click and watch, zero installs. (`https://party.trihardgaming.com` still
  ingresses the same port through the Cloudflare Tunnel if you want HTTPS links back —
  just set `base_url` to it.)
- **LAN only**: `http://192.168.50.29:8090` for anyone on the home network.
- Bandwidth leaves your line: ~3–8 Mbps for 1080p, ~15–35 Mbps for 4K.

## Pitfalls (each cost a debugging session)

- **Launchers must hard-code the project venv.** A bare `python` resolves by
  ambient PATH order (Python313/314, Hermes venv) and the winner may lack
  `discord.py` → `ModuleNotFoundError` on double-click. The agent shell is a
  false green (it prepends the Hermes venv) — validate under the real registry PATH.
- **Never run the NAS library scan on the event loop** (~60s for 1.2k movies /
  16k episodes → Discord's 3s ack deadline kills `/play`). Persistent
  `library_cache.json` + startup preload + background refresh + `asyncio.to_thread`.
- **Route by actual container, not extension** — stream-rip `.mp4` files are
  often MPEG-TS; browsers can't demux raw TS. `probe_media` reads ffprobe's
  `format_name`.
- **hls.js does not propagate playlist query params to segments** — inject the
  token via `xhrSetup` or every segment 403s while the playlist returns 200.
- **A track switch must not move the HLS origin** and must not rewrite the
  shared clock — `gestureMuted` is a hard mute; a timed suppress window loses.
- Text/ext subtitle changes need **no re-encode and no reload**: only a BURN
  change bumps `track_gen`.
- Native Windows tools can't read MSYS paths (`X:/...`, never `/x/...`).

## Notes

- Uses its OWN bot token — it cannot share the Hermes bot token (Discord
  disconnects two processes on one token).
- Sessions persist to `sessions.json`; resume positions survive restarts.
- Dev mode: `WATCHPARTY_DEV=1` enables `POST /api/dev/session` for testing
  without Discord.

## Commands (secondary interface)

`/play`, `/pause`, `/resume`, `/seek`, `/status`, `/end`, `/host`, `/hostlink`,
`/tracks`, `/audio`, `/subs` (same as the host dropdown — sets for everyone), `/library`.
`/play` takes `binge` (default on for TV): the rest of the season is queued and
plays back-to-back — but the queue itself lives in the web app (rail), not here.
