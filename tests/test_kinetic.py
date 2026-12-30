"""Data safety, speech wiring and real CPU render (opt-in smoke)."""
import copy
import json
import os
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from kinetic import audit_video, build_ass, from_images, from_words, render_film, validate_spec


def recipe():
    return {"version": 1, "bpm": 120, "beats": 4, "width": 360, "height": 640,
            "scenes": [{"at": 0, "beats": 2, "text": "HOLA", "style": "slide"},
                       {"at": 2, "beats": 2, "text": "MUNDO", "style": "punch"}]}


@pytest.mark.parametrize("key,value", [("bpm", float("nan")), ("beats", float("inf")),
                                       ("bpm", True), ("fps", 29), ("width", 720),
                                       ("width", 360.0), ("version", True)])
def test_invalid_spec(key, value):
    spec = recipe()
    spec[key] = value
    with pytest.raises(ValueError):
        validate_spec(spec)


def test_reject_overlap_and_out_of_range():
    spec = recipe()
    spec["scenes"][1]["at"] = 1
    with pytest.raises(ValueError, match="non-overlapping"):
        validate_spec(spec)
    spec["scenes"][1]["at"] = 3
    with pytest.raises(ValueError, match="inside"):
        validate_spec(spec)


def test_deterministic_and_text_cannot_inject_ass():
    spec = recipe()
    spec["scenes"][0]["text"] = r"{\pos(0,0)}\N"
    before = copy.deepcopy(spec)
    result = build_ass(spec)
    assert result == build_ass(spec)
    assert spec == before
    assert r"{\pos(0,0)}" not in result
    assert "｛＼pos" in result


def test_voice_timings_preserve_offset_and_cap_end():
    spec = from_words([{"word": "UNO", "start": 2, "end": 2.4},
                       {"word": "DOS", "start": 2.45, "end": 3}], 3)
    assert spec["bpm"] == 60
    assert spec["scenes"][0]["at"] == 2
    assert spec["scenes"][0]["beats"] == pytest.approx(.45)
    assert spec["scenes"][-1]["at"] + spec["scenes"][-1]["beats"] == 3
    with pytest.raises(ValueError):
        from_words([{"word": "X", "start": 0, "end": float("nan")}], 3)


def test_existing_bundle_never_overwritten(tmp_path):
    sentinel = tmp_path / "film.mp4"
    sentinel.write_bytes(b"existing")
    with pytest.raises(FileExistsError):
        render_film(recipe(), tmp_path)
    assert sentinel.read_bytes() == b"existing"


def test_missing_audio_fails_before_writing(tmp_path):
    with pytest.raises(ValueError, match="local"):
        render_film(recipe(), tmp_path / "new", tmp_path / "absent.wav")
    assert not (tmp_path / "new").exists()


def test_image_scene_validation_and_explicit_converter(tmp_path):
    image = tmp_path / "orbit.png"
    spec = from_images([{"path": image, "text": "NIEBLA", "fit": "contain"},
                        {"path": tmp_path / "second.jpg"}], seconds_per_image=2)
    assert spec["beats"] == 4
    assert spec["scenes"][0]["text"] == "NIEBLA"
    assert "text" not in spec["scenes"][1]
    assert spec["scenes"][0]["image"]["fit"] == "contain"
    assert "NIEBLA" in build_ass(spec)
    with pytest.raises(ValueError, match="Network"):
        from_images(["https://example.invalid/art.png"])
    with pytest.raises(ValueError, match="Network"):
        from_images(["//server/share/art.png"])
    with pytest.raises(ValueError, match="PNG or JPEG"):
        from_images([tmp_path / "art.webp"])


def test_api_requires_absolute_images_before_writing(tmp_path):
    spec = recipe()
    spec["scenes"][0]["image"] = {"path": "relative.png", "fit": "cover"}
    with pytest.raises(ValueError, match="absolute"):
        render_film(spec, tmp_path / "new")
    assert not (tmp_path / "new").exists()


def test_cli_resolves_images_relative_to_recipe(monkeypatch, tmp_path):
    import kinetic
    image = tmp_path / "art.png"
    image.write_bytes(b"not decoded in this unit test")
    spec = recipe()
    spec["scenes"][0]["image"] = {"path": "art.png", "fit": "cover"}
    spec_path = tmp_path / "recipe.json"
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    seen = []
    monkeypatch.setattr(kinetic, "render_film", lambda value, *_: seen.append(value) or Path("film.mp4"))
    args = type("Args", (), {"spec": str(spec_path), "validate_only": False,
                             "out": str(tmp_path / "out"), "audio": None})()
    assert kinetic.cli(args) == 0
    assert seen[0]["scenes"][0]["image"]["path"] == str(image.resolve())


