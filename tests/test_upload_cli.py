"""Tests del wiring CLI de ``python main.py upload`` (sub-comando ``--upload``).

Cubre el slice 5 del módulo de subida: dry-run de un slug específico desde
el CLI. Estos tests no tocan red ni credenciales: ejercitan ``main.cmd_upload``
contra un manifest y unos ``.mp4`` sintéticos en ``tmp_path``.

Las reglas duras del proyecto dicen que este CLI NUNCA hace el POST real
(la activación la hace el operador a mano), así que los tests verifican
explícitamente que ``dry_run=True`` y ``video_id is None``.
"""

import json
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main  # noqa: E402
import config  # noqa: E402


def _make_manifest(ruta: Path, entries: list[dict]) -> None:
    ruta.parent.mkdir(parents=True, exist_ok=True)
    ruta.write_text(json.dumps(entries, ensure_ascii=False, indent=2),
                    encoding="utf-8")


def _make_video(ruta: Path) -> Path:
    """Crea un mp4 fake. El wrapper sólo necesita que el archivo exista
    y se pueda abrir (``Path.read_bytes``); los tests no decodifican
    pixeles.
    """
    ruta.parent.mkdir(parents=True, exist_ok=True)
    ruta.write_bytes(b"\x00" * 32)
    return ruta


def _args(**overrides):
    """Arma el ``types.SimpleNamespace`` que ``cmd_upload`` espera."""
    base = {
        "manifest": None,            # se setea en cada test
        "videos_dir": None,          # idem
        "upload_target": None,
        "as_json": False,
        "do_list": True,             # default; lo sobreescribimos en cada test
        "do_preview": True,
        "privacy": None,
    }
    base.update(overrides)
    return types.SimpleNamespace(**base)


def test_upload_sin_slug_lista_como_antes(monkeypatch, tmp_path, capsys):
    """Compatibilidad: sin ``--upload``, hace revisión matutina (default)."""
    manifest = tmp_path / "manifest.json"
    vid = _make_video(tmp_path / "videos" / "foo.mp4")
    _make_manifest(manifest, [
        {"slug": "foo", "status": "ok", "titulo": "Foo",
         "video": str(vid), "duracion_s": 30.0},
    ])
    # mockeamos el OUTPUT default de config
    monkeypatch.setattr(config, "OUTPUT", tmp_path)
    monkeypatch.setitem(config.DIRS, "videos", tmp_path / "videos")

    args = _args(manifest=str(manifest))
    rc = main.cmd_upload(args)
    assert rc == 0
    out = capsys.readouterr().out
    assert "foo" in out and "ready" in out


def test_upload_dry_run_imprime_metadata_en_texto(monkeypatch, tmp_path, capsys):
    manifest = tmp_path / "manifest.json"
    vid = _make_video(tmp_path / "videos" / "foo.mp4")
    _make_manifest(manifest, [
        {"slug": "foo", "status": "ok", "titulo": "Pasillo 1",
         "video": str(vid), "duracion_s": 30.0},
    ])
    monkeypatch.setattr(config, "OUTPUT", tmp_path)
    monkeypatch.setitem(config.DIRS, "videos", tmp_path / "videos")

    args = _args(manifest=str(manifest), upload_target="foo")
    rc = main.cmd_upload(args)
    assert rc == 0
    out = capsys.readouterr().out
    assert "DRY RUN" in out
    assert "foo" in out
    assert "Pasillo 1" in out           # título que se mandaría
    assert "video_id        = None" in out
    assert "madeForKids     = False" in out
    assert "selfDeclaredMFK" in out and "False" in out


def test_upload_dry_run_json_tiene_estructura_completa(monkeypatch, tmp_path, capsys):
    manifest = tmp_path / "manifest.json"
    vid = _make_video(tmp_path / "videos" / "foo.mp4")
    _make_manifest(manifest, [
        {"slug": "foo", "status": "ok", "titulo": "Pasillo 1",
         "video": str(vid), "duracion_s": 30.0},
    ])
    monkeypatch.setattr(config, "OUTPUT", tmp_path)
    monkeypatch.setitem(config.DIRS, "videos", tmp_path / "videos")

    args = _args(manifest=str(manifest), upload_target="foo", as_json=True)
    rc = main.cmd_upload(args)
    assert rc == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert payload["video_id"] is None        # dry-run nunca devuelve id
    assert payload["slug"] == "foo"
    assert payload["privacyStatus"] == "private"   # default del módulo
    meta = payload["metadata"]
    assert meta["snippet"]["title"] == "Pasillo 1"
    assert meta["snippet"]["selfDeclaredMadeForKids"] is False
    assert meta["status"]["privacyStatus"] == "private"
    assert meta["status"]["madeForKids"] is False


