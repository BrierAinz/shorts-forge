import json
import subprocess
from pathlib import Path

import pytest
from audio import effect
from subtitle_builder import build_ass
from imageio_ffmpeg import get_ffmpeg_exe
from shorts import parse, render, timeline

EXAMPLES = Path(__file__).parents[1] / "examples"


def test_scripts_match():
    shots = parse(EXAMPLES / "orbit.md")
    assert shots == parse(EXAMPLES / "orbit.json")
    words = list(timeline(shots))
    assert words[0]["start"] == 0 and words[-1]["end"] == 9
    assert all(a["end"] == b["start"] for a, b in zip(words, words[1:]))


@pytest.mark.parametrize(
    "change",
    [
        {"seconds": True},
        {"seconds": float("nan")},
        {"seconds": 0},
        {"scene": "unknown"},
        {"text": "  "},
        {"text": "{override}"},
        {"text": "a" * 25},
        {"text": "a\nb"},
    ],
)
def test_reject_invalid_shot(change, tmp_path):
    script = tmp_path / "shot.json"
    script.write_text(
        json.dumps([dict({"seconds": 1, "text": "OK", "scene": "climb"}, **change)])
    )
    with pytest.raises(ValueError):
        parse(script)


def test_subtitles_do_not_overlap_or_fill_silence(tmp_path):
    words = [
        dict(word="a", start=0, end=0.3),
        dict(word="b", start=5, end=5.89),
        dict(word="c", start=5.90, end=6.5),
    ]
    path = build_ass(words, tmp_path / "test.ass")
    text = path.read_text()
    assert "0:00:00.00,0:00:00.45" in text
    assert "0:00:05.00,0:00:05.90" in text


def test_effect_repeats():
    audio = effect("orbit", 24000, 3)
    assert any(audio) and len(audio) == 48000 and audio == effect("orbit", 24000, 3)


def decode(path, options):
    return subprocess.check_output(
        [get_ffmpeg_exe(), "-v", "error", "-i", str(path), *options, "-"]
    )


def test_full_movie(tmp_path):
    path = tmp_path / "first cut.mp4"
    render(EXAMPLES / "orbit.md", path)
    assert (
        path.with_suffix(".ass").read_bytes() == (EXAMPLES / "orbit.ass").read_bytes()
    )
    video = decode(path, ["-vf", "scale=9:16", "-pix_fmt", "rgb24", "-f", "rawvideo"])
    size = 9 * 16 * 3
    assert len(video) == size * 216
    assert len(set(video[i : i + size] for i in range(0, len(video), size))) > 100
    audio = decode(path, ["-ac", "1", "-ar", "24000", "-f", "s16le"])
    assert abs(len(audio) - 9 * 24000 * 2) < 4096 and any(audio)


def test_orchestrator_accepts_local_script(tmp_path):
    import sys
    result = subprocess.run([sys.executable, "main.py", "demo", "examples/orbit.json",
                             "--out", str(tmp_path / "shot.mp4")],
                            cwd=EXAMPLES.parent, check=True, capture_output=True)
    assert b"Created" in result.stdout
    assert (tmp_path / "shot.mp4").stat().st_size > 10000
