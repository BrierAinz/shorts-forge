"""Tests de audio_assembler (módulo 3: medir/concatenar audio, offset de timestamps).

No invoca ffmpeg/ffprobe reales: mockea ``subprocess.run`` y verifica el
cableado (qué recibe ffmpeg, qué retorna) y los caminos de error.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import audio_assembler  # noqa: E402


class _FakeProc:
    def __init__(self, stdout: str = "", stderr: str = "", returncode: int = 0):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


@pytest.fixture
def fake_run(monkeypatch):
    """Captura los argv que ``audio_assembler._run`` le pasa a subprocess.run."""
    calls: list[list[str]] = []

    def _run(cmd, **kwargs):
        calls.append(list(cmd))
        return _FakeProc(stdout="0.000\n")

    monkeypatch.setattr(audio_assembler.subprocess, "run", _run)
    return calls


# --- media_duration ---------------------------------------------------------


def test_media_duration_parsea_ffprobe_correctamente(fake_run):
    """Sabe leer la única línea numérica que emite ffprobe con -of default."""
    fake_run_result = _FakeProc(stdout="12.345678\n")
    # Para este test puntual devolvemos un stdout específico.
    audio_assembler.subprocess.run = lambda *a, **k: fake_run_result  # type: ignore

    assert audio_assembler.media_duration("a.mp3") == 12.345678


def test_media_duration_usa_ffprobe_y_show_entries(fake_run):
    """El argv invoca ffprobe con los flags exactos que el módulo declara."""
    audio_assembler.media_duration("foo.mp3")
    cmd = fake_run[0]
    assert cmd[0] == "ffprobe"
    assert "-show_entries" in cmd
    assert "format=duration" in cmd
    assert "foo.mp3" in cmd


# --- assemble_audio ---------------------------------------------------------


def test_assemble_audio_llama_ffprobe_y_ffmpeg_en_orden(fake_run, tmp_path):
    """Concatena intro + narración: primero mide la intro, después concatena."""
    intro = tmp_path / "intro.mp3"
    narr = tmp_path / "narr.mp3"
    out = tmp_path / "out.mp3"
    intro.write_bytes(b"")
    narr.write_bytes(b"")
    # Primer run (ffprobe) devuelve 3.5; el resto (ffmpeg) no importa.
    responses = [_FakeProc(stdout="3.500000\n"), _FakeProc()]

    def _run(cmd, **kwargs):
        fake_run.append(list(cmd))
        return responses[len(fake_run) - 1]

    audio_assembler.subprocess.run = _run  # type: ignore

    ruta, intro_dur = audio_assembler.assemble_audio(str(intro), str(narr), str(out))

    assert ruta == str(out)
    assert intro_dur == 3.5
    # El segundo comando es la concatenación con ffmpeg.
    assert fake_run[1][0] == "ffmpeg"
    assert "concat=n=2:v=0:a=1" in " ".join(fake_run[1])


def test_assemble_audio_crea_el_directorio_de_salida_si_no_existe(fake_run, tmp_path):
    """El directorio de ``out`` se crea automáticamente; no falle si falta."""
    out = tmp_path / "no_existe" / "out.mp3"
    audio_assembler.subprocess.run = lambda *a, **k: _FakeProc(stdout="0.0\n")  # type: ignore

    audio_assembler.assemble_audio("a.mp3", "b.mp3", str(out))

    assert out.parent.exists()


# --- _run (manejador de errores) -------------------------------------------


def test_run_propaga_el_stderr_cuando_ffmpeg_falla(monkeypatch):
    """Si subprocess devuelve código != 0, ``_run`` levanta con el final del stderr."""
    def _fake(cmd, **kwargs):
        return _FakeProc(stderr="líneas largas\n" * 200 + "ERROR FATAL\n", returncode=1)

    monkeypatch.setattr(audio_assembler.subprocess, "run", _fake)

    with pytest.raises(RuntimeError) as exc:
        audio_assembler._run(["ffmpeg", "-i", "in.mp3"])
    msg = str(exc.value)
    assert "ffmpeg" in msg and "-i" in msg
    # El mensaje sólo trae el final del stderr (no se trae todo), pero trae
    # el error fatal.
    assert "ERROR FATAL" in msg


# --- offset_timestamps (puro) ----------------------------------------------


def test_offset_timestamps_suma_el_offset_y_redondea_a_3_decimales():
    """Cada palabra gana el offset en start y end, redondeada a 3 decimales."""
    palabras = [
        {"word": "hola", "start": 0.0, "end": 0.123},
        {"word": "mundo", "start": 0.5, "end": 1.0},
    ]
    out = audio_assembler.offset_timestamps(palabras, 2.5)

    assert out == [
        {"word": "hola", "start": 2.5, "end": 2.623},
        {"word": "mundo", "start": 3.0, "end": 3.5},
    ]


def test_offset_timestamps_no_muta_la_entrada():
    """La lista original queda intacta (la salida es una lista nueva)."""
    palabras = [{"word": "a", "start": 0.0, "end": 0.5}]
    copia = [{"word": "a", "start": 0.0, "end": 0.5}]
    audio_assembler.offset_timestamps(palabras, 1.0)
    assert palabras == copia


def test_offset_timestamps_lista_vacia_devuelve_vacia():
    assert audio_assembler.offset_timestamps([], 5.0) == []
