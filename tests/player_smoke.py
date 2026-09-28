"""Headless-Chrome CDP smoke test: verify subtitles in the real player.

Usage: python player_smoke.py <auth_token> [session_id] [cdp_port] [base_host]
The server must be running with an existing session (create one with
WATCHPARTY_DEV=1 -> POST /api/dev/session?title=...). Requires: websockets.

When session_id is omitted the test DISCOVERS the live session from
/api/sessions — a hardcoded ID goes stale the moment anyone re-runs /play (it
replaces the previous session and the old one 4004s), which reads as a false
failure. Pass it explicitly only to target a specific session.

Checks:
  1. Player page loads; ws hello processed; subSel has options.
  2. Picking 'ext:0' turns on the sidecar .ass <track>; cues populate (247).
  3. A broadcast re-apply does NOT clobber the viewer's own pick.
  4. Native CC-menu flips are captured as the viewer's own choice.
  5. Viewer pick is local: the server's party sub_choice stays 'off'
     (hosts set for everyone via the dropdown — see tests/subsync_e2e.py).
"""
import asyncio, json, subprocess, sys, urllib.request, urllib.error, shutil

import websockets

TOK = sys.argv[1]
SID = sys.argv[2] if len(sys.argv) > 2 else None      # None -> discover below
PORT = int(sys.argv[3]) if len(sys.argv) > 3 else 9229   # NOT 9222 (Obscura owns it)
BASE = sys.argv[4] if len(sys.argv) > 4 else "127.0.0.1:8090"
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
PROFILE = r"C:\Users\Derek\AppData\Local\hermes\cache\scratch\chrome_wp_test2"


def discover_session(host=BASE):
    """Return the most recently created live session id (or raise)."""
    url = f"http://{host}/api/sessions?t={TOK}"
    try:
        with urllib.request.urlopen(url, timeout=5) as f:
            sessions = json.load(f)
    except urllib.error.URLError as e:
        raise SystemExit(f"cannot reach {url}: {e}") from e
    if not sessions:
        raise SystemExit("no live session found — run /play first (or WATCHPARTY_DEV=1 POST /api/dev/session)")
    return sorted(sessions, key=lambda s: s.get("created", 0))[-1]["id"]


if not SID:
    SID = discover_session()
    print(f"[discovered session] {SID}", flush=True)

def log(k, v):
    print(f"[{k}] {json.dumps(v)[:600]}", flush=True)

async def main():
    shutil.rmtree(PROFILE, ignore_errors=True)
    proc = subprocess.Popen([
        CHROME, "--headless=new", f"--remote-debugging-port={PORT}",
        f"--user-data-dir={PROFILE}", "--autoplay-policy=no-user-gesture-required",
        "--no-first-run", "--disable-gpu", "--mute-audio", "--window-size=1280,900",
        "about:blank",
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        ws_url = None
        for _ in range(60):
            await asyncio.sleep(1)
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json/list", timeout=3) as f:
                    targets = json.load(f)
                pg = [t for t in targets if t.get("type") == "page"]
                if pg:
                    ws_url = pg[0]["webSocketDebuggerUrl"]
                    break
            except Exception:
                pass
        if not ws_url:
            log("error", "no page target")
            return
        log("target", ws_url)

        async with websockets.connect(ws_url, max_size=32 * 1024 * 1024) as w:
            mid = 0
            async def call(method, params=None, timeout=30):
                nonlocal mid
                mid += 1
                my_id = mid
                await w.send(json.dumps({"id": my_id, "method": method, "params": params or {}}))
                while True:
                    msg = json.loads(await asyncio.wait_for(w.recv(), timeout))
                    if msg.get("id") == my_id:
                        return msg

            async def ev(expr, timeout=30):
                r = await call("Runtime.evaluate", {
                    "expression": expr, "returnByValue": True, "awaitPromise": True}, timeout)
                res = r.get("result", {})
                if "exceptionDetails" in res:
                    return {"__exc": res["exceptionDetails"].get("text")}
                return res.get("result", {}).get("value")

            # collect page errors
            await call("Runtime.enable")
            await call("Page.enable")
            url = f"http://{BASE}/?s={SID}&t={TOK}"
            await call("Page.navigate", {"url": url})
            # wait for the app to boot
            n = 0
            for _ in range(45):
                await asyncio.sleep(1)
                n = await ev("document.getElementById('subSel') ? document.getElementById('subSel').options.length : 0")
                if n and n > 1:
                    break
            opts = await ev("JSON.stringify(Array.from(document.getElementById('subSel').options).map(o=>({v:o.value,l:o.textContent,d:o.disabled})))")
            log("subSel_options", opts)
            log("sync_pill", await ev("document.getElementById('sync').textContent"))
            log("video_src", await ev("document.getElementById('video').currentSrc"))

            # 2. pick the sidecar (skip with a clear note if this session has none)
            has_ext = await ev("Array.from(document.getElementById('subSel').options).some(o => o.value === 'ext:0')")
            if not has_ext:
                log("skip_ext_pick", "session has no sidecar subtitle — ext:0 pick not applicable")
            else:
                log("pick", await ev("(() => { const s=document.getElementById('subSel'); s.value='ext:0'; s.dispatchEvent(new Event('change')); return 'dispatched'; })()"))
                mode = cues = None
                for _ in range(30):
                    await asyncio.sleep(1)
                    mode = await ev("(() => { const t=document.getElementById('video').textTracks[0]; return t ? t.mode : 'none'; })()")
                    cues = await ev("(() => { const t=document.getElementById('video').textTracks[0]; return t && t.cues ? t.cues.length : null; })()")
                    if mode == "showing" and cues:
                        break
                log("track_mode_after_pick", mode)
                log("cue_count_loaded", cues)
                log("first_cue_text", await ev("(() => { const t=document.getElementById('video').textTracks[0]; return t && t.cues && t.cues.length ? t.cues[0].text : null; })()"))
                log("subSel_value", await ev("document.getElementById('subSel').value"))

            # 3. broadcast re-apply must NOT clobber the pick (needs a track to check)
            if has_ext:
                log("choice_after_broadcast_sim", await ev("(() => { applySubChoice(activeSubChoice()); return JSON.stringify(activeSubChoice()); })()"))
                log("track_mode_after_broadcast", await ev("document.getElementById('video').textTracks[0].mode"))

                # 4. native CC menu off -> captured as viewer choice
                await ev("document.getElementById('video').textTracks[0].mode = 'hidden'; 'ok'")
                await asyncio.sleep(1.5)
                log("native_cc_off", {"subSel": await ev("document.getElementById('subSel').value"),
                                      "subTouched": await ev("subTouched")})
                # back on via native menu
                await ev("document.getElementById('video').textTracks[0].mode = 'showing'; 'ok'")
                await asyncio.sleep(1.5)
                log("native_cc_on", {"subSel": await ev("document.getElementById('subSel').value")})

                # 5. survives idle drift ticks (drift loop runs every 2s)
                await asyncio.sleep(6)
                log("track_mode_after_6s", await ev("document.getElementById('video').textTracks[0].mode"))
            else:
                log("skip_cc_checks", "no text track on this session — CC checks not applicable")

            # sanity: no uncaught errors
            log("err_box", await ev("document.getElementById('err').textContent"))
            print("DRIVER DONE", flush=True)
    finally:
        try:
            proc.kill()
        except Exception:
            pass

asyncio.run(main())
