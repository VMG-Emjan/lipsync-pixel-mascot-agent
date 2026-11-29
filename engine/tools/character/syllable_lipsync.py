"""Syllable-driven lip-sync GIF generator for static pixel-art characters.

Reads a dialogue script (plain text), splits each spoken line into Turkish
syllables, maps each syllable to a mouth-shape PNG (a viseme), composites the
mouth onto the character pose named by the script line, and writes one
animated GIF per line plus a manifest.

This is the text-driven cousin of Adobe Animate's audio-driven Auto Lip-Sync:
same goal (automatic viseme keyframing over mouth poses), different input
signal (text syllables instead of audio phonemes). Fully local, deterministic,
zero cost.

Asset contract:
- Character poses and mouth overlays share one canvas size; every mouth PNG is
  pre-positioned on that canvas, so compositing is an alpha paste at origin.
- Poses may carry a baked-in mouth. Before stamping a new mouth, the tool
  erases the mouth region with a "mouthless plate" cut from a neutral pose
  (baked mouth colours replaced by the dominant skin colour), so any baked
  mouth — small, wide, or offset — is covered regardless of which overlay
  lands on top.

Script line grammar (one line per beat):
    Sahne1                     -> scene marker
    Guven1 Point1: dialogue    -> speaker + pose + spoken text
    Guven1: dialogue           -> speaker, default pose
    Guven1 death stare         -> pose change only (no speech; pose kept as-is)
    bare dialogue              -> default speaker/pose
"""

from __future__ import annotations

import difflib
import json
import re
import time
from pathlib import Path
from typing import Any

from tools.base_tool import (
    BaseTool,
    Determinism,
    ExecutionMode,
    ResourceProfile,
    ToolResult,
    ToolRuntime,
    ToolStability,
    ToolTier,
)


VOWELS = set("aeıioöuüâîû")

# Default letter -> mouth mapping, tuned for the UnshapedContents/Guven set.
# Written to <mouths_dir>/letter_map.json on first run so the artist can edit
# it; the JSON on disk always wins afterwards.
DEFAULT_MAPPING: dict[str, Any] = {
    "_readme": [
        "letters: first letter of a syllable -> mouth PNG stem. If the first",
        "letter is not listed, the syllable's first vowel is looked up instead.",
        "shout: mouth -> louder mouth, applied when a word is ALL CAPS.",
        "rest: mouth used for pauses, punctuation and line ends.",
        "no_vowel: mouth for vowel-less words like 'hmm'.",
    ],
    "letters": {
        "a": "agiz1", "ı": "agiz1", "i": "agiz1",
        "e": "agiz2",
        "o": "agiz3", "u": "agiz3", "ö": "agiz3", "ü": "agiz3",
        "m": "agiz8", "b": "agiz8", "p": "agiz8",
        "f": "agiz7", "v": "agiz7",
    },
    "shout": {"agiz1": "agiz5", "agiz2": "agiz5", "agiz3": "agiz6", "agiz4": "agiz5"},
    "rest": "agiz9",
    "no_vowel": "agiz8",
}

DEFAULT_TIMING = {
    "syllable_ms": 140,
    "lead_in_ms": 120,
    "comma_ms": 200,
    "punct_ms": 280,
    "ellipsis_ms": 380,
    "end_hold_ms": 400,
    "pose_only_hold_ms": 800,
}

_TOKEN_RE = re.compile(r"(?P<word>[^\W\d_]+)|(?P<punct>[.,!?…;:]+)", re.UNICODE)
_SCENE_RE = re.compile(r"^sahne\s*(\d+)\s*$", re.IGNORECASE)
# named scene markers on their own line: Outro / Intro / Giris / Kapanis
_SCENE_NAME_RE = re.compile(r"^(intro|outro|giri[sş]|kapan[ıi][sş])$", re.IGNORECASE)
_SPEAKER_RE = re.compile(r"^[^\W\d_]+\d+$", re.UNICODE)
# "Guven(huray2)" / "Guven1(death stare)" / "Guven (huzurlu)text" / "Guven(Point): text"
# — pose in parentheses, digits optional, colon optional, trailing dialogue optional
_SPEAKER_POSE_RE = re.compile(
    r"^(?P<sp>[^\W\d_]+\d*)\s*\(\s*(?P<pose>[^)]+?)\s*\)\s*:?\s*(?P<text>.*)$",
    re.UNICODE,
)
_INLINE_NOTE_RE = re.compile(r"\s*\(([^)]*)\)")


def _tr_lower(text: str) -> str:
    """Lowercase with Turkish dotted/dotless I handling."""
    return text.replace("İ", "i").replace("I", "ı").lower()


def _norm_key(name: str) -> str:
    return "".join(c for c in _tr_lower(name) if c.isalnum())


