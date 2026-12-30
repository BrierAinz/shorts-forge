"""Tests del guionista: proveedor configurable y reintento con corrección."""

import json
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config  # noqa: E402
import story_engine  # noqa: E402

CANON = {"nivel": {"id": 0, "nombre": "N", "estetica": "e"}, "ente": {"nombre": "x"}}


def _guion_json(palabras: int = 120, **extra) -> str:
    g = {
        "meta": {"titulo_capitulo": "t"},
        "human_voice_intro": "intro",
        "narration_ai": " ".join(["palabra"] * palabras),
        "loop_close_phrase": "y entonces",
        "subtitle_emphasis": ["a"],
        "cta_comentario": "¿cuál?",
    }
    g.update(extra)
    return json.dumps(g, ensure_ascii=False)


class _FakeClient:
    """Cliente OpenAI de mentira: devuelve las respuestas en orden."""

    def __init__(self, respuestas):
        self._respuestas = list(respuestas)
        self.llamadas = []
        self.chat = types.SimpleNamespace(
            completions=types.SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.llamadas.append(kwargs)
        contenido = self._respuestas.pop(0)
        msg = types.SimpleNamespace(content=contenido)
        return types.SimpleNamespace(choices=[types.SimpleNamespace(message=msg)])


@pytest.fixture
def cache_dir(monkeypatch, tmp_path):
    monkeypatch.setitem(config.DIRS, "cache_scripts", tmp_path)
    return tmp_path


# --- proveedor configurable ---------------------------------------------------

def test_sin_base_url_usa_openai(monkeypatch):
    creado = {}

    class _OpenAI:
        def __init__(self, **kw):
            creado.update(kw)

    monkeypatch.setattr(config, "OPENAI_API_KEY", "sk-test")
    monkeypatch.setattr(config, "OPENAI_BASE_URL", None)
    monkeypatch.setitem(sys.modules, "openai", types.SimpleNamespace(OpenAI=_OpenAI))

    story_engine._client()
    assert "base_url" not in creado


def test_con_base_url_apunta_al_proveedor_alternativo(monkeypatch):
    creado = {}

    class _OpenAI:
        def __init__(self, **kw):
            creado.update(kw)

    monkeypatch.setattr(config, "OPENAI_API_KEY", "sk-test")
    monkeypatch.setattr(config, "OPENAI_BASE_URL", "https://api.kimi.com/coding/v1")
    monkeypatch.setitem(sys.modules, "openai", types.SimpleNamespace(OpenAI=_OpenAI))

    story_engine._client()
    assert creado["base_url"] == "https://api.kimi.com/coding/v1"


def test_sin_api_key_falla_temprano(monkeypatch):
    monkeypatch.setattr(config, "OPENAI_API_KEY", None)
    with pytest.raises(RuntimeError, match="OPENAI_API_KEY"):
        story_engine._client()


# --- reintento con corrección -------------------------------------------------

def test_narracion_larga_se_reintenta_con_el_error_como_feedback(monkeypatch, cache_dir):
    cliente = _FakeClient([_guion_json(160), _guion_json(120)])
    monkeypatch.setattr(story_engine, "_client", lambda: cliente)

    guion = story_engine.generate_script(CANON, ["x"])

    assert len(guion["narration_ai"].split()) == 120
    assert len(cliente.llamadas) == 2
    # El segundo intento arrastra la respuesta mala y el motivo del rechazo.
    mensajes = cliente.llamadas[1]["messages"]
    assert mensajes[-2]["role"] == "assistant"
    assert "160 palabras" in mensajes[-1]["content"]


def test_json_roto_tambien_se_reintenta(monkeypatch, cache_dir):
    cliente = _FakeClient(["{esto no es json", _guion_json(120)])
    monkeypatch.setattr(story_engine, "_client", lambda: cliente)

    guion = story_engine.generate_script(CANON, ["x"])
    assert guion["meta"]["titulo_capitulo"] == "t"


def test_se_rinde_tras_agotar_los_reintentos(monkeypatch, cache_dir):
    cliente = _FakeClient([_guion_json(200)] * 3)
    monkeypatch.setattr(story_engine, "_client", lambda: cliente)

    with pytest.raises(RuntimeError, match="3 intentos"):
        story_engine.generate_script(CANON, ["x"], max_retries=2)
    assert len(cliente.llamadas) == 3


def test_el_guion_valido_se_cachea_y_no_vuelve_a_llamar(monkeypatch, cache_dir):
    cliente = _FakeClient([_guion_json(120)])
    monkeypatch.setattr(story_engine, "_client", lambda: cliente)

    primero = story_engine.generate_script(CANON, ["x"])
    segundo = story_engine.generate_script(CANON, ["x"])

    assert primero == segundo
    assert len(cliente.llamadas) == 1, "el segundo salió de la caché"


def test_la_temperatura_sale_de_la_config(monkeypatch, cache_dir):
    monkeypatch.setattr(config, "OPENAI_TEMPERATURE", 1.0)
    cliente = _FakeClient([_guion_json(120)])
    monkeypatch.setattr(story_engine, "_client", lambda: cliente)

    story_engine.generate_script(CANON, ["x"])
    assert cliente.llamadas[0]["temperature"] == 1.0


# --- saneo editorial de participación ----------------------------------------

def test_usuario_adulto_seguro_se_sanea_sin_forzar_semilla():
    """Un alias seguro conserva la participación sin exponer puntuación."""
    audience, seed = story_engine.sanitize_audience_input(
        "Adulto.Real-OK", "comentario normal", False)

    assert audience == "AdultoRealOK"
    assert seed is False


def test_username_con_senal_de_menor_fuerza_modo_semilla():
    """Un año compatible con menor nunca llega al prompt como identidad."""
    assert story_engine.sanitize_audience_input(
        "fan2018", "comentario normal", False) == ("", True)


def test_comentario_con_senal_de_menor_fuerza_modo_semilla():
    """La señal en el comentario protege aunque el alias parezca adulto."""
    assert story_engine.sanitize_audience_input(
        "AliasAdulto", "esto lo escribió un niño", False) == ("", True)


def test_username_sin_caracteres_seguros_fuerza_modo_semilla():
    """Un alias que queda vacío tras sanear no debe vocalizarse."""
    assert story_engine.sanitize_audience_input(
        "✨✨", "comentario normal", False) == ("", True)


def test_validate_reporta_campo_obligatorio_faltante():
    """Un guion incompleto falla con el nombre del campo accionable."""
    guion = json.loads(_guion_json())
    del guion["cta_comentario"]

    with pytest.raises(ValueError, match="cta_comentario"):
        story_engine._validate(guion)
