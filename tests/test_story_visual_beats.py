"""Tests del contrato visual_beats entre story_engine y visual_engine."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import story_engine  # noqa: E402
import visual_engine as ve  # noqa: E402

CANON = {
    "nivel": {"id": 1, "nombre": "Los Baños Sigma",
              "estetica": "sanitarios infinitos, goteo constante"},
    "ente": {"nombre": "El Inodoro Sigma"},
}


def _guion(**extra) -> dict:
    g = {
        "meta": {"titulo_capitulo": "t"},
        "human_voice_intro": "intro",
        "narration_ai": " ".join(["palabra"] * 120),
        "loop_close_phrase": "y entonces",
        "subtitle_emphasis": ["a", "b", "c"],
        "cta_comentario": "¿cuál?",
    }
    g.update(extra)
    return g


# --- validación del guion -----------------------------------------------------

def test_guion_sin_visual_beats_sigue_siendo_valido():
    story_engine._validate(_guion())          # los guiones cacheados no los traen


def test_visual_beats_valido_pasa():
    story_engine._validate(_guion(visual_beats=["empty flooded stalls", "dripping pipes"]))


@pytest.mark.parametrize("malos", [["ok", ""], ["ok", 3], "no soy lista"])
def test_visual_beats_malformado_falla(malos):
    with pytest.raises(ValueError, match="visual_beats"):
        story_engine._validate(_guion(visual_beats=malos))


def test_la_cache_se_invalida_si_cambia_el_system_prompt(monkeypatch):
    payload = {"canon": CANON, "trend_keywords": []}
    antes = story_engine._key(payload)
    monkeypatch.setattr(story_engine, "SYSTEM_PROMPT", story_engine.SYSTEM_PROMPT + "\nregla nueva")
    assert story_engine._key(payload) != antes, "editar el prompt debe romper la caché"


# --- lo que este repo aporta a la escena --------------------------------------
# El armado del prompt (estilo, negativos, encuadres) es de la Forja y se
# testea allá; acá solo se verifica lo que Shorts Forge le entrega.

def test_la_escena_sale_de_la_estetica_en_ingles_del_canon():
    canon = {"nivel": dict(CANON["nivel"],
                           estetica_en="infinite public restroom, tiled stalls"),
             "ente": CANON["ente"]}
    assert ve.scene_from_canon(canon) == "infinite public restroom, tiled stalls"


def test_sin_estetica_en_usa_la_espanola():
    assert ve.scene_from_canon(CANON) == CANON["nivel"]["estetica"]


def test_el_ente_nunca_entra_en_la_escena():
    """Las figuras concretas rompen el look liminal: la escena es solo entorno."""
    assert "Inodoro" not in ve.scene_from_canon(CANON)