def syllabify(word: str) -> list[str]:
    """Split a lowercase word into Turkish syllables.

    Standard rule: a single consonant between vowels starts the next syllable
    (V-CV); of several consonants, all but the last stay left (VC-CV, VCC-CV).
    Adjacent vowels split (sa-at) — which makes stretched screams like
    'yaaaak' come out as ya-a-a-ak, each held vowel getting its own frame.
    """
    letters = list(word)
    vowel_idx = [i for i, c in enumerate(letters) if c in VOWELS]
    if not vowel_idx:
        return ["".join(letters)] if letters else []
    bounds = [0]
    for a, b in zip(vowel_idx, vowel_idx[1:]):
        gap = b - a - 1
        bounds.append(a + 1 + max(0, gap - 1))
    bounds.append(len(letters))
    return ["".join(letters[s:e]) for s, e in zip(bounds, bounds[1:])]


def _pick_mouth(syllable: str, shouting: bool, mapping: dict[str, Any]) -> str:
    letters_map = mapping.get("letters", {})
    mouth = letters_map.get(syllable[0])
    if mouth is None:
        for ch in syllable:
            if ch in VOWELS:
                mouth = letters_map.get(ch)
                break
    if mouth is None:
        mouth = mapping.get("no_vowel", mapping.get("rest", ""))
    if shouting:
        mouth = mapping.get("shout", {}).get(mouth, mouth)
    return mouth


def _is_vowel_hold(prev_syl: str | None, syl: str) -> bool:
    """True when `syl` just continues the previous syllable's stretched vowel
    (ya-a-a-ak) — the mouth should stay held instead of re-articulating."""
    if not prev_syl:
        return False
    prev_vowels = [c for c in prev_syl if c in VOWELS]
    return bool(prev_vowels) and syl[0] in VOWELS and syl[0] == prev_vowels[-1]


def _plan_frames(
    text: str, mapping: dict[str, Any], timing: dict[str, int]
) -> tuple[list[tuple[str, int]], list[dict[str, Any]]]:
    """Turn one dialogue line into [(mouth_stem, duration_ms)] + a syllable log."""
    rest = mapping["rest"]
    frames: list[tuple[str, int]] = [(rest, timing["lead_in_ms"])]
    log: list[dict[str, Any]] = []
    prev_syl: str | None = None
    for match in _TOKEN_RE.finditer(text):
        if match.lastgroup == "word":
            raw = match.group("word")
            shouting = raw.isupper() and len(raw) > 1
            for syl in syllabify(_tr_lower(raw)):
                mouth = _pick_mouth(syl, shouting, mapping)
                dur = timing["syllable_ms"]
                if (
                    frames[-1][0] == mouth
                    and mouth != rest
                    and not _is_vowel_hold(prev_syl, syl)
                ):
                    frames.append((rest, 40))
                    dur -= 40
                frames.append((mouth, dur))
                log.append({"syllable": syl, "mouth": mouth, "shout": shouting})
                prev_syl = syl
        else:
            p = match.group("punct")
            if "…" in p or p.count(".") >= 2:
                dur = timing["ellipsis_ms"]
            elif any(c in p for c in ".!?"):
                dur = timing["punct_ms"]
            else:
                dur = timing["comma_ms"]
            frames.append((rest, dur))
    frames.append((rest, timing["end_hold_ms"]))
    merged: list[tuple[str, int]] = []
    for mouth, dur in frames:
        if merged and merged[-1][0] == mouth:
            merged[-1] = (mouth, merged[-1][1] + dur)
        else:
            merged.append((mouth, dur))
    return merged, log


def group_utterances(words: list[dict[str, Any]], gap_s: float = 0.6) -> list[list[dict[str, Any]]]:
    """Split a flat ASR word list into utterance groups at silence gaps."""
    groups: list[list[dict[str, Any]]] = []
    for w in words:
        if groups and w["start"] - groups[-1][-1]["end"] < gap_s:
            groups[-1].append(w)
        else:
            groups.append([w])
    return groups


def align_words_to_script(script_words: list[str], asr_words: list[dict[str, Any]]) -> list[dict[str, float]]:
    """Return one {start, end} per script word from an utterance's ASR words.

    If counts match, ASR boundaries are used directly. Otherwise the utterance
    span is redistributed across script words proportional to syllable count —
    ASR merges/splits ("Baldur's Gate" vs "baldursgate") then cost only
    intra-word precision, not line timing.
    """
    if len(asr_words) == len(script_words):
        return [{"start": w["start"], "end": w["end"]} for w in asr_words]
    start, end = asr_words[0]["start"], asr_words[-1]["end"]
    weights = [max(1, len(syllabify(_tr_lower(w)))) for w in script_words]
    total = sum(weights)
    out = []
    t = start
    for wgt in weights:
        step = (end - start) * wgt / total
        out.append({"start": t, "end": t + step})
        t += step
    return out


