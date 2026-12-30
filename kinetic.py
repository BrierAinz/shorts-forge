"""Local kinetic typography: JSON -> timed ASS -> CPU H.264 + measured QA.

Original implementation; no Scenario code, assets, services or credentials.
This module deliberately does not import config or contact any provider.
"""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import re
import subprocess
import textwrap


def _number(value, label, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label}: expected a number")
    if not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f"{label}: expected {low}..{high}")
    return value


def validate_spec(spec: dict) -> dict:
    """Normalize a bounded, data-only recipe without touching the filesystem."""
    if not isinstance(spec, dict) or type(spec.get("version")) is not int or spec.get("version") != 1:
        raise ValueError("Expected kinetic recipe version 1")
    bpm = _number(spec.get("bpm"), "bpm", 30, 300)
    beats = _number(spec.get("beats"), "beats", .1, 1800)
    duration = beats * 60 / bpm
    if not .2 <= duration <= 180:
        raise ValueError("Duration must be between 0.2 and 180 seconds")
    width, height = spec.get("width", 1080), spec.get("height", 1920)
    if (type(width) is not int or type(height) is not int or
            (width, height) not in ((1080, 1920), (1920, 1080), (1080, 1080), (360, 640))):
        raise ValueError("Unsupported canvas (use native 9:16, 16:9 or square)")
    fps = spec.get("fps", 30)
    if type(fps) is not int or fps not in (24, 30, 60):
        raise ValueError("fps must be 24, 30 or 60")
    palette = {"background": "#111827", "foreground": "#F9FAFB", "accent": "#FBBF24"}
    supplied = spec.get("palette", {})
    if not isinstance(supplied, dict) or supplied.keys() - palette.keys():
        raise ValueError("Unknown palette keys")
    palette.update(supplied)
    if any(not isinstance(c, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", c) for c in palette.values()):
        raise ValueError("Palette colors must be #RRGGBB")
    scenes = spec.get("scenes")
    if not isinstance(scenes, list) or not 1 <= len(scenes) <= 1000:
        raise ValueError("Expected 1..1000 scenes")
    normalized, last_end = [], 0.0
    for scene in scenes:
        if not isinstance(scene, dict):
            raise ValueError("Scene must be an object")
        at = _number(scene.get("at"), "scene.at", 0, beats)
        length = _number(scene.get("beats"), "scene.beats", .01, beats)
        if at < last_end - 1e-8 or at + length > beats + 1e-8:
            raise ValueError("Scenes must be ordered, non-overlapping and inside the film")
        text = scene.get("text")
        if text is not None and (not isinstance(text, str) or len(text.strip()) > 120):
            raise ValueError("Scene text must contain at most 120 characters")
        text = text.strip() if isinstance(text, str) else None
        if text and any(ord(c) < 32 and c != "\n" for c in text):
            raise ValueError("Control characters are not allowed")
        image = scene.get("image")
        if image is not None:
            if not isinstance(image, dict) or image.keys() - {"path", "fit"}:
                raise ValueError("scene.image accepts only path and fit")
            path = image.get("path")
            fit = image.get("fit", "cover")
            if not isinstance(path, str) or not path.strip() or "\x00" in path:
                raise ValueError("scene.image.path must be a local PNG/JPEG path")
            if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", path) or path.startswith(("\\\\", "//")):
                raise ValueError("Network image paths are not allowed")
            if Path(path).suffix.lower() not in (".png", ".jpg", ".jpeg"):
                raise ValueError("Scene images must be PNG or JPEG")
            if fit not in ("contain", "cover"):
                raise ValueError("scene.image.fit must be contain or cover")
            image = {"path": path, "fit": fit}
        if not text and image is None:
            raise ValueError("Scene must contain text or image")
        style = scene.get("style", "punch")
        if style not in ("punch", "slide", "hold"):
            raise ValueError("Scene style must be punch, slide or hold")
        normalized_scene = {"at": at, "beats": length, "style": style}
        if text:
            normalized_scene["text"] = text
        if image is not None:
            normalized_scene["image"] = image
        normalized.append(normalized_scene)
        last_end = at + length
    return {"version": 1, "bpm": bpm, "beats": beats, "width": width,
            "height": height, "fps": fps, "palette": palette, "scenes": normalized}


def from_words(words: list[dict], duration: float) -> dict:
    """Use real speech timings, not a fabricated music grid (60 BPM = seconds)."""
    _number(duration, "duration", .2, 180)
    scenes = []
    previous = -1.0
    for i, word in enumerate(words):
        start = _number(word["start"], "word.start", 0, duration)
        end = _number(word["end"], "word.end", 0, duration)
        if start < previous or end <= start:
            raise ValueError("Word timestamps must be ordered with positive durations")
        previous = start
        next_start = words[i + 1]["start"] if i + 1 < len(words) else duration
        _number(next_start, "next word.start", 0, duration)
        stop = min(end + .1, next_start, duration)
        if stop <= start:
            raise ValueError("Duplicate or overlapping word starts")
        scenes.append({"at": start, "beats": stop - start, "text": word["word"],
                       "style": "punch" if i % 3 else "slide"})
    return validate_spec({"version": 1, "bpm": 60, "beats": duration, "scenes": scenes})


def from_images(images: list[str | Path | dict], *, texts: list[str | None] | None = None,
                seconds_per_image: float = 3, fit: str = "cover", width: int = 1080,
                height: int = 1920, fps: int = 30) -> dict:
    """Build a recipe from an explicit ordered list; never scans or selects a gallery.

    Each item is a PNG/JPEG path or ``{"path": ..., "text": ..., "fit": ...}``.
    Paths are retained as supplied; callers of :func:`render_film` must make them
    absolute, while the CLI resolves them relative to the recipe file.
    """
    if not isinstance(images, list) or not images:
        raise ValueError("Expected an explicit non-empty image list")
    _number(seconds_per_image, "seconds_per_image", .1, 180)
    if texts is not None and (not isinstance(texts, list) or len(texts) != len(images)):
        raise ValueError("texts must have one entry per image")
    scenes = []
    for index, item in enumerate(images):
        if isinstance(item, (str, Path)):
            path, item_fit, text = str(item), fit, texts[index] if texts is not None else None
        elif isinstance(item, dict) and not item.keys() - {"path", "text", "fit"}:
            path = item.get("path")
            item_fit = item.get("fit", fit)
            text = item.get("text", texts[index] if texts is not None else None)
        else:
            raise ValueError("Each image item must be a path or path/text/fit object")
        scene = {"at": index * seconds_per_image, "beats": seconds_per_image,
                 "style": "hold", "image": {"path": str(path), "fit": item_fit}}
        if text is not None:
            scene["text"] = text
        scenes.append(scene)
    return validate_spec({"version": 1, "bpm": 60, "beats": len(images) * seconds_per_image,
                          "width": width, "height": height, "fps": fps, "scenes": scenes})


def _clock(seconds):
    cs = round(seconds * 100)
    h, rest = divmod(cs, 360000)
    m, rest = divmod(rest, 6000)
    s, c = divmod(rest, 100)
    return f"{h}:{m:02}:{s:02}.{c:02}"


def _color(hex_color):
    return "&H" + hex_color[5:7] + hex_color[3:5] + hex_color[1:3] + "&"


def _safe_text(text):
    # Full-width punctuation prevents ASS override and line-break injection.
    return text.replace("\\", "＼").replace("{", "｛").replace("}", "｝")


def build_ass(spec: dict) -> str:
    spec = validate_spec(spec)
    w, h = spec["width"], spec["height"]
    duration = spec["beats"] * 60 / spec["bpm"]
    fg, accent = (_color(spec["palette"][key]) for key in ("foreground", "accent"))
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {w}
PlayResY: {h}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Type,Arial,100,{fg},{fg},&H00111827,&H00111827,-1,0,0,0,100,100,0,0,1,0,0,5,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events = [header]

    def event(layer, start, end, body):
        if _clock(start) == _clock(end):
            raise ValueError("Scene is too short for ASS centisecond precision")
        events.append(f"Dialogue: {layer},{_clock(start)},{_clock(end)},Type,,0,0,0,,{body}")

    # Native-canvas accents: moving rails and progress, deterministic in time.
    rail = max(2, w // 160)
    event(0, 0, duration, f"{{\\an7\\p1\\c{accent}\\alpha&H70&\\move(0,{h*.22:.0f},0,{h*.3:.0f})}}"
          f"m 0 0 l {w} 0 {w} {rail} 0 {rail}")
    event(0, 0, duration, f"{{\\an7\\p1\\c{accent}\\move({-w},{h*.82:.0f},0,{h*.82:.0f})}}"
          f"m 0 0 l {w} 0 {w} {rail*2} 0 {rail*2}")
    for scene in spec["scenes"]:
        if "text" not in scene:
            continue
        start, end = scene["at"] * 60 / spec["bpm"], (scene["at"] + scene["beats"]) * 60 / spec["bpm"]
        # Conservative wrapping, including long unbroken words. Keep UI safe zones.
        raw = _safe_text(scene["text"])
        lines = [part for line in raw.splitlines() for part in textwrap.wrap(line, 18)]
        longest = max(map(len, lines))
        size = min(w * .17, w * .85 / max(1, longest), h * .45 / (len(lines) * 1.3))
        text = r"\N".join(lines)
        ms = max(1, round((end - start) * 1000))
        settle = min(180, ms // 2)
        pos = f"\\pos({w//2},{h//2})"
        if scene["style"] == "slide":
            pos = f"\\move({w*.42:.0f},{h//2},{w//2},{h//2},0,{settle})"
        scale = (f"\\fscx125\\fscy125\\t(0,{settle},\\fscx100\\fscy100)"
                 if scene["style"] == "punch" else "")
        if scene["style"] != "hold":
            scale += f"\\t({settle},{ms},\\fscx108\\fscy108)"
        event(1, start, end, f"{{{pos}\\fs{size:.2f}{scale}}}{text}")
    return "\n".join(events) + "\n"


def _run(command, **kwargs):
    result = subprocess.run(command, capture_output=True, text=True, **kwargs)
    if result.returncode:
        raise RuntimeError(f"{command[0]} failed: {result.stderr[-1600:]}")
    return result.stdout


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _image_resources(spec: dict) -> list[dict]:
    resources = []
    for index, scene in enumerate(spec["scenes"]):
        if "image" not in scene:
            continue
        path = Path(scene["image"]["path"])
        if not path.is_absolute():
            raise ValueError("API image paths must be absolute; CLI paths are relative to the recipe")
        path = path.resolve()
        if str(path).startswith(("\\\\", "//")):
            raise ValueError("Network image paths are not allowed")
        if not path.is_file():
            raise ValueError(f"Scene image does not exist: {path}")
        with path.open("rb") as handle:
            header = handle.read(8)
        if not (header.startswith(b"\x89PNG\r\n\x1a\n") if path.suffix.lower() == ".png" else header.startswith(b"\xff\xd8\xff")):
            raise ValueError("Image bytes do not match PNG/JPEG extension")
        resources.append({"scene": index, "path": path, "fit": scene["image"]["fit"]})
    if len(resources) > 32:
        raise ValueError("At most 32 image scenes per render")
    return resources


def audit_video(video: Path, spec: dict, expect_audio: bool) -> dict:
    """Check decoded frames, native canvas, duration, codecs and full decode.

    Repeated-frame statistics are diagnostic, not an artistic approval.
    """
    spec = validate_spec(spec)
    metadata = json.loads(_run(["ffprobe", "-v", "error", "-count_frames", "-show_streams",
                                "-show_format", "-of", "json", str(video)]))
    stream = next(s for s in metadata["streams"] if s["codec_type"] == "video")
    frames = math.ceil(spec["beats"] * 60 / spec["bpm"] * spec["fps"] - 1e-8)
    has_audio = any(s["codec_type"] == "audio" for s in metadata["streams"])
    checks = {"frames": int(stream.get("nb_read_frames", 0)) == frames,
              "canvas": (stream["width"], stream["height"]) == (spec["width"], spec["height"]),
              "codec": stream["codec_name"] == "h264" and stream.get("pix_fmt") == "yuv420p",
              "audio": has_audio == expect_audio,
              "duration": abs(float(stream["duration"]) - frames / spec["fps"]) <= 1 / spec["fps"]}
    if expect_audio:
        audio_streams = [s for s in metadata["streams"] if s["codec_type"] == "audio"]
        checks["audio_duration"] = bool(audio_streams) and abs(
            float(audio_streams[0].get("duration", 0)) - frames / spec["fps"]) < .1
    _run(["ffmpeg", "-v", "error", "-xerror", "-i", str(video), "-f", "null", "-"])
    checks["full_decode"] = True
    digest_text = _run(["ffmpeg", "-v", "error", "-i", str(video), "-map", "0:v:0",
                       "-vf", "scale=160:284", "-f", "framemd5", "-"])
    hashes = [line.rsplit(",", 1)[-1].strip() for line in digest_text.splitlines() if not line.startswith("#") and line.strip()]
    repeats = sum(a == b for a, b in zip(hashes, hashes[1:]))
    report = {"status": "pass" if all(checks.values()) else "fail", "checks": checks,
              "frames": int(stream.get("nb_read_frames", 0)), "expected_frames": frames,
              "duplicate_frame_share": repeats / max(1, len(hashes) - 1),
              "bytes": video.stat().st_size, "sha256": _sha256(video),
              "art_approved": False, "hardware_playback_tested": False}
    return report


def render_film(spec: dict, output_dir: str | Path, audio: str | Path | None = None) -> Path:
    """Create a new bundle; never overwrite an existing run. Optional local audio."""
    spec = validate_spec(spec)
    images = _image_resources(spec)
    ass = build_ass(spec)
    audio_path = Path(audio).resolve() if audio else None
    if audio_path and not audio_path.is_file():
        raise ValueError("Audio must be an existing local file")
    destination = Path(output_dir).resolve()
    destination.mkdir(parents=True, exist_ok=False)
    qa_path = destination / "qa.json"
    qa_path.write_text(json.dumps({"status": "rendering", "art_approved": False}), encoding="utf-8")
    (destination / "spec.json").write_text(json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8")
    (destination / "timeline.ass").write_text(ass, encoding="utf-8")
    frames = math.ceil(spec["beats"] * 60 / spec["bpm"] * spec["fps"] - 1e-8)
    duration = frames / spec["fps"]
    cmd = ["ffmpeg", "-v", "error", "-nostdin", "-n", "-f", "lavfi", "-i",
           f"color=c={spec['palette']['background']}:s={spec['width']}x{spec['height']}:r={spec['fps']}"]
    for resource in images:
        decoder = "png" if resource["path"].suffix.lower() == ".png" else "mjpeg"
        cmd += ["-protocol_whitelist", "file", "-f", "image2", "-pattern_type", "none",
                "-loop", "1", "-framerate", str(spec["fps"]), "-c:v", decoder, "-i", str(resource["path"])]
    if audio_path:
        cmd += ["-protocol_whitelist", "file", "-i", str(audio_path)]
    filters, previous = [], "0:v"
    for number, resource in enumerate(images, 1):
        scene = spec["scenes"][resource["scene"]]
        start = scene["at"] * 60 / spec["bpm"]
        end = (scene["at"] + scene["beats"]) * 60 / spec["bpm"]
        scaled, overlaid = f"image{number}", f"scene{number}"
        if resource["fit"] == "contain":
            transform = (f"scale={spec['width']}:{spec['height']}:force_original_aspect_ratio=decrease,"
                         f"pad={spec['width']}:{spec['height']}:(ow-iw)/2:(oh-ih)/2:"
                         f"color={spec['palette']['background']}")
        else:
            transform = (f"scale={spec['width']}:{spec['height']}:force_original_aspect_ratio=increase,"
                         f"crop={spec['width']}:{spec['height']}")
        filters.append(f"[{number}:v]{transform},setsar=1[{scaled}]")
        filters.append(f"[{previous}][{scaled}]overlay=0:0:enable='between(t,{start:.9f},{end:.9f})'[{overlaid}]")
        previous = overlaid
    filters.append(f"[{previous}]ass=timeline.ass[vout]")
    cmd += ["-filter_complex_threads", "2", "-filter_complex", ";".join(filters), "-map", "[vout]", "-frames:v", str(frames),
            "-c:v", "libx264", "-threads", "2", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"]
    if audio_path:
        audio_index = 1 + len(images)
        cmd += ["-map", f"{audio_index}:a:0", "-af", f"apad,atrim=duration={duration:.9f}",
                "-c:a", "aac", "-b:a", "192k"]
    cmd += ["-t", f"{duration:.9f}", "-movflags", "+faststart", "film.mp4"]
    try:
        _run(cmd, cwd=destination)
        video = destination / "film.mp4"
        report = audit_video(video, spec, audio_path is not None)
        report["spec_sha256"] = _sha256(destination / "spec.json")
        report["audio_sha256"] = _sha256(audio_path) if audio_path else None
        report["resources"] = [{"scene": item["scene"], "fit": item["fit"],
                                "sha256": _sha256(item["path"])} for item in images]
    except (OSError, RuntimeError, ValueError, KeyError, StopIteration) as exc:
        qa_path.write_text(json.dumps({"status": "fail", "art_approved": False,
                                      "error": str(exc)}, indent=2), encoding="utf-8")
        raise
    qa_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    if report["status"] != "pass":
        raise RuntimeError(f"Kinetic QA failed: {destination / 'qa.json'}")
    return video


def cli(args) -> int:
    """Shared CLI handler: python main.py kinetic --spec ... --out NEW_FOLDER."""
    try:
        spec_path = Path(args.spec).resolve()
        spec = validate_spec(json.loads(spec_path.read_text(encoding="utf-8-sig")))
        for scene in spec["scenes"]:
            if "image" in scene and not Path(scene["image"]["path"]).is_absolute():
                scene["image"]["path"] = str((spec_path.parent / scene["image"]["path"]).resolve())
        if args.validate_only:
            _image_resources(spec)
            build_ass(spec)
            print(json.dumps({"status": "valid", "duration": spec["beats"] * 60 / spec["bpm"]}))
        else:
            if not args.out:
                raise ValueError("--out is required for rendering (new bundle directory)")
            print(render_film(spec, args.out, args.audio))
        return 0
    except (ValueError, OSError, RuntimeError, KeyError) as exc:
        print(f"Kinetic: {exc}")
        return 1


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Local kinetic typography, CPU only")
    parser.add_argument("--spec", required=True)
    parser.add_argument("--out")
    parser.add_argument("--audio")
    parser.add_argument("--validate-only", action="store_true")
    raise SystemExit(cli(parser.parse_args()))
