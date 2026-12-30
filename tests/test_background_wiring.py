"""Tests del cableado de fondos (gameplay|ai) en compositor y main.

No tocan APIs ni ffmpeg: mockean ``media_duration``, ``subprocess.run`` y el
generador de fondos de la Forja.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import compositor  # noqa: E402
import config  # noqa: E402
import main  # noqa: E402


class _FakeProc:
    returncode = 0
    stderr = ""


@pytest.fixture
def ffmpeg_spy(monkeypatch):
    """Captura el argv que compositor le pasa a ffmpeg, sin ejecutarlo."""
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return _FakeProc()

    monkeypatch.setattr(compositor.subprocess, "run", fake_run)
    monkeypatch.setattr(compositor, "media_duration", lambda _p: 12.0)
    return calls


def test_fondo_inyectado_se_usa_desde_el_segundo_cero(ffmpeg_spy, tmp_path):
    """Un fondo ya renderizado se consume entero: -ss 0.0 y sin elegir gameplay."""
    bg = tmp_path / "bg.mp4"
    bg.write_bytes(b"")

    compositor.assemble_short("audio.mp3", "subs.ass", "slug-test", background=bg)

    cmd = ffmpeg_spy[0]
    assert cmd[cmd.index("-ss") + 1] == "0.0"
    assert str(bg) in cmd


def test_sin_fondo_inyectado_cae_al_clip_de_gameplay(ffmpeg_spy, monkeypatch, tmp_path):
    clip = tmp_path / "gameplay.mp4"
    clip.write_bytes(b"")
    monkeypatch.setattr(compositor, "pick_background", lambda _d: (clip, 3.5))

    compositor.assemble_short("audio.mp3", "subs.ass", "slug-test")

    cmd = ffmpeg_spy[0]
    assert cmd[cmd.index("-ss") + 1] == "3.5"
    assert str(clip) in cmd


# --- selección de modo en main ------------------------------------------------

_CANON = {"nivel": {"id": 0, "nombre": "N", "estetica": "e"}, "ente": {"nombre": "x"}}
_GUION = {"meta": {"titulo_capitulo": "t"}}


def test_modo_gameplay_no_invoca_la_forja(monkeypatch):
    monkeypatch.setattr(config, "BACKGROUND_MODE", "gameplay")
    assert main._resolve_background({"slug": "s"}, _CANON, _GUION, "audio.mp3") is None


def test_el_job_puede_forzar_modo_ai(monkeypatch):
    monkeypatch.setattr(config, "BACKGROUND_MODE", "gameplay")
    monkeypatch.setattr(main, "media_duration", lambda _p: 20.0)
    llamadas = {}

    def fake_build(canon, guion, duration, slug, force=False):
        llamadas.update({"canon": canon, "duration": duration, "slug": slug})
        return Path("bg.mp4")

    import visual_engine
    monkeypatch.setattr(visual_engine, "build_ai_background", fake_build)

    out = main._resolve_background({"slug": "s1", "background": "ai"}, _CANON, _GUION, "a.mp3")

    assert out == "bg.mp4"
    assert llamadas["duration"] == 20.0
    assert llamadas["slug"] == "s1"


def test_el_job_puede_forzar_gameplay_con_default_ai(monkeypatch):
    monkeypatch.setattr(config, "BACKGROUND_MODE", "ai")
    assert main._resolve_background({"slug": "s", "background": "gameplay"},
                                    _CANON, _GUION, "a.mp3") is None
