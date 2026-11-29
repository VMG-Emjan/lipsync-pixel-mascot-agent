# Lipsync Agent — portable copy

Self-contained copy of the **lipsync-animator** agent: turns a dialogue `.txt`
into per-line talking-character GIFs (a pixel-art mascot) by mapping Turkish
syllables to mouth shapes, optionally synced to a voice recording, and emits a
TimeTable for the editor.

Extracted from OpenMontage on 2026-07-28. Runs standalone — the engine only needs
Python + Pillow (no OpenMontage repo, no tool registry).

## What's inside

```
lipsync-agent/
├── agent/lipsync-animator.md      # the subagent contract (all rules + conventions)
├── skill/syllable-lipsync.md      # the skill (grammar, pitfalls, workflow)
├── engine/tools/                  # the actual code, importable as `tools.*`
│   ├── base_tool.py               #   only dependency of the engine
│   └── character/syllable_lipsync.py   # the engine: SyllableLipsync + write_timetable
├── character/                     # Guven assets so it runs out of the box
│   ├── *.png                      #   17 pose PNGs (naturel, point1, huray, ...)
│   └── Mouth Animations/          #   9 mouth overlays (agiz1..9) + letter_map.json
└── examples/
    ├── run_lipsync.py             # minimal text-timed run
    └── sample_script.txt
```

## Requirements

- Python 3.10+
- `pip install Pillow`  (GIF/plate compositing — the only hard dep)
- **Audio-timed runs only:** `pip install faster-whisper` + an `ffmpeg` binary on PATH
  (for transcription + silence detection). Text-timed runs need neither.

## Quick start (text-timed)

```bash
pip install Pillow
python examples/run_lipsync.py
```

GIFs + `manifest.json` + `TimeTable.md/.pdf` appear in `examples/out/`.
`TimeTable.pdf` needs `pip install fpdf2`; without it the `.md` is still written.

## Calling the engine directly

```python
import sys; sys.path.insert(0, "engine")
from tools.character.syllable_lipsync import SyllableLipsync, write_timetable

tool = SyllableLipsync()
res = tool.execute({
    "script_path": "myscript.txt",
    "character_dir": "character",      # poses at top level, mouths in "Mouth Animations"/
    "output_dir": "out",
    # optional: "default_pose": "naturel",
    #           "pose_aliases": {"Natural": "naturel", "Hurray": "huray"},
})
assert res.success, res.error
write_timetable("out/manifest.json")   # -> TimeTable.md + .pdf
```

## Script grammar (in the .txt)

- `Guven (pose):text` — one spoken beat in that pose (colon optional).
- `Guven (pose):` — pose-only static beat (no speech).
- `Sahne 1`, `Sahne 2` … — numeric scene markers (fill the TimeTable "Sahne" column).
- `Intro` / `Outro` / `Giris` / `Kapanis` — named scene markers.
- Leading `(...)` line = stage direction (no GIF). Inline `(...)` = SFX note, stripped
  from speech. Unknown pose names fuzzy-match the closest PNG stem.

## Audio-timed runs (sync to a recording)

Text timing is self-paced. To sync to a real recording you pass `line_timings` —
per-line word spans on the audio's clock — and the engine fits the syllables to them:

```python
res = tool.execute({
    "script_path": ..., "character_dir": "character", "output_dir": "out",
    "line_names": {2: "G1-1", 3: "G1-2"},                     # 1-based entry index -> GIF name
    "line_timings": {                                          # entry index -> spans
        3: {"words": [{"start": 0.42, "end": 0.64}, ...], "source": "voice.m4a"},
    },
})
```

Get the word spans from `faster-whisper` (model `small`, `language="tr"`,
`word_timestamps=True`). **Pitfall:** Whisper stretches the first word after a pause
back into the silence — correct each GIF-start onset with
`ffmpeg -af silencedetect=noise=-35dB:d=0.3` (use the `silence_end` as the true onset).
When ASR splits/merges a word so its span count != the script line's word count, the
line falls back to text timing — merge/split the spans so the counts match.
The full recipe, with every deviation handled, is in `agent/lipsync-animator.md`.

## Standing conventions (baked into the agent)

- GIFs named `G<char#>-<seq>` in script order (Guven1 -> G1-1, G1-2, …; Guven2 -> G2-1).
- Always emit `TimeTable.md` **and** `TimeTable.pdf` (Sahne column) after a run.
- Verify before declaring done: 0 ms drift (frame delays sum == manifest duration_ms)
  and no cross-frame pixel change outside the mouth box `[150,170,200,210]`.

The neutral pose is `naturel.png`; mouths heal from it (baked mouth removed, animated
mouth composited over the `mouth_region`). Edit `character/Mouth Animations/letter_map.json`
to retune which letter maps to which mouth.

> Note: character/mascot sprite images are not included in this repository for privacy reasons. Add your own sprites with the same file names to run it.
