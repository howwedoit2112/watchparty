"""Shelf feature integration checks. Usage: shelf_check.py <auth_token> <host:port>
Run against a WATCHPARTY_DEV=1 sandbox. Sections grow per plan task."""
import asyncio, json, sys, time, requests
import websockets

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
import sandbox_ctl as ctl  # shared PID-matched sandbox restart helpers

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
    await shelf_ws_section()
    library_section()
    await legacy_row_section()
    print(f"TOTAL: {P} pass / {F} fail")
    return F

# ---------------------------------------------------------------- library section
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

# ---------------------------------------------------------------- ws section
async def _ws(sid, host_token=None):
    url = f"{WSB}/ws/{sid}?t={TOK}" + (f"&h={host_token}" if host_token else "")
    return await websockets.connect(url)

async def _recv_type(ws, want, timeout=8.0):
    """First message of type `want`. The join handshake sends hello (+ a
    viewers broadcast) BEFORE any reply to a message we send, and advance
    pushes state/chat frames — so filtering by type is the only reliable way
    to match a reply. Returns {} on timeout: a missing reply reads as FAIL
    instead of crashing the suite mid-section."""
    end = time.time() + timeout
    while True:
        left = end - time.time()
        if left <= 0:
            return {}
        try:
            m = json.loads(await asyncio.wait_for(ws.recv(), left))
        except (asyncio.TimeoutError, websockets.exceptions.ConnectionClosed):
            return {}
        if m.get("type") == want:
            return m

# Titles chosen from the sandbox library_cache.json (1282 movies / 381 shows):
# "Tenet" resolves via find_item's startswith pass to the movie "Tenet (2020)"
# (title = folder name minus the {tmdb-...} tag). "3 Body Problem" is a show
# whose S1 on the NAS holds 7 files STARTING AT E02 "Red Coast" (E01 is not in
# the library) — find_item must land on the first *available* episode.
SHOW = "3 Body Problem"

