"""Minimal runnable example for the lipsync engine.

Text-timed run: no registry, no Whisper, no ffmpeg needed. Each line's GIF is
self-paced from its syllables. Run:

    pip install Pillow
    python examples/run_lipsync.py

Output GIFs + manifest.json + TimeTable.md/.pdf land in examples/out/.
For audio-timed (sync to a recording) see ../README.md -> "Audio-timed runs".
"""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "engine"))   # makes `import tools...` resolve

from tools.character.syllable_lipsync import SyllableLipsync, write_timetable

OUT = HERE / "out"
tool = SyllableLipsync()
res = tool.execute({
    "script_path": str(HERE / "sample_script.txt"),
    "character_dir": str(ROOT / "character"),          # poses + "Mouth Animations"/ inside
    "output_dir": str(OUT),
})
if not res.success:
    raise SystemExit("FAILED: " + str(res.error))

for ln in res.data["lines"]:
    print(f"{Path(ln['gif']).name:10s} {ln['duration_ms']:6d}ms  {ln['pose']:10s}  {ln['text'][:40]}")
print("warnings:", res.data["warnings"])

tt = write_timetable(str(OUT / "manifest.json"), output_dir=OUT)
print("timetable:", tt)
