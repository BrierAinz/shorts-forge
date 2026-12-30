"""Test de orquestación de _produce_one: el camino de `run` sin tocar APIs.

Mockea story_engine, tts_engine, el ensamblado de audio, los subtítulos y el
render: lo que se verifica es el CABLEADO (qué recibe cada etapa y qué se
reporta), no las etapas en sí.
"""

import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config  # noqa: E402
import main  # noqa: E402

GUION = {
    "meta": {"titulo_capitulo": "Manual del Sigma: Nivel 1"},
    "human_voice_intro": "Reporte de campo entrante.",
    "narration_ai": " ".join(["palabra"] * 120),
    "loop_close_phrase": "y entonces",
    "subtitle_emphasis": ["a"],
    "cta_comentario": "¿cuál?",
    "visual_beats": ["flooded stalls"],
}


@pytest.fixture
def pipeline(monkeypatch, tmp_path):
    """Instala dobles de todas las etapas y devuelve el registro de llamadas."""
    calls = {}

    story = types.ModuleType("story_engine")
    story.generate_script = lambda *a, **k: GUION
    monkeypatch.setitem(sys.modules, "story_engine", story)

    tts = types.ModuleType("tts_engine")
    tts.generate_voice = lambda guion, slug: {
        "audio_file_path": str(tmp_path / "narr.mp3"),
        "word_timestamps": [{"word": "HOLA", "start": 0.0, "end": 0.4}],
    }
    tts.generate_intro = lambda texto, slug: str(tmp_path / "intro.mp3")
    monkeypatch.setitem(sys.modules, "tts_engine", tts)

    monkeypatch.setattr(main, "assemble_audio",
                        lambda intro, narr, dest: (dest, 2.0))
    monkeypatch.setattr(main, "offset_timestamps",
                        lambda ts, off: [dict(t, start=t["start"] + off) for t in ts])
    monkeypatch.setattr(main, "build_ass", lambda words, dest: dest)
    monkeypatch.setattr(main, "media_duration", lambda _p: 42.0)

    def fake_assemble_short(final, ass, slug, background=None):
        calls["render"] = {"slug": slug, "background": background}
        return tmp_path / f"{slug}.mp4"

    monkeypatch.setattr(main, "assemble_short", fake_assemble_short)
    return calls


def test_job_ok_reporta_titulo_y_video(pipeline, monkeypatch):
    monkeypatch.setattr(config, "BACKGROUND_MODE", "gameplay")

    r = main._produce_one({"slug": "short_001", "trends": ["Sigma"]})

    assert r["status"] == "ok"
    assert r["titulo"] == "Manual del Sigma: Nivel 1"
    assert r["slug"] == "short_001"
    assert pipeline["render"]["background"] is None


def test_un_short_demasiado_largo_se_reporta_con_aviso(pipeline, monkeypatch):
    """62s pasa el corte de Shorts y castiga retención: tiene que verse."""
    monkeypatch.setattr(config, "BACKGROUND_MODE", "gameplay")
    monkeypatch.setattr(config, "MAX_SHORT_SECONDS", 58.0)
    monkeypatch.setattr(main, "media_duration", lambda _p: 62.4)

    r = main._produce_one({"slug": "largo"})

    assert r["status"] == "ok"
    assert r["duracion_s"] == 62.4
    assert "62.4s" in r["aviso"]


def test_un_short_en_rango_no_lleva_aviso(pipeline, monkeypatch):
    monkeypatch.setattr(config, "BACKGROUND_MODE", "gameplay")
    monkeypatch.setattr(main, "media_duration", lambda _p: 47.0)

    r = main._produce_one({"slug": "ok"})

    assert "aviso" not in r
    assert r["duracion_s"] == 47.0


def test_job_en_modo_ai_le_pasa_el_fondo_generado_al_render(pipeline, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "BACKGROUND_MODE", "ai")
    visto = {}

    def fake_bg(canon, guion, duration, slug, force=False):
        visto.update({"duration": duration, "slug": slug, "beats": guion.get("visual_beats")})
        return tmp_path / "bg.mp4"

    import visual_engine
    monkeypatch.setattr(visual_engine, "build_ai_background", fake_bg)

    r = main._produce_one({"slug": "short_002"})

    assert r["status"] == "ok"
    # El fondo dura lo que el audio final y el guion llega con sus beats.
    assert visto == {"duration": 42.0, "slug": "short_002", "beats": ["flooded stalls"]}
    assert pipeline["render"]["background"] == str(tmp_path / "bg.mp4")


def test_si_la_forja_falla_el_job_se_reporta_como_error_sin_tumbar_la_cola(
        pipeline, monkeypatch):
    monkeypatch.setattr(config, "BACKGROUND_MODE", "ai")

    def boom(*a, **k):
        raise RuntimeError("La Forja rechazó el token (401/403)")

    import visual_engine
    monkeypatch.setattr(visual_engine, "build_ai_background", boom)

    r = main._produce_one({"slug": "short_003"})

    assert r["status"] == "error"
    assert "401" in r["error"]
    assert "render" not in pipeline, "no debe renderizar si el fondo falló"
