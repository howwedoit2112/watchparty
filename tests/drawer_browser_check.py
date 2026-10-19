"""Browser driver for the library drawer + browse-idle card (library-shelf Tasks 5-6).

Usage: python drawer_browser_check.py [auth_token] [base]
  token defaults to the sandbox token file; base defaults to 127.0.0.1:8091.
  NEVER point this at the live 8090 server — the sandbox is the target.

Launches two real Chrome instances (headless=new, CDP 9251 host / 9252 viewer;
9222 belongs to Obscura) with fresh --user-data-dir scratch profiles, then:
  A. movies browse session (host link &h=): hamburger visible, the browse-idle
     card (overlay 'The party is browsing', joinBtn hidden), drawer AUTO-OPENS
     for the host and closes/reopens cleanly via the hamburger, >100 rows,
     search 'tenet' -> exactly 1 row containing 'Tenet', a .libPlay exists.
  B. same session while STILL idle, VIEWER link (no &h=): drawer does NOT
     auto-open for the viewer; opening it manually shows rows with NO .libPlay
     carrying 'ask the host'; the viewer closes it, ws.close() -> auto-reconnect
     must keep the drawer closed for the viewer (no auto-open) while the list
     repopulates (>100 rows) and the browse card re-renders.
  C. host clicks Play on the filtered row -> server state 'playing' on Tenet.
  D. shows browse session (host): drawer auto-opened, search '3 body' -> drill
     into the show -> S01E02 row appears (3 Body Problem's first episode is
     S01E02) -> click Play -> server state 'playing', season 1, episode 2.
  E. reconnect re-derivation (host, fresh movies browse session): browse card +
     auto-opened drawer + >100 rows; host closes the drawer, ws.close() ->
     auto-reconnect brings the card AND the drawer back (host-only auto-open,
     list repopulated), then the hamburger closes it again cleanly (no
     double-toggle wedging).
  F. unicode/special-char row safety E2E: a synthetic library item with unicode
     + quotes + angle brackets + pipe injected into libData renders as a plain
     text span (byte-for-byte textContent, no stray nodes, embedded <script>
     inert); its Play click is denied why:"gone" IN THE BROWSER'S OWN FRAME and
     the session stays idle.
  G. demote re-gate E2E: host tab open with Play buttons -> host_token rotated
     on disk + sandbox restart (the state change Discord /host makes) -> the
     tab auto-reconnects as a viewer WITHOUT page reload: drawer stays open but
     re-gated to 0 .libPlay + 'ask the host', stale token denied per-message,
     new token controls the session.
"""
import asyncio, json, os, shutil, subprocess, sys, urllib.parse, urllib.request

import websockets

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sandbox_ctl as ctl  # PID-matched sandbox restart helpers (never /IM kills)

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
# Task 6 browse-card / auto-open probes (libOpen and ws are page-global lets)
AUTOOPEN = ("(() => libOpen === true &&"
            "document.getElementById('libDrawer').style.display === 'block')()")
NO_AUTOOPEN = "(() => libOpen === false)()"
# Task 6 review: the browse card copy is host/viewer split — only the host
# variant may promise the Play control (viewer drawer rows carry 'ask the
# host', no Play button). Card-text checks are role-aware and match exactly.
BROWSE_CARD_HOST = "🍿 The party is browsing — open ☰ Library, search, press Play."
BROWSE_CARD_VIEWER = "🍿 The party is browsing — open ☰ Library to browse; ask the host to start something."
def browsing_card(role):
    msg = BROWSE_CARD_HOST if role == "host" else BROWSE_CARD_VIEWER
    return ("(() => { const m = document.getElementById('ovMsg');"
            f"return !!m && m.textContent === {json.dumps(msg)}; }})()")
