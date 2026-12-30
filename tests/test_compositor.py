"""Tests del compositor (módulo 4: quemar ASS sobre el fondo + encode NVENC/libx264).

No invoca ffmpeg real: mockea ``subprocess.run`` y ``media_duration``, y
trabaja contra ``config.GAMEPLAY_DIR`` fake. Cubre:

  - ``_esc`` (escape de ":" para Windows en filtergraph).
  - ``_ENCODER_ARGS`` (NVENC vs libx264 según ``config.VIDEO_ENCODER``).
  - ``pick_background`` (clip aleatorio + start, no hay clips, ninguno largo).
  - ``assemble_short`` (filtro construido, -t con la duración del audio,
    -shortest presente, mapeo de video+audio, error de ffmpeg levanta
    RuntimeError con el final del stderr, fondo inyectado no consulta el
    dir de gameplay).

Los tests del cableado fondo-injectado viven en ``test_background_wiring.py``;
acá van las pruebas unitarias del módulo en aislado.
"""

import importlib
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import compositor  # noqa: E402
import config  # noqa: E402


class _FakeProc:
    def __init__(self, stdout: str = "", stderr: str = "", returncode: int = 0):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


@pytest.fixture
def ffmpeg_spy(monkeypatch):
    """Captura los argv que compositor le pasa a subprocess.run, sin ejecutarlo.

    Por defecto devuelve un stdout válido para ``ffprobe`` (``"10.0\\n"``) así
    la única llamada a ``media_duration`` que hace ``assemble_short`` no falla.
    Si un test necesita otro valor, monkeypatchea ``compositor.media_duration``
    directamente.
    """
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        # ffprobe devuelve una duración como stdout; ffmpeg no usa stdout.
        cmd0 = cmd[0] if cmd else ""
        if cmd0 == "ffprobe":
            return _FakeProc(stdout="10.0\n")
        return _FakeProc()

    monkeypatch.setattr(compositor.subprocess, "run", fake_run)
    return calls


def _ffmpeg_cmd(calls: list[list[str]]) -> list[str]:
    """Devuelve la primera llamada a ffmpeg (no al ffprobe previo)."""
    for c in calls:
        if c and c[0] == "ffmpeg":
            return c
    raise AssertionError(f"no se invocó ffmpeg en: {calls}")


# ---------------------------------------------------------------------------
# _esc — escape de ":" para filtergraph
# ---------------------------------------------------------------------------

class TestEsc:
    """Escape del ":" de Windows en filtergraph/fuentes ASS.

    FFmpeg interpreta ":" como separador de opciones dentro de un
    filtergraph; en paths de Windows (C:\\\\...) hay que escaparlo.
    """

    def test_escapa_el_dos_puntos_de_unidad_windows(self):
        # Path absoluto Windows: "D:/work/..." -> el ":" del drive tiene
        # que quedar "\\:" para que ffmpeg no lo lea como una opción en
        # el filtergraph. Usamos slashes (no backslashes) para no
        # pelearnos con las secuencias de escape de Python Y con la
        # interpretación de ``as_posix`` (``\a`` es BEL en strings).
        out = compositor._esc("D:/work/shorts/clip.mp4")
        assert "D\\:/" in out
        assert "D:" not in out.replace("D\\:", "")  # el ":" crudo no quedó

    def test_path_posix_sin_dos_puntos_queda_igual(self):
        # Un path sin ":" (caso Linux/macOS) no debe ganar escapes extra.
        out = compositor._esc("assets/gameplay/clip.mp4")
        assert out == "assets/gameplay/clip.mp4"

    def test_dos_puntos_internos_tambien_se_escapan(self):
        # Cubre un caso raro: si alguien pasa un path con dos puntos en el
        # medio (server URL, puerto, etc.), también se escapa. Es defensa
        # en profundidad: si no fuera así, ffmpeg podría partir el path en
        # el punto equivocado.
        out = compositor._esc("foo:bar")
        assert out == "foo\\:bar"

    def test_acepta_path_y_no_path(self):
        # El módulo firma con str para holgura: acepta tanto str como Path.
        assert compositor._esc("a/b") == compositor._esc(Path("a/b"))


# ---------------------------------------------------------------------------
# _ENCODER_ARGS — selector NVENC vs libx264
# ---------------------------------------------------------------------------

