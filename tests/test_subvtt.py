"""Offline check: .ass/.srt -> WebVTT conversion on REAL library files."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(r"D:\AISHIT\hermesworkspace\projects\watchparty")))
import watchparty as wp  # noqa: E402

ASS = Path(r"X:\TV Shows\The Apothecary Diaries {tmdb-220542}\Season 01\The Apothecary Diaries - S01E04 - The Threat.eng.ass")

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

# timestamp fn unit checks
for t in ["0:00:04.56", "0:01:30.82", "1:02:03.4", "0:00:01:10"]:
    print(f"_ass_ts({t!r}) ->", wp._ass_ts(t))