async def shelf_ws_section():
    # title is a REQUIRED query param of /api/dev/session even for shelf
    # sessions (it is ignored when shelf is set) — pass a throwaway.
    r = requests.post(f"{BASE}/api/dev/session", params={"title": "shelf", "shelf": "movies", "t": TOK})
    sid, ht = r.json()["id"], r.json()["host_token"]
    # viewer shelf_play -> denied AND inert (session unchanged)
    async with await _ws(sid) as vw:
        await vw.send(json.dumps({"t": "shelf_play", "kind": "movie", "title": "Tenet"}))
        m = await _recv_type(vw, "denied", 5)
        chk("viewer shelf_play denied", m.get("type") == "denied" and m.get("why") == "viewer", str(m))
    g = requests.get(f"{BASE}/api/session/{sid}", params={"t": TOK}).json()
    chk("viewer shelf_play inert", g["state"] == "waiting" and g["title"] is None)
    # idle browse session advertises stream:/api/stream/<sid> but has item=None;
    # the stream endpoint must answer 404, not TypeError->500
    r2 = requests.get(f"{BASE}/api/stream/{sid}", params={"t": TOK})
    chk("idle stream 404 not 500", r2.status_code == 404, str(r2.status_code))
    # host plays a movie from idle
    async with await _ws(sid, ht) as hs:
        await hs.send(json.dumps({"t": "shelf_play", "kind": "movie", "title": "Tenet"}))
        seen = {}
        end = time.time() + 30            # ffprobe of the movie happens in the handler
        while time.time() < end:
            try:
                m = json.loads(await asyncio.wait_for(hs.recv(), end - time.time()))
            except (asyncio.TimeoutError, websockets.exceptions.ConnectionClosed):
                break
            seen[m.get("type")] = m
            ses = m.get("session") or {}
            if ses.get("state") == "playing" and str(ses.get("title") or "").startswith("Tenet"):
                break
        st = (seen.get("state") or {}).get("session") or {}
        chk("host shelf_play starts media",
            st.get("state") == "playing" and str(st.get("title") or "").startswith("Tenet"),
            str(seen.get("denied") or ""))
        # NOTE: read the session while the host socket is still open. The
        # existing freeze-on-last-leave (playing->paused when the last
        # connection drops) is pre-existing party logic — checking after the
        # async-with closes would assert against that freeze, not shelf_play.
        g = requests.get(f"{BASE}/api/session/{sid}", params={"t": TOK}).json()
        chk("idle browse -> playing", g["state"] == "playing" and g["duration"] > 0, g["state"])
    # double-click while advancing: second is a complete no-op (ruling 2).
    # Pinned hard per review: baseline GET is captured only after click 1 has
    # verifiably landed, BOTH clicks are verifiably exercised, and the exact
    # thing ruling 2 forbids is asserted — media_gen/season/episode and state
    # must not move at all. A regression that re-advances while the party stays
    # 'playing' (queue-head swap + media_gen bump + HLS wipe + restart) now
    # FAILS this test instead of passing a state-only check.
    async with await _ws(sid, ht) as hs:
        # The previous block's host-socket close froze the session
        # playing->paused (pre-existing last-leave logic), so 'playing' here
        # can only come from click 1 — waiting for the playing state frame
        # proves click 1 was processed before the baseline is taken.
        await hs.send(json.dumps({"t": "shelf_play", "kind": "movie", "title": "Tenet"}))
        st = {}
        end = time.time() + 20
        while time.time() < end and not (st.get("state") == "playing"
                                         and str(st.get("title") or "").startswith("Tenet")):
            st = ((await _recv_type(hs, "state", max(0.5, end - time.time())))
                  .get("session") or {})
        g2a = requests.get(f"{BASE}/api/session/{sid}", params={"t": TOK}).json()
        chk("double click 1 settles baseline",
            g2a["state"] == "playing" and str(g2a["title"] or "").startswith("Tenet"),
            f"{g2a['state']} {g2a['title']}")
        # Click 2 is the no-op under test. Ping/pong on the SAME socket proves
        # processing: a connection handles its messages in order, so a pong
        # received after the second click means that handler ran to completion
        # — the GET below cannot race against pre-click-2 state.
        await hs.send(json.dumps({"t": "shelf_play", "kind": "movie", "title": "Tenet"}))
        await hs.send(json.dumps({"t": "ping", "_t": "double_click_done"}))
        pong = await _recv_type(hs, "pong", 10)
        processed = pong.get("_t") == "double_click_done"
        g2b = requests.get(f"{BASE}/api/session/{sid}", params={"t": TOK}).json()
        chk("double shelf_play no crash",
            processed
            and g2b["state"] == "playing" == g2a["state"]
            and g2b["media_gen"] == g2a["media_gen"]
            and g2b["season"] == g2a["season"]
            and g2b["episode"] == g2a["episode"],
            (f"processed={processed} media_gen {g2a['media_gen']}->{g2b['media_gen']} "
             f"state {g2a['state']}->{g2b['state']} "
             f"S{g2a['season']}E{g2a['episode']}->S{g2b['season']}E{g2b['episode']}"))
    # unknown title -> denied why:"gone"
    async with await _ws(sid, ht) as hs:
        await hs.send(json.dumps({"t": "shelf_play", "kind": "movie", "title": "ZZZ not a movie ZZZ"}))
        m = await _recv_type(hs, "denied", 5)
        chk("unknown title gone", m.get("type") == "denied" and m.get("why") == "gone", str(m))
    # hostile/unknown title with unicode + quotes + pipe (deferred from the
    # shelf_play review): the string is ONE opaque query for find_item — no
    # quoting/escaping games, no filesystem touch. Must land on the miss path:
    # denied why:"gone", chat sys-line only, media state byte-identical.
    HOSTILE = 'Tenet "2020" | 测试'
    async with await _ws(sid, ht) as hs:
        pre = requests.get(f"{BASE}/api/session/{sid}", params={"t": TOK}).json()
        await hs.send(json.dumps({"t": "shelf_play", "kind": "movie", "title": HOSTILE}))
        m = await _recv_type(hs, "denied", 5)
        chk("hostile title denied gone", m.get("type") == "denied" and m.get("why") == "gone", str(m))
        post = requests.get(f"{BASE}/api/session/{sid}", params={"t": TOK}).json()
        chk("hostile title media inert",
            all(pre.get(k) == post.get(k) for k in ("state", "title", "media_gen", "season", "episode")),
            f"{pre['state']}/{pre['title']} -> {post['state']}/{post['title']} mg {pre['media_gen']}->{post['media_gen']}")
        chat = requests.get(f"{BASE}/api/chat/{sid}", params={"t": TOK}).json()
        chk("hostile title sys-line",
            any("no longer available" in str(msg.get("text", "")) for msg in chat.get("messages", [])))
    # shows ride the same handler on a FRESH idle session: resolves through
    # find_item (season/episode optional -> first available) and the rest of
    # the season lands behind the picked episode. s.item is None here, which
    # is exactly the path _queue_season used to crash on.
    r3 = requests.post(f"{BASE}/api/dev/session", params={"title": "shelf", "shelf": "shows", "t": TOK})
    sid2, ht2 = r3.json()["id"], r3.json()["host_token"]
    async with await _ws(sid2, ht2) as hs2:
        await hs2.send(json.dumps({"t": "shelf_play", "kind": "show", "title": SHOW}))
        end = time.time() + 45            # ffprobe + season queue walk
        landed = {}
        while time.time() < end:
            try:
                m = json.loads(await asyncio.wait_for(hs2.recv(), end - time.time()))
            except (asyncio.TimeoutError, websockets.exceptions.ConnectionClosed):
                break
            landed[m.get("type")] = m
            ses = m.get("session") or {}
            if ses.get("state") == "playing" and ses.get("show") == SHOW:
                break
        g3 = requests.get(f"{BASE}/api/session/{sid2}", params={"t": TOK}).json()
        chk("shelf_play show from idle",
            g3["state"] == "playing" and g3["show"] == SHOW and g3["season"] == 1
            and g3["episode"] == 2,
            str(landed.get("denied") or f"{g3['state']} S{g3['season']}E{g3['episode']}"))
        chk("show seasons binge behind", len(g3["queue"]) >= 1, f"queue={len(g3['queue'])}")
    # cleanup: end both test sessions so the detached sandbox keeps no live
    # HLS runners or clock-advancing sessions behind us
    async with await _ws(sid2, ht2) as hs2:
        await hs2.send(json.dumps({"t": "end"}))
    async with await _ws(sid, ht) as hs:
        await hs.send(json.dumps({"t": "end"}))
    ok_end = (requests.get(f"{BASE}/api/session/{sid2}", params={"t": TOK}).status_code == 404
              and requests.get(f"{BASE}/api/session/{sid}", params={"t": TOK}).status_code == 404)
    chk("test sessions ended", ok_end)


