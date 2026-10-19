# Library Shelf — Design Spec

Date: 2026-10-19 · Status: approved in conversation, awaiting written-spec review
Owner: Derek · Author: Hermes Agent

## 1. What we're building

A "browse session": the Discord bot mints a party link that is **not** bound to one title. The session carries a shelf — the entire movies category or the entire shows category — and the web player gains a hamburger-toggled Library drawer with search. The host picks a title from the drawer and playback starts (or switches mid-party) using the existing binge-queue machinery. Viewers browse read-only.

This is the app-first step toward Plex-like: from opened link to watching any title, nobody touches Discord again.

### Decisions made with Derek (2026-10-19)
1. Shelf scope: **bot picks a category per request** — `/watch movies` or `/watch shows`; the shelf is that whole category. (Curated named shelves rejected for now; the session field leaves room for them later.)
2. Playback control: **host only**. Viewers browse the shelf; clicking a title does nothing for them (tooltip "ask the host").

### Assumptions (stated, correctable)
- Existing `/play <title>` stays unchanged; `/watch` is an additional command.
- Picking a show from a shows-shelf expands to season → episode drill-down and queues the rest of the season as a binge (same semantics as `/play … binge=on`).
- A browse session with no media yet shows a "the party is browsing" panel instead of the dead waiting overlay.

## 2. Non-goals (explicit YAGNI)
- Curated/named shelves, per-session shelf curation UI.
- Viewer-initiated playback or vote-to-play.
- Continue-watching resume points per title ("Up next for you").
- Posters/artwork (library scan has no art metadata; text list first).
- New HTTP endpoints for episode lists (client filters the existing `/api/library` payload).

## 3. Server design (`watchparty.py`)

### 3.1 Session model
- `Session.shelf: str | None` — `"movies" | "shows" | None`. Set only at creation. Persisted in `save_sessions()`/`load_sessions()` beside `media_gen` (default `None` for legacy rows; a legacy row without the attribute must never crash — read via `getattr`, same defense as `host_token`).
- Exposed in `to_dict()` as `shelf` so every client knows the session is browsable.
- Browse sessions start with `media = None`, `duration = 0`, state `waiting`. The sweeper's existing end-of-media rule is guarded by `s.duration > 0` and therefore cannot end an idle browse session. Idle lifetime: the **existing** rule — no connections and 12h since `last_activity` → session dropped (already exactly the waiting-room lifetime we want; no sweeper change).

### 3.2 Discord command
- `@bot.tree.command(name="watch")` with `category: Literal["movies","shows"]` (Literal, not `choices` — discord.py Choice-object pitfall).
- Behavior mirrors `/play`'s two-message flow exactly (channel embed = viewer link; ephemeral follow-up = host link with `&h=`; same existing-session replacement behavior `/play` already has). Bump `last_activity` on creation.
- `/play` untouched.