def test_upload_respeta_privacy_flag(monkeypatch, tmp_path, capsys):
    manifest = tmp_path / "manifest.json"
    vid = _make_video(tmp_path / "videos" / "foo.mp4")
    _make_manifest(manifest, [
        {"slug": "foo", "status": "ok", "titulo": "Pasillo 1",
         "video": str(vid), "duracion_s": 30.0},
    ])
    monkeypatch.setattr(config, "OUTPUT", tmp_path)
    monkeypatch.setitem(config.DIRS, "videos", tmp_path / "videos")

    args = _args(manifest=str(manifest), upload_target="foo",
                 privacy="unlisted", as_json=True)
    rc = main.cmd_upload(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["privacyStatus"] == "unlisted"
    assert payload["metadata"]["status"]["privacyStatus"] == "unlisted"


def test_upload_slug_no_ready_devuelve_exit_3(monkeypatch, tmp_path, capsys):
    """Slug que está en el manifest pero con status != 'ok'."""
    manifest = tmp_path / "manifest.json"
    _make_manifest(manifest, [
        {"slug": "broken", "status": "error", "error": "boom"},
    ])
    monkeypatch.setattr(config, "OUTPUT", tmp_path)
    monkeypatch.setitem(config.DIRS, "videos", tmp_path / "videos")

    args = _args(manifest=str(manifest), upload_target="broken")
    rc = main.cmd_upload(args)
    assert rc == 3
    err = capsys.readouterr().err
    assert "broken" in err and "ready" in err


def test_upload_slug_inexistente_devuelve_exit_3(monkeypatch, tmp_path, capsys):
    """Slug que no aparece en el manifest → listo, pero al dry-run no lo
    encuentro en el archivo crudo. Mismo exit code."""
    manifest = tmp_path / "manifest.json"
    _make_manifest(manifest, [
        {"slug": "foo", "status": "ok", "titulo": "Foo",
         "video": str(tmp_path / "videos" / "foo.mp4"), "duracion_s": 30.0},
    ])
    monkeypatch.setattr(config, "OUTPUT", tmp_path)
    monkeypatch.setitem(config.DIRS, "videos", tmp_path / "videos")

    args = _args(manifest=str(manifest), upload_target="nope")
    rc = main.cmd_upload(args)
    assert rc == 3


def test_upload_sin_manifest_para_cualquier_slug_devuelve_exit_3(monkeypatch, tmp_path, capsys):
    """Si el manifest no existe en disco, el slug tampoco va a estar.

    ``list_shorts`` ya tolera manifest ausente y devuelve lista vacía,
    así que el corte con mensaje aparece cuando ``next(...)`` no
    encuentra el slug. Sólo verificamos que NO haya traceback: el
    exit code distinto de 0 y un mensaje a stderr.
    """
    monkeypatch.setattr(config, "OUTPUT", tmp_path)
    monkeypatch.setitem(config.DIRS, "videos", tmp_path / "videos")

    args = _args(manifest=str(tmp_path / "no.json"), upload_target="foo")
    rc = main.cmd_upload(args)
    assert rc == 3
    err = capsys.readouterr().err
    assert err.strip() != ""          # hubo mensaje, no traceback


def test_upload_privacy_invalida_lo_normaliza_es_estricto(monkeypatch, tmp_path, capsys):
    """El módulo ``youtube_uploader`` es ESTRICTO con ``privacy``: un valor
    fuera de ``VISIBILITY_CHOICES`` levanta ``ValueError`` (no baja al
    default silenciosamente). argparse nunca va a dejarlo llegar porque
    filtra por ``choices=``, pero si programáticamente se llama directo
    con un valor raro, la falla explícita es la postura correcta.

    El caso real es: el caller se entera de que le pasó fruta y arregla
    el CLI, en vez de subir todo como 'private' sin querer.
    """
    from youtube_uploader import validate_privacy
    with pytest.raises(ValueError, match="privacy"):
        validate_privacy("censored")
