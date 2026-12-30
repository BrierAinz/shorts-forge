"""Tests del backend de voz gratuito (Edge TTS) y de la selección de backend."""

import asyncio
import json
import sys
import types
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config  # noqa: E402
import edge_tts  # noqa: E402  (tts_edge._synth hace import local; necesitamos el módulo ya cargado para parchearlo)
import main  # noqa: E402
import tts_edge  # noqa: E402

GUION = {"narration_ai": "El sujeto abrio la lonchera.", "human_voice_intro": "Reporte."}


@pytest.fixture
def dirs(monkeypatch, tmp_path):
    monkeypatch.setitem(config.DIRS, "meta", tmp_path / "meta")
    monkeypatch.setitem(config.DIRS, "audio", tmp_path / "audio")
    for d in ("meta", "audio"):
        config.DIRS[d].mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    return tmp_path


def _fake_synth(palabras):
    """Doble de _synth: escribe audio de mentira y devuelve los timestamps dados."""
    def _inner(text, voice, rate, dest):
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_bytes(b"ID3fake")
        _inner.llamadas.append({"text": text, "voice": voice, "rate": rate})
        return list(palabras)
    _inner.llamadas = []
    return _inner


def test_generate_voice_devuelve_el_mismo_shape_que_elevenlabs(monkeypatch, dirs):
    palabras = [{"word": "El", "start": 0.1, "end": 0.3},
                {"word": "sujeto", "start": 0.3, "end": 0.8}]
    synth = _fake_synth(palabras)
    monkeypatch.setattr(tts_edge, "_synth", synth)

    meta = tts_edge.generate_voice(GUION, "slug1")

    assert set(meta) >= {"slug", "audio_file_path", "model", "word_timestamps"}
    assert meta["word_timestamps"] == palabras
    assert meta["model"].startswith("edge:")
    assert Path(meta["audio_file_path"]).exists()
    assert synth.llamadas[0]["text"] == GUION["narration_ai"]


def test_sin_timestamps_falla_explicito(monkeypatch, dirs):
    """Sin word boundaries no hay subtítulos: mejor fallar que entregar un short mudo."""
    monkeypatch.setattr(tts_edge, "_synth", _fake_synth([]))
    with pytest.raises(RuntimeError, match="timestamps"):
        tts_edge.generate_voice(GUION, "slug2")


def test_la_meta_se_cachea(monkeypatch, dirs):
    synth = _fake_synth([{"word": "x", "start": 0.0, "end": 0.2}])
    monkeypatch.setattr(tts_edge, "_synth", synth)

    primera = tts_edge.generate_voice(GUION, "slug3")
    segunda = tts_edge.generate_voice(GUION, "slug3")

    assert primera == segunda
    assert len(synth.llamadas) == 1


def test_usa_la_voz_y_la_velocidad_de_la_config(monkeypatch, dirs):
    monkeypatch.setattr(config, "EDGE_VOICE", "es-AR-TomasNeural")
    monkeypatch.setattr(config, "EDGE_RATE", "+20%")
    synth = _fake_synth([{"word": "x", "start": 0.0, "end": 0.2}])
    monkeypatch.setattr(tts_edge, "_synth", synth)

    tts_edge.generate_voice(GUION, "slug4")

    assert synth.llamadas[0]["voice"] == "es-AR-TomasNeural"
    assert synth.llamadas[0]["rate"] == "+20%"


def test_generate_intro_escribe_el_placeholder(monkeypatch, dirs):
    monkeypatch.setattr(tts_edge, "_synth", _fake_synth([]))
    out = tts_edge.generate_intro("Reporte de campo entrante.", "slug5")
    assert Path(out).exists()
    assert "placeholder" in Path(out).name


# --- selección de backend en main ---------------------------------------------

def test_backend_edge_selecciona_tts_edge(monkeypatch):
    monkeypatch.setattr(config, "TTS_BACKEND", "edge")
    assert main._tts() is tts_edge


def test_backend_por_defecto_es_elevenlabs(monkeypatch):
    monkeypatch.setattr(config, "TTS_BACKEND", "elevenlabs")
    import tts_engine
    assert main._tts() is tts_engine


def test_el_json_de_jobs_con_BOM_no_rompe(tmp_path, monkeypatch):
    """Windows: Notepad y PowerShell guardan con BOM y json.loads lo rechaza."""
    jobs = tmp_path / "jobs.json"
    jobs.write_bytes(b"\xef\xbb\xbf" + json.dumps([{"slug": "s1"}]).encode("utf-8"))

    args = types.SimpleNamespace(jobs=str(jobs), dry_run=True, workers=1)
    assert main.cmd_run(args) == 0