def test_failed_render_has_explicit_failed_qa(monkeypatch, tmp_path):
    import kinetic
    def fail(*a, **k):
        raise RuntimeError("synthetic encoder failure")
    monkeypatch.setattr(kinetic, "_run", fail)
    with pytest.raises(RuntimeError, match="encoder"):
        render_film(recipe(), tmp_path / "failed")
    report = json.loads((tmp_path / "failed" / "qa.json").read_text())
    assert report["status"] == "fail"
    assert report["art_approved"] is False


def test_hash_does_not_read_entire_file(monkeypatch, tmp_path):
    import hashlib
    import kinetic
    data = b"test" * 400000
    path = tmp_path / "large.bin"
    path.write_bytes(data)
    monkeypatch.setattr(Path, "read_bytes", lambda *a: pytest.fail("unbounded read"))
    assert kinetic._sha256(path) == hashlib.sha256(data).hexdigest()


def test_job_uses_voice_timings_without_old_compositor(monkeypatch, tmp_path):
    import config
    import kinetic
    import main
    calls = []
    monkeypatch.setitem(config.DIRS, "videos", tmp_path)
    monkeypatch.setattr(main, "media_duration", lambda _: 3)
    monkeypatch.setattr(main, "build_ass", lambda *a: pytest.fail("duplicate subtitles"))
    monkeypatch.setattr(main, "assemble_short", lambda *a, **k: pytest.fail("old compositor"))
    def render(spec, destination, audio):
        calls.append((spec, destination, audio))
        return destination / "film.mp4"
    monkeypatch.setattr(kinetic, "render_film", render)
    result = main._compose_job({"slug": "speech", "background": "kinetic"}, {}, {}, "local.wav",
                               [{"word": "HOLA", "start": 1.5, "end": 2}])
    assert calls[0][0]["scenes"][0]["at"] == 1.5
    assert calls[0][2] == "local.wav"
    assert result.name == "film.mp4"


def test_invalid_kinetic_slug_fails_before_provider(monkeypatch):
    import main
    import story_engine
    monkeypatch.setattr(story_engine, "generate_script", lambda *a, **k: pytest.fail("provider called"))
    monkeypatch.setattr(main, "_tts", lambda: type("TTS", (), {"generate_voice": None})())
    result = main._produce_one({"slug": "../outside", "background": "kinetic"})
    assert result["status"] == "error"
    assert "slug" in result["error"]


@pytest.mark.skipif(os.environ.get("KINETIC_SMOKE") != "1", reason="explicit local FFmpeg smoke")
def test_real_render_audio_and_fractional_duration(tmp_path):
    import subprocess
    audio = tmp_path / "short.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=0.2",
                    str(audio)], check=True)
    spec = recipe()
    spec["bpm"] = 137
    video = render_film(spec, tmp_path / "run", audio)
    report = json.loads(video.with_name("qa.json").read_text())
    assert report["status"] == "pass"
    assert report["expected_frames"] == 53
    assert report["duplicate_frame_share"] < .8
    wrong = copy.deepcopy(spec)
    wrong["width"], wrong["height"] = 1080, 1920
    assert audit_video(video, wrong, True)["status"] == "fail"


@pytest.mark.skipif(os.environ.get("KINETIC_SMOKE") != "1", reason="explicit local FFmpeg smoke")
def test_real_render_local_images_and_resource_hashes(tmp_path):
    import hashlib
    import subprocess
    wide, tall = tmp_path / "wide.png", tmp_path / "tall.jpg"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                    "color=c=red:s=320x180", "-frames:v", "1", str(wide)], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                    "color=c=blue:s=180x320", "-frames:v", "1", str(tall)], check=True)
    spec = from_images([{"path": wide, "text": "ORBIT", "fit": "contain"},
                        {"path": tall, "fit": "cover"}],
                       seconds_per_image=.5, width=360, height=640)
    video = render_film(spec, tmp_path / "images")
    report = json.loads(video.with_name("qa.json").read_text())
    assert report["status"] == "pass"
    assert report["frames"] == 30
    assert [item["fit"] for item in report["resources"]] == ["contain", "cover"]
    assert [item["sha256"] for item in report["resources"]] == [
        hashlib.sha256(path.read_bytes()).hexdigest() for path in (wide, tall)]
    def pixel(second, y):
        raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(second), "-i", str(video),
                              "-frames:v", "1", "-vf", f"crop=2:2:10:{y},format=rgb24",
                              "-f", "rawvideo", "-"], capture_output=True, check=True).stdout
        return tuple(raw[:3])
    red, blue, band = pixel(.25, 320), pixel(.75, 320), pixel(.25, 20)
    assert red[0] > 180 and red[2] < 70  # first image actually visible
    assert blue[2] > 180 and blue[0] < 70  # second image replaces it
    assert max(band) < 70  # contain preserves background bands
