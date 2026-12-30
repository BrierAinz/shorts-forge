"""Tests del cliente de secuencias de la Forja.

Desde que la especialidad visual vive en la Forja, este módulo solo traduce el
capítulo (canon + beats) a la petición y baja el clip: eso es lo que se prueba.
El prompting SDXL y el montaje Ken Burns tienen sus tests en el repo de la Forja.
"""

import sys
from pathlib import Path

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config  # noqa: E402
import visual_engine as ve  # noqa: E402

CANON = {
    "nivel": {"id": 2, "nombre": "La Zona del Cometa Olvidado",
              "estetica": "tuberías, cabezas parlantes lejanas",
              "estetica_en": "industrial basement of exposed pipes, concrete walls"},
    "ente": {"nombre": "El Inodoro Sigma"},
}


@pytest.fixture(autouse=True)
def entorno(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "FORJA_AGENT_TOKEN", "tok-test")
    monkeypatch.setattr(config, "FORJA_API_URL", "http://forja.test:8000")
    monkeypatch.setattr(config, "OUTPUT", tmp_path)
    for var in ("SECONDS_PER_IMAGE", "CROSSFADE_SECONDS", "BACKGROUND_DIM",
                "FORJA_MODEL", "FORJA_IMAGE_W", "FORJA_IMAGE_H", "FORJA_STEPS"):
        monkeypatch.delenv(var, raising=False)


class _Resp:
    def __init__(self, status=200, payload=None, text="", content=b""):
        self.status_code = status
        self.ok = 200 <= status < 300
        self._payload = payload
        self.text = text
        self._content = content

    def json(self):
        if self._payload is None:
            raise ValueError("sin json")
        return self._payload

    def iter_content(self, chunk_size=1):
        yield self._content

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


_OK = {"video": "s.mp4", "video_url": "/api/v1/videos/s.mp4", "images": ["00.png"],
       "image_urls": [], "n_images": 3, "reused": 0, "elapsed_s": 12.5}


def _mock_forja(monkeypatch, payload=_OK, status=200, capturado=None):
    def fake_post(url, json=None, headers=None, timeout=None):
        if capturado is not None:
            capturado.update({"url": url, "json": json, "headers": headers, "timeout": timeout})
        return _Resp(status, payload, text="detalle")

    def fake_get(url, headers=None, stream=None, timeout=None):
        return _Resp(200, content=b"MP4DATA")

    monkeypatch.setattr(ve.requests, "post", fake_post)
    monkeypatch.setattr(ve.requests, "get", fake_get)


# --- traducción del capítulo a la petición ------------------------------------

def test_manda_la_estetica_en_ingles_como_escena(monkeypatch):
    cap = {}
    _mock_forja(monkeypatch, capturado=cap)

    ve.build_ai_background(CANON, None, 15.0, "slug1")

    assert cap["url"] == "http://forja.test:8000/api/v1/agent/sequence"
    assert cap["json"]["scene"] == "industrial basement of exposed pipes, concrete walls"
    assert cap["json"]["duration_s"] == 15.0
    assert cap["json"]["cache_key"] == "slug1"
    assert cap["headers"]["X-Forja-Token"] == "tok-test"


def test_sin_estetica_en_cae_a_la_espanola():
    canon = {"nivel": {"estetica": "solo español"}, "ente": {}}
    assert ve.scene_from_canon(canon) == "solo español"


def test_los_beats_del_guion_viajan_a_la_forja(monkeypatch):
    cap = {}
    _mock_forja(monkeypatch, capturado=cap)
    guion = {"visual_beats": ["flooded stalls", "  ", "dripping pipes"]}

    ve.build_ai_background(CANON, guion, 20.0, "slug2")

    assert cap["json"]["beats"] == ["flooded stalls", "dripping pipes"], "los vacíos se filtran"


def test_las_env_de_ajuste_se_propagan(monkeypatch):
    cap = {}
    _mock_forja(monkeypatch, capturado=cap)
    monkeypatch.setenv("SECONDS_PER_IMAGE", "7")
    monkeypatch.setenv("CROSSFADE_SECONDS", "0.9")
    monkeypatch.setenv("BACKGROUND_DIM", "0.3")
    monkeypatch.setenv("FORJA_STEPS", "30")
    monkeypatch.setenv("FORJA_MODEL", "SOL-ILv1")

    ve.build_ai_background(CANON, None, 30.0, "slug3")

    assert cap["json"]["seconds_per_image"] == 7
    assert cap["json"]["crossfade_s"] == 0.9
    assert cap["json"]["dim"] == 0.3
    assert cap["json"]["steps"] == 30
    assert cap["json"]["model"] == "SOL-ILv1"


def test_force_se_reenvia_para_invalidar_la_cache(monkeypatch):
    cap = {}
    _mock_forja(monkeypatch, capturado=cap)

    ve.build_ai_background(CANON, None, 10.0, "slug4", force=True)
    assert cap["json"]["force"] is True