# --- _synth: contrato con edge_tts.Communicate --------------------------------
# _synth es el único punto de contacto entre tts_edge.py y la lib edge-tts.
# Sin tests a este nivel, la conversión ticks→segundos y el manejo de chunks
# "audio" vs "WordBoundary" solo se ejercitaban en el cron de las 3:15 AM
# contra el servicio real de Microsoft. Mockeamos ``edge_tts.Communicate`` para
# ejercitar la coroutine en aislamiento: ni red ni credenciales.

def _async_iter(chunks):
    """Devuelve un async-iterable que emite los chunks dados en orden."""
    async def _gen():
        for c in chunks:
            yield c
    return _gen()


def _make_communicate_mock(chunks, capture):
    """Construye un doble de edge_tts.Communicate que emite ``chunks``.

    ``stream()`` en la lib real es un ``async def`` que retorna un
    ``AsyncGenerator`` directamente (NO un context manager). ``capture`` es
    una lista donde se guardan los kwargs con los que se construyó
    Communicate (para asserts sobre text/voice/rate/boundary).
    """
    class _FakeCommunicate:
        def __init__(self, text, voice, rate=None, boundary=None, **_extra):
            capture.append({"text": text, "voice": voice,
                            "rate": rate, "boundary": boundary})

        def stream(self):
            return _async_iter(chunks)

    return _FakeCommunicate