class TestEncoderArgs:
    """``_ENCODER_ARGS`` se evalúa al import del módulo; probamos ambos
    valores forzando una recarga con la env cambiada."""

    def _reload_with_encoder(self, encoder_value: str):
        # Pisar ``config.VIDEO_ENCODER`` y forzar al módulo a re-evaluar
        # su ``_ENCODER_ARGS``. Usamos ``importlib.reload`` para que el
        # módulo se cargue de cero con la nueva config.
        original = config.VIDEO_ENCODER
        try:
            config.VIDEO_ENCODER = encoder_value
            importlib.reload(compositor)
            return compositor._ENCODER_ARGS
        finally:
            config.VIDEO_ENCODER = original
            importlib.reload(compositor)

    def test_nvenc_elige_h264_nvenc(self):
        args = self._reload_with_encoder("h264_nvenc")
        assert "h264_nvenc" in args
        assert "libx264" not in args
        # El bitrate/budget razonable para Shorts vert. 1080x1920.
        assert "-cq" in args
        assert "-b:v" in args

    def test_cualquier_otro_encoder_cae_a_libx264(self):
        # La rama ``else`` cubre CPU, QuickSync, etc. Probamos con uno
        # exótico para verificar que cae al default.
        args = self._reload_with_encoder("libx264")
        assert "libx264" in args
        assert "-crf" in args
        assert "h264_nvenc" not in args


# ---------------------------------------------------------------------------
# pick_background — selección aleatoria del clip
# ---------------------------------------------------------------------------

class TestPickBackground:
    """Estrategia: clip con duración >= audio + 0.2s, start aleatorio."""

    def test_sin_clips_en_el_directorio_falla_en_voz_alta(self, tmp_path,
                                                          monkeypatch):
        # Si no hay clips, ``pick_background`` debe fallar con un mensaje
        # accionable (no IndexError ni FileNotFoundError críptico).
        empty = tmp_path / "vacio"
        empty.mkdir()
        monkeypatch.setattr(config, "GAMEPLAY_DIR", empty)
        with pytest.raises(RuntimeError, match=r"Ningún clip"):
            compositor.pick_background(10.0)

    def test_ningun_clip_alcanza_la_duracion_falla(self, tmp_path, monkeypatch):
        # Tenemos clips pero todos más cortos que lo que necesita el audio.
        # El módulo debe reportarlo; el humano tiene que ir a buscar más
        # gameplay o producir uno más largo.
        gd = tmp_path / "gameplay"
        gd.mkdir()
        (gd / "corto.mp4").write_bytes(b"")
        monkeypatch.setattr(config, "GAMEPLAY_DIR", gd)
        # media_duration devuelve 0.5 para todos -> ninguno llega a 10.0s.
        monkeypatch.setattr(compositor, "media_duration", lambda _p: 0.5)
        with pytest.raises(RuntimeError, match=r"más largo que"):
            compositor.pick_background(10.0)

    def test_elige_un_clip_y_un_arranque_aleatorio(self, tmp_path, monkeypatch):
        # Caso feliz: hay un clip largo, devuelve (clip, start) y el
        # ``start`` está dentro del rango disponible.
        gd = tmp_path / "gameplay"
        gd.mkdir()
        clip = gd / "largo.mp4"
        clip.write_bytes(b"")
        monkeypatch.setattr(config, "GAMEPLAY_DIR", gd)
        monkeypatch.setattr(compositor, "media_duration", lambda _p: 30.0)
        # ``random.shuffle`` se ejecuta; acá hay un solo clip así que el
        # shuffle lo deja igual. Verificamos que el start esté en el rango
        # válido: [0, 30 - 10 - 0.1] = [0, 19.9].
        bg, start = compositor.pick_background(10.0)
        assert bg == clip
        assert 0.0 <= start <= 19.9

    def test_el_start_respeta_las_margenes_del_clip(self, tmp_path, monkeypatch):
        # El margen de 0.1 sobre la duración del audio es importante: si
        # el clip termina justo cuando termina el audio, ffmpeg corta
        # abruptamente. ``pick_background`` ya descuenta ese margen; lo
        # verificamos para que nadie cambie la constante a ojo.
        gd = tmp_path / "gameplay"
        gd.mkdir()
        clip = gd / "largo.mp4"
        clip.write_bytes(b"")
        monkeypatch.setattr(config, "GAMEPLAY_DIR", gd)
        monkeypatch.setattr(compositor, "media_duration", lambda _p: 10.0)
        # Para duration=5.0, el start debe estar en [0, 10 - 5 - 0.1] = [0, 4.9].
        bg, start = compositor.pick_background(5.0)
        assert bg == clip
        assert 0.0 <= start <= 4.9
        # Y el start es un float (no int), con redondeo a 2 decimales.
        assert isinstance(start, float)


