"""Offline check: .ass/.srt -> WebVTT conversion on REAL library files.

Reads the media roots from config.json (copy config.example.json first) and
expects one .ass sidecar in the TV library; set WP_TEST_ASS to override the
path to any .ass/.ssa file.
"""
import json
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import watchparty as wp  # noqa: E402

_cfg = json.loads((REPO / "config.json").read_text(encoding="utf-8"))
ASS = Path(os.environ.get("WP_TEST_ASS") or (
    Path(_cfg.get("tv_dir", "X:/TV Shows")) /
    "The Apothecary Diaries {tmdb-220542}" / "Season 01" /
    "The Apothecary Diaries - S01E04 - The Threat.eng.ass"))
if not ASS.exists():
    raise SystemExit(f"test asset not found: {ASS} (set WP_TEST_ASS to any .ass file)")

text = ASS.read_text(encoding="utf-8", errors="replace")
vtt = wp._to_vtt(text, ".ass", 0.0)

cues = [ln for ln in vtt.splitlines() if "-->" in ln]
print("=== .ass conversion (real file) ===")
print("total lines:", len(vtt.splitlines()), "| cue count:", len(cues))
print("first 3 cues:")
for c in cues[:3]:
    print("  ", c)
# show cue text next to a couple of timestamps
lines = vtt.splitlines()
for i, ln in enumerate(lines):
    if "-->" in ln and i + 1 < len(lines):
        pass

# find the "How dare you" cue and confirm text survived intact
idx = vtt.find("How dare you try to feed")
print("text preserved:", "YES" if idx > 0 else "NO")
if idx > 0:
    print("  ...", repr(vtt[max(0, idx-80):idx+60]))

# comma-in-text case: craft one
synthetic = """[Script Info]
ScriptType: v4.00+

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:01:00.00,0:01:02.00,Default,,0,0,0,,Hello, world! This, has commas.
Dialogue: 0,0:00:05.10,0:00:06.20,Default,,0,0,0,,{\\p1}m 0 0 l 100 0 100 100 0 100{\\p0}
Dialogue: 0,0:00:07.00,0:00:08.00,Default,,0,0,0,,Line one\\NLine two
"""
vtt2 = wp._to_vtt(synthetic, ".ass", 0.0)
print()
print("=== synthetic edge cases ===")
print(vtt2)

# .srt still works (shift path)
srt = """1
00:00:01,000 --> 00:00:02,500
Sub one

2
00:00:03,000 --> 00:00:04,000
Sub two
"""
vtt3 = wp._to_vtt(srt, ".srt", 10.0)
print("=== .srt with shift=10 ===")
print(vtt3)

# --- regression: .vtt WITH a shift used to return a bare "WEBVTT" stub ------
print()
print("=== .vtt with shift (was: 0 cues) ===")
vtt_in = "WEBVTT\n\n00:00:10.000 --> 00:00:12.000\nHello\n\n00:01:00.000 --> 00:01:02.000 align:start position:10%\nWorld\n"
vtt_shifted = wp._to_vtt(vtt_in, ".vtt", shift=-5.0)
cues = [ln for ln in vtt_shifted.splitlines() if "-->" in ln]
print(vtt_shifted)
assert len(cues) == 2, f"expected 2 cues, got {len(cues)}"
assert "00:00:05.000 --> 00:00:07.000" in vtt_shifted, "first cue not shifted"
assert "00:00:55.000 --> 00:00:57.000 align:start position:10%" in vtt_shifted, "cue settings must survive"
print("PASS: shifted .vtt keeps cues + settings")

# .vtt WITHOUT shift must still pass through byte-identical
assert wp._to_vtt(vtt_in, ".vtt", 0.0) == vtt_in, "no-shift .vtt must be passthrough"
print("PASS: no-shift .vtt passthrough")

# --- _ts_shift unit checks (no-hours form + fraction padding) --------------
print()
print("=== _ts_shift edge cases ===")
checks = [
    ("00:01:00.000", 5.0, "00:01:05.000"),     # standard hh:mm:ss.mmm
    ("01:00.000", 5.0, "00:01:05.000"),        # mm:ss.mmm (hours omitted)
    ("00:00:10.4", 0.0, "00:00:10.400"),       # 1-digit fraction = 400ms
    ("00:00:10.45", 0.0, "00:00:10.450"),      # 2-digit fraction = 450ms
    ("00:00:02.000", -5.0, "00:00:00.000"),    # clamped at zero
]
for ts, sh, want in checks:
    got = wp._ts_shift(ts, sh)
    status = "ok" if got == want else f"**MISMATCH want {want}**"
    print(f"  _ts_shift({ts!r}, {sh}) -> {got!r}  [{status}]")
    assert got == want, f"_ts_shift({ts!r},{sh}) = {got!r}, want {want!r}"
print("PASS: _ts_shift edges")

# timestamp fn unit checks
for t in ["0:00:04.56", "0:01:30.82", "1:02:03.4", "0:00:01:10"]:
    print(f"_ass_ts({t!r}) ->", wp._ass_ts(t))