def test_el_presupuesto_http_cuenta_todas_las_imagenes(monkeypatch):
    """Bug real: presupuestar una sola imagen abandonaba la secuencia a la mitad."""
    cap = {}
    _mock_forja(monkeypatch, capturado=cap)
    monkeypatch.setenv("SECONDS_PER_IMAGE", "7")
    monkeypatch.setenv("FORJA_IMAGE_TIMEOUT", "180")

    ve.build_ai_background(CANON, None, 50.0, "slug5")   # 8 imágenes

    assert cap["json"]["timeout"] == 180, "el servidor recibe el timeout POR IMAGEN"
    assert cap["timeout"] == 8 * 180 + 120, "el cliente espera por la secuencia entera"


def test_una_sola_imagen_tambien_tiene_presupuesto(monkeypatch):
    cap = {}
    _mock_forja(monkeypatch, capturado=cap)
    monkeypatch.setenv("SECONDS_PER_IMAGE", "60")
    monkeypatch.setenv("FORJA_IMAGE_TIMEOUT", "180")

    ve.build_ai_background(CANON, None, 10.0, "slug5b")
    assert cap["timeout"] == 300


# --- descarga del clip --------------------------------------------------------

def test_el_clip_se_baja_a_output_video_bg(monkeypatch, tmp_path):
    _mock_forja(monkeypatch)

    out = ve.build_ai_background(CANON, None, 12.0, "slug6")

    assert out == tmp_path / "video_bg" / "slug6_bg.mp4"
    assert out.read_bytes() == b"MP4DATA"


# --- errores ------------------------------------------------------------------

def test_sin_token_error_explicito(monkeypatch):
    monkeypatch.setattr(config, "FORJA_AGENT_TOKEN", None)
    with pytest.raises(ve.ForjaError, match="FORJA_AGENT_TOKEN"):
        ve.build_ai_background(CANON, None, 10.0, "x")


@pytest.mark.parametrize("status,fragmento", [
    (401, "token"), (403, "token"), (503, "ComfyUI"), (504, "timeout"), (500, "500"),
])
def test_los_status_se_traducen_a_mensajes_accionables(monkeypatch, status, fragmento):
    _mock_forja(monkeypatch, status=status)
    with pytest.raises(ve.ForjaError, match=fragmento):
        ve.build_ai_background(CANON, None, 10.0, "x")


def test_conexion_caida_sugiere_levantar_la_forja(monkeypatch):
    def boom(*a, **k):
        raise requests.ConnectionError("refused")

    monkeypatch.setattr(ve.requests, "post", boom)
    with pytest.raises(ve.ForjaError, match="forja.ps1"):
        ve.build_ai_background(CANON, None, 10.0, "x")


def test_health_devuelve_false_si_no_hay_forja(monkeypatch):
    def boom(*a, **k):
        raise requests.ConnectionError("refused")

    monkeypatch.setattr(ve.requests, "get", boom)
    assert ve.forja_health() is False


def test_descarga_reintenta_conexion_transitoria(monkeypatch, tmp_path):
    """Un corte breve al bajar el MP4 no debe desperdiciar la secuencia generada."""
    calls = {"n": 0}
    sleeps = []

    def fake_get(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise requests.ConnectionError("reset")
        return _Resp(200, content=b"MP4-RECUPERADO")

    monkeypatch.setattr(ve.requests, "get", fake_get)
    out = ve._download_video(
        "/api/v1/videos/x.mp4", "retry-conn", sleep=sleeps.append,
    )

    assert calls["n"] == 2
    assert sleeps == [0.5]
    assert out == tmp_path / "video_bg" / "retry-conn_bg.mp4"
    assert out.read_bytes() == b"MP4-RECUPERADO"


def test_descarga_reintenta_503_transitorio(monkeypatch):
    """Un 503 de descarga es transitorio; el segundo GET puede recuperar el clip."""
    responses = [_Resp(503), _Resp(200, content=b"MP4")]
    sleeps = []

    def fake_get(*a, **k):
        return responses.pop(0)

    monkeypatch.setattr(ve.requests, "get", fake_get)
    ve._download_video(
        "/api/v1/videos/x.mp4", "retry-503", sleep=sleeps.append,
    )

    assert responses == []
    assert sleeps == [0.5]


def test_descarga_agota_reintentos_de_timeout(monkeypatch):
    """Un timeout persistente conserva el error operativo después del backoff."""
    calls = {"n": 0}
    sleeps = []

    def boom(*a, **k):
        calls["n"] += 1
        raise requests.Timeout("slow")

    monkeypatch.setattr(ve.requests, "get", boom)
    with pytest.raises(ve.ForjaError, match="descargar"):
        ve._download_video(
            "/api/v1/videos/x.mp4", "retry-timeout",
            attempts=3, sleep=sleeps.append,
        )

    assert calls["n"] == 3
    assert sleeps == [0.5, 1.0]


def test_descarga_404_no_se_reintenta(monkeypatch):
    """Un video inexistente no aparecerá por repetir el mismo GET."""
    calls = {"n": 0}

    def fake_get(*a, **k):
        calls["n"] += 1
        return _Resp(404)

    monkeypatch.setattr(ve.requests, "get", fake_get)
    with pytest.raises(ve.ForjaError, match="404"):
        ve._download_video(
            "/api/v1/videos/x.mp4", "no-retry-404",
            sleep=lambda _: pytest.fail("un 404 no debe esperar ni reintentar"),
        )

    assert calls["n"] == 1