### 3.3 WebSocket protocol
- New client→server message: `{t: "shelf_play", kind: "movie"|"show", title: str, season?: int, episode?: int}`.
  - Added to the host-only tuple at the guard (`watchparty.py:1605`) **and dropped with `continue`** — the viewer fall-through invariant applies; a viewer send gets `{"type":"denied","why":"viewer"}` and never executes.
  - Server-side resolution: reuse `find_item(title, season, episode)` (line 1038). The client may only ever send strings it obtained from `/api/library`; resolution against the library cache is the injection boundary — no file paths cross the wire, ever.
  - Execution = existing machinery: insert resolved item at the **head** of `s.queue`, then `await _advance_session(s)`. This gives in-place swap (`media_gen` bump, HLS wipe+restart from origin, `_carry_selection` of audio/sub picks, system chat line, `advancing` guard) for free. If the session was idle (`media=None`), `_advance_session`'s existing swap path starts it; confirm its idle-start edge (no prev media) is exercised in tests — first run will tell whether it needs a one-line branch.
  - On resolution failure (title vanished from cache mid-party): `{type:"denied","why":"gone"}` + system chat line `"<title> is no longer available"` + drop the queue head + party survives (mirrors `_advance_session`'s transient-failure handling).
  - `s.state` transitions like a binge advance: `playing`, offset from 0 (starting a title is a fresh start — no resume memory in v1).

### 3.4 HTTP
- `GET /api/library?t=…&cat=movies|shows` — optional `cat` filter param returning only that category's list (server-side slice of the cached dict; keeps the drawer payload small). No shape changes to the movie/show entries.

## 4. Client design (`static/index.html`)

### 4.1 Drawer
- Header gains a `☰ Library` button, rendered **only when `session.shelf` is set**. It toggles a fixed left drawer (~320px, full-height, overlays `.main-col`; on ≤1000px it overlays the stacked layout — same breakpoint as the rail).
- Drawer contents: search input (debounced 200ms), category tab strip (Movies / Shows — only the shelf's category is enabled), results list.
- Payload: fetched **once per drawer open** from `/api/library?cat=<shelf>`; filtered client-side (case-insensitive substring on title). Shows drill down: show → season chips → episode list with Play buttons.
- Every Play affordance is host-gated via the existing `applyHostUI()` pattern: host sees Play buttons; viewers see titles with tooltip "ask the host" and inert rows. `applyHostUI` must now also re-gate the drawer (it re-runs on demote).

### 4.2 Browse-idle view
- When `session.shelf` and no `session.media`: main area shows a "🍿 The party is browsing…" card (reuses the waiting-overlay slot); the drawer auto-opens for the host only. Controls bar renders disabled.
- First successful `shelf_play` = an ordinary `media_gen` bump → existing `mediaChanged`/`loadSource` path loads the title for everyone. No new client media state.

### 4.3 Mid-party switch
- Drawer stays usable while media plays; host clicking Play while something is playing is exactly a queue head-insert + advance (same as the rail's play-next). Rail "Up next" and chat system lines already surface the change.

## 5. Error handling
| Case | Behavior |
|---|---|
| Viewer sends `shelf_play` | denied (`why:"viewer"`) + dropped, UI unchanged |
| Title gone from library cache | denied (`why:"gone"`) + system chat line + head popped, party unaffected |
| Library cold at drawer open | drawer shows "library still loading…" + retry button; host Play on cold cache resolves against the stale disk copy if present (same as `/play` today), else denied `why:"gone"` |
| Shelf session idles unattended | existing 12h no-connection sweeper drop |
| ws blip while browsing | reconnect re-reads `to_dict()`; drawer state is derived, nothing to restore |

## 6. Security invariants (must-hold)
- `shelf_play` in the host-only tuple **with the drop** (`continue` before the handler chain) — never a cosmetic-only deny.
- Item resolution strictly via `find_item` against the server's library cache; client-supplied strings only; no paths, no ids that map to filesystem locations.
- `/api/library` remains auth-gated (`compare_digest` on `t=`); `cat` is a plain filter and must not bypass the auth check.
- Chat system lines from the existing sanitizer path (`from:"system"`), no raw title strings injected as HTML (drawer rows are built with `textContent`, per the PiP cue precedent).

## 7. Testing
- New `tests/shelf_check.py` (runs against the sandbox on 8091, same CLI convention `<tok> <host:port>`): dev-created browse session; `to_dict().shelf`; viewer `shelf_play` denied AND inert (state unchanged); host `shelf_play` movie from idle → state playing + `media_gen` bumped; mid-party switch carries `sub_choice` via `_carry_selection`; resolved-gone case; `cat` filter auth-gate.
- Browser driver (scratch CDP pattern, ports 92xx, fresh `--user-data-dir`): drawer opens/closes, search filters list, viewers' rows inert, host rows Play → player starts; browse-idle card shows for a no-media session.
- Existing suites re-run green against the sandbox (security / stability / viewers / player_smoke / subsync_e2e) before any deploy.

## 8. Rollout
1. Sandbox validation (port 8091) — all suites + shelf tests.
2. Deploy to PC2: scp `watchparty.py` + `static/index.html`; **server restart required** (bot command). Use the scheduled-task procedure with the restart pitfall: find the real python PID by command line, `taskkill /F`, then `schtasks /Run` — never `schtasks /End` alone, never `/IM python.exe` (Strata).
3. Verify: health 200, `/watch` appears in the synced-commands count (12 → 13), a live `/watch movies` smoke via dev endpoint rather than Discord first.
4. Commit + push; `git log --all -- config.json` must remain empty.

## 9. Tunables (fixed defaults, named for later tweaking)
- Drawer width 320px; search debounce 200ms; browse-session idle lifetime = existing 12h sweeper rule; shelf drawer list caps rendering at 300 rows with "keep typing to narrow" past that.

## 10. Future hooks this design leaves open (not commitments)
- `shelf` could later hold a curated list name instead of a category.
- Drawer rows are the natural home for a future vote UI.
- Slim per-show episode endpoint if the shows payload ever measures heavy.
