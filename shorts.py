"""Turn a small shot list into a captioned vertical MP4."""

import argparse
import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from art import SIZE, frame
from audio import soundtrack
from subtitle_builder import build_ass
from compositor import assemble_frames

FPS = 24


def parse(path):
    raw = path.read_text(encoding="utf-8-sig")
    if path.suffix.lower() == ".md":
        items = []
        for line in raw.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if not line.startswith("- "):
                raise ValueError("Expected - seconds | scene | text")
            seconds, scene, text = map(str.strip, line[2:].split("|", 2))
            items.append(dict(seconds=float(seconds), scene=scene, text=text))
    elif path.suffix.lower() == ".json":
        items = json.loads(raw)
    else:
        raise ValueError("Use a .json or .md script")
    if not isinstance(items, list) or not 1 <= len(items) <= 30:
        raise ValueError("Use 1 to 30 shots")
    for item in items:
        if not isinstance(item, dict) or set(item) != {"seconds", "scene", "text"}:
            raise ValueError("Each shot needs seconds, scene and text")
        duration = item.pop("seconds")
        if type(duration) not in (int, float) or not 1 <= duration <= 30:
            raise ValueError("Shot duration must be 1 to 30 seconds")
        item["frames"] = round(duration * FPS)
        if item["scene"] not in ("launch", "climb", "orbit"):
            raise ValueError("Choose launch, climb or orbit")
        text = item["text"]
        if (
            not isinstance(text, str)
            or not text.strip()
            or not text.isprintable()
            or any(c in text for c in "{}\\")
        ):
            raise ValueError("Use printable text without ASS controls")
        words = text.split()
        if len(words) > duration * 5 or max(map(len, words)) > 24:
            raise ValueError(
                "Use at most five words per second and 24 characters per word"
            )
    return items


def timeline(scenes):
    offset = 0
    for scene in scenes:
        words = scene["text"].split()
        count = scene["frames"]
        for i, word in enumerate(words):
            yield dict(
                start=(offset + i * count // len(words)) / FPS,
                end=(offset + (i + 1) * count // len(words)) / FPS,
                word=word,
            )
        offset += count


def draw_frames(scenes):
    for index, scene in enumerate(scenes):
        words = scene["text"].split()
        count = scene["frames"]
        for i in range(count):
            word = words[((i + 1) * len(words) - 1) // count]
            picture = frame(
                scene["scene"],
                i / (count - 1),
                word.upper(),
                index,
                len(scenes),
            )
            yield picture.tobytes()


def render(script, output, voice="demo"):
    if output.suffix.lower() != ".mp4":
        raise ValueError("Choose an .mp4 output")
    scenes = parse(script)
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as temp:
        folder = Path(temp).resolve()
        sound = soundtrack(scenes, voice, folder, FPS)
        target = folder / "video.mp4"
        assemble_frames(draw_frames(scenes), SIZE, FPS, sound, target)
        build_ass(list(timeline(scenes)), folder / "video.ass", exact=True)
        target.replace(output)
        (folder / "video.ass").replace(output.with_suffix(".ass"))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("script", type=Path)
    cli.add_argument("output", type=Path)
    cli.add_argument("--voice", choices=("demo", "sapi", "espeak"), default="demo")
    args = cli.parse_args()
    try:
        render(args.script, args.output, args.voice)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        cli.error(str(exc))
    print(f"Created {args.output} and {args.output.with_suffix('.ass')}")
