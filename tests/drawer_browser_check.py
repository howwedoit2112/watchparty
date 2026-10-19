"""Browser driver for the library drawer (library-shelf Task 5).

Usage: python drawer_browser_check.py [auth_token] [base]
  token defaults to the sandbox token file; base defaults to 127.0.0.1:8091.
  NEVER point this at the live 8090 server — the sandbox is the target.

Launches two real Chrome instances (headless=new, CDP 9251 host / 9252 viewer;
9222 belongs to Obscura) with fresh --user-data-dir scratch profiles, then:
  A. movies browse session (host link &h=): hamburger visible, drawer opens,
     >100 rows, search 'tenet' -> exactly 1 row containing 'Tenet', a
     .libPlay button exists, clicking it -> server state 'playing' on Tenet.
  B. same session with a VIEWER link (no &h=): drawer rows have NO .libPlay
     and carry 'ask the host'.
  C. shows browse session (host): search '3 body' -> drill into the show ->
     S01E02 row appears (3 Body Problem's first episode is S01E02) -> click
     Play -> server state 'playing', season 1, episode 2.
"""
import asyncio, json, os, shutil, subprocess, sys, urllib.parse, urllib.request

import websockets

TOK = sys.argv[1] if len(sys.argv) > 1 else open(
    os.path.join(os.environ["LOCALAPPDATA"], "hermes", "cache", "scratch",
                 "wp_shelf_sandbox", ".sandbox_token")).read().strip()
BASE = sys.argv[2] if len(sys.argv) > 2 else "127.0.0.1:8091"
if BASE.endswith(":8090"):
    raise SystemExit("refusing to drive the live server — use the sandbox (127.0.0.1:8091)")
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
SCRATCH = os.path.join(os.environ["LOCALAPPDATA"], "hermes", "cache", "scratch")

RESULTS = []
def check(name, ok, detail=None):
    RESULTS.append((name, bool(ok)))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}  {str(detail)[:300] if detail else ''}", flush=True)

def api(method, path, timeout=20):
    req = urllib.request.Request(f"http://{BASE}{path}", method=method)
    with urllib.request.urlopen(req, timeout=timeout) as f:
        return json.loads(f.read())

def mint(shelf):
    q = urllib.parse.urlencode({"shelf": shelf, "title": "drawer-probe", "t": TOK})
    return api("POST", f"/api/dev/session?{q}")

