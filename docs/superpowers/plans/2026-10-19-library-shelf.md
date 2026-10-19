# Library Shelf Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Browse sessions — `/watch movies|shows` mints a party bound to a category shelf; the web player gains a search-capable Library drawer; host picks start/switch playback via the existing queue + `_advance_session` machinery.

**Architecture:** Shelf is one new `Session` field plus one host-only ws message (`shelf_play`) resolved through `find_item()` and executed as queue-head-insert + `_advance_session`. Client gains a drawer (fetch `/api/library?cat=`, client-side filter, show drill-down) and a browse-idle view. No new media pipeline, endpoints beyond a `cat` filter, or protocol state.

**Tech Stack:** Python 3.13 FastAPI/websockets (project `.venv`), discord.py slash commands, vanilla-JS single-file client, integration tests as scripts against a sandbox instance.

**Spec:** `docs/superpowers/specs/2026-10-19-library-shelf-design.md` — read it with this plan.

## Global Constraints
- Interpreter: `D:/AISHIT/hermesworkspace/projects/watchparty/.venv/Scripts/python.exe` for every server/test command.
- Repo root: `D:\AISHIT\hermesworkspace\projects\watchparty`.
- Sandbox for all tests: scratch dir copy of `watchparty.py` + `static/` + `library_cache.json` + `config.json` with `port: 8091`, `bind: 127.0.0.1`, `bot_token: ""`, run with `WATCHPARTY_DEV=1`. NEVER test against live :8090.
- Host-only ws messages must be in the deny tuple AND dropped (`continue`) — never a cosmetic-only deny.
- Never block the event loop: anything touching NAS/ffprobe goes through `asyncio.to_thread`.
- discord.py command params use `Literal[...]`, never `@app_commands.choices`.
- All client DOM built with `textContent`/`createElement` (PiP-cue precedent); no `innerHTML` with data.
- Test Chrome CDP ports: 92xx; NEVER 9222 (Obscura owns it); fresh `--user-data-dir` per browser run.
- `git log --all -- config.json` must stay empty; never print tokens in output.
- Commits after every task, exact messages given below.

## Review Focus (spec-implied inputs; each pinned to a task's test)
1. Legacy `sessions.json` row without `shelf` → restore + every broadcast must survive (`getattr` defense): Task 1 test.
2. Titles with unicode/quotes/`|` markdown chars → drawer rows safe (textContent), `find_item` exact/startswith semantics, unknown title → `denied why:"gone"`: Task 2 + Task 5 tests.
3. Rapid double-click of a drawer Play button → second click is a no-op (`advancing` guard returns False), party not disturbed: Task 2 test.
4. `/api/library?cat=` without/with wrong token → 403 exactly like `/api/library`: Task 4 test.
5. Idle browse session + ws blip/reconnect → drawer re-renders from `to_dict()` (drawer state derived, nothing client-side to restore): Task 6 test.

---

## Task 1: Session shelf model + idle-browse construction

**Files:**
- Modify: `watchparty.py` — `Session.__init__` (372), `to_dict` (462), `_session_to_disk` (~515-545), `load_sessions` (~580-600), `dev_session` (1527)
- Create: `tests/shelf_check.py` (starts with model asserts; grows in Tasks 2/4)
- Create sandbox: `%LOCALAPPDATA%/hermes/cache/scratch/wp_shelf_sandbox` (dir layout per `tests/` sandbox convention from the watchparty skill)

**Interfaces:**
- Produces: `Session(item, show_title=None, season=None, episode=None, shelf=None)` accepting `item=None`; `to_dict()["shelf"]` ∈ `"movies"|"shows"|None`; `to_dict()["title"]` is `None` for idle browse sessions; dev endpoint `POST /api/dev/session?...&shelf=movies` returns browse session with `host_token`.