def _plan_frames_timed(
    text: str,
    word_times: list[dict[str, float]],
    mapping: dict[str, Any],
    timing: dict[str, int],
) -> tuple[list[tuple[str, int]], list[dict[str, Any]], float]:
    """Frame plan driven by real word timings (seconds, absolute in the audio).

    The GIF timeline starts exactly at the first word's onset; the returned
    origin (seconds) is where the GIF should be placed on the audio track.
    Boundaries are quantised cumulatively so rounding never drifts.
    """
    rest = mapping["rest"]
    words = [m.group("word") for m in _TOKEN_RE.finditer(text) if m.lastgroup == "word"]
    if len(words) != len(word_times):
        raise ValueError(
            f"line has {len(words)} script words but {len(word_times)} timed words"
        )
    events: list[tuple[str, float, float]] = []
    log: list[dict[str, Any]] = []
    prev_syl: str | None = None
    for k, raw in enumerate(words):
        shouting = raw.isupper() and len(raw) > 1
        sylls = syllabify(_tr_lower(raw))
        w0, w1 = word_times[k]["start"], word_times[k]["end"]
        per = (w1 - w0) / len(sylls)
        for j, syl in enumerate(sylls):
            mouth = _pick_mouth(syl, shouting, mapping)
            s0, s1 = w0 + j * per, w0 + (j + 1) * per
            if (
                events
                and events[-1][0] == mouth
                and mouth != rest
                and not _is_vowel_hold(prev_syl, syl)
            ):
                flap = min(0.06, (s1 - s0) * 0.3)
                events.append((rest, s0, s0 + flap))
                s0 += flap
            events.append((mouth, s0, s1))
            log.append({"syllable": syl, "mouth": mouth, "shout": shouting,
                        "start_s": round(s0, 3)})
            prev_syl = syl
        if k + 1 < len(words):
            gap0, gap1 = w1, word_times[k + 1]["start"]
            if gap1 - gap0 >= 0.06:
                events.append((rest, gap0, gap1))
            elif gap1 > gap0:
                events[-1] = (events[-1][0], events[-1][1], gap1)
    origin = events[0][1]
    frames: list[tuple[str, int]] = []
    t_prev = 0
    for mouth, _, e in events:
        end_ms = round((e - origin) * 1000)
        dur = end_ms - t_prev
        if dur < 20 and frames:
            frames[-1] = (frames[-1][0], frames[-1][1] + dur)
        else:
            frames.append((mouth, max(dur, 20)))
        t_prev = end_ms
    frames.append((rest, timing["end_hold_ms"]))
    merged: list[tuple[str, int]] = []
    for mouth, dur in frames:
        if merged and merged[-1][0] == mouth:
            merged[-1] = (mouth, merged[-1][1] + dur)
        else:
            merged.append((mouth, dur))
    return merged, log, origin