class CDP:
    """One headless Chrome + CDP page session (pattern from tests/player_smoke.py)."""
    def __init__(self, port, tag):
        self.port, self.tag = port, tag
        self.profile = os.path.join(SCRATCH, f"chrome_drawer_{tag}")

    async def start(self):
        shutil.rmtree(self.profile, ignore_errors=True)
        self.proc = subprocess.Popen([
            CHROME, "--headless=new", f"--remote-debugging-port={self.port}",
            f"--user-data-dir={self.profile}", "--autoplay-policy=no-user-gesture-required",
            "--no-first-run", "--disable-gpu", "--mute-audio", "--window-size=1280,900",
            "about:blank",
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        ws_url = None
        for _ in range(60):
            await asyncio.sleep(1)
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/json/list", timeout=3) as f:
                    pg = [t for t in json.load(f) if t.get("type") == "page"]
                if pg:
                    ws_url = pg[0]["webSocketDebuggerUrl"]
                    break
            except Exception:
                pass
        if not ws_url:
            raise RuntimeError(f"no CDP page target on {self.port}")
        self.ws = await websockets.connect(ws_url, max_size=32 * 1024 * 1024)
        self.mid = 0
        await self.call("Runtime.enable")
        await self.call("Page.enable")

    async def call(self, method, params=None, timeout=30):
        self.mid += 1
        my_id = self.mid
        await self.ws.send(json.dumps({"id": my_id, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(await asyncio.wait_for(self.ws.recv(), timeout))
            if msg.get("id") == my_id:
                return msg

    async def ev(self, expr, timeout=30):
        r = await self.call("Runtime.evaluate",
                            {"expression": expr, "returnByValue": True, "awaitPromise": True}, timeout)
        res = r.get("result", {})
        if "exceptionDetails" in res:
            return {"__exc": res["exceptionDetails"].get("text")}
        return res.get("result", {}).get("value")

    async def open(self, url):
        await self.call("Page.navigate", {"url": url})

    async def wait_for(self, expr, tries=45, delay=1.0):
        for _ in range(tries):
            v = await self.ev(expr)
            if v is True:
                return True
            await asyncio.sleep(delay)
        return False

    async def stop(self):
        try:
            await self.ws.close()
        except Exception:
            pass
        try:
            self.proc.kill()
        except Exception:
            pass

HAMBURGER = ("(() => { const b = document.getElementById('libBtn');"
             "return !!(b && b.style.display !== 'none'); })()")
LIST_N = "document.getElementById('libList').children.length"
ROWS_N = "document.querySelectorAll('#libList .libRow').length"
PLAY_N = "document.querySelectorAll('#libList .libPlay').length"
def open_drawer():  # click + wait until the drawer is visible and populated
    return ("(() => { document.getElementById('libBtn').click();"
            "return document.getElementById('libDrawer').style.display; })()")
def type_search(q):
    return (f"(() => {{ const i = document.getElementById('libSearch');"
            f"i.value = {json.dumps(q)}; i.dispatchEvent(new Event('input'));"
            "return i.value; })()")
def row_text(substr):
    return (f"(() => {{ const r = [...document.querySelectorAll('#libList .libRow')]"
            f".find(r => r.textContent.includes({json.dumps(substr)}));"
            "return r ? r.textContent : null; })()")
def click_row_play(substr):
    return (f"(() => {{ const r = [...document.querySelectorAll('#libList .libRow')]"
            f".find(r => r.textContent.includes({json.dumps(substr)}));"
            "if (!r) return 'no-row'; const b = r.querySelector('button.libPlay');"
            "if (!b) return 'no-button'; b.click(); return 'clicked'; })()")

def get_state(sid):
    return api("GET", f"/api/session/{sid}?t={TOK}")

async def wait_state(cdp_ready, sid, pred, tries=60):
    for _ in range(tries):
        try:
            s = get_state(sid)
            if pred(s):
                return s
        except Exception:
            pass
        await asyncio.sleep(1)
    return None

async def main():
    host = CDP(9251, "host")
    viewer = CDP(9252, "viewer")
    try:
        await host.start()
        await viewer.start()

        # ---------- A. movies browse session, HOST ----------
        sess = mint("movies")
        sid, htok = sess["id"], sess["host_token"]
        print(f"[movies session] {sid}", flush=True)
        await host.open(f"http://{BASE}/?s={sid}&t={TOK}&h={htok}")
        check("A1 hamburger visible for host on browse session", await host.wait_for(HAMBURGER))
        check("A2 browse heading instead of 'null' title", await host.wait_for(
            "document.getElementById('title').textContent.includes('Browsing')"))
        check("A3 no video-error banner on idle browse", await host.wait_for(
            "document.getElementById('err').style.display === 'none' || !document.getElementById('err').textContent"))
        opened = await host.ev(open_drawer())
        check("A4 drawer opens on hamburger click", opened == "block", opened)
        check("A5 >100 shelf rows loaded", await host.wait_for(f"{LIST_N} > 100", tries=30))
        check("A6 host sees Play buttons", await host.wait_for(f"{PLAY_N} > 0"))
        await host.ev(type_search("tenet"))
        await asyncio.sleep(1.0)   # 200ms debounce + slack
        n = await host.ev(LIST_N)
        row = await host.ev(row_text("Tenet"))
        check("A7 search 'tenet' filters to exactly 1 row", n == 1, f"children={n}")
        check("A8 filtered row is Tenet", isinstance(row, str) and "Tenet" in row, row)
        check("A9 Play exists on the filtered row", (await host.ev(PLAY_N)) == 1)
        clicked = await host.ev(click_row_play("Tenet"))
        check("A10 Play click dispatched", clicked == "clicked", clicked)
        s = await wait_state(host, sid, lambda s: s["state"] == "playing" and "Tenet" in (s.get("title") or ""))
        check("A11 server reaches 'playing' with Tenet", s is not None, s and {k: s.get(k) for k in ("state", "title", "media_gen", "shelf")})
        pill = await host.ev("document.getElementById('state').textContent")
        check("A12 page pill shows playing", isinstance(pill, str) and "playing" in pill, pill)
        hdr = await host.ev("document.getElementById('title').textContent")
        check("A13 header swaps to the played title", isinstance(hdr, str) and "Tenet" in hdr, hdr)

        # ---------- B. same session, VIEWER link ----------
        await viewer.open(f"http://{BASE}/?s={sid}&t={TOK}")
        check("B1 hamburger visible for viewer", await viewer.wait_for(HAMBURGER))
        opened = await viewer.ev(open_drawer())
        check("B2 viewer can open the drawer", opened == "block", opened)
        ok_rows = await viewer.wait_for(f"{ROWS_N} > 100", tries=30)
        check("B3 viewer sees the shelf rows", ok_rows)
        plays = await viewer.ev(PLAY_N)
        check("B4 viewer rows have NO Play buttons", plays == 0, f"libPlay={plays}")
        hint = await viewer.ev("document.getElementById('libList').textContent.includes('ask the host')")
        check("B5 viewer rows say 'ask the host'", hint is True)

        # ---------- C. shows browse session, HOST drill-down ----------
        sess2 = mint("shows")
        sid2, htok2 = sess2["id"], sess2["host_token"]
        print(f"[shows session] {sid2}", flush=True)
        await host.open(f"http://{BASE}/?s={sid2}&t={TOK}&h={htok2}")
        check("C1 hamburger on shows session", await host.wait_for(HAMBURGER))
        opened = await host.ev(open_drawer())
        check("C2 drawer opens (shows)", opened == "block", opened)
        check("C3 >100 show rows", await host.wait_for(f"{ROWS_N} > 100", tries=30))
        await host.ev(type_search("3 body"))
        await asyncio.sleep(1.0)
        shown = await host.ev(row_text("3 Body Problem"))
        check("C4 search finds the show", isinstance(shown, str) and "3 Body Problem" in shown, shown)
        drilled = await host.ev(click_row_play("3 Body Problem"))   # level-1 ▶ drills into the show
        check("C5 drill click dispatched", drilled == "clicked", drilled)
        check("C6 episode rows with S01E02 appear", await host.wait_for(
            "(() => { const r = [...document.querySelectorAll('#libList .libRow')].find(r => r.textContent.includes('S01E02'));"
            "return !!r; })()", tries=20))
        ep_row = await host.ev(row_text("S01E02"))
        check("C7 S01E02 row label is correct", isinstance(ep_row, str) and "3 Body Problem" in ep_row and "S01E02" in ep_row, ep_row)
        clicked = await host.ev(click_row_play("S01E02"))
        check("C8 episode Play click dispatched", clicked == "clicked", clicked)
        s2 = await wait_state(host, sid2, lambda s: s["state"] == "playing" and (s.get("show") or "").lower().startswith("3 body"))
        check("C9 server plays 3 Body Problem S01E02",
              s2 is not None and s2.get("season") == 1 and s2.get("episode") == 2,
              s2 and {k: s2.get(k) for k in ("state", "show", "title", "season", "episode")})

        # sanity: no app-level error text on the host page
        err = await host.ev("document.getElementById('err').textContent")
        check("C10 no error banner on host page", not err, err)
    finally:
        await host.stop()
        await viewer.stop()
        shutil.rmtree(host.profile, ignore_errors=True)
        shutil.rmtree(viewer.profile, ignore_errors=True)

    fails = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(fails)}/{len(RESULTS)} checks passed"
          + (f" — FAILED: {fails}" if fails else " — DRAWER CHECK PASS"), flush=True)
    sys.exit(1 if fails else 0)

asyncio.run(main())
