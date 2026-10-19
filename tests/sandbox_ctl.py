"""Shared sandbox control helpers for the shelf regression checks.

Restart the 127.0.0.1:8091 sandbox with PID matched ON THE PORT — never by
image name (the Strata model server is python.exe too). The repo copy of
watchparty.py/static must already be head code; these helpers only
kill/relaunch, they never push. Port 8090 (live) is never touched.
"""
import os
import subprocess
import time
from pathlib import Path

SANDBOX = Path(os.environ["LOCALAPPDATA"]) / "hermes" / "cache" / "scratch" / "wp_shelf_sandbox"
SESSIONS_JSON = SANDBOX / "sessions.json"
ERR_LOG = SANDBOX / "sandbox.err.log"
PORT = 8091


def server_pids(port=PORT):
    """PIDs LISTENING on 127.0.0.1:<port> — read straight from netstat."""
    out = subprocess.run(["netstat", "-ano"], capture_output=True, text=True).stdout
    pids = set()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[1] == f"127.0.0.1:{port}" and parts[3] == "LISTENING":
            pids.add(parts[4])
    return pids


def kill_server(port=PORT):
    """PID-matched kill of the sandbox listener ONLY (no /IM image kills)."""
    pids = server_pids(port)
    for pid in pids:
        subprocess.run(["taskkill", "/PID", pid, "/F"], capture_output=True, text=True)
    for _ in range(20):
        if not server_pids(port):
            return sorted(pids)
        time.sleep(0.5)
    raise RuntimeError(f"port {port} still LISTENING after taskkill of {pids}")


def start_server(wait_s=60):
    """Relaunch the sandbox exactly like launch_sandbox.ps1 (WATCHPARTY_DEV=1),
    with the PYTHONPATH/VIRTUAL_ENV/PYTHONHOME leak stripped per AGENTS.md, and
    wait until the port is LISTENING. 60s headroom: a boot that restores
    sessions with binge queues can block on the cold NAS drive (queue watchdog
    walks the library) before uvicorn binds — observed at ~50s. Callers that
    pre-end their sessions boot in seconds."""
    py = Path(__file__).resolve().parent.parent / ".venv" / "Scripts" / "python.exe"
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYTHONPATH", "VIRTUAL_ENV", "PYTHONHOME")}
    env["WATCHPARTY_DEV"] = "1"
    out = open(SANDBOX / "sandbox.log", "w", encoding="utf-8")
    err = open(ERR_LOG, "w", encoding="utf-8")
    subprocess.Popen([str(py), "watchparty.py"], cwd=str(SANDBOX),
                     stdout=out, stderr=err, env=env)
    deadline = time.time() + wait_s
    while time.time() < deadline:
        if server_pids():
            return True
        time.sleep(0.5)
    return False
