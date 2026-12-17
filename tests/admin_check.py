"""Admin console + request audit log checks.

Usage: admin_check.py <auth_token> <host:port>

Needs a WATCHPARTY_DEV=1 sandbox (creates a throwaway media session). Verifies:
  A1. /admin and /api/admin/* refuse missing tokens
  A2. /admin page serves the console; overview returns service/discord/library/system/encoder
  A3. admin sessions list shows a created session; admin end removes it
  A4. host/viewer WS actions are audited with nicknames (denied viewer action ok=False)
  A5. admin checkpoint/end actions are audited under actor "admin"
  A6. the audit payload never leaks the auth token
"""
import asyncio, json, sys, urllib.error, urllib.parse, urllib.request
import websockets

TOK = sys.argv[1]
HOST = sys.argv[2] if len(sys.argv) > 2 else "127.0.0.1:8090"
BASE = f"http://{HOST}"
P, F = 0, 0


def chk(label, ok, detail=""):
    global P, F
    print(f"[{label:<40}] -> {'PASS' if ok else 'FAIL'} {detail}")
    P, F = P + (1 if ok else 0), F + (0 if ok else 1)


def http(path, method="GET"):
    sep = "&" if "?" in path else "?"
    req = urllib.request.Request(f"{BASE}{path}{sep}t={TOK}", method=method)
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.status, r.read().decode("utf-8", "replace")


def getj(path, method="GET"):
    return json.loads(http(path, method)[1])


def no_auth_code(path, method="GET"):
    try:
        req = urllib.request.Request(f"{BASE}{path}", method=method)
        urllib.request.urlopen(req, timeout=10)
        return 200
    except urllib.error.HTTPError as e:
        return e.code


async def main():
    # A1: auth gate
    chk("/admin without token refused", no_auth_code("/admin") == 403)
    chk("/api/admin/overview without token refused",
        no_auth_code("/api/admin/overview") == 403)
    chk("/api/admin/requests without token refused",
        no_auth_code("/api/admin/requests") == 403)
    chk("/api/admin/sessions without token refused",
        no_auth_code("/api/admin/sessions") == 403)
    chk("/api/admin/history without token refused",
        no_auth_code("/api/admin/history") == 403)
    chk("admin refresh without token refused",
        no_auth_code("/api/admin/refresh", "POST") == 403)
    chk("admin checkpoint without token refused",
        no_auth_code("/api/admin/checkpoint", "POST") == 403)
    chk("admin end-session without token refused",
        no_auth_code("/api/admin/session/whatever/end", "POST") == 403)

    # A2: page + overview shape
    st, page = http("/admin")
    chk("/admin serves console HTML", st == 200 and "Server Console" in page and "admin" in page.lower())
    ov = getj("/api/admin/overview")
    chk("overview has section groups",
        all(k in ov for k in ("service", "discord", "library", "sessions", "system", "encoder")))
    chk("overview service healthy", ov["service"].get("ok") is True and ov["service"].get("port"))
    chk("overview discord has commands count", "commands" in ov["discord"])
    chk("overview library counts ints",
        isinstance(ov["library"].get("movies"), int) and isinstance(ov["library"].get("shows"), int))
    chk("overview system metrics present",
        all(k in ov["system"] for k in ("cpu_percent", "memory", "disk", "gpu", "hls_bytes")))
    chk("overview encoder paths pinned",
        bool(ov["encoder"].get("ffmpeg")) and bool(ov["encoder"].get("ffprobe")))

    # A3: session lifecycle via admin endpoints
    lib = getj("/api/library?cat=movies")
    title = lib["movies"][0]["title"]
    sess = getj("/api/dev/session?title=" + urllib.parse.quote(title), "POST")
    sid, htok = sess["id"], sess["host_token"]
    rows = getj("/api/admin/sessions")["sessions"]
    row = next((r for r in rows if r["id"] == sid), None)
    chk("admin sessions lists created session", row is not None, title)
    chk("session row carries playback fields",
        bool(row) and all(k in row for k in ("label", "state", "delivery", "viewers", "progress", "duration", "queue")))

    # unknown query values must never reach the audit log (credential safety)
    http("/api/library?foo=NEVER_LOG_THIS_SECRET")

    # A4: WS actions audited with who + denied viewer flagged
    host_nick, viewer_nick = "AdminCheckHost", "AdminCheckViewer"
    async with websockets.connect(
            f"ws://{HOST}/ws/{sid}?t={TOK}&h={htok}",
            additional_headers={"Cookie": f"wp_nick={host_nick}"}) as ws:
        await ws.recv()
        await ws.send(json.dumps({"t": "play", "offset": 0}))
        await asyncio.sleep(0.4)
        await ws.send(json.dumps({"t": "seek", "offset": "not-a-number"}))
        await asyncio.sleep(0.2)
        await ws.send(json.dumps({"t": "pause"}))
        await asyncio.sleep(0.3)
    async with websockets.connect(
            f"ws://{HOST}/ws/{sid}?t={TOK}",
            additional_headers={"Cookie": f"wp_nick={viewer_nick}"}) as ws:
        await ws.recv()
        await ws.send(json.dumps({"t": "pause"}))
        try:
            await asyncio.wait_for(ws.recv(), timeout=3)
        except asyncio.TimeoutError:
            pass
        await asyncio.sleep(0.3)

    # A5: admin actions audited
    cp = getj("/api/admin/checkpoint", "POST")
    chk("admin checkpoint ok", cp.get("ok") is True)
    end = getj(f"/api/admin/session/{sid}/end", "POST")
    chk("admin end session ok", end.get("ok") is True)
    rows2 = getj("/api/admin/sessions")["sessions"]
    chk("ended session removed from list", all(r["id"] != sid for r in rows2))

    # audit payload checks
    audit = getj("/api/admin/requests?limit=200")
    items = audit.get("items") or []
    chk("audit returns newest-first items", isinstance(items, list) and len(items) > 0
        and (len(items) < 2 or items[0].get("ts", 0) >= items[1].get("ts", 0)))
    actors = {e.get("actor") for e in items}
    host_actions = [e for e in items if e.get("actor") == host_nick
                    and e.get("action") in ("play", "pause")]
    chk("host control actions attributed to nickname",
        {"play", "pause"} <= {e.get("action") for e in host_actions})
    chk("viewer connect attributed to nickname", viewer_nick in actors)
    bad_seek = [e for e in items if e.get("actor") == host_nick
                and e.get("action") == "seek" and e.get("ok") is False]
    chk("malformed control logged ok=False", bool(bad_seek))
    viewer_denied = [e for e in items if e.get("actor") == viewer_nick and e.get("ok") is False]
    chk("denied viewer action logged ok=False", bool(viewer_denied)
        and any("host-only" in (e.get("detail") or "") for e in viewer_denied))
    admin_actions = [e for e in items if e.get("actor") == "admin" and e.get("source") == "admin"]
    chk("admin actions logged under admin", {e.get("action") for e in admin_actions} >=
        {"checkpoint sessions", "end session"})
    blob = json.dumps(audit)
    chk("audit payload excludes auth token", TOK not in blob)
    chk("unknown query values never logged", "NEVER_LOG_THIS_SECRET" not in blob)
    print(json.dumps({"total": audit.get("total"), "actors": sorted(a for a in actors if a)}, indent=2))
    print(f"\n=== ADMIN CONSOLE: {'ALL PASS' if not F else str(F) + ' FAIL'} ({P} checks) ===")
    return F


sys.exit(1 if asyncio.run(main()) else 0)