class TestSynthContract:
    """_synth: el contrato con edge_tts.Communicate, sin red."""

    def test_convierte_ticks_100ns_a_segundos_con_redondeo_3_decimales(self, dirs):
        """Los offsets de edge-tts vienen en unidades de 100ns. _synth los pasa
        a segundos con ``round(., 3)``. Este test fija ese contrato."""
        # 1.5s = 15_000_000 ticks; un word de 0.25s = 2_500_000 ticks.
        chunks = [
            {"type": "WordBoundary", "offset": 15_000_000,
             "duration": 2_500_000, "text": "sujeto"},
        ]
        capture = []
        with patch.object(edge_tts, "Communicate",
                          _make_communicate_mock(chunks, capture)):
            ts = tts_edge._synth("x", "es-MX-JorgeNeural", "+22%", dirs / "out.mp3")

        assert ts == [{"word": "sujeto", "start": 1.5, "end": 1.75}]

    def test_redondeo_a_tres_decimales_no_a_dos(self, dirs):
        """0.0001s = 1000 ticks. round(0.0001, 3) = 0.0, NO 0.00 truncado.

        Si en el futuro alguien cambia el redondeo a ``round(., 2)``, el
        subtitulado pierde precisión en pausas cortas entre palabras."""
        chunks = [
            {"type": "WordBoundary", "offset": 1_000, "duration": 1_000, "text": "a"},
        ]
        capture = []
        with patch.object(edge_tts, "Communicate",
                          _make_communicate_mock(chunks, capture)):
            ts = tts_edge._synth("x", "es-MX-JorgeNeural", "+22%", dirs / "out.mp3")

        # round(1_000 / 10_000_000, 3) == 0.0
        assert ts == [{"word": "a", "start": 0.0, "end": 0.0}]

    def test_audio_y_wordboundary_se_procesan_en_orden(self, dirs):
        """``audio`` se escribe al archivo en el orden en que llega;
        ``WordBoundary`` se acumula en la lista de timestamps. Mezclados."""
        chunks = [
            {"type": "audio", "data": b"\x01\x02"},
            {"type": "WordBoundary", "offset": 0, "duration": 5_000_000, "text": "a"},
            {"type": "audio", "data": b"\x03\x04\x05"},
            {"type": "WordBoundary", "offset": 5_000_000, "duration": 5_000_000, "text": "b"},
        ]
        capture = []
        dest = dirs / "out.mp3"
        with patch.object(edge_tts, "Communicate",
                          _make_communicate_mock(chunks, capture)):
            ts = tts_edge._synth("hola", "es-MX-JorgeNeural", "+22%", dest)

        # El archivo queda con los bytes concatenados EN ORDEN.
        assert dest.read_bytes() == b"\x01\x02\x03\x04\x05"
        # Los timestamps conservan el orden de aparición.
        assert [t["word"] for t in ts] == ["a", "b"]
        assert ts[0] == {"word": "a", "start": 0.0, "end": 0.5}
        assert ts[1] == {"word": "b", "start": 0.5, "end": 1.0}

    def test_chunks_de_tipo_desconocido_se_ignoran(self, dirs):
        """edge-tts puede emitir tipos nuevos (p.ej. ``SentenceBoundary`` si
        boundary= se cambiara). _synth solo procesa ``audio`` y ``WordBoundary``
        y descarta el resto silenciosamente. Si un chunk desconocido se
        colara en la lista, el subtitulado traería keys espurias como
        ``word=metadata``."""
        chunks = [
            {"type": "SentenceBoundary", "offset": 0, "duration": 1},
            {"type": "audio", "data": b"\xff"},
            {"type": "TurnStart", "extra": "foo"},
            {"type": "WordBoundary", "offset": 0, "duration": 5_000_000, "text": "x"},
        ]
        capture = []
        with patch.object(edge_tts, "Communicate",
                          _make_communicate_mock(chunks, capture)):
            ts = tts_edge._synth("x", "es-MX-JorgeNeural", "+22%", dirs / "out.mp3")

        assert ts == [{"word": "x", "start": 0.0, "end": 0.5}]

    def test_solo_audio_sin_wordboundaries_no_falla(self, dirs):
        """Si edge-tts emitiera solo audio (sin WordBoundary), _synth escribe
        el archivo y devuelve lista vacía. ``generate_voice`` se encarga
        después de convertir la lista vacía en RuntimeError."""
        chunks = [{"type": "audio", "data": b"\x01\x02\x03"}]
        capture = []
        dest = dirs / "out.mp3"
        with patch.object(edge_tts, "Communicate",
                          _make_communicate_mock(chunks, capture)):
            ts = tts_edge._synth("x", "es-MX-JorgeNeural", "+22%", dest)

        assert ts == []
        assert dest.read_bytes() == b"\x01\x02\x03"

    def test_communicate_recibe_los_argumentos_del_contrato(self, dirs):
        """``boundary="WordBoundary"`` es lo único que hace que edge-tts
        emita timestamps por palabra. Si alguien borra el kwarg, el
        subtitulado se rompe en producción sin que pytest lo note — el
        test grid atrapa esa regresión."""
        capture = []
        chunks = [{"type": "WordBoundary", "offset": 0, "duration": 1,
                   "text": "x"}]
        with patch.object(edge_tts, "Communicate",
                          _make_communicate_mock(chunks, capture)):
            tts_edge._synth("el sujeto", "es-MX-JorgeNeural", "+22%",
                            dirs / "out.mp3")

        assert len(capture) == 1
        assert capture[0] == {
            "text": "el sujeto",
            "voice": "es-MX-JorgeNeural",
            "rate": "+22%",
            "boundary": "WordBoundary",
        }

    def test_dest_se_abre_en_modo_binario_para_que_sirva_para_mp3(self, dirs):
        """``open(dest, "wb")`` en tts_edge._synth: si alguien lo cambia a
        ``"w"`` (texto) el archivo mp3 queda corrupto. Verificamos que
        bytes altos (0xff, 0xfe) lleguen intactos al disco."""
        chunks = [
            {"type": "audio", "data": b"\xff\xfe\xfd"},
            {"type": "audio", "data": b"\x00\x01\x02"},
        ]
        capture = []
        dest = dirs / "out.mp3"
        with patch.object(edge_tts, "Communicate",
                          _make_communicate_mock(chunks, capture)):
            tts_edge._synth("x", "es-MX-JorgeNeural", "+22%", dest)

        assert dest.read_bytes() == b"\xff\xfe\xfd\x00\x01\x02"

    def test_chunks_wordboundary_vacios_text_no_caen_a_valueerror(self, dirs):
        """edge-tts puede emitir WordBoundary con ``text=""`` (p.ej. tokens
        de puntuación o pausas). _synth no debe crashear con KeyError o
        exigir que text sea no vacío — solo propaga el word aunque venga
        vacío para que ``generate_voice`` decida qué hacer."""
        chunks = [
            {"type": "WordBoundary", "offset": 0, "duration": 1_000_000, "text": ""},
        ]
        capture = []
        with patch.object(edge_tts, "Communicate",
                          _make_communicate_mock(chunks, capture)):
            ts = tts_edge._synth("x", "es-MX-JorgeNeural", "+22%", dirs / "out.mp3")

        assert ts == [{"word": "", "start": 0.0, "end": 0.1}]
