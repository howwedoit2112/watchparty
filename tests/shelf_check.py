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