- [ ] **Step 1: Build the sandbox** (copy the four files; `config.json`: `auth_token` = fresh `secrets.token_urlsafe(24)`, `base_url: "http://127.0.0.1:8091"`, `port: 8091`, `bind: "127.0.0.1"`, `bot_token: ""`, `movies_dir: "Z:/Movies"`→ on PC1 use the PC1 config's movie/show dirs from the live `config.json` copied as-is; store token in sandbox `.sandbox_token`). Start: `WATCHPARTY_DEV=1 <venv python> watchparty.py > sandbox.log 2>&1` (background). Wait for `:8091 LISTENING`.

- [ ] **Step 2: Write the failing test** `tests/shelf_check.py`:

```python
"""Shelf feature integration checks. Usage: shelf_check.py <auth_token> <host:port>
Run against a WATCHPARTY_DEV=1 sandbox. Sections grow per plan task."""
import asyncio, json, sys, requests
import websockets

TOK = sys.argv[1]; BASE = f"http://{sys.argv[2]}"; WSB = f"ws://{sys.argv[2]}"
P = F = 0
def chk(name, ok, detail=""):
    global P, F
    print(f"[{name:<38}] -> {'PASS' if ok else 'FAIL'} {detail}")
    P, F = P + (1 if ok else 0), F + (0 if ok else 1)

async def main():
    # --- model: browse session via dev endpoint ---
    r = requests.post(f"{BASE}/api/dev/session", params={"title": "Tenet", "shelf": "movies", "t": TOK})
    chk("dev shelf session", r.status_code == 200, str(r.status_code))
    s = r.json()
    chk("shelf in to_dict", s.get("shelf") == "movies")
    chk("title null for idle browse", s.get("title") is None)
    chk("duration 0 idle browse", s.get("duration") == 0)
    chk("state waiting", s.get("state") == "waiting")
    chk("host_token minted", bool(s.get("host_token")))
    sid = s["id"]
    # --- GET /api/session/<sid> must expose shelf too ---
    g = requests.get(f"{BASE}/api/session/{sid}", params={"t": TOK}).json()
    chk("shelf on GET session", g.get("shelf") == "movies")
    # --- legacy restore safety: sessions.json row without shelf survives ---
    print(f"\nMODEL: {P} pass / {F} fail")
    return F

if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
```

Create a legacy-row probe by editing the sandbox `sessions.json` after creation (strip the `shelf` key from one entry, restart the sandbox server, re-GET) — do this inside the test runner shell step:

- [ ] **Step 3: Run it, verify it fails** (`dev shelf session` 400/422: unknown param; later asserts KeyError). Expected: FAIL.

- [ ] **Step 4: Implement model changes** in `watchparty.py`:

`Session.__init__` signature: `def __init__(self, item, show_title=None, season=None, episode=None, shelf=None):`. Replace the ffprobe block with an idle-tolerant branch:

```python
        self.shelf = shelf                      # "movies" | "shows" | None (browse session)
        if item is None:
            # Browse session: no media yet. duration 0 keeps the sweeper's
            # auto-end guard (s.duration > 0) from ever firing on an idle shelf.
            self.delivery = "direct"; self.copy_video = False; self.copy_audio = False
            self.duration = 0.0
            self.audio_tracks = []; self.sub_tracks = []
        else:
            p = probe_media(item["file"])
            self.delivery = p["delivery"]
            self.copy_video = p["copy_video"]
            self.copy_audio = p["copy_audio"]
            self.duration = p["duration"]
            self.audio_tracks = p.get("audio_tracks", [])
            self.sub_tracks = p.get("sub_tracks", [])
```

(`to_dict`'s existing poster/subs lines already use `self.item.get(...)` — with `item=None` they crash; guard them.)

`to_dict`: `"title": self.item["title"] if self.item else None,`, add `"shelf": getattr(self, "shelf", None),`; guard the poster/subs lines: `("..." if self.item and self.item.get("poster") else None)` and `self.item.get("subs", []) if self.item else []`.

`_session_to_disk`: add `"shelf": getattr(s, "shelf", None),` beside `"media_gen"`.
`load_sessions`: after the media_gen line add `s.shelf = d.get("shelf") or None` (missing key → None: legacy rows safe, same defense as host_token).

`dev_session`: new param `shelf: str | None = None`; validate `shelf in ("movies", "shows") or shelf is None` (400 otherwise); when `shelf` is set, IGNORE title/binge and create idle browse session: `s = Session(None, shelf=shelf)`.

- [ ] **Step 5: Restart sandbox, re-run test → 6 PASS, legacy probe:** strip `"shelf"` from `sessions.json` entry, restart sandbox, `curl /api/session/<sid>?t=` returns `shelf: null` and no crash in `sandbox.log` → PASS.

- [ ] **Step 6: Commit**

```bash
git add watchparty.py tests/shelf_check.py
git commit -m "shelf model: Session(shelf), idle-browse construction, persistence, dev endpoint"
```

## Task 2: `shelf_play` ws handler (host-only, resolve, queue-head, advance)

**Files:**
- Modify: `watchparty.py` — host-only guard tuple (1605), new `elif t == "shelf_play":` branch (insert after `queue_next` ~1730)
- Modify: `tests/shelf_check.py` — append ws sections

**Interfaces:**
- Consumes: `find_item(query, season, episode) -> (item, show, sn, ep)` (1038); `_advance_session(s)`; `_queue_season(s, show, season, from_episode)`; `_sys_msg`, `_broadcast_chat`, `broadcast`.
- Produces: ws message `{t:"shelf_play", kind:"movie"|"show", title:str, season?:int, episode?:int}`; denial reasons `"viewer"` and `"gone"`; after a successful shelf_play from idle: `state == "playing"`.

- [ ] **Step 1: Append failing tests to `shelf_check.py`:**

```python
async def _ws(sid, host_token=None):
    url = f"{WSB}/ws/{sid}?t={TOK}" + (f"&h={host_token}" if host_token else "")
    return await websockets.connect(url)

async def shelf_ws_section():
    r = requests.post(f"{BASE}/api/dev/session", params={"shelf": "movies", "t": TOK}).json()
    sid, ht = r["id"], r["host_token"]
    # viewer shelf_play -> denied AND inert (session unchanged)
    async with await _ws(sid) as vw:
        await vw.send(json.dumps({"t": "shelf_play", "kind": "movie", "title": "Tenet"}))
        m = json.loads(await asyncio.wait_for(vw.recv(), 5))
        chk("viewer shelf_play denied", m.get("type") == "denied" and m.get("why") == "viewer", str(m))
    g = requests.get(f"{BASE}/api/session/{sid}", params={"t": TOK}).json()
    chk("viewer shelf_play inert", g["state"] == "waiting" and g["title"] is None)
    # host plays a movie from idle
    async with await _ws(sid, ht) as hs:
        await hs.send(json.dumps({"t": "shelf_play", "kind": "movie", "title": "Tenet"}))
        seen = {}
        for _ in range(12):
            m = json.loads(await asyncio.wait_for(hs.recv(), 8)); seen[m.get("type")] = m
            if "state" in seen and seen["state"]["state"] == "playing": break
        chk("host shelf_play starts media", "state" in seen and seen["state"].get("title") == "Tenet", str(seen.get("err") or ""))
    g = requests.get(f"{BASE}/api/session/{sid}", params={"t": TOK}).json()
    chk("idle browse -> playing", g["state"] == "playing" and g["duration"] > 0)
    # double-click while advancing: second is a silent no-op, party survives
    async with await _ws(sid, ht) as hs:
        await hs.send(json.dumps({"t": "shelf_play", "kind": "movie", "title": "Tenet"}))
        await hs.send(json.dumps({"t": "shelf_play", "kind": "movie", "title": "Tenet"}))
        g2 = requests.get(f"{BASE}/api/session/{sid}", params={"t": TOK}).json()
        chk("double shelf_play no crash", g2["state"] in ("playing", "waiting"))
    # unknown title -> denied why:"gone"
    async with await _ws(sid, ht) as hs:
        await hs.send(json.dumps({"t": "shelf_play", "kind": "movie", "title": "ZZZ not a movie ZZZ"}))
        m = json.loads(await asyncio.wait_for(hs.recv(), 5))
        chk("unknown title gone", m.get("type") == "denied" and m.get("why") == "gone", str(m))
```

Wire `shelf_ws_section()` into `main()`.

- [ ] **Step 2: Run → FAIL** (`unknown message type`/no denial). Expected: FAIL.

- [ ] **Step 3: Implementation.** Add `"shelf_play"` to the guard tuple at 1605-1606. Insert after the `queue_next` branch:

```python
            elif t == "shelf_play":
                # Host starts a title from the session's library shelf. Resolved
                # ONLY through find_item against the server's library cache —
                # client strings never touch the filesystem directly.
                if not _host_now():
                    await ws.send_json({"type": "denied", "why": "viewer"})
                    continue
                kind = data.get("kind")
                title = str(data.get("title") or "")[:200]
                season = data.get("season"); episode = data.get("episode")
                item, show, sn, ep = await asyncio.to_thread(
                    find_item, title, int(season) if season is not None else None,
                    int(episode) if episode is not None else None)
                if item is None:
                    await ws.send_json({"type": "denied", "why": "gone"})
                    await _broadcast_chat(s, _sys_msg(s, f"😕 {title[:80]} is no longer available."))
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
```

- [ ] **Step 4: Restart sandbox → re-run shelf_check → 13/13 PASS.**

- [ ] **Step 5: Commit** `git commit -am "shelf_play ws handler: host-only, find_item-resolved, rides queue+advance"`.

## Task 3: `/watch` discord command

**Files:**
- Modify: `watchparty.py` beside `play` (~1930)

**Interfaces:** Produces slash command `/watch category:movies|shows` creating a browse session (`shelf=category`), channel embed (viewer link) + ephemeral host link; ends the channel's previous sessions (same as `/play`).

- [ ] **Step 1: Implement** (mirrors `play`'s flow — defer, end-old, create, two messages):

```python
@bot.tree.command(name="watch", description="Start a browse party: pick any movie or show live from the player page")
@app_commands.describe(category="Which shelf the party can browse")
async def watch(interaction: discord.Interaction, category: Literal["movies", "shows"]):
    await interaction.response.defer(ephemeral=False)
    for old in [x for x in SESSIONS.values() if x.channel_id == interaction.channel_id]:
        await _end_session(old)
    s = Session(None, shelf=category)          # no ffprobe on the idle path
    SESSIONS[s.id] = s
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
```

Ensure `Literal` is imported (the `/audio`/`/subs` commands already use `Literal` — reuse their import line; if they use `app_commands`, verify `from typing import Literal` exists at top).

- [ ] **Step 2: Verify statically (sandbox is web-only; a second real Discord login would kick PlexBot off):** `<venv python> -c "import ast; t=ast.parse(open('watchparty.py',encoding='utf-8').read()); cmds=[d.name.value for d in ast.walk(t) if isinstance(d,ast.FunctionDef) and any(getattr(dd,'func',None) and 'tree.command' in ast.unparse(dd.func) for dd in d.decorator_list)]; print(sorted(cmds))"` → must list `watch` alongside `play` (13 commands total).
- [ ] **Step 3: Sandbox boot check:** restart sandbox, `sandbox.log` clean (bot empty-token path still starts web-only).
- [ ] **Step 4: Commit** `git commit -am "feat(/watch): category browse parties"`.

## Task 4: `/api/library?cat=` filter

**Files:** Modify `watchparty.py:1238-1243`; append to `tests/shelf_check.py`

**Interfaces:** Produces `GET /api/library?t=&cat=movies|shows` → `{movies:[...], shows:[]}` or `{movies:[], shows:[...]}`; without `cat` behaves exactly as before.

- [ ] **Step 1: Failing tests:**

```python
def library_section():
    full = requests.get(f"{BASE}/api/library", params={"t": TOK}).json()
    movies = requests.get(f"{BASE}/api/library", params={"t": TOK, "cat": "movies"}).json()
    shows = requests.get(f"{BASE}/api/library", params={"t": TOK, "cat": "shows"}).json()
    chk("cat=movies slices", len(movies.get("movies", [])) > 100 and not movies.get("shows"))
    chk("cat=shows slices", len(shows.get("shows", [])) > 100 and not shows.get("movies"))
    chk("full unchanged", len(full.get("movies", [])) == len(movies.get("movies", []))
        and len(full.get("shows", [])) == len(shows.get("shows", [])))
    bad = requests.get(f"{BASE}/api/library", params={"t": "wrong", "cat": "movies"})
    chk("cat does not bypass auth", bad.status_code == 403)
    none = requests.get(f"{BASE}/api/library", params={"cat": "movies"})
    chk("cat without token 403", none.status_code == 403)
```

- [ ] **Step 2: Run → FAIL** (`cat` ignored → `shows` not empty). - [ ] **Step 3: Implement:**

```python
@app.get("/api/library")
async def api_library(t: str | None = None, cat: str | None = None):
    if not _auth_ok(t):
        raise HTTPException(403, "unauthorized")
    lib = await get_library_async()
    if cat == "movies":
        lib = {"movies": lib.get("movies", []), "shows": []}
    elif cat == "shows":
        lib = {"movies": [], "shows": lib.get("shows", [])}
    return JSONResponse(lib)
```

- [ ] **Step 4: Run → 5/5 PASS.** - [ ] **Step 5: Commit** `git commit -am "feat(api): /api/library cat filter (auth-gated)"`.

## Task 5: Library drawer (HTML/CSS/JS) + browser driver test

**Files:** Modify `static/index.html` (header near `joinBtn` line 143; CSS block; JS before `renderViewers`); Create `tests/drawer_browser_check.py`

**Interfaces:** Consumes `session.shelf` from state broadcasts, `authQ` (line 227), `send()`. Produces DOM ids `libBtn`, `libDrawer`, `libSearch`, `libList`; function `renderLibList(filter)`; sends `shelf_play` via `send({t:'shelf_play',...})`.

- [ ] **Step 1: HTML** — insert after the `joinBtn` button line:

```html
    <button id="libBtn" class="btn" style="display:none" aria-label="Open the media library">☰ Library</button>
```

and before `</div><!-- /main-col -->` (line 188):

```html
  <div id="libDrawer" aria-label="Media library" style="display:none">
    <input id="libSearch" type="search" placeholder="Search this shelf…" aria-label="Search library" maxlength="80">
    <div id="libList" role="list"></div>
  </div>
```

CSS (inside the main `<style>`, after the `.pip-cues` block):

```css
  #libBtn { margin-left:8px; }
  #libDrawer { position:fixed; left:0; top:0; bottom:0; width:320px; max-width:86vw; z-index:40;
               background:var(--card); border-right:1px solid var(--border); padding:12px;
               overflow-y:auto; box-shadow:2px 0 14px rgba(0,0,0,.45); }
  #libSearch { width:100%; padding:8px; margin-bottom:8px; background:var(--bg,#000);
               color:inherit; border:1px solid var(--border); border-radius:6px; }
  #libList .libRow { padding:8px 6px; border-bottom:1px solid var(--border); font-size:13px;
                     cursor:pointer; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  #libList .libRow:hover { background:var(--accent); }
  #libList .libRow.off { cursor:default; opacity:.55; }
  #libList .libRow.off:hover { background:transparent; }
  #libList button.libPlay { font-size:12px; padding:2px 8px; margin-left:6px; }
  #libList .libHint { color:var(--dim); font-size:12px; padding:6px; }
```

- [ ] **Step 2: JS** (insert near `applyHostUI`, ~line 1245):

```js
// ---- Library drawer (browse sessions) ------------------------------------
let libData = null, libOpen = false, libDrill = null;   // libDrill = drilled-into show title
const libBtn = document.getElementById('libBtn'), libDrawer = document.getElementById('libDrawer');
const libSearch = document.getElementById('libSearch'), libList = document.getElementById('libList');
async function libEnsure(){
  if (libData) return;
  libList.replaceChildren();
  const p = document.createElement('div'); p.className = 'libHint';
  p.textContent = 'Loading library…'; libList.appendChild(p);
  try {
    const r = await fetch(`/api/library?cat=${encodeURIComponent(session.shelf)}${authQ ? (authQ.includes('?') ? '&' : '?') + authQ.slice(1) : authQ}`);
    if (!r.ok) throw new Error('http ' + r.status);
    libData = await r.json();
    renderLibList('');
  } catch (e) { p.textContent = 'Library still loading — retry'; p.onclick = () => { libData = null; libEnsure(); }; }
}
function libRow(text, onPlay, hint){
  const d = document.createElement('div'); d.className = 'libRow' + (onPlay ? '' : ' off');
  const s = document.createElement('span'); s.textContent = text; d.appendChild(s);
  if (onPlay) { const b = document.createElement('button'); b.className = 'btn libPlay';
                b.textContent = '▶'; b.onclick = (ev) => { ev.stopPropagation(); onPlay(); }; d.appendChild(b); }
  else if (hint) { const h = document.createElement('span'); h.className = 'libHint'; h.textContent = ' · ' + hint; d.appendChild(h); }
  return d;
}
function renderLibList(filter){
  if (!libData || !session || !session.shelf) return;
  const q = filter.trim().toLowerCase(), MAX = 300; libList.replaceChildren();
  if (session.shelf === 'movies') {
    let n = 0;
    for (const m of libData.movies) {
      if (q && !m.title.toLowerCase().includes(q)) continue;
      if (n >= MAX) { const h = document.createElement('div'); h.className = 'libHint'; h.textContent = `${MAX}+ matches — keep typing to narrow`; libList.appendChild(h); break; }
      n++;
      libList.appendChild(libRow(m.title, amHost ? () => send({t:'shelf_play', kind:'movie', title:m.title}) : null, amHost ? null : 'ask the host'));
    }
    if (!n) { const h = document.createElement('div'); h.className = 'libHint'; h.textContent = 'nothing matches'; libList.appendChild(h); }
    return;
  }
  if (!libDrill) {                       // shows: level 1 = titles
    let n = 0;
    for (const s of libData.shows) {
      if (q && !s.title.toLowerCase().includes(q)) continue;
      if (n++ >= MAX) break;
      const t = s.title;
      libList.appendChild(libRow(t, () => { libDrill = t; renderLibList(libSearch.value); }, null));
    }
    return;
  }
  const s = libData.shows.find(x => x.title === libDrill);   // level 2 = seasons -> episodes
  if (!s) { libDrill = null; return renderLibList(''); }
  const back = libRow('← all shows', () => { libDrill = null; renderLibList(libSearch.value); }, null);
  back.className = 'libRow'; libList.appendChild(back);
  const seasons = Object.entries(s.seasons || {}).sort((a,b) => Number(a[0]) - Number(b[0]));
  for (const [sn, eps] of seasons) {
    if (q && !('S' + sn).includes(q)) { } // seasons filter is title-level; episodes shown under drilled show
    for (const ep of (eps || [])) {
      const label = `${s.title} — S${String(sn).padStart(2,'0')}E${String(ep.episode ?? ep.num ?? sn).padStart(2,'0')} ${ep.title || ''}`.trim();
      const play = amHost ? () => send({t:'shelf_play', kind:'show', title:s.title, season:Number(sn), episode:Number(ep.episode ?? ep.num)}) : null;
      libList.appendChild(libRow(label, play, amHost ? null : 'ask the host'));
    }
  }
}
function toggleLib(open){
  libOpen = open !== undefined ? open : !libOpen;
  libDrawer.style.display = libOpen ? 'block' : 'none';
  if (libOpen) { libEnsure(); libSearch.value = ''; renderLibList(''); libSearch.focus(); }
}
libBtn.onclick = () => toggleLib();
let libSearchT = 0;
libSearch.addEventListener('input', () => { clearTimeout(libSearchT); libSearchT = setTimeout(() => renderLibList(libSearch.value), 200); });
```

**Verify the episode-object shape from the live `/api/library` payload BEFORE finalizing the episode labels** (`curl http://127.0.0.1:8091/api/library?t=…&cat=shows | head -c 1500`): the skill says shows are `{id,title,seasons:{...}}` — adapt `ep.episode ?? ep.num` and `ep.title` to the actual keys, don't ship a guess.

- [ ] **Step 3: Gating + visibility wiring:** in `applyHostUI()` (1245) append `document.querySelectorAll('#libList .libRow').forEach(r => {}); renderLibList(libSearch ? libSearch.value : '');` (re-render re-gates Play buttons on demote). In `renderSession`/`applyState` where `session` gets set (after `let myViewerId` handling): `libBtn.style.display = session && session.shelf ? 'inline-block' : 'none'; if (!session || !session.shelf) toggleLib(false);`.
- [ ] **Step 4: Browser driver** `tests/drawer_browser_check.py` (launch REAL Chrome — not headless — visible via CDP port 9251, fresh `--user-data-dir`, host link `&h=`; join, click `#libBtn`, assert `#libList` children > 100, type `"tenet"` in `#libSearch`, assert filtered children == 1 and contains `Tenet`, assert a `.libPlay` exists for host; second Chrome on 9252 with viewer link: assert drawer rows have NO `.libPlay` and carry `ask the host`): follow the exact launch/CDP pattern in the watchparty skill's "Verify position/seek bugs…" bullet (about:blank start + `Page.navigate`, `Runtime.evaluate` JSON, `document.title` sanity). Full driver code mirrors the proven `wp_ui_check.py` scratch driver; keep the helper `ev(expr)` returning `JSON.stringify` results.
- [ ] **Step 5: Run driver against sandbox (browse session from dev endpoint) → all PASS.**
- [ ] **Step 6: Commit** `git commit -am "feat(ui): library drawer — search, shows drill-down, host-gated Play"`.

## Task 6: Browse-idle view + reconnect re-render

**Files:** Modify `static/index.html` (`renderSession`/`applyState` waiting paths, ~595/791)

**Interfaces:** Consumes `session.shelf`, `session.title === null`, `overlayFor` (594), `toggleLib` (Task 5).

- [ ] **Step 1: Browser driver extension** in `tests/drawer_browser_check.py`: for the idle browse session, assert host page shows overlay text `'The party is browsing'`, `#joinBtn` hidden, drawer auto-opened (`libOpen` via `getLibOpen()`), and after `ws.close()` from the viewer + 8s auto-reconnect the drawer list is repopulated (children > 100). (Add to driver, run → FAIL.)
- [ ] **Step 2: Implement.** In the waiting branch (~595 and `overlayFor('waiting'…)` call site ~791):

```js
  if (session && session.shelf && !session.title) {
    overlayFor('browsing', '🍿 The party is browsing — open ☰ Library, search, press Play.');
    joinBtn.style.display = 'none';
    if (amHost && !libOpen) toggleLib(true);     // host lands straight in the shelf
  } else if (session && session.shelf) {
    // media later picked from the shelf: normal playback UI, button stays available
  }
```

Match the existing if/else shape at BOTH waiting code paths (the state-pill path ~595 and the overlay path ~791); the browse condition must be checked BEFORE the generic waiting branch so an idle shelf never shows "hit Play to resume".
- [ ] **Step 3: Re-run driver → PASS (including reconnect re-render — drawer data refetches because `libData` stays cached but list rebuilds on open; assert list length > 0 after blip).**
- [ ] **Step 4: Commit** `git commit -am "feat(ui): browse-idle card, host drawer auto-open, derived state survives reconnect"`.

## Task 7: Full sandbox regression

**Files:** none new.

- [ ] **Step 1: Re-run every suite against the SAME sandbox** (restart it first for a clean process): `security_check.py`, `stability_check.py`, `viewers_check.py`, `queue_check.py` if present, `subsync_e2e.py <tok> http://127.0.0.1:8091 9255`, `player_smoke.py <tok> "" 9256 127.0.0.1:8091`, `shelf_check.py <tok> 127.0.0.1:8091`, `drawer_browser_check.py`. Ports: one fresh 92xx per browser test; fresh profile dirs; kill Chromes after.
- [ ] **Step 2: All green, zero FAIL lines.** If any suite fails: fix forward (systematic-debugging), re-run, only then continue.
- [ ] **Step 3: Kill sandbox + remove scratch dir. `git push`** (token-in-URL method; `gh auth token`), verify `gh api repos/howwedoit2112/watchparty/commits/main` head SHA matches local `git rev-parse HEAD`.

## Task 8: PC2 deploy + restart + verify

**Files:** remote `C:\watchparty\watchparty.py`, `C:\watchparty\static\index.html`.

- [ ] **Step 1: scp both files** to PC2; verify MD5 local==remote for both.
- [ ] **Step 2: Restart via the documented pitfall procedure** (scp'd `restart.ps1`, run with `-File`): find real PID (`Get-CimInstance Win32_Process | ? CommandLine -match 'watchparty'`), `taskkill /F /PID`, then `schtasks /Run /TN WatchParty`. NEVER `schtasks /End` alone; NEVER `/IM python.exe` (Strata).
- [ ] **Step 3: Verify:** `curl http://127.0.0.1:8090/api/health` → ok:true; PC2 server log shows **13 commands synced** including `watch`; `/api/library?cat=movies` with the PC2 token → sliced payload; live-session `to_dict` on a legacy pre-shelf session shows `shelf:null` with no errors in the log.
- [ ] **Step 4: Live smoke:** run `/watch movies` in Derek's Discord channel (Derek runs it; assistant verifies server-side: new session with `shelf:"movies"` appears in `/api/sessions`). Then host-start a title via player UI and confirm viewers' `media_gen` reload — OR scripted equivalent over ws if Derek prefers.
- [ ] **Step 5: Update the watchparty skill** (shelf invariants: find_item-only resolution, shelf in deny tuple WITH drop, idle Session no-probe path, 12h sweeper note, drawer DOM ids) — `skill_manage` patch.

## Self-review notes (already applied)
- Spec §3.1→Task 1, §3.2→Task 3, §3.3→Task 2, §3.4→Task 4, §4.1→Task 5, §4.2/§4.3→Task 6, §5 tables→Tasks 2/4/6 tests, §7→Tasks 2/4/5/6/7, §8→Task 7/8. No spec requirement left without a task.
- One deliberate refinement vs spec §3.3: auto-play after a shelf pick (`waiting → playing`) — the click IS the play gesture; noted in Task 2.
- Task 5 flags one verify-before-finalize detail: exact episode keys inside `shows[].seasons` must be read from the live sandbox payload, not guessed.