OVERLAY_BROWSING = browsing_card("host")          # host-role pages (A/E series)
OVERLAY_BROWSING_VIEWER = browsing_card("viewer") # viewer-role pages (B series)
JOIN_HIDDEN = "(() => document.getElementById('joinBtn').style.display === 'none')()"
WS_UP = "(() => !!ws && ws.readyState === 1)()"
BLIP = "(() => { try { ws.close(); } catch(e){} return true; })()"
def click_lib():  # toggle the drawer via the hamburger; returns its display value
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

def api_ok_404(path):
    """True when the API answers 404 for this path (session gone)."""
    import urllib.error
    try:
        api("GET", path)
        return False
    except urllib.error.HTTPError as e:
        return e.code == 404

async def end_session(sid, htok):
    """End a session as its host (raw ws, same protocol the UI uses)."""
    try:
        async with await websockets.connect(f"ws://{BASE}/ws/{sid}?t={TOK}&h={htok}") as ws:
            await ws.send(json.dumps({"t": "end"}))
            try:
                await asyncio.wait_for(ws.recv(), 5)
            except (asyncio.TimeoutError, websockets.exceptions.ConnectionClosed):
                pass
    except Exception:
        pass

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

        # ---------- A. movies browse session, HOST: browse card + auto-open ----------
        sess = mint("movies")
        sid, htok = sess["id"], sess["host_token"]
        print(f"[movies session] {sid}", flush=True)
        await host.open(f"http://{BASE}/?s={sid}&t={TOK}&h={htok}")
        check("A1 hamburger visible for host on browse session", await host.wait_for(HAMBURGER))
        check("A2 browse heading instead of 'null' title", await host.wait_for(
            "document.getElementById('title').textContent.includes('Browsing')"))
        check("A3 no video-error banner on idle browse", await host.wait_for(
            "document.getElementById('err').style.display === 'none' || !document.getElementById('err').textContent"))
        check("A4 browse card: overlay says 'The party is browsing'", await host.wait_for(OVERLAY_BROWSING))
        check("A5 joinBtn hidden on idle browse", await host.wait_for(JOIN_HIDDEN))
        check("A6 drawer auto-opened for host", await host.wait_for(AUTOOPEN))
        closed = await host.ev(click_lib())
        check("A7 hamburger closes the auto-opened drawer", closed == "none", closed)
        reopened = await host.ev(click_lib())
        check("A8 hamburger reopens it (no double-toggle wedging)", reopened == "block", reopened)
        check("A9 >100 shelf rows loaded", await host.wait_for(f"{LIST_N} > 100", tries=30))
        check("A10 host sees Play buttons", await host.wait_for(f"{PLAY_N} > 0"))
        await host.ev(type_search("tenet"))
        await asyncio.sleep(1.0)   # 200ms debounce + slack
        n = await host.ev(LIST_N)
        row = await host.ev(row_text("Tenet"))
        check("A11 search 'tenet' filters to exactly 1 row", n == 1, f"children={n}")
        check("A12 filtered row is Tenet", isinstance(row, str) and "Tenet" in row, row)
        check("A13 Play exists on the filtered row", (await host.ev(PLAY_N)) == 1)

        # ---------- B. same session while STILL idle, VIEWER link ----------
        await viewer.open(f"http://{BASE}/?s={sid}&t={TOK}")
        check("B1 hamburger visible for viewer", await viewer.wait_for(HAMBURGER))
        check("B2 viewer drawer does NOT auto-open", (await viewer.ev(NO_AUTOOPEN)) is True)
        opened = await viewer.ev(click_lib())
        check("B3 viewer can open the drawer manually", opened == "block", opened)
        check("B4 viewer sees the shelf rows", await viewer.wait_for(f"{ROWS_N} > 100", tries=30))
        plays = await viewer.ev(PLAY_N)
        check("B5 viewer rows have NO Play buttons", plays == 0, f"libPlay={plays}")
        hint = await viewer.ev("document.getElementById('libList').textContent.includes('ask the host')")
        check("B6 viewer rows say 'ask the host'", hint is True)
        closed = await viewer.ev(click_lib())   # viewer closes the drawer
        check("B7 viewer closes the drawer", closed == "none", closed)
        await viewer.ev(BLIP)                   # ws.close() from the viewer
        check("B8 viewer auto-reconnects after ws blip", await viewer.wait_for(WS_UP, tries=30))
        check("B9 drawer stays CLOSED for viewer after reconnect", (await viewer.ev(NO_AUTOOPEN)) is True)
        check("B10 viewer drawer list repopulated after blip (>100)", await viewer.wait_for(f"{LIST_N} > 100", tries=20))
        check("B11 browse card re-renders for viewer after reconnect", await viewer.wait_for(OVERLAY_BROWSING_VIEWER, tries=20))
        check("B12 joinBtn stays hidden for viewer after reconnect", (await viewer.ev(JOIN_HIDDEN)) is True)

        # ---------- C. host presses Play on the filtered row ----------
        clicked = await host.ev(click_row_play("Tenet"))
        check("C1 Play click dispatched", clicked == "clicked", clicked)
        s = await wait_state(host, sid, lambda s: s["state"] == "playing" and "Tenet" in (s.get("title") or ""))
        check("C2 server reaches 'playing' with Tenet", s is not None, s and {k: s.get(k) for k in ("state", "title", "media_gen", "shelf")})
        pill = await host.ev("document.getElementById('state').textContent")
        check("C3 page pill shows playing", isinstance(pill, str) and "playing" in pill, pill)
        hdr = await host.ev("document.getElementById('title').textContent")
        check("C4 header swaps to the played title", isinstance(hdr, str) and "Tenet" in hdr, hdr)
        err = await host.ev("document.getElementById('err').textContent")
        check("C5 no error banner on host page", not err, err)

        # ---------- D. shows browse session, HOST drill-down ----------
        sess2 = mint("shows")
        sid2, htok2 = sess2["id"], sess2["host_token"]
        print(f"[shows session] {sid2}", flush=True)
        await host.open(f"http://{BASE}/?s={sid2}&t={TOK}&h={htok2}")
        check("D1 hamburger on shows session", await host.wait_for(HAMBURGER))
        check("D2 drawer auto-opened for host (shows)", await host.wait_for(AUTOOPEN))
        check("D3 >100 show rows", await host.wait_for(f"{ROWS_N} > 100", tries=30))
        await host.ev(type_search("3 body"))
        await asyncio.sleep(1.0)
        shown = await host.ev(row_text("3 Body Problem"))
        check("D4 search finds the show", isinstance(shown, str) and "3 Body Problem" in shown, shown)
        drilled = await host.ev(click_row_play("3 Body Problem"))   # level-1 ▶ drills into the show
        check("D5 drill click dispatched", drilled == "clicked", drilled)
        check("D6 episode rows with S01E02 appear", await host.wait_for(
            "(() => { const r = [...document.querySelectorAll('#libList .libRow')].find(r => r.textContent.includes('S01E02'));"
            "return !!r; })()", tries=20))
        ep_row = await host.ev(row_text("S01E02"))
        check("D7 S01E02 row label is correct", isinstance(ep_row, str) and "3 Body Problem" in ep_row and "S01E02" in ep_row, ep_row)
        clicked = await host.ev(click_row_play("S01E02"))
        check("D8 episode Play click dispatched", clicked == "clicked", clicked)
        s2 = await wait_state(host, sid2, lambda s: s["state"] == "playing" and (s.get("show") or "").lower().startswith("3 body"))
        check("D9 server plays 3 Body Problem S01E02",
              s2 is not None and s2.get("season") == 1 and s2.get("episode") == 2,
              s2 and {k: s2.get(k) for k in ("state", "show", "title", "season", "episode")})

        # ---------- E. host reconnect re-derivation (browse card + drawer) ----------
        sess3 = mint("movies")
        sid3, htok3 = sess3["id"], sess3["host_token"]
        print(f"[reconnect session] {sid3}", flush=True)
        await host.open(f"http://{BASE}/?s={sid3}&t={TOK}&h={htok3}")
        check("E1 browse card shows on fresh browse session", await host.wait_for(OVERLAY_BROWSING))
        check("E2 joinBtn hidden (host browse)", await host.wait_for(JOIN_HIDDEN))
        check("E3 drawer auto-opened (host browse)", await host.wait_for(AUTOOPEN))
        check("E4 >100 rows before blip", await host.wait_for(f"{LIST_N} > 100", tries=30))
        closed = await host.ev(click_lib())
        check("E5 host closes the drawer before the blip", closed == "none", closed)
        await host.ev(BLIP)
        check("E6 host auto-reconnects after ws blip", await host.wait_for(WS_UP, tries=30))
        check("E7 browse card re-derived after reconnect", await host.wait_for(OVERLAY_BROWSING, tries=20))
        check("E8 drawer auto-reopened for host after reconnect", await host.wait_for(AUTOOPEN, tries=20))
        check("E9 drawer list repopulated after blip (>100)", await host.wait_for(f"{LIST_N} > 100", tries=20))
        closed = await host.ev(click_lib())
        check("E10 hamburger closes the re-derived drawer cleanly", closed == "none", closed)
        err = await host.ev("document.getElementById('err').textContent")
        check("E11 no error banner after reconnect", not err, err)

        # ---------- F. unicode/special-char drawer row safety (E2E) ----------
        # A synthetic library item with unicode + quotes + angle brackets + a
        # pipe goes straight into the page's libData and re-renders: the row
        # must stay a plain text span + Play button (textContent byte-for-byte,
        # no HTML interpretation, no stray nodes, the embedded <script> must
        # never become scriptable), and its Play click must hit find_item's
        # miss path server-side: the browser's own ws frame says denied
        # why:"gone" and the session stays idle.
        NASTY = '测试 «Test» "2020" <script>alert(1)</scr' + 'ipt> | ZZZ'
        sess4 = mint("movies")
        sid4, htok4 = sess4["id"], sess4["host_token"]
        print(f"[nasty-row session] {sid4}", flush=True)
        await host.open(f"http://{BASE}/?s={sid4}&t={TOK}&h={htok4}")
        check("F1 host drawer auto-opened (nasty section)", await host.wait_for(AUTOOPEN))
        check("F2 >100 rows before injection", await host.wait_for(f"{ROWS_N} > 100", tries=30))
        scripts_before = await host.ev("document.querySelectorAll('script').length")
        # alert trap: the title embeds <script>alert(1)</script> — if any sink
        # ever interprets it, this fires and we record it.
        await host.ev("(() => { window.__alert_fired = false; window.alert = () => { window.__alert_fired = true; }; return true; })()")
        # wrap the live ws so the browser's OWN denied frame is observable
        await host.ev("(() => { window.__frames = []; const orig = ws.onmessage;"
                      " ws.onmessage = (e) => { try { window.__frames.push(JSON.parse(e.data)); } catch (_) {}"
                      " if (orig) orig(e); }; return true; })()")
        inj = await host.ev(f"(() => {{ libData.movies.unshift({{ title: {json.dumps(NASTY)},"
                            f" id: 'wp-nasty-test' }}); renderLibList('');"
                            f" return libData.movies[0].title === {json.dumps(NASTY)}; }})()")
        check("F3 synthetic nasty title injected + re-rendered", inj is True)
        row_txt = await host.ev("(() => { const r = document.querySelector('#libList .libRow');"
                                " return r ? r.textContent : null; })()")
        check("F4 first row textContent byte-for-byte exact", row_txt == NASTY + "▶", row_txt)
        span_txt = await host.ev("(() => { const s = document.querySelector('#libList .libRow span');"
                                 " return s ? s.textContent : null; })()")
        check("F5 title span exact, no HTML interpretation", span_txt == NASTY)
        struct = await host.ev("(() => { const r = document.querySelector('#libList .libRow');"
                               " const s = r.querySelector('span');"
                               " return JSON.stringify({kids: r.children.length, spanKids: s.childNodes.length,"
                               " textNode: !!(s.firstChild && s.firstChild.nodeType === 3),"
                               " stray: !!r.querySelector('script,b,i,a,font,div,span[class]'),"
                               " scripts: document.querySelectorAll('script').length}); })()")
        st = json.loads(struct) if isinstance(struct, str) else {}
        check("F6 row = span+Play only, no stray nodes",
              st.get("kids") == 2 and st.get("spanKids") == 1 and st.get("textNode")
              and not st.get("stray"), struct)
        check("F7 document <script> count unchanged", st.get("scripts") == scripts_before,
              f"{scripts_before}->{st.get('scripts')}")
        pre4 = get_state(sid4)
        clicked = await host.ev("(() => { const b = document.querySelector('#libList .libRow button.libPlay');"
                                " if (!b) return 'no-button'; b.click(); return 'clicked'; })()")
        check("F8 nasty Play click dispatched", clicked == "clicked", clicked)
        frames_ok, denied_whys = False, []
        for _ in range(20):
            denied_whys = await host.ev("(() => window.__frames.filter(f => f.type === 'denied').map(f => f.why))()")
            if isinstance(denied_whys, list) and "gone" in denied_whys:
                frames_ok = True
                break
            await asyncio.sleep(0.5)
        check("F9 server denies nasty Play (browser frame denied/gone)", frames_ok, denied_whys)
        post4 = get_state(sid4)
        check("F10 session stays idle after nasty Play",
              post4["state"] == "waiting" and post4["title"] is None
              and post4["media_gen"] == pre4["media_gen"],
              {k: post4.get(k) for k in ("state", "title", "media_gen")})
        check("F11 embedded alert never fired", (await host.ev("window.__alert_fired")) is False)
        chat4 = api("GET", f"/api/chat/{sid4}?t={TOK}")
        check("F12 'no longer available' sys-line carries the nasty text",
              any("no longer available" in str(m.get("text", "")) and "测试" in str(m.get("text", ""))
                  for m in chat4.get("messages", [])))

        # ---------- G. demote re-gate E2E (host drawer -> viewer, no reload) ----------
        # The literal {type:'demoted'} frame is sent only by Discord /host, so
        # this drives the SAME state change the command makes: host_token
        # rotation (rotate on disk + restart to load it back). The host tab is
        # open with the drawer showing Play buttons; after the restart its
        # auto-reconnect presents the now-stale &h= token, hello says host:false,
        # and applyHostUI() must re-gate the already-open drawer to 0 .libPlay
        # controls + the viewer hint, WITHOUT any page reload.
        sess5 = mint("movies")
        sid5, htok5 = sess5["id"], sess5["host_token"]
        print(f"[demote session] {sid5}", flush=True)
        await host.open(f"http://{BASE}/?s={sid5}&t={TOK}&h={htok5}")
        check("G1 host drawer auto-opened (demote session)", await host.wait_for(AUTOOPEN))
        plays_before = await host.ev(PLAY_N)
        check("G2 >100 rows + Play buttons before demote",
              await host.wait_for(f"{ROWS_N} > 100", tries=30)
              and isinstance(plays_before, int) and plays_before > 0, plays_before)
        await host.ev("(() => { window.__no_reload = 'wp-demote-e2e'; return true; })()")
        # Hygiene first: end every earlier session of this run so the restart
        # restores ONLY sid5 — a boot restoring binge queues (sid2) touches the
        # cold NAS drive and delays uvicorn binding past the reconnect budget.
        for esid, etok in ((sid, htok), (sid2, htok2), (sid3, htok3), (sid4, htok4)):
            await end_session(esid, etok)
        await asyncio.sleep(1.0)
        rows = json.loads(ctl.SESSIONS_JSON.read_text(encoding="utf-8"))
        row5 = next((x for x in rows if x.get("id") == sid5), None)
        if row5 is None:
            check("G3 demote session row on disk", False)
        else:
            strays = [x.get("id") for x in rows if x.get("id") != sid5]
            check("G3 demote session row on disk", row5.get("host_token") == htok5,
                  f"strays dropped for a deterministic boot: {strays}")
            new_tok = "e2e" + format(os.getpid(), "06x") + "dead"   # the rotated token
            ctl.kill_server()                 # rotate while NO server can re-save
            row5["host_token"] = new_tok
            # rewrite keeps ONLY the demote session: a boot that restores
            # another suite's binge queue touches the cold NAS drive and can
            # delay uvicorn binding past the browser's reconnect budget.
            ctl.SESSIONS_JSON.write_text(json.dumps([row5]), encoding="utf-8")
            check("G4 sandbox restarted LISTENING", ctl.start_server())
            # reconnect lands as a demoted viewer (readyState 1 AND amHost flipped)
            check("G5 host tab auto-reconnects demoted, no reload needed",
                  await host.wait_for("(() => !!ws && ws.readyState === 1 && amHost === false)()", tries=45))
            check("G6 no page reload (window marker intact)",
                  (await host.ev("window.__no_reload")) == "wp-demote-e2e")
            check("G7 amHost flipped to viewer", (await host.ev("amHost === false")) is True)
            disp = await host.ev("document.getElementById('libDrawer').style.display")
            check("G8 drawer stays OPEN after demote (session still browses)", disp == "block", disp)
            plays_after = await host.ev(PLAY_N)
            check("G9 drawer re-gated: 0 Play buttons after demote", plays_after == 0, f"libPlay={plays_after}")
            hint = await host.ev("document.getElementById('libList').textContent.includes('ask the host')")
            check("G10 rows now carry the 'ask the host' viewer hint", hint is True)
            mode = await host.ev("document.getElementById('modeHint').textContent")
            check("G11 modeHint switched to viewer copy", isinstance(mode, str) and "Viewer mode" in mode, mode)
            check("G12 browse card re-renders with viewer copy",
                  await host.wait_for(OVERLAY_BROWSING_VIEWER, tries=20))
            # server side: the stale host token is dead per-message (the exact
            # guarantee _host_now() makes after a /host transfer)
            stale = await websockets.connect(f"ws://{BASE}/ws/{sid5}?t={TOK}&h={htok5}")
            try:
                await stale.send(json.dumps({"t": "shelf_play", "kind": "movie", "title": "Tenet"}))
                why = None
                loop = asyncio.get_running_loop()
                end = loop.time() + 8
                while why is None and loop.time() < end:
                    try:
                        m = json.loads(await asyncio.wait_for(stale.recv(), 2))
                    except (asyncio.TimeoutError, websockets.exceptions.ConnectionClosed):
                        break
                    if m.get("type") == "denied":
                        why = m.get("why")
                check("G13 stale host token denied why:viewer per-message", why == "viewer", why)
            finally:
                await stale.close()
            s5 = get_state(sid5)
            check("G14 stale token left media untouched (session still idle browse)",
                  s5["state"] == "waiting" and s5["title"] is None and s5.get("shelf") == "movies",
                  {k: s5.get(k) for k in ("state", "title", "shelf")})
            # the NEW host token works — proof the rotation is authoritative
            endws = await websockets.connect(f"ws://{BASE}/ws/{sid5}?t={TOK}&h={new_tok}")
            try:
                await endws.send(json.dumps({"t": "end"}))
                try:
                    await asyncio.wait_for(endws.recv(), 5)
                except (asyncio.TimeoutError, websockets.exceptions.ConnectionClosed):
                    pass
            finally:
                await endws.close()
            await asyncio.sleep(1.0)
            check("G15 new host token controls the session (ended)",
                  api_ok_404(f"/api/session/{sid5}?t={TOK}"))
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
