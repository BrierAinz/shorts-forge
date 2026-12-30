"""Tests del Módulo 1 (tendencias): parseo del RSS, filtro editorial y armado de jobs."""

import sys
from pathlib import Path

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import trends_engine as te  # noqa: E402

RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:ht="https://trends.google.com/trending/rss">
  <channel>
    <item>
      <title>comet garden</title>
      <ht:approx_traffic>2000+</ht:approx_traffic>
    </item>
    <item>
      <title>accidente en la carretera</title>
      <ht:approx_traffic>5000+</ht:approx_traffic>
    </item>
    <item>
      <title>Comet Garden</title>
      <ht:approx_traffic>1000+</ht:approx_traffic>
    </item>
    <item>
      <title>solar flare</title>
    </item>
  </channel>
</rss>
"""


class _Resp:
    def __init__(self, content=b"", status=200):
        self.content = content
        self.status_code = status
        self.ok = 200 <= status < 300


@pytest.fixture
def rss_ok(monkeypatch):
    monkeypatch.setattr(te.requests, "get",
                        lambda *a, **k: _Resp(RSS.encode("utf-8")))


# --- parseo -------------------------------------------------------------------

def test_google_trends_parsea_titulo_y_trafico(rss_ok):
    items = te.google_trends("MX")
    assert [i["keyword"] for i in items] == [
        "comet garden", "accidente en la carretera", "Comet Garden", "solar flare"]
    assert items[0]["traffic"] == "2000+"
    assert items[3]["traffic"] == ""          # el item sin approx_traffic no rompe
    assert items[0]["source"] == "google:MX"


def test_fuente_caida_devuelve_vacio_sin_romper(monkeypatch):
    def boom(*a, **k):
        raise requests.ConnectionError("sin red")

    monkeypatch.setattr(te.requests, "get", boom)
    assert te.google_trends("MX", attempts=1) == []


def test_blip_de_red_reintenta_y_recupera(monkeypatch):
    calls = {"n": 0}
    sleeps = []

    def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise requests.ConnectionError("reset")
        return _Resp(RSS.encode("utf-8"))

    monkeypatch.setattr(te.requests, "get", flaky)
    items = te.google_trends(
        "MX", attempts=3, backoff_base=0.25, sleep=sleeps.append,
    )

    assert items[0]["keyword"] == "comet garden"
    assert calls["n"] == 2
    assert sleeps == [0.25]


def test_503_transitorio_reintenta_y_recupera(monkeypatch):
    responses = [_Resp(b"", 503), _Resp(RSS.encode("utf-8"))]
    calls = []

    def flaky(*a, **k):
        calls.append(1)
        return responses.pop(0)

    monkeypatch.setattr(te.requests, "get", flaky)
    items = te.google_trends("MX", attempts=3, backoff_base=0, sleep=lambda _: None)

    assert items[0]["keyword"] == "comet garden"
    assert len(calls) == 2


def test_rss_corrupto_devuelve_vacio(monkeypatch):
    monkeypatch.setattr(te.requests, "get", lambda *a, **k: _Resp(b"<rss>roto"))
    assert te.google_trends("MX") == []


def test_status_no_ok_devuelve_vacio_sin_reintentar(monkeypatch):
    calls = []

    def client_error(*a, **k):
        calls.append(1)
        return _Resp(b"", 429)

    monkeypatch.setattr(te.requests, "get", client_error)
    assert te.google_trends("MX", attempts=3) == []
    assert len(calls) == 1


# --- filtro editorial ---------------------------------------------------------

@pytest.mark.parametrize("kw", [
    "accidente en la carretera", "murió el actor", "tiroteo en escuela",
    "sismo cdmx", "elecciones 2026", "onlyfans filtrado", "guerra en ucrania",
])
def test_temas_sensibles_se_descartan(kw):
    assert not te.is_safe_topic(kw)


@pytest.mark.parametrize("kw", [
    "comet garden", "solar flare", "blue team", "nuevo album",
])
def test_temas_de_comedia_pasan(kw):
    assert te.is_safe_topic(kw)


def test_el_filtro_ignora_acentos_y_mayusculas():
    assert not te.is_safe_topic("MURIÓ el cantante")


@pytest.mark.parametrize("kw", [
    "elección presidencial 2026",
    "debate de presidentes",
    "senadores aprueban reforma",
    "diputada presenta iniciativa",
    "Partido PRI anuncia candidato",
])
def test_politica_dura_se_descarta(kw):
    """La política partidaria nunca debe llegar al guionista de comedia teen."""
    assert not te.is_safe_topic(kw)


def test_fetch_trends_filtra_y_deduplica(rss_ok):
    out = te.fetch_trends(geo="MX", limit=10)
    kws = [t["keyword"] for t in out]
    assert kws == ["comet garden", "solar flare"], \
        "descarta el accidente y el duplicado por mayúsculas"


def test_no_filter_deja_pasar_todo(rss_ok):
    out = te.fetch_trends(geo="MX", limit=10, safe_only=False)
    assert any("accidente" in t["keyword"] for t in out)


def test_limit_corta_la_lista(rss_ok):
    assert len(te.fetch_trends(geo="MX", limit=1)) == 1


# --- armado de jobs -----------------------------------------------------------

def _trends(n):
    return [{"keyword": f"kw{i}", "traffic": "", "source": "test"} for i in range(n)]


def test_build_jobs_reparte_las_tendencias_sin_repetir():
    jobs = te.build_jobs(_trends(6), count=2, trends_per_job=3)
    assert [j["slug"] for j in jobs] == ["short_001", "short_002"]
    assert jobs[0]["trends"] == ["kw0", "kw1", "kw2"]
    assert jobs[1]["trends"] == ["kw3", "kw4", "kw5"]


def test_build_jobs_omite_los_jobs_sin_material():
    jobs = te.build_jobs(_trends(3), count=3, trends_per_job=3)
    assert len(jobs) == 1, "mejor un short que tres con el mismo material"


def test_build_jobs_propaga_el_modo_de_fondo():
    jobs = te.build_jobs(_trends(3), count=1, background="ai")
    assert jobs[0]["background"] == "ai"


def test_build_jobs_sin_background_no_mete_la_clave():
    jobs = te.build_jobs(_trends(3), count=1)
    assert "background" not in jobs[0]
