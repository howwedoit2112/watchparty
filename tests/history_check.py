"""Play-history checks: history.json records starts/positions, and the API stays clean.

Usage: history_check.py <auth_token> <host:port> [sandbox_dir]

Needs a WATCHPARTY_DEV=1 sandbox (it mints a browse session through /api/dev/session).
The optional 3rd arg is the sandbox's own directory, used only to assert that the
history FILE lands on disk (same convention as queue_check.py's sessions.json arg).
"""
import asyncio, json, os, sys, urllib.parse, urllib.request
import websockets

TOK = sys.argv[1]
BASE = f"http://{sys.argv[2]}"
WSB = f"ws://{sys.argv[2]}"
SB = sys.argv[3] if len(sys.argv) > 3 else None
P = F = 0


def chk(name, ok, detail=""):
    global P, F
    print(f"[{name:<38}] -> {'PASS' if ok else 'FAIL'} {detail}")
    P, F = P + (1 if ok else 0), F + (0 if ok else 1)


def get(path):
    sep = "&" if "?" in path else "?"
    with urllib.request.urlopen(f"{BASE}{path}{sep}t={TOK}", timeout=20) as r:
        return json.loads(r.read())


def post(path):
    sep = "&" if "?" in path else "?"
    req = urllib.request.Request(f"{BASE}{path}{sep}t={TOK}", method="POST")
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read())


async def main():
    out = {}
    lib = get("/api/library")
    show = next(s for s in lib["shows"] if s["seasons"])
    sn = sorted(show["seasons"], key=int)[0]
    ep = show["seasons"][sn][0]
    out["pick"] = f"{show['title']} S{sn}E{ep['episode']}"

    sess = post("/api/dev/session?title=x&shelf=movies")
    sid, htok = sess["id"], sess["host_token"]
    out["session"] = sid

    before = get("/api/history")["items"]
    out["history_before"] = len(before)
    chk("history endpoint answers", isinstance(before, list), f"{len(before)} rows")

    ws_url = f"{WSB}/ws/{sid}?t={TOK}&h={htok}"
    async with websockets.connect(ws_url) as ws:
        hello = json.loads(await ws.recv())
        out["hello_host"] = hello.get("host")
        chk("host ws connected", hello.get("host") is True)
        await ws.send(json.dumps({"t": "shelf_play", "kind": "show",
                                  "title": show["title"], "season": int(sn),
                                  "episode": int(ep["episode"]), "binge": False}))
        # collect frames until the session reports the new media or we time out
        got = None
        for _ in range(40):
            try:
                f = json.loads(await asyncio.wait_for(ws.recv(), timeout=6))
            except asyncio.TimeoutError:
                break
            if f.get("type") == "state" and f["session"].get("title") == ep["title"]:
                got = f["session"]
                break
        out["media_switched"] = bool(got)
        chk("shelf_play started the episode", bool(got), str((got or {}).get("title")))
        out["now_playing"] = (got or {}).get("title")
        out["delivery"] = (got or {}).get("delivery")
        # host pauses -> progress should be written into the history row
        await ws.send(json.dumps({"t": "play", "offset": 0}))
        await asyncio.sleep(1.2)
        await ws.send(json.dumps({"t": "pause"}))
        await asyncio.sleep(1.0)
        await ws.send(json.dumps({"t": "end"}))
        await asyncio.sleep(0.4)

    hist = get("/api/history")["items"]
    out["history_after"] = len(hist)
    out["top"] = {k: hist[0].get(k) for k in
                  ("label", "kind", "title", "show", "season", "episode", "progress", "duration", "done")}
    out["top_is_pick"] = hist[0]["episode"] == int(ep["episode"]) and hist[0]["season"] == int(sn)
    out["progress_written"] = hist[0]["progress"] > 0
    out["no_paths_leaked"] = all("file" not in h and "\\\\" not in json.dumps(h) for h in hist)
    chk("newest row is the pick", out["top_is_pick"], out["top"]["label"])
    chk("position written on pause", out["progress_written"], f"{out['top']['progress']}s")
    chk("no file paths in payload", out["no_paths_leaked"])
    # Play a DIFFERENT title first so the target row is no longer at the top;
    # then rewatch the target and prove it bumps back to index 0 without dupes.
    other_title = lib["movies"][0]["title"]
    other = post("/api/dev/session?title=" + urllib.parse.quote(other_title))
    async with websockets.connect(
            f"{WSB}/ws/{other['id']}?t={TOK}&h={other['host_token']}") as ws:
        await ws.recv()
        await ws.send(json.dumps({"t": "end"}))
        await asyncio.sleep(0.3)
    pre = get("/api/history")["items"]
    chk("different title moved to top", pre[0]["label"] != out["top"]["label"], pre[0]["label"])

    sess2 = post("/api/dev/session?title=x&shelf=movies")
    got2 = False
    async with websockets.connect(
            f"{WSB}/ws/{sess2['id']}?t={TOK}&h={sess2['host_token']}") as ws:
        await ws.recv()
        await ws.send(json.dumps({"t": "shelf_play", "kind": "show",
                                  "title": show["title"], "season": int(sn),
                                  "episode": int(ep["episode"]), "binge": False}))
        for _ in range(40):
            try:
                f = json.loads(await asyncio.wait_for(ws.recv(), timeout=6))
            except asyncio.TimeoutError:
                break
            if f.get("type") == "state" and f["session"].get("title") == ep["title"]:
                got2 = True
                break
        await ws.send(json.dumps({"t": "end"}))
        await asyncio.sleep(0.4)
    chk("rewatch playback started", got2)
    hist2 = get("/api/history")["items"]
    same_row = [i for i, r in enumerate(hist2) if r["label"] == out["top"]["label"]]
    chk("rewatch bumps, never duplicates", len(same_row) == 1 and same_row[0] == 0,
        f"idx={same_row}")
    if SB:
        f = os.path.join(SB, "history.json")
        chk("history.json on disk", os.path.exists(f))
        if os.path.exists(f):
            blob = json.load(open(f, encoding="utf-8"))
            chk("disk file is atomic-shaped", isinstance(blob, dict) and "items" in blob)
            chk("disk file has no .tmp twin", not os.path.exists(f + ".tmp"))
    chk("history capped at 100", len(hist) <= 100, f"{len(hist)} rows")
    print(json.dumps(out, indent=2))
    print(f"\n=== PLAY HISTORY: {'ALL PASS' if not F else str(F) + ' FAIL'} ({P} checks) ===")
    return F


sys.exit(1 if asyncio.run(main()) else 0)