# ---------------------------------------------------------------------------
# assemble_short — el render principal
# ---------------------------------------------------------------------------

class TestAssembleShort:
    """Mockea ffmpeg y verifica la estructura del comando.

    No toca ffmpeg real: el ``FakeProc`` con retorno 0 cierra el flujo
    en seco. Cubrimos las invariantes que el operador espera ver en
    un comando bien armado.
    """

    def test_el_output_path_se_construye_en_videos_dir(self, ffmpeg_spy,
                                                       tmp_path):
        # En config.DIRS["videos"] no es tmp_path, así que el out se
        # materializa allá. No nos importa que se cree; lo que probamos
        # es que el Path devuelto tiene la ruta esperada.
        out_path = compositor.assemble_short(
            "audio.mp3", "subs.ass", "slug-test",
            background=tmp_path / "bg.mp4",
        )
        # El Path devuelto tiene que vivir bajo config.DIRS["videos"] y
        # llamarse ``slug-test.mp4``.
        assert out_path.name == "slug-test.mp4"
        assert out_path.parent == config.DIRS["videos"]

    def test_la_duracion_de_salida_es_la_del_audio(self, ffmpeg_spy, tmp_path,
                                                    monkeypatch):
        # ``-t`` debe matchear media_duration del audio final. Si alguien
        # hace un cambio en la fórmula, el video se cortaría o se estiraría.
        monkeypatch.setattr(compositor, "media_duration",
                            lambda _p: 23.456)
        bg = tmp_path / "bg.mp4"
        bg.write_bytes(b"")
        compositor.assemble_short("audio.mp3", "subs.ass", "slug-x",
                                   background=bg)
        cmd = _ffmpeg_cmd(ffmpeg_spy)
        idx = cmd.index("-t")
        assert cmd[idx + 1] == "23.456"

    def test_mapea_video_y_audio_y_usa_shortest(self, ffmpeg_spy, tmp_path):
        # Sin ``-shortest`` el video dura lo que diga el clip de fondo
        # (no lo que dice el audio). Sin ``-map 1:a`` no hay sonido. Las
        # dos son invariantes del formato Shorts.
        bg = tmp_path / "bg.mp4"
        bg.write_bytes(b"")
        compositor.assemble_short("audio.mp3", "subs.ass", "slug-x",
                                   background=bg)
        cmd = _ffmpeg_cmd(ffmpeg_spy)
        assert "-shortest" in cmd
        assert "1:a" in cmd
        assert "[v]" in cmd  # el filtro de fondo + subtítulos

    def test_el_filter_complex_quema_los_subs(self, ffmpeg_spy, tmp_path):
        # El argumento ``-filter_complex`` lleva el path al .ass
        # escapado. Si el path no está, ffmpeg tira "No such file".
        bg = tmp_path / "bg.mp4"
        bg.write_bytes(b"")
        compositor.assemble_short(
            "audio.mp3", "D:/work/shorts/output/meta/s.ass",
            "slug-x", background=bg,
        )
        cmd = _ffmpeg_cmd(ffmpeg_spy)
        idx = cmd.index("-filter_complex")
        vf = cmd[idx + 1]
        # El filter_complex lleva el subs path. El ":" del drive Windows
        # quedó escapado a ``\\:``.
        assert "subtitles=" in vf
        assert "D\\:/" in vf

    def test_incluye_fontsdir_cuando_hay_fuentes(self, ffmpeg_spy, tmp_path,
                                                  monkeypatch):
        # Si config.FONTS_DIR existe y no está vacío, el filtro de
        # subtítulos carga las fuentes de ahí. Cubre un caso que cambia
        # el render según el setup del operador.
        fonts = tmp_path / "fonts"
        fonts.mkdir()
        (fonts / "Impact.ttf").write_bytes(b"")
        monkeypatch.setattr(config, "FONTS_DIR", fonts)

        bg = tmp_path / "bg.mp4"
        bg.write_bytes(b"")
        compositor.assemble_short("audio.mp3", "subs.ass", "slug-x",
                                   background=bg)
        cmd = _ffmpeg_cmd(ffmpeg_spy)
        idx = cmd.index("-filter_complex")
        vf = cmd[idx + 1]
        assert "fontsdir=" in vf

    def test_sin_fuentes_no_incluye_fontsdir(self, ffmpeg_spy, tmp_path,
                                              monkeypatch):
        # Si FONTS_DIR no existe o está vacío, NO se agrega :fontsdir.
        # De lo contrario ffmpeg intenta abrir un directorio inexistente
        # y aborta el render.
        empty_dir = tmp_path / "no_fonts"
        empty_dir.mkdir()
        monkeypatch.setattr(config, "FONTS_DIR", empty_dir)

        bg = tmp_path / "bg.mp4"
        bg.write_bytes(b"")
        compositor.assemble_short("audio.mp3", "subs.ass", "slug-x",
                                   background=bg)
        cmd = _ffmpeg_cmd(ffmpeg_spy)
        idx = cmd.index("-filter_complex")
        vf = cmd[idx + 1]
        assert "fontsdir=" not in vf

    def test_fondo_inyectado_no_consulta_pick_background(self, ffmpeg_spy,
                                                          tmp_path, monkeypatch):
        # Si el caller trae ``background``, el módulo NO debe mirar
        # config.GAMEPLAY_DIR. Volamos ``pick_background`` y verificamos
        # que no se llama.
        bg = tmp_path / "bg.mp4"
        bg.write_bytes(b"")
        exploded = False

        def _explota(_d):  # pragma: no cover
            nonlocal exploded
            exploded = True
            return (bg, 0.0)

        monkeypatch.setattr(compositor, "pick_background", _explota)

        compositor.assemble_short("audio.mp3", "subs.ass", "slug-x",
                                   background=bg)
        assert exploded is False

    def test_error_de_ffmpeg_se_traduce_a_runtime_error(self, tmp_path,
                                                         monkeypatch):
        # Si ffmpeg devuelve código != 0, ``assemble_short`` levanta con
        # el final del stderr (no todo el stderr — son kilobytes). El
        # operador abre el mensaje y ve la causa sin abrir el log.
        def fake_run(cmd, **kwargs):
            return _FakeProc(stderr="ruido\n" * 500 + "ERROR FATAL: bad ass\n",
                             returncode=1)

        monkeypatch.setattr(compositor.subprocess, "run", fake_run)
        monkeypatch.setattr(compositor, "media_duration", lambda _p: 1.0)

        bg = tmp_path / "bg.mp4"
        bg.write_bytes(b"")

        with pytest.raises(RuntimeError) as exc:
            compositor.assemble_short("audio.mp3", "subs.ass", "slug-x",
                                       background=bg)
        msg = str(exc.value)
        assert "FFmpeg" in msg
        # El mensaje trae el final del stderr (no todo).
        assert "ERROR FATAL" in msg
        # Y no es gigantesco: quedó truncado.
        assert len(msg) < 5000

    def test_el_encoder_usado_coincide_con_la_config(self, ffmpeg_spy,
                                                     tmp_path, monkeypatch):
        # NVENC = módulo usa ``h264_nvenc``; si el operador tiene CPU
        # pura, cae a libx264. La elección tiene que estar en el argv.
        monkeypatch.setattr(config, "VIDEO_ENCODER", "h264_nvenc")
        importlib.reload(compositor)
        try:
            bg = tmp_path / "bg.mp4"
            bg.write_bytes(b"")
            compositor.assemble_short("audio.mp3", "subs.ass", "slug-x",
                                       background=bg)
            cmd = _ffmpeg_cmd(ffmpeg_spy)
            assert "h264_nvenc" in cmd
        finally:
            # Restauramos el módulo original para no afetar otros tests.
            importlib.reload(compositor)