def _parse_script(text: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    scene = 0
    scene_label = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        m = _SCENE_RE.match(line)
        if m:
            scene = int(m.group(1))
            scene_label = str(scene)
            continue
        if _SCENE_NAME_RE.match(line):
            scene_label = line
            continue
        speaker = None
        pose_hint = None
        notes: list[str] = []
        if line.startswith("("):
            # leading parenthetical = stage direction, not speech
            entries.append(
                {
                    "scene": scene,
                    "scene_label": scene_label,
                    "speaker": None,
                    "pose_hint": None,
                    "text": "",
                    "kind": "note",
                    "notes": [line],
                    "raw": raw.rstrip(),
                }
            )
            continue
        paren = _SPEAKER_POSE_RE.match(line)
        if paren:
            speaker = paren.group("sp")
            pose_hint = paren.group("pose")
            dialogue = paren.group("text").strip()
        else:
            dialogue = line
            left, sep, right = line.partition(":")
            tokens = left.split()
            if sep and tokens and _SPEAKER_RE.match(tokens[0]):
                speaker = tokens[0]
                pose_hint = " ".join(tokens[1:]) or None
                dialogue = right.strip()
            elif not sep and tokens and _SPEAKER_RE.match(tokens[0]):
                speaker = tokens[0]
                pose_hint = " ".join(tokens[1:]) or None
                dialogue = ""
        if dialogue and "(" in dialogue:
            # inline parentheticals are SFX/stage notes, not speech
            notes.extend(s.strip() for s in _INLINE_NOTE_RE.findall(dialogue) if s.strip())
            dialogue = _INLINE_NOTE_RE.sub("", dialogue).strip()
        kind = "dialogue" if dialogue else "pose_only"
        entries.append(
            {
                "scene": scene,
                "scene_label": scene_label,
                "speaker": speaker,
                "pose_hint": pose_hint,
                "text": dialogue,
                "kind": kind,
                "notes": notes,
                "raw": raw.rstrip(),
            }
        )
    return entries


class _Compositor:
    """Loads pose/mouth assets and produces composited RGBA frames."""

    def __init__(
        self,
        character_dir: Path,
        mouths_dir: Path,
        neutral_pose: str | None,
        mouth_region: tuple[int, int, int, int] | None,
        warnings: list[str],
        pose_aliases: dict[str, str] | None = None,
    ) -> None:
        from PIL import Image

        self._Image = Image
        self.warnings = warnings
        self.aliases = {_norm_key(k): v for k, v in (pose_aliases or {}).items()}
        self.poses = {p.stem: p for p in sorted(character_dir.glob("*.png"))}
        if not self.poses:
            raise ValueError(f"No pose PNGs found in {character_dir}")
        self.mouths = {
            p.stem: Image.open(p).convert("RGBA")
            for p in sorted(mouths_dir.glob("*.png"))
        }
        if not self.mouths:
            raise ValueError(f"No mouth PNGs found in {mouths_dir}")

        sizes = {im.size for im in self.mouths.values()}
        if len(sizes) > 1:
            warnings.append(f"Mouth overlays have mixed canvas sizes: {sizes}")
        self.canvas = next(iter(sizes))

        if neutral_pose and neutral_pose in self.poses:
            self.neutral = neutral_pose
        else:
            naturels = [s for s in self.poses if _norm_key(s).startswith(("naturel", "neutral"))]
            self.neutral = sorted(naturels)[0] if naturels else sorted(self.poses)[0]

        if mouth_region:
            self.region = tuple(mouth_region)
        else:
            box = None
            for im in self.mouths.values():
                b = im.getchannel("A").getbbox()
                if b:
                    box = b if box is None else (
                        min(box[0], b[0]), min(box[1], b[1]),
                        max(box[2], b[2]), max(box[3], b[3]),
                    )
            if box is None:
                raise ValueError("Mouth overlays are fully transparent")
            self.region = box

        self.plate = self._build_plate()
        self._base_cache: dict[str, Any] = {}
        self._frame_cache: dict[tuple[str, str], Any] = {}

    def _colors(self, im) -> set[tuple[int, int, int, int]]:
        data = im.get_flattened_data() if hasattr(im, "get_flattened_data") else im.getdata()
        return {c for c in data if c[3] > 0}

    def _build_plate(self):
        """Mouth-region crop of the neutral pose with its baked mouth healed away.

        Erase candidates are the colours used by the mouth overlays (plus pure
        black), MINUS every colour found in the rows just above the region —
        that strip is face context (skin, highlights, outlines) that mouth art
        never occupies, which keeps skin tones out of the erase set even though
        big overlays repaint chin skin. Erased pixels heal from the nearest
        surviving pixel above in the same column, so skin continues downward
        and scarf/jacket pixels in the region are left untouched.
        """
        neutral = self._Image.open(self.poses[self.neutral]).convert("RGBA")
        if neutral.size != self.canvas:
            self.warnings.append(
                f"Neutral pose {self.neutral} size {neutral.size} != mouth canvas {self.canvas}"
            )
        x0, y0, x1, y1 = self.region
        plate = neutral.crop(self.region)
        overlay_colors: set[tuple[int, int, int, int]] = set()
        for im in self.mouths.values():
            overlay_colors |= self._colors(im)
        context = neutral.crop((x0, max(0, y0 - 3), x1, y0))
        protected = self._colors(context)
        erase = (overlay_colors | {(0, 0, 0, 255)}) - protected

        px = plate.load()
        npx = neutral.load()
        w, h = plate.size
        for x in range(w):
            last = None
            for yy in range(y0 - 1, max(-1, y0 - 6), -1):
                c = npx[x0 + x, yy]
                if c[3] > 0 and c not in erase:
                    last = c
                    break
            for y in range(h):
                c = px[x, y]
                if c in erase:
                    if last is not None:
                        px[x, y] = last
                elif c[3] > 0:
                    last = c
        for x in range(w):  # columns with nothing usable above heal from below
            last = None
            for y in range(h - 1, -1, -1):
                c = px[x, y]
                if c in erase and last is not None:
                    px[x, y] = last
                elif c[3] > 0 and c not in erase:
                    last = c
        return plate

    def resolve_pose(self, name: str | None, default: str) -> tuple[str, str]:
        """Return (pose_stem, how_it_matched)."""
        if not name:
            return default, "default"
        norm_map = {_norm_key(s): s for s in self.poses}
        key = _norm_key(name)
        if key in self.aliases:
            tkey = _norm_key(self.aliases[key])
            if tkey in norm_map:
                return norm_map[tkey], f"alias({name})"
            self.warnings.append(
                f"pose_aliases target '{self.aliases[key]}' for '{name}' not found; resolving normally"
            )
        if key in norm_map:
            return norm_map[key], "exact"
        close = difflib.get_close_matches(key, list(norm_map), n=1, cutoff=0.6)
        if close:
            return norm_map[close[0]], f"fuzzy({name})"
        starts = [s for k, s in sorted(norm_map.items()) if k.startswith(key) or key.startswith(k)]
        if starts:
            return starts[0], f"prefix({name})"
        self.warnings.append(f"Pose '{name}' not found; using default '{default}'")
        return default, "fallback"

    def base(self, pose_stem: str):
        if pose_stem not in self._base_cache:
            im = self._Image.open(self.poses[pose_stem]).convert("RGBA")
            if im.size == self.canvas:
                im.paste(self.plate, (self.region[0], self.region[1]))
            else:
                self.warnings.append(
                    f"Pose {pose_stem} size {im.size} != mouth canvas {self.canvas}; mouth not replaced"
                )
            self._base_cache[pose_stem] = im
        return self._base_cache[pose_stem]

    def raw_pose(self, pose_stem: str):
        """Pose as authored, baked mouth untouched (for pose-only beats)."""
        return self._Image.open(self.poses[pose_stem]).convert("RGBA")

    def frame(self, pose_stem: str, mouth_stem: str):
        key = (pose_stem, mouth_stem)
        if key not in self._frame_cache:
            if mouth_stem not in self.mouths:
                self.warnings.append(f"Mouth '{mouth_stem}' missing; using first available")
                mouth_stem = sorted(self.mouths)[0]
            im = self.base(pose_stem).copy()
            im.alpha_composite(self.mouths[mouth_stem])
            self._frame_cache[key] = im
        return self._frame_cache[key]


def _quantize_centiseconds(durations: list[int]) -> list[int]:
    """GIF stores frame delays in 10ms units; round with error carry so the
    total stays within one unit of the intended timeline instead of drifting."""
    out: list[int] = []
    err = 0.0
    for d in durations:
        q = max(10, int(round((d + err) / 10.0)) * 10)
        err += d - q
        out.append(q)
    return out


def _save_gif(frames: list, durations: list[int], path: Path, scale: int, loop: int) -> None:
    from PIL import Image

    durations = _quantize_centiseconds(durations)
    if scale != 1:
        frames = [
            f.resize((f.width * scale, f.height * scale), Image.NEAREST) for f in frames
        ]
    colors: set[tuple[int, int, int, int]] = set()
    for f in frames:
        data = f.get_flattened_data() if hasattr(f, "get_flattened_data") else f.getdata()
        colors.update(c for c in data if c[3] > 0)
    opaque = sorted({c[:3] for c in colors})
    if len(opaque) > 255:
        raise ValueError(f"Too many colours for a paletted GIF: {len(opaque)}")
    palette = [(255, 0, 255)] + opaque  # index 0 reserved for transparency
    flat = [v for rgb in palette for v in rgb]
    flat += [0] * (768 - len(flat))
    pal_img = Image.new("P", (1, 1))
    pal_img.putpalette(flat)

    out = []
    for f in frames:
        q = f.convert("RGB").quantize(palette=pal_img, dither=Image.Dither.NONE)
        mask = f.getchannel("A").point(lambda a: 255 if a == 0 else 0)
        q.paste(0, mask=mask)
        out.append(q)
    path.parent.mkdir(parents=True, exist_ok=True)
    out[0].save(
        path,
        save_all=True,
        append_images=out[1:],
        duration=durations,
        loop=loop,
        transparency=0,
        disposal=2,
        optimize=False,
    )


def write_timetable(
    manifest_path: str | Path,
    notes: list[str] | None = None,
    output_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Emit TimeTable.md AND TimeTable.pdf from a run manifest (Guven convention).

    output_dir defaults to the project folder (parent of the manifest's
    AnimatedGIFS directory). The PDF needs fpdf2 (`pip install fpdf2`) and uses
    Windows Arial for Turkish glyphs; if that fails the .md is still written
    and the problem lands in the returned "warnings".
    """
    import datetime

    manifest_path = Path(manifest_path)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    out_dir = Path(output_dir) if output_dir else manifest_path.parent.parent
    notes = notes or []

    def ts(sec: float) -> str:
        m = int(sec // 60)
        return f"{m}:{sec - m * 60:05.2f}"

    script = Path(str(manifest.get("script", "script"))).stem
    today = datetime.date.today().isoformat()
    rows: list[tuple[str, ...]] = []
    for line in manifest["lines"]:
        name = Path(line["gif"]).name
        # scripts without Sahne markers count as one scene
        sahne = line.get("scene_label") or (str(line["scene"]) if line.get("scene") else "1")
        if line.get("timing_mode") == "audio" and line.get("audio_start_s") is not None:
            s = line["audio_start_s"]
            d = line["duration_ms"] / 1000
            rows.append((name, sahne, line.get("audio_source") or "?", ts(s), ts(s + d),
                         f"{d:.2f}s", line["pose"], line["text"]))
        else:
            rows.append((name, sahne, "-", "free", "free", f"{line['duration_ms']/1000:.2f}s",
                         line["pose"], line["text"] or "(pose beat, no speech)"))

    md = [
        f"# {script} - GIF Time Table",
        "",
        f"Generated: {today} from `AnimatedGIFS/{manifest_path.name}`.",
        "",
        "**How to place:** drop each GIF so its FIRST FRAME lands at `Start` on its audio",
        "file's clock. Each GIF ends with a closed-mouth hold after the last word",
        "(already inside `Duration`).",
        "",
        "| GIF | Sahne | Audio file | Start | End | Duration | Pose | Line |",
        "|-----|-------|------------|-------|-----|----------|------|------|",
    ] + ["| " + " | ".join(r) + " |" for r in rows]
    if notes:
        md += ["", "Notes:"] + [f"- {n}" for n in notes]
    md += ["", f"Machine-readable twin: `AnimatedGIFS/{manifest_path.name}`. PDF copy: `TimeTable.pdf`."]
    md_path = out_dir / "TimeTable.md"
    md_path.write_text("\n".join(md) + "\n", encoding="utf-8")

    written: dict[str, Any] = {"md": str(md_path), "warnings": []}
    try:
        from fpdf import FPDF

        fonts = Path("C:/Windows/Fonts")
        pdf = FPDF(orientation="landscape", format="A4")
        pdf.set_auto_page_break(auto=True, margin=12)
        pdf.add_page()
        pdf.add_font("ArialTR", "", str(fonts / "arial.ttf"))
        pdf.add_font("ArialTR", "B", str(fonts / "arialbd.ttf"))
        pdf.set_font("ArialTR", "B", 16)
        pdf.cell(0, 10, f"{script} - GIF Time Table", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("ArialTR", "", 9)
        pdf.cell(
            0, 6,
            f"Generated {today} from {manifest_path.name} | place each GIF's first frame "
            "at Start on its audio file's clock; Duration already includes the end hold.",
            new_x="LMARGIN", new_y="NEXT",
        )
        pdf.ln(3)
        with pdf.table(col_widths=(24, 14, 32, 16, 16, 18, 28, 112), line_height=5.5) as table:
            head = table.row()
            for h in ("GIF", "Sahne", "Audio file", "Start", "End", "Duration", "Pose", "Line"):
                head.cell(h)
            for r in rows:
                row = table.row()
                for c in r:
                    row.cell(c)
        if notes:
            pdf.ln(4)
            pdf.set_font("ArialTR", "B", 10)
            pdf.cell(0, 6, "Notes", new_x="LMARGIN", new_y="NEXT")
            pdf.set_font("ArialTR", "", 9)
            for n in notes:
                pdf.multi_cell(0, 5, f"- {n}", new_x="LMARGIN", new_y="NEXT")
        pdf_path = out_dir / "TimeTable.pdf"
        pdf.output(str(pdf_path))
        written["pdf"] = str(pdf_path)
    except Exception as exc:  # PDF is best-effort; the .md is already on disk
        written["warnings"].append(f"PDF skipped: {type(exc).__name__}: {exc}")
    return written


class SyllableLipsync(BaseTool):
    name = "syllable_lipsync"
    version = "1.0.0"
    tier = ToolTier.GENERATE
    capability = "character_animation"
    provider = "openmontage"
    stability = ToolStability.BETA
    execution_mode = ExecutionMode.SYNC
    determinism = Determinism.DETERMINISTIC
    runtime = ToolRuntime.LOCAL

    dependencies = ["python:PIL"]
    install_instructions = "pip install Pillow"

    agent_skills: list[str] = []

    capabilities = [
        "lip_sync_gif",
        "syllable_viseme_mapping",
        "turkish_syllabification",
        "script_to_character_animation",
    ]

    best_for = [
        "Turning a dialogue script into per-line talking-character GIFs",
        "Pixel-art characters with a fixed-position mouth overlay set",
        "Text-driven lip flap when no per-line audio timing exists",
    ]
    not_good_for = [
        "Audio-accurate phoneme sync (use audio timing or wav2lip-style tools)",
        "Characters whose mouth position moves between poses",
    ]

    supports = {
        "languages": "Turkish syllable rules; behaves reasonably on other Latin-script text",
        "output": "animated GIF per script line + manifest.json",
        "transparency": True,
    }

    side_effects = [
        "writes GIFs and manifest.json to output_dir",
        "writes letter_map.json into mouths_dir on first run (editable mapping)",
    ]

    user_visible_verification = [
        "Open the generated GIFs and check the mouth flaps against the line text",
        "Review manifest.json for per-line syllables, mouth choices, and warnings",
    ]

    resource_profile = ResourceProfile(cpu_cores=1, ram_mb=256, disk_mb=50)

    input_schema = {
        "type": "object",
        "required": ["character_dir"],
        "properties": {
            "script_path": {
                "type": "string",
                "description": "Path to the dialogue .txt (one of script_path/text required)",
            },
            "text": {
                "type": "string",
                "description": "Raw dialogue text instead of script_path",
            },
            "character_dir": {
                "type": "string",
                "description": "Folder with pose PNGs (e.g. .../UnshapedContents/Guven)",
            },
            "mouths_dir": {
                "type": "string",
                "description": "Folder with mouth overlay PNGs (default: <character_dir>/Mouth Animations)",
            },
            "output_dir": {
                "type": "string",
                "description": "Where GIFs go (default: <character_dir>/LipSync/<script stem>)",
            },
            "mapping_path": {
                "type": "string",
                "description": "letter->mouth JSON (default: <mouths_dir>/letter_map.json, created on first run)",
            },
            "default_pose": {
                "type": "string",
                "description": "Pose stem for lines without a pose (default: naturel1-like)",
            },
            "neutral_pose": {
                "type": "string",
                "description": "Pose used to build the mouthless plate (default: naturel1-like)",
            },
            "mouth_region": {
                "type": "array",
                "items": {"type": "integer"},
                "description": "Override [x0,y0,x1,y1] mouth region (default: union of overlay bboxes)",
            },
            "syllable_ms": {"type": "integer", "description": "Duration per syllable (default 140)"},
            "scale": {"type": "integer", "description": "Integer nearest-neighbour upscale (default 1)"},
            "loop": {"type": "integer", "description": "GIF loop count, 0 = forever (default 0)"},
            "line_names": {
                "type": "object",
                "description": "Optional {line_index (1-based): file name without .gif}",
            },
            "pose_aliases": {
                "type": "object",
                "description": (
                    "Optional {script pose hint: pose PNG stem} for hints that don't "
                    "fuzzy-match any file (e.g. {'PC Dusunen': 'desktop', "
                    "'PointMirrored': 'point2'})"
                ),
            },
            "note_lines": {
                "type": "array",
                "items": {"type": "integer"},
                "description": (
                    "Optional 1-based entry indexes to treat as stage-direction notes "
                    "(no GIF). Notes still consume an index for line_names/line_timings."
                ),
            },
            "line_timings": {
                "type": "object",
                "description": (
                    "Optional {line_index: {words: [{start,end} seconds, one per script "
                    "word], source: label}}. Build via transcriber word timestamps + "
                    "group_utterances/align_words_to_script helpers. Timed GIFs start at "
                    "the first word onset (manifest audio_start_s)."
                ),
            },
        },
    }

    output_schema = {
        "type": "object",
        "properties": {
            "lines": {"type": "array"},
            "manifest_path": {"type": "string"},
            "mapping_path": {"type": "string"},
            "warnings": {"type": "array"},
        },
    }

    def execute(self, inputs: dict[str, Any]) -> ToolResult:
        start = time.time()
        try:
            character_dir = Path(inputs["character_dir"])
            if not character_dir.is_dir():
                return ToolResult(success=False, error=f"character_dir not found: {character_dir}")

            script_path = inputs.get("script_path")
            text = inputs.get("text")
            if script_path:
                script_file = Path(script_path)
                if not script_file.is_file():
                    return ToolResult(success=False, error=f"script not found: {script_file}")
                text = script_file.read_text(encoding="utf-8", errors="replace")
                stem = script_file.stem
            elif text:
                stem = "text"
            else:
                return ToolResult(success=False, error="Provide script_path or text")

            mouths_dir = Path(inputs.get("mouths_dir") or character_dir / "Mouth Animations")
            if not mouths_dir.is_dir():
                return ToolResult(success=False, error=f"mouths_dir not found: {mouths_dir}")
            output_dir = Path(inputs.get("output_dir") or character_dir / "LipSync" / stem)

            warnings: list[str] = []
            mapping_path = Path(inputs.get("mapping_path") or mouths_dir / "letter_map.json")
            if mapping_path.is_file():
                mapping = json.loads(mapping_path.read_text(encoding="utf-8"))
            else:
                mapping = DEFAULT_MAPPING
                mapping_path.write_text(
                    json.dumps(DEFAULT_MAPPING, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                warnings.append(f"Created default mapping at {mapping_path} — edit it to retune mouths")

            timing = dict(DEFAULT_TIMING)
            if inputs.get("syllable_ms"):
                timing["syllable_ms"] = int(inputs["syllable_ms"])
            scale = int(inputs.get("scale", 1))
            loop = int(inputs.get("loop", 0))

            comp = _Compositor(
                character_dir,
                mouths_dir,
                inputs.get("neutral_pose"),
                tuple(inputs["mouth_region"]) if inputs.get("mouth_region") else None,
                warnings,
                pose_aliases={
                    str(k): str(v) for k, v in (inputs.get("pose_aliases") or {}).items()
                },
            )
            referenced = set(mapping.get("letters", {}).values())
            referenced |= set(mapping.get("shout", {}).values())
            referenced |= {mapping.get("rest", ""), mapping.get("no_vowel", "")}
            missing = sorted(m for m in referenced if m and m not in comp.mouths)
            if missing:
                warnings.append(f"Mapping references missing mouths: {missing}")

            default_pose, _ = comp.resolve_pose(inputs.get("default_pose"), comp.neutral)
            entries = _parse_script(text)
            if not entries:
                return ToolResult(success=False, error="Script contained no usable lines")

            line_names = {int(k): str(v) for k, v in (inputs.get("line_names") or {}).items()}
            line_timings = {int(k): v for k, v in (inputs.get("line_timings") or {}).items()}
            note_lines = {int(k) for k in (inputs.get("note_lines") or [])}

            lines_out: list[dict[str, Any]] = []
            script_notes: list[dict[str, Any]] = []
            artifacts: list[str] = []
            for idx, entry in enumerate(entries, 1):
                if idx in note_lines:
                    entry["kind"] = "note"
                if entry["kind"] == "note":
                    script_notes.append(
                        {"line": idx, "scene": entry["scene"], "note": entry["raw"]}
                    )
                    continue
                pose, matched = comp.resolve_pose(entry["pose_hint"], default_pose)
                if idx in line_names:
                    gif_name = f"{line_names[idx]}.gif"
                else:
                    tag = _norm_key(entry["speaker"] or "line") or "line"
                    gif_name = f"s{entry['scene']}_{idx:02d}_{tag}_{pose}.gif"
                gif_path = output_dir / gif_name
                audio_start = None
                timing_mode = "text"
                if entry["kind"] == "pose_only":
                    frames = [comp.raw_pose(pose)]
                    durations = [timing["pose_only_hold_ms"]]
                    log: list[dict[str, Any]] = []
                    timing_mode = "static"
                else:
                    timed = line_timings.get(idx)
                    if timed:
                        try:
                            plan, log, audio_start = _plan_frames_timed(
                                entry["text"], timed["words"], mapping, timing
                            )
                            timing_mode = "audio"
                        except ValueError as exc:
                            warnings.append(f"line {idx}: {exc}; fell back to text timing")
                            plan, log = _plan_frames(entry["text"], mapping, timing)
                    else:
                        plan, log = _plan_frames(entry["text"], mapping, timing)
                    frames = [comp.frame(pose, mouth) for mouth, _ in plan]
                    durations = [d for _, d in plan]
                _save_gif(frames, durations, gif_path, scale, loop)
                artifacts.append(str(gif_path))
                lines_out.append(
                    {
                        "gif": str(gif_path),
                        "scene": entry["scene"],
                        "scene_label": entry.get("scene_label", ""),
                        "speaker": entry["speaker"],
                        "pose": pose,
                        "pose_match": matched,
                        "kind": entry["kind"],
                        "text": entry["text"],
                        "timing_mode": timing_mode,
                        "audio_start_s": audio_start,
                        "audio_source": (line_timings.get(idx) or {}).get("source"),
                        "syllables": log,
                        "frame_count": len(frames),
                        "duration_ms": sum(durations),
                        "notes": entry.get("notes") or [],
                        "raw_line": entry["raw"],
                    }
                )

            manifest = {
                "tool": self.name,
                "version": self.version,
                "script": script_path or "(inline text)",
                "character_dir": str(character_dir),
                "mouths_dir": str(mouths_dir),
                "mapping_path": str(mapping_path),
                "mouth_region": list(comp.region),
                "neutral_pose": comp.neutral,
                "timing": timing,
                "scale": scale,
                "lines": lines_out,
                "script_notes": script_notes,
                "warnings": warnings,
            }
            manifest_path = output_dir / "manifest.json"
            manifest_path.parent.mkdir(parents=True, exist_ok=True)
            manifest_path.write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            artifacts.append(str(manifest_path))

            return ToolResult(
                success=True,
                data={
                    "lines": lines_out,
                    "manifest_path": str(manifest_path),
                    "mapping_path": str(mapping_path),
                    "warnings": warnings,
                },
                artifacts=artifacts,
                duration_seconds=round(time.time() - start, 3),
            )
        except Exception as exc:  # noqa: BLE001 - tool boundary
            return ToolResult(success=False, error=f"{type(exc).__name__}: {exc}")

    def estimate_runtime(self, inputs: dict[str, Any]) -> float:
        return 2.0
