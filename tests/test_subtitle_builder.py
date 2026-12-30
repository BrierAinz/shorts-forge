"""Tests del constructor de subtítulos ASS (una palabra centrada por evento)."""

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from subtitle_builder import build_ass  # noqa: E402

_EVENTO = re.compile(r"^Dialogue: 0,(\d):(\d{2}):(\d{2})\.(\d{2}),(\d):(\d{2}):(\d{2})\.(\d{2}),")


def _tiempos(ruta) -> list[tuple[float, float]]:
    fuera = []
    for linea in Path(ruta).read_text(encoding="utf-8").splitlines():
        m = _EVENTO.match(linea)
        if not m:
            continue
        h1, m1, s1, c1, h2, m2, s2, c2 = (int(g) for g in m.groups())
        fuera.append((h1 * 3600 + m1 * 60 + s1 + c1 / 100,
                      h2 * 3600 + m2 * 60 + s2 + c2 / 100))
    return fuera


def test_los_eventos_nunca_se_solapan(tmp_path):
    """Bug de producción: dos palabras encimadas ("DE" sobre "CONFUNDIDO").

    Pasa cuando hay un silencio largo: el recorte de la palabra se iba más
    allá del arranque de la siguiente.
    """
    palabras = [
        {"word": "desactualizado", "start": 20.9, "end": 21.752},
        {"word": "lo", "start": 21.762, "end": 21.9},
        {"word": "confundido", "start": 21.95, "end": 22.4},
    ]
    tiempos = _tiempos(build_ass(palabras, str(tmp_path / "s.ass")))

    for (_, fin), (inicio_sig, _) in zip(tiempos, tiempos[1:]):
        assert fin <= inicio_sig + 1e-9, f"evento hasta {fin} pisa al que arranca en {inicio_sig}"


def test_una_palabra_aislada_no_queda_clavada_en_el_silencio(tmp_path):
    palabras = [
        {"word": "uno", "start": 0.0, "end": 0.3},
        {"word": "dos", "start": 5.0, "end": 5.4},
    ]
    tiempos = _tiempos(build_ass(palabras, str(tmp_path / "s.ass")))

    # El primer evento se recorta cerca de su fin real, no se estira 5s.
    assert tiempos[0][1] < 1.0


def test_palabras_pegadas_usan_el_arranque_de_la_siguiente(tmp_path):
    palabras = [
        {"word": "rapido", "start": 1.0, "end": 1.2},
        {"word": "seguido", "start": 1.25, "end": 1.5},
    ]
    tiempos = _tiempos(build_ass(palabras, str(tmp_path / "s.ass")))
    assert tiempos[0][1] == 1.25


def test_la_ultima_palabra_se_extiende_un_poco(tmp_path):
    """Sin palabra siguiente se estira un poco más allá de su fin, sin colgarse."""
    palabras = [{"word": "final", "start": 2.0, "end": 2.4}]
    inicio, fin = _tiempos(build_ass(palabras, str(tmp_path / "s.ass")))[0]

    assert inicio == 2.0
    assert 2.4 < fin <= 2.6


def test_todo_evento_tiene_duracion_positiva(tmp_path):
    palabras = [
        {"word": "a", "start": 1.0, "end": 1.0},
        {"word": "b", "start": 1.0, "end": 1.3},
    ]
    tiempos = _tiempos(build_ass(palabras, str(tmp_path / "s.ass")))
    for inicio, fin in tiempos:
        assert fin > inicio


def test_las_palabras_van_en_mayuscula(tmp_path):
    ruta = build_ass([{"word": "silencio", "start": 0.0, "end": 0.4}], str(tmp_path / "s.ass"))
    assert "SILENCIO" in Path(ruta).read_text(encoding="utf-8")
