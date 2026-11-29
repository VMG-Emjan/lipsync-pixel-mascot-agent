# Syllable Lip-Sync GIF Usage for OpenMontage

> Sources: OpenMontage `tools/character/syllable_lipsync.py` implementation; concept
> parallels Adobe Animate's Auto Lip-Sync (phoneme→viseme keyframing), but driven by
> **text syllables** instead of audio analysis. Fully local, deterministic, $0.

## Quick Reference Card

```
TOOL:             syllable_lipsync (capability: character_animation)
INPUT:            dialogue .txt script + pose PNG folder + mouth PNG folder
OUTPUT:           one transparent animated GIF per script line + manifest.json
MAPPING:          <mouths_dir>/letter_map.json  (created on first run — EDIT THIS)
TIMING:           140ms per syllable default; punctuation inserts rest-mouth pauses
KEY RULE:         mouth PNGs must share the pose canvas and be pre-positioned
KNOWN-GOOD SET:   %USERPROFILE%/Desktop/UnshapedContents/Guven (+ Mouth Animations)
```

## When to Use

- Turning a written dialogue/scene script into per-line **talking-character GIFs** for
  editing over separately recorded voice tracks
- Pixel-art or flat characters with a **swap-mouth** rig (fixed mouth position)
- No per-line audio timing exists yet — text is the only timing source

**NOT for:** audio-accurate phoneme sync (use `lip_sync` on video), moving-head
characters, or one-off pose GIFs (just use the pose PNG).

## How It Works

1. Parses the script line grammar (all forms supported):
   - `Sahne1` / `Sahne 1` — scene marker; named markers `Outro` / `Intro` /
     `Giris` / `Kapanis` on their own line also work. Sets `scene_label` on
     following lines → the TimeTable's Sahne column
   - `Guven1 Point1: dialogue` — speaker + pose + speech (speaker needs digits)
   - `Guven(huzurlu): dialogue` — pose in parentheses; speaker digits optional
   - `Guven (huzurlu)dialogue` / `Guven (huzurlu) dialogue` — colon optional
   - `Guven1 death stare` / `Guven(naturel2)` — pose-only beat (no dialogue, 1 frame)
   - `(Guven pc basinda) anything` — line starting with `(...)` = stage
     direction: no GIF, recorded in manifest `script_notes`
   - inline `(karin gurultusu sesi)` inside dialogue = SFX note — stripped
     from speech, kept in the line's `notes`
   - bare line — default speaker/pose dialogue; force to note via
     `note_lines=[index]` input when the recording proves it unspoken
   Pose names fuzzy-match PNG stems (`Hurray` → `huray.png`, `death stare` →
   `deathstare.png`); for hints fuzzy can't reach, pass
   `pose_aliases={"PC Dusunen": "desktop", "PointMirrored": "point2"}`.
2. Splits words into **Turkish syllables** (V-CV / VC-CV rules). Stretched screams
   (`MANYAAAAAAAK` → man-ya-a-a-a-…-ak) hold the mouth naturally.
3. Picks a mouth per syllable: **first letter** if mapped, else **first vowel**,
   else the `no_vowel` mouth. ALL-CAPS words remap through the `shout` table
   (small mouths → big open mouths).
4. Composites: erases the pose's baked-in mouth with a "mouthless plate" cut from
   the neutral pose, then alpha-pastes the chosen mouth overlay. Poses and mouths
   must share one canvas; the mouth region is auto-derived from overlay bboxes.
5. Writes one GIF per line (`s<scene>_<nn>_<speaker>_<pose>.gif`, transparent
   background, loops forever) plus `manifest.json` with per-line syllables, mouth
   choices, durations, and warnings.

## Running It

```python
from tools.tool_registry import registry
registry.discover()
result = registry.get("syllable_lipsync").execute({
    "script_path": r"C:\path\to\script.txt",
    "character_dir": r"%USERPROFILE%\Desktop\UnshapedContents\Guven",
    # optional: mouths_dir, output_dir, syllable_ms, scale, default_pose
})
```

Default output: `<character_dir>/LipSync/<script stem>/`.

## Tuning the Mouth Mapping

`<mouths_dir>/letter_map.json` is the artist-facing control surface. Guven set
(default): `a/ı/i → agiz1`, `e → agiz2`, `o/u/ö/ü → agiz3`, `m/b/p → agiz8` (closed
lips), `f/v → agiz7` (teeth on lip), rest `agiz9`; shouting remaps `agiz1/2/4 → agiz5`
and `agiz3 → agiz6` (big open). `agiz4` is unmapped by default — assign it to any
letter you want a distinct shape for. Edit the JSON and re-run; the file on disk
always wins over built-in defaults.

## Timing Cheatsheet

| Event | Default | Note |
|---|---|---|
| syllable | 140ms | `syllable_ms` input; ~7 syllables/sec energetic speech |
| comma / `;` | 200ms rest | |
| `.` `!` `?` | 280ms rest | |
| `…` / `...` | 380ms rest | |
| line end | 400ms rest hold | |
| pose-only beat | 800ms single frame | |

Per-line total duration is in the manifest — compare against the recorded WAV and
adjust `syllable_ms` if lines run long/short overall.

## Verification (always do this)

1. Open 2–3 GIFs — mouth must sit on the face exactly like the authored poses
   (compare with the pose PNG; big shout mouths intentionally cover the chin).
2. Check `manifest.json` `warnings` — pose fallbacks and missing mouths land there.
3. Spot-check syllables of one shouted word and one normal word in the manifest.

## Audio-Accurate Timing (Adobe Auto Lip-Sync parity)

When per-speaker voice recordings exist (e.g. `Guven1.wav` containing all of
Guven1's lines in script order):

1. Transcribe each WAV with the `transcriber` tool (`model_size="small"`,
   `language="tr"`) — it returns `word_timestamps` with start/end seconds.
2. Split the flat word list into utterances with `group_utterances(words, gap_s=0.6)`
   (silence-based). Verify the utterance count matches that speaker's dialogue
   line count; tune `gap_s` or merge/split groups using anchor words if not.
3. Per line, build word timings with `align_words_to_script(script_words, asr_words)`
   (exact ASR boundaries when word counts match, syllable-weighted redistribution
   when the ASR merged/split words).
4. Pass `line_timings={line_index: {"words": [...], "source": "Guven1.wav"}}` to
   `syllable_lipsync`. Timed GIFs start exactly at the first word's onset; the
   manifest records `audio_start_s` — the timecode where the editor should place
   the GIF on the audio track.

Custom output names: pass `line_names={line_index: "G1-1"}` (no extension).

## Mascot Standing Conventions

These are the user's chosen defaults — apply them unless told otherwise
(full agent contract: `.claude/agents/lipsync-animator.md`):

1. Names: `G<character#>-<seq>` per-character running counter in script order
   (pose-only beats count; speakerless lines belong to Guven1).
2. Output: `<project folder>\AnimatedGIFS\` next to the script and WAVs.
3. After every audio-timed run, generate `TimeTable.md` **and `TimeTable.pdf`**
   in the project folder via `write_timetable(manifest_path, notes=[...])`
   (exported by the tool module; PDF needs `pip install fpdf2` once): GIF /
   **sahne** (from scene markers; "1" if the script has none) / audio file /
   start / end / duration / pose / line, plus placement notes for
   static beats and any script-vs-recording mismatch decisions.

## Limitations

- One character folder per run; run per-character for multi-character scripts.
- Mouth region must be static across poses (true for the Guven set).
- ASR on shouted/stretched words ("MANYAAAAAAAK") may merge words — the
  syllable-weighted fallback in `align_words_to_script` absorbs this.