# ---------------------------------------------------------------- legacy rows
async def legacy_row_section():
    """sessions.json rows that predate the shelf key must survive a boot:
    strip 'shelf' from a shelf row and clone the row WITHOUT the key at all,
    restart the sandbox (PID-matched kill), and assert both load with
    shelf=None over a healthy ws handshake with zero traceback (deferred from
    the shelf-model review). Ends its own sessions and leaves the sandbox
    running on head code for the suites that follow."""
    r = requests.post(f"{BASE}/api/dev/session", params={"title": "legacy", "shelf": "movies", "t": TOK})
    s = r.json()
    sid, htok = s["id"], s["host_token"]
    rows = json.loads(ctl.SESSIONS_JSON.read_text(encoding="utf-8"))
    row = next((x for x in rows if x.get("id") == sid), None)
    chk("legacy: shelf row hit disk", bool(row) and row.get("shelf") == "movies")
    if row is None:
        chk("legacy: abort (no disk row)", False)
        return
    # clone minus the key entirely (a true pre-shelf row), then strip the key
    # from the live row; kill BEFORE editing so no server write can race.
    legacy = {k: v for k, v in row.items() if k != "shelf"}
    legacy["id"] = "legacy-shelfless-row"
    killed = ctl.kill_server()
    chk("legacy: server killed PID-matched", bool(killed), ",".join(killed))
    row.pop("shelf")
    rows.append(legacy)
    ctl.SESSIONS_JSON.write_text(json.dumps(rows), encoding="utf-8")
    chk("legacy: server restarted LISTENING", ctl.start_server())
    sess = requests.get(f"{BASE}/api/sessions", params={"t": TOK}).json()
    by = {x["id"]: x for x in sess}
    chk("legacy row key-stripped shelf=None", sid in by and by[sid].get("shelf") is None, by.get(sid, {}).get("state"))
    chk("legacy row key-missing loads", "legacy-shelfless-row" in by
        and by["legacy-shelfless-row"].get("shelf") is None, by.get("legacy-shelfless-row", {}).get("state"))
    errtxt = ctl.ERR_LOG.read_text(encoding="utf-8", errors="replace")
    chk("legacy boot: no traceback", "Traceback" not in errtxt and "load_sessions failed" not in errtxt,
        errtxt.strip()[-200:] if errtxt.strip() else "")
    # the restored rows must serve a real ws handshake, host-capable (the
    # host_token survived on disk exactly as load_sessions intends)
    async with await _ws(sid, htok) as hs:
        hello = await _recv_type(hs, "hello", 8)
        chk("legacy row ws hello host-capable", hello.get("host") is True)
        await hs.send(json.dumps({"t": "end"}))
    async with await _ws("legacy-shelfless-row", htok) as hs2:
        hello2 = await _recv_type(hs2, "hello", 8)
        chk("shelfless row ws hello", hello2.get("session") is not None)
        await hs2.send(json.dumps({"t": "end"}))
    await asyncio.sleep(1.0)
    gone = (requests.get(f"{BASE}/api/session/{sid}", params={"t": TOK}).status_code == 404
            and requests.get(f"{BASE}/api/session/legacy-shelfless-row", params={"t": TOK}).status_code == 404)
    chk("legacy test sessions ended", gone)

if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
