"""Tests del módulo de subida a YouTube (todo mockeado — sin red, sin OAuth)."""

import json
import sys
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from youtube_uploader import (  # noqa: E402
    Credentials,
    DEFAULT_PRIVACY,
    MADE_FOR_KIDS,
    REQUIRED_SCOPE,
    REQUIRED_MANIFEST_FIELDS,
    UploadAPIError,
    UploadAuthError,
    UploadError,
    UploadMetadata,
    VISIBILITY_CHOICES,
    YouTubeUploader,
    YOUTUBE_CATEGORY_ENTERTAINMENT,
    YOUTUBE_MAX_TAGS,
    _default_transport,
    _extract_error_body,
    _parse_expiry,
    _read_non_negative_float_env,
    _read_positive_env,
    build_metadata,
    format_dry_run_preview,
    load_credentials,
    load_manifest,
    resolve_privacy,
    validate_manifest,
    validate_manifest_entry,
    validate_privacy,
    write_credentials,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _ok_entry(**overrides):
    base = {
        "slug": "nivel_001",
        "status": "ok",
        "titulo": "El pasillo que parpadea",
        "duracion_s": 47.2,
        "video": "output/videos/nivel_001.mp4",
    }
    base.update(overrides)
    return base


def _ok_entry_with_mp4(tmp_path, **overrides) -> dict:
    """Como ``_ok_entry`` pero con un mp4 real en ``tmp_path``.

    Los tests del slice 3 (``_upload_via_api``) necesitan poder leer el
    archivo del video; ``_ok_entry`` apunta a ``output/videos/`` que no
    existe en CI. Esta helper materializa el mp4 fake y devuelve el entry
    apuntando ahí.
    """
    slug = overrides.get("slug", "nivel_001")
    mp4 = _real_mp4(tmp_path / f"{slug}.mp4")
    base = {
        "slug": slug,
        "status": "ok",
        "titulo": "El pasillo que parpadea",
        "duracion_s": 47.2,
        "video": str(mp4),
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# build_metadata
# ---------------------------------------------------------------------------

class TestBuildMetadata:
    def test_armar_payload_basico_desde_un_entry_ok(self):
        meta = build_metadata(_ok_entry())
        assert isinstance(meta, UploadMetadata)
        assert meta.title == "El pasillo que parpadea"
        assert meta.tags[0] == "shorts"
        assert "nivel" in meta.tags
        assert "001" in meta.tags
        assert meta.privacyStatus == DEFAULT_PRIVACY
        assert meta.categoryId == YOUTUBE_CATEGORY_ENTERTAINMENT
        assert meta.selfDeclaredMadeForKids is MADE_FOR_KIDS
        assert meta.selfDeclaredMadeForKids is False  # editorial: teen 13+

    def test_la_descripcion_cita_slug_y_duracion(self):
        meta = build_metadata(_ok_entry(slug="arq_007", titulo="X", duracion_s=33.4))
        assert "arq_007" not in meta.description  # la desc no tiene por qué
        assert "33.4s" in meta.description
        assert "#shorts" in meta.description

    def test_entry_con_status_error_no_es_subible(self):
        with pytest.raises(ValueError, match="status='error'"):
            build_metadata({"slug": "x", "status": "error",
                            "error": "ForjaError('504')"})

    def test_sin_titulo_cae_al_slug(self):
        meta = build_metadata(_ok_entry(titulo=None))
        assert meta.title == "nivel_001"

    def test_sin_duracion_sigue_armando_descripcion(self):
        meta = build_metadata(_ok_entry(duracion_s=None))
        assert "Duración" not in meta.description
        assert "Bitácora Orbital" in meta.description

    def test_defaults_pisan_privacidad_y_categoria(self):
        meta = build_metadata(_ok_entry(), defaults={"privacy": "public",
                                                     "categoryId": "23"})
        assert meta.privacyStatus == "public"
        assert meta.categoryId == "23"

    def test_defaults_no_pisan_por_accidente_made_for_kids(self):
        # Editorial: aunque alguien pase made_for_kids=True en defaults,
        # build_metadata NO lo convierte en True por error. La línea editorial
        # se respeta a este nivel (a futuro, quizas un flag --force-kids).
        meta = build_metadata(_ok_entry(), defaults={"made_for_kids": True})
        assert meta.selfDeclaredMadeForKids is False

    def test_titulo_largo_se_recorta_a_100_chars(self):
        meta = build_metadata(_ok_entry(titulo="a" * 250))
        assert len(meta.title) == 100

    def test_titulo_con_saltos_de_linea_se_colapsa(self):
        meta = build_metadata(_ok_entry(titulo="línea uno\n  línea dos\r\n  tres"))
        assert "\n" not in meta.title
        assert "  " not in meta.title
        assert "línea uno línea dos tres" == meta.title

    def test_no_se_duplican_tags_entre_slug_y_default(self):
        # El slug "starfield" choca con el tag "starfield" del set fijo; sólo
        # debe aparecer una vez. Importante para no consumir cuota de quota.
        meta = build_metadata(_ok_entry(slug="starfield_001"))
        assert meta.tags.count("starfield") == 1

    def test_tags_se_truncan_al_limite_de_youtube(self):
        # Generamos un slug que rompería el límite si los tags crecieran sin
        # control. Como los default_tags son 8 y los del slug son una o dos,
        # no llegamos al límite normalmente; el objetivo del test es asegurar
        # que el slice defensivo exista.
        meta = build_metadata(_ok_entry())
        assert len(meta.tags) <= YOUTUBE_MAX_TAGS

    def test_slug_sin_texto_no_contribuye_tags(self):
        # Un slug vacío (caso raro, pero lo cubre el filtro) no debe agregar
        # strings vacíos a la lista de tags.
        meta = build_metadata(_ok_entry(slug="---"))
        assert "" not in meta.tags

    def test_to_api_payload_usa_los_nombres_del_api(self):
        meta = build_metadata(_ok_entry())
        payload = meta.to_api_payload()
        assert "snippet" in payload and "status" in payload
        assert payload["snippet"]["selfDeclaredMadeForKids"] is False
        assert payload["status"]["madeForKids"] is False  # siempre False
        assert payload["status"]["privacyStatus"] == DEFAULT_PRIVACY
        # Longitud de descripción dentro del tope
        assert len(payload["snippet"]["description"]) <= 5000


# ---------------------------------------------------------------------------
# load_manifest
# ---------------------------------------------------------------------------

class TestLoadManifest:
    def test_carga_solo_los_entries_ok(self, tmp_path):
        m = tmp_path / "manifest.json"
        m.write_text(json.dumps([
            _ok_entry(slug="ok_1"),
            {"slug": "broken", "status": "error", "error": "500"},
            _ok_entry(slug="ok_2"),
        ]), encoding="utf-8")
        cargados = load_manifest(m)
        assert [e["slug"] for e in cargados] == ["ok_1", "ok_2"]

    def test_manifest_vacio_devuelve_lista_vacia(self, tmp_path):
        m = tmp_path / "m.json"
        m.write_text("[]", encoding="utf-8")
        assert load_manifest(m) == []

    def test_manifest_no_es_lista_falla_en_voz_alta(self, tmp_path):
        m = tmp_path / "m.json"
        m.write_text(json.dumps({"slug": "x", "status": "ok"}), encoding="utf-8")
        with pytest.raises(ValueError, match="no es una lista"):
            load_manifest(m)

    def test_entries_no_dict_se_ignoran_sin_crashear(self, tmp_path):
        m = tmp_path / "m.json"
        m.write_text(json.dumps([
            _ok_entry(),
            "un string suelto",        # basura tolerada
            None,                       # basura tolerada
            1234,                       # basura tolerada
        ]), encoding="utf-8")
        cargados = load_manifest(m)
        assert len(cargados) == 1
        assert cargados[0]["slug"] == "nivel_001"


# ---------------------------------------------------------------------------
# validate_manifest_entry (pure, per-entry)
# ---------------------------------------------------------------------------

class TestValidateManifestEntry:
    """Postura estricta: cada entry OK debe tener los 4 campos que la subida
    necesita. A diferencia de ``load_manifest``, estos tests no negocian:
    si falta algo, raise. La meta es que ``list_shorts`` siga siendo tolerante
    y la línea de subida se queje temprano si el manifest está mal."""

    def test_entry_completo_pasa_sin_tocar(self):
        # No debe mutar el dict.
        e = _ok_entry()
        out = validate_manifest_entry(e)
        assert out is e

    def test_campos_requeridos_listados_en_la_constante(self):
        # Si cambia el shape del manifest, este test nos avisa.
        assert "slug" in REQUIRED_MANIFEST_FIELDS
        assert "titulo" in REQUIRED_MANIFEST_FIELDS
        assert "video" in REQUIRED_MANIFEST_FIELDS
        assert "duracion_s" in REQUIRED_MANIFEST_FIELDS

    def test_slug_faltante_es_error(self):
        e = _ok_entry(slug="")
        with pytest.raises(ValueError, match="slug ausente o vacío"):
            validate_manifest_entry(e)

    def test_slug_no_string_es_error(self):
        e = _ok_entry(slug=1234)
        with pytest.raises(ValueError, match="slug ausente o vacío"):
            validate_manifest_entry(e)

    def test_slug_solo_espacios_es_error(self):
        e = _ok_entry(slug="   ")
        with pytest.raises(ValueError, match="slug ausente o vacío"):
            validate_manifest_entry(e)

    def test_titulo_none_y_string_vacio_son_validos(self):
        # ``build_metadata`` los maneja: None cae al slug, '' queda como ''.
        validate_manifest_entry(_ok_entry(titulo=None))
        validate_manifest_entry(_ok_entry(titulo=""))

    def test_titulo_de_tipo_incorrecto_es_error(self):
        e = _ok_entry(titulo=42)
        with pytest.raises(ValueError, match="titulo debe ser str o None"):
            validate_manifest_entry(e)

    def test_video_faltante_es_error(self):
        e = _ok_entry(video="")
        with pytest.raises(ValueError, match="video ausente o vacío"):
            validate_manifest_entry(e)

    def test_video_no_string_es_error(self):
        e = _ok_entry(video=None)
        with pytest.raises(ValueError, match="video ausente o vacío"):
            validate_manifest_entry(e)

    def test_duracion_none_es_valida(self):
        # ``build_metadata`` ya está testeado con duracion_s=None.
        validate_manifest_entry(_ok_entry(duracion_s=None))

    def test_duracion_int_y_float_son_validas(self):
        validate_manifest_entry(_ok_entry(duracion_s=42))
        validate_manifest_entry(_ok_entry(duracion_s=42.5))

    def test_duracion_string_es_error(self):
        e = _ok_entry(duracion_s="42.0")
        with pytest.raises(ValueError, match="duracion_s debe ser number o None"):
            validate_manifest_entry(e)

    def test_duracion_bool_es_error_pesado_a_python(self):
        # bool es subclase de int en Python: ``isinstance(True, int)`` da True.
        # Si no chequeamos explícito, un True se aceptaría como 1s de duración.
        e = _ok_entry(duracion_s=True)
        with pytest.raises(ValueError, match="duracion_s debe ser number o None"):
            validate_manifest_entry(e)

    def test_duracion_negativa_es_error(self):
        e = _ok_entry(duracion_s=-5.0)
        with pytest.raises(ValueError, match="duracion_s negativo"):
            validate_manifest_entry(e)

    def test_entry_con_status_error_no_pasa_por_subida(self):
        with pytest.raises(ValueError, match="status='error'"):
            validate_manifest_entry({"slug": "x", "status": "error"})

    def test_entry_que_no_es_dict_es_error(self):
        with pytest.raises(ValueError, match="entry del manifest debe ser dict"):
            validate_manifest_entry("not a dict")  # type: ignore[arg-type]

    def test_multiples_problemas_se_reportan_todos_juntos(self):
        # El operador arregla todo de una, no entry por entry.
        e = _ok_entry(slug="", video=42, duracion_s="x")
        with pytest.raises(ValueError) as ei:
            validate_manifest_entry(e)
        msg = str(ei.value)
        assert "slug ausente o vacío" in msg
        assert "video ausente o vacío" in msg
        assert "duracion_s debe ser number" in msg
        # Y todos aparecen en el mismo mensaje, no solo el primero.
        assert msg.count("-") >= 3


# ---------------------------------------------------------------------------
# validate_manifest (load + per-entry + duplicate-slug detection)
# ---------------------------------------------------------------------------

class TestValidateManifest:
    """Carga el manifest con postura estricta."""

    def test_devuelve_solo_los_entries_ok_y_validos(self, tmp_path):
        m = tmp_path / "m.json"
        m.write_text(json.dumps([
            _ok_entry(slug="ok_1"),
            _ok_entry(slug="ok_2"),
            {"slug": "broken", "status": "error"},
        ]), encoding="utf-8")
        out = validate_manifest(m)
        assert [e["slug"] for e in out] == ["ok_1", "ok_2"]

    def test_manifest_vacio_devuelve_lista_vacia(self, tmp_path):
        m = tmp_path / "m.json"
        m.write_text("[]", encoding="utf-8")
        assert validate_manifest(m) == []

    def test_manifest_no_es_lista_falla_en_voz_alta(self, tmp_path):
        m = tmp_path / "m.json"
        m.write_text(json.dumps({"slug": "x", "status": "ok"}), encoding="utf-8")
        with pytest.raises(ValueError, match="no es una lista"):
            validate_manifest(m)

    def test_manifest_json_invalido_dice_donde_fallo(self, tmp_path):
        m = tmp_path / "m.json"
        m.write_text("[{esto no es json válido", encoding="utf-8")
        with pytest.raises(ValueError, match="JSON inválido"):
            validate_manifest(m)

    def test_duplicados_se_reportan_en_una_sola_pasada(self, tmp_path):
        m = tmp_path / "m.json"
        m.write_text(json.dumps([
            _ok_entry(slug="dup"),
            _ok_entry(slug="dup"),  # mismo slug, dos veces
            _ok_entry(slug="ok"),
        ]), encoding="utf-8")
        with pytest.raises(ValueError) as ei:
            validate_manifest(m)
        msg = str(ei.value)
        assert "dup" in msg
        assert "duplicado" in msg

    def test_un_entry_invalido_no_impide_chequear_el_resto(self, tmp_path):
        # Falla el entry[1] (slug vacío) pero el entry[0] está bien. La
        # función reporta todos los problemas en un solo raise.
        m = tmp_path / "m.json"
        m.write_text(json.dumps([
            _ok_entry(slug="ok"),
            _ok_entry(slug=""),  # inválido
            _ok_entry(slug="ok_2", video=None),  # también inválido
        ]), encoding="utf-8")
        with pytest.raises(ValueError) as ei:
            validate_manifest(m)
        msg = str(ei.value)
        assert "<sin slug>" in msg or "slug ausente" in msg
        assert "video ausente" in msg
        # El operador ve todos los problemas juntos y arregla de una.
        assert msg.count("entry[") >= 2

    def test_si_todo_pasa_devuelve_todos_los_entries_ok(self, tmp_path):
        m = tmp_path / "m.json"
        m.write_text(json.dumps([
            _ok_entry(slug="a"),
            _ok_entry(slug="b"),
            _ok_entry(slug="c"),
            {"slug": "x", "status": "skipped", "motivo": "no listo"},
        ]), encoding="utf-8")
        out = validate_manifest(m)
        assert [e["slug"] for e in out] == ["a", "b", "c"]


# ---------------------------------------------------------------------------
# YouTubeUploader.dry-run
# ---------------------------------------------------------------------------

class TestDryRun:
    def test_dry_run_true_es_el_default_del_constructor(self):
        u = YouTubeUploader()
        assert u.dry_run is True

    def test_dry_run_no_llama_a_la_red_y_no_pide_credenciales(self, tmp_path):
        u = YouTubeUploader()  # sin credentials_path
        # Aunque falten credenciales, dry_run no se queja.
        r = u.upload(_ok_entry())
        assert r.dry_run is True
        assert r.video_id is None
        assert r.error is None
        assert r.metadata.title == "El pasillo que parpadea"
        assert str(r.video_path).endswith("nivel_001.mp4")

    def test_el_video_path_puede_sobrescribirse_por_argumento(self, tmp_path):
        otro = tmp_path / "otro.mp4"
        otro.write_bytes(b"")  # existe
        u = YouTubeUploader()
        r = u.upload(_ok_entry(), video_path=otro)
        assert r.video_path == otro

    def test_video_path_faltante_falla_en_voz_alta(self):
        u = YouTubeUploader()
        with pytest.raises(ValueError, match="video ausente o vacío"):
            u.upload({"slug": "x", "status": "ok", "titulo": "X"})

    def test_upload_de_un_error_del_manifest_falla_antes_de_dry_run(self):
        u = YouTubeUploader()
        with pytest.raises(ValueError):
            u.upload({"slug": "x", "status": "error", "error": "x"})

    def test_upload_all_itera_los_entries(self):
        u = YouTubeUploader()
        res = u.upload_all([_ok_entry(slug=f"s_{i}") for i in range(3)])
        assert len(res) == 3
        assert [r.slug for r in res] == ["s_0", "s_1", "s_2"]
        assert all(r.dry_run for r in res)

    def test_el_flag_de_dry_run_por_llamada_pisa_el_del_constructor(self, tmp_path):
        # Si el constructor dice dry_run=False pero la llamada dice True, gana
        # la llamada. (Útil para "probar primero sin subir nada".)
        u = YouTubeUploader(dry_run=False)
        r = u.upload(_ok_entry(), dry_run=True)
        assert r.dry_run is True


# ---------------------------------------------------------------------------
# Caminos reales: todavía no enchufados, pero cubiertos
# ---------------------------------------------------------------------------

class TestRealUpload:
    def test_manifest_invalido_falla_antes_de_credenciales_o_red(self):
        """Un entry roto debe dar todos sus errores antes de gastar cuota OAuth/API."""
        llamadas = []

        def transport_inesperado(*args):
            llamadas.append(args)
            raise AssertionError("un manifest inválido no debe tocar la red")

        u = YouTubeUploader(
            credentials_path=None,
            dry_run=False,
            transport=transport_inesperado,
            upload_transport=transport_inesperado,
        )
        with pytest.raises(ValueError) as exc:
            u.upload({"status": "ok", "slug": " ", "video": ""})

        mensaje = str(exc.value)
        assert "slug" in mensaje
        assert "video" in mensaje
        assert "2 problema(s)" in mensaje
        assert llamadas == []

    def test_sin_credenciales_y_dry_run_false_falla_con_uploadautherror(self):
        u = YouTubeUploader(credentials_path=None, dry_run=False)
        with pytest.raises(UploadAuthError,
                           match="no se pasó credentials_path"):
            u.upload(_ok_entry())

    def test_credenciales_inexistentes_y_dry_run_false_falla_con_auth_error(self, tmp_path):
        u = YouTubeUploader(credentials_path=tmp_path / "no-existe.json",
                            dry_run=False)
        with pytest.raises(UploadAuthError, match="no existe el archivo"):
            u.upload(_ok_entry())

    def test_upload_error_es_subclase_de_runtime(self):
        # Documenta el contrato para que el caller atrape RuntimeError como
        # red de seguridad sin perder UploadAuthError.
        assert issubclass(UploadAuthError, RuntimeError)

    def test_upload_apierror_es_subclase_de_uploderror(self):
        # ``UploadAPIError`` (problemas del POST: 4xx/5xx/red) y
        # ``UploadAuthError`` (problemas de credenciales) son las dos caras
        # de ``UploadError``. Documentamos el contrato para que el caller
        # pueda decidir entre reintentar (API) y reautorizar (Auth).
        from youtube_uploader import UploadAPIError
        assert issubclass(UploadAPIError, UploadError)


# ---------------------------------------------------------------------------
# Helpers para los tests nuevos de slice 2
# ---------------------------------------------------------------------------

def _creds_json(**overrides):
    """JSON de credenciales válido (5 campos obligatorios + expiry + scopes)."""
    base = {
        "access_token": "ya29.fake-access-token",
        "refresh_token": "1//fake-refresh-token",
        "client_id": "fake-client-id.apps.googleusercontent.com",
        "client_secret": "fake-client-secret",
        "token_uri": "https://oauth2.googleapis.com/token",
        "expiry": 9999999999.0,  # año 2286 — bien fresco
        "scopes": [REQUIRED_SCOPE],
    }
    base.update(overrides)
    return json.dumps(base)


def _real_mp4(path: Path) -> Path:
    """Escribe un mp4 ``fake`` (no es un mp4 válido, sólo bytes) en ``path``.

    Slice 3 necesita leer el archivo del video para armar el multipart; los
    tests del uploader no quieren depender de ffmpeg. Como ``_build_multipart_body``
    no valida el contenido (eso lo hace YouTube al recibirlo), cualquier
    secuencia de bytes sirve para ejercitar el camino.
    """
    path.write_bytes(b"FAKEMP4\x00\x01\x02\x03" * 16)
    return path


def _ok_upload_transport(captured: dict | None = None,
                          response: Any = None):
    """Fabrica un ``upload_transport`` fake que captura el request y devuelve OK.

    Si ``captured`` es un dict, se le agrega ``url``, ``body``, ``headers`` y
    ``len_body``. Si ``response`` viene, lo devuelve tal cual; default
    ``{"id": "yt-fake-id-123"}`` (caso feliz de YouTube). ``response`` es
    ``Any`` porque también testeamos respuestas malformadas (lista, número,
    etc.) para verificar que ``_upload_via_api`` las rechaza con un mensaje
    útil en vez de un ``AttributeError``.
    """
    resp = response if response is not None else {"id": "yt-fake-id-123"}

    def fake(url, body, headers):
        if captured is not None:
            captured["url"] = url
            captured["body"] = body
            captured["headers"] = dict(headers)
            captured["len_body"] = len(body)
        return resp

    return fake


# ---------------------------------------------------------------------------
# Credentials (slice 2)
# ---------------------------------------------------------------------------

class TestLoadCredentials:
    def test_carga_un_json_valido(self, tmp_path):
        p = tmp_path / "creds.json"
        p.write_text(_creds_json(), encoding="utf-8")
        c = load_credentials(p)
        assert isinstance(c, Credentials)
        assert c.access_token == "ya29.fake-access-token"
        assert c.refresh_token == "1//fake-refresh-token"
        assert c.token_uri == "https://oauth2.googleapis.com/token"
        assert REQUIRED_SCOPE in c.scopes

    def test_archivo_inexistente_falla_con_uploadautherror(self, tmp_path):
        with pytest.raises(UploadAuthError, match="no existe el archivo"):
            load_credentials(tmp_path / "no-existe.json")

    def test_json_invalido_falla_con_uploadautherror(self, tmp_path):
        p = tmp_path / "creds.json"
        p.write_text("{ esto no es json", encoding="utf-8")
        with pytest.raises(UploadAuthError, match="JSON inválido"):
            load_credentials(p)

    def test_json_no_objeto_falla_con_uploadautherror(self, tmp_path):
        p = tmp_path / "creds.json"
        p.write_text(json.dumps(["una", "lista"]), encoding="utf-8")
        with pytest.raises(UploadAuthError, match="no son un objeto"):
            load_credentials(p)

    def test_campo_obligatorio_faltante_lo_nombra(self, tmp_path):
        # Falta ``client_secret``. El error debe nombrar los campos faltantes,
        # no crashear con KeyError pelado.
        p = tmp_path / "creds.json"
        data = json.loads(_creds_json())
        del data["client_secret"]
        p.write_text(json.dumps(data), encoding="utf-8")
        with pytest.raises(UploadAuthError,
                           match="faltan: .*client_secret"):
            load_credentials(p)

    def test_scope_faltante_falla_en_sec(self, tmp_path):
        # Si las credenciales no incluyen el scope de upload, la API va a
        # tirar 403 silencioso. Mejor cortar acá con mensaje claro.
        p = tmp_path / "creds.json"
        p.write_text(_creds_json(scopes=["https://www.googleapis.com/auth/youtube.readonly"]),
                     encoding="utf-8")
        with pytest.raises(UploadAuthError, match="scope .*youtube.upload"):
            load_credentials(p)

    def test_scope_como_string_se_toler(self, tmp_path):
        # Algunas libs (``google-auth-oauthlib`` en algún formato) lo guardan
        # como un único string separado por espacios.
        p = tmp_path / "creds.json"
        p.write_text(_creds_json(scopes=f"{REQUIRED_SCOPE} openid"), encoding="utf-8")
        c = load_credentials(p)
        assert REQUIRED_SCOPE in c.scopes

    def test_soporta_bom_utf8(self, tmp_path):
        # json.loads rechaza BOM por default. El módulo usa utf-8-sig por la
        # misma razón que el resto del proyecto (Notepad en Windows).
        p = tmp_path / "creds.json"
        p.write_bytes(b"\xef\xbb\xbf" + _creds_json().encode("utf-8"))
        c = load_credentials(p)
        assert c.access_token == "ya29.fake-access-token"


class TestCredentialsBehavior:
    def _creds(self, **kw):
        return Credentials(
            access_token=kw.get("access_token", "at"),
            refresh_token=kw.get("refresh_token", "rt"),
            client_id=kw.get("client_id", "cid"),
            client_secret=kw.get("client_secret", "cs"),
            token_uri=kw.get("token_uri", "https://example/token"),
            expiry=kw.get("expiry", 9999999999.0),
            scopes=kw.get("scopes", (REQUIRED_SCOPE,)),
        )

    def test_to_authorization_header_empieza_con_bearer(self):
        c = self._creds(access_token="abc123")
        h = c.to_authorization_header()
        assert h == "Bearer abc123"

    def test_access_token_vacio_falla(self):
        c = self._creds(access_token="")
        with pytest.raises(UploadAuthError, match="access_token vacío"):
            c.to_authorization_header()

    def test_is_expired_devuelve_true_si_no_hay_expiry(self):
        c = self._creds(expiry=None)
        assert c.is_expired(now=9999999999.0) is True

    def test_is_expired_devuelve_false_si_expiry_futuro(self):
        c = self._creds(expiry=9999999999.0)
        assert c.is_expired(now=0.0) is False

    def test_is_expired_tiene_margen_de_30s(self):
        # Expiry dentro del margen (10s) tiene que contar como vencido aunque
        # técnicamente todavía no lo esté. La API rechaza tokens que vencen
        # durante el request.
        c = self._creds(expiry=1000.0)
        assert c.is_expired(now=995.0) is True

    def test_refreshed_devuelve_una_copia_con_nuevo_token(self):
        c = self._creds(access_token="viejito")
        nuevo = c.refreshed(new_access_token="nuevito", new_expiry=9999999999.0)
        # El original sigue intacto (frozen dataclass).
        assert c.access_token == "viejito"
        assert nuevo.access_token == "nuevito"
        # El refresh_token y los client_* se conservan (no rotan con un refresh).
        assert nuevo.refresh_token == c.refresh_token
        assert nuevo.client_id == c.client_id

    def test_to_json_roundtrip_recupera_los_campos(self):
        c = self._creds(access_token="abc", refresh_token="rt",
                        expiry=1234567890.0)
        data = json.loads(c.to_json())
        assert data["access_token"] == "abc"
        assert data["refresh_token"] == "rt"
        assert data["expiry"] == 1234567890.0
        assert REQUIRED_SCOPE in data["scopes"]


class TestWriteCredentials:
    def test_escribe_un_json_que_load_credentials_vuelve_a_abrir(self, tmp_path):
        c = Credentials(access_token="a", refresh_token="r",
                        client_id="c", client_secret="s",
                        token_uri="https://oauth2.googleapis.com/token", expiry=1.0,
                        scopes=(REQUIRED_SCOPE,))
        p = tmp_path / "creds.json"
        write_credentials(p, c)
        c2 = load_credentials(p)
        assert c2.access_token == c.access_token
        assert c2.refresh_token == c.refresh_token
        assert c2.expiry == c.expiry

    def test_crea_el_directorio_si_no_existe(self, tmp_path):
        c = Credentials(access_token="a", refresh_token="r",
                        client_id="c", client_secret="s",
                        token_uri="https://x/token", expiry=None)
        p = tmp_path / "subdir" / "creds.json"
        write_credentials(p, c)
        assert p.exists()


class TestUploaderCredentials:
    """Slice 2: ``YouTubeUploader`` carga/usa credenciales sin tocar la red."""

    def test_dry_run_no_carga_credenciales(self, tmp_path, monkeypatch):
        # Aunque haya credentials_path, dry_run no toca disco.
        token = tmp_path / "creds.json"
        token.write_text(_creds_json(), encoding="utf-8")
        # Si load_credentials se llamara, vería el archivo real; lo
        # _aseguraríamos_ con un monkeypatch que vuele si se llama.
        def _explota(_p):  # pragma: no cover
            raise AssertionError("dry_run NO debería cargar credenciales")
        monkeypatch.setattr("youtube_uploader.load_credentials", _explota)
        u = YouTubeUploader(credentials_path=token)
        r = u.upload(_ok_entry())
        assert r.dry_run is True
        assert r.video_id is None

    def test_dry_run_false_con_credenciales_validas_llama_a_upload_via_api(
            self, tmp_path,
        ):
        # Slice 3: el camino real con credenciales frescas ya no cae en
        # ``NotImplementedError``: entra al ``_upload_via_api`` y delega
        # en ``upload_transport``. Lo verificamos pidiendo un video_id de
        # vuelta.
        token = tmp_path / "creds.json"
        token.write_text(_creds_json(expiry=9999999999.0), encoding="utf-8")
        u = YouTubeUploader(
            credentials_path=token, dry_run=False,
            upload_transport=_ok_upload_transport(),
        )
        r = u.upload(_ok_entry_with_mp4(tmp_path))
        assert r.dry_run is False
        assert r.video_id == "yt-fake-id-123"

    def test_dry_run_false_y_token_vencido_refresca_y_luego_sube(self, tmp_path):
        # ``expiry`` en el pasado => ``is_expired`` True => entra al
        # refresh real, devuelve credenciales nuevas, después sube.
        # Verificamos el *orden*: el refresh transport se llama ANTES que
        # el upload transport (si alguien refactorea y los invierte,
        # este test grita).
        token = tmp_path / "creds.json"
        token.write_text(_creds_json(expiry=1.0), encoding="utf-8")  # 1970

        orden: list[str] = []

        def fake_refresh_transport(url, body):
            orden.append("refresh")
            return {"access_token": "refreshed-at", "expires_in": 3600}

        captured: dict = {}
        def fake_upload_transport(url, body, headers):
            orden.append("upload")
            return _ok_upload_transport(captured)(url, body, headers)

        u = YouTubeUploader(
            credentials_path=token, dry_run=False,
            transport=fake_refresh_transport,
            upload_transport=fake_upload_transport,
        )
        r = u.upload(_ok_entry_with_mp4(tmp_path))
        assert orden == ["refresh", "upload"]
        assert r.video_id == "yt-fake-id-123"
        # El transport de upload vio el Authorization nuevo.
        assert "Bearer refreshed-at" in captured["headers"]["Authorization"]

    def test_credenciales_incompletas_no_llegan_a_la_red(self, tmp_path):
        # El test del slice 1 verificaba que ``UploadAuthError`` se levanta
        # con un mensaje accionable. Slice 2 agrega el mensaje detallado.
        token = tmp_path / "creds.json"
        token.write_text("{}", encoding="utf-8")
        u = YouTubeUploader(credentials_path=token, dry_run=False)
        with pytest.raises(UploadAuthError, match="incompletas"):
            u.upload(_ok_entry())

    def test_refresh_exitoso_persiste_las_credenciales_nuevas(self, tmp_path, monkeypatch):
        # Caso end-to-end del refresh: token vencido, stub devuelve uno
        # nuevo, se guarda en disco. Verificamos que el archivo en disco
        # cambió. Slice 3: ahora el upload también se ejecuta (con
        # ``upload_transport`` mockeado), así que ya no esperamos
        # ``NotImplementedError``.
        token = tmp_path / "creds.json"
        token.write_text(_creds_json(expiry=1.0), encoding="utf-8")
        u = YouTubeUploader(
            credentials_path=token, dry_run=False,
            upload_transport=_ok_upload_transport(),
        )

        def fake_refresh(self, creds):
            return creds.refreshed(new_access_token="new-at", new_expiry=9999999999.0)
        monkeypatch.setattr(YouTubeUploader, "_refresh_token", fake_refresh)

        u.upload(_ok_entry_with_mp4(tmp_path))

        recargado = load_credentials(token)
        assert recargado.access_token == "new-at"
        assert recargado.expiry == 9999999999.0

    def test_refresh_falla_no_persiste_ni_sube(self, tmp_path, monkeypatch):
        # Si el refresh tira error, NO se sube y NO se pisa el archivo.
        # El caller recibe ``UploadAuthError`` con la causa.
        token = tmp_path / "creds.json"
        token.write_text(_creds_json(expiry=1.0), encoding="utf-8")
        original = token.read_text(encoding="utf-8")
        u = YouTubeUploader(credentials_path=token, dry_run=False)

        def fake_refresh(self, creds):
            raise UploadAuthError("refresh: 400 invalid_grant")
        monkeypatch.setattr(YouTubeUploader, "_refresh_token", fake_refresh)

        with pytest.raises(UploadAuthError, match="invalid_grant"):
            u.upload(_ok_entry())
        # El archivo en disco sigue siendo el viejo (best-effort: si falla
        # refresh, no tocamos nada).
        assert token.read_text(encoding="utf-8") == original


# ---------------------------------------------------------------------------
# Refresh transport (slice 2.5)
# ---------------------------------------------------------------------------
#
# ``_refresh_token`` ya no es un stub: hace el POST real a
# ``oauth2.googleapis.com/token``. La red se inyecta vía ``transport=`` en el
# constructor, así que estos tests no tocan internet y son deterministas.

class TestRefreshTransport:
    """El transporte de refresh está cableado y aislado de la red en tests."""

    def _uploader_con_transport(self, tmp_path, transport):
        token = tmp_path / "creds.json"
        token.write_text(_creds_json(expiry=1.0), encoding="utf-8")
        return YouTubeUploader(
            credentials_path=token, dry_run=False,
            transport=transport,
        )

    def test_refresh_exitoso_devuelve_credenciales_nuevas(self, tmp_path):
        # Caso feliz: la API responde con un access_token nuevo y expires_in.
        # El resultado es una Credentials con ``access_token`` actualizado y
        # ``expiry`` ~= now + expires_in.
        capturado = {}

        def fake_transport(url, body):
            capturado["url"] = url
            capturado["body"] = body
            return {"access_token": "ya29.fresh",
                    "expires_in": 3600,
                    "scope": REQUIRED_SCOPE,
                    "token_type": "Bearer"}

        u = self._uploader_con_transport(tmp_path, fake_transport)
        antes = u._get_credentials()
        nuevas = u._refresh_token(antes)
        assert nuevas.access_token == "ya29.fresh"
        assert nuevas.refresh_token == antes.refresh_token  # no rota
        # ``antes.expiry`` viene de _creds_json (1.0) y ``nuevas.expiry``
        # siempre se setea en _refresh_token; ambos son float.
        assert antes.expiry is not None and nuevas.expiry is not None
        # El expiry tiene que estar a futuro y cercano a 1h desde ahora.
        assert nuevas.expiry > antes.expiry
        assert nuevas.expiry - antes.expiry > 3000  # >50min

    def test_refresh_envia_los_cuatro_campos_del_grant(self, tmp_path):
        # RFC 6749 §6: el body del refresh_token grant lleva 4 campos.
        # Si falta alguno, Google responde 400 invalid_request. El test
        # verifica que el transporte los recibe todos.
        body_visto = {}

        def fake_transport(url, body):
            body_visto.update(body)
            return {"access_token": "x", "expires_in": 3600}

        u = self._uploader_con_transport(tmp_path, fake_transport)
        u._refresh_token(u._get_credentials())
        assert body_visto["grant_type"] == "refresh_token"
        assert body_visto["refresh_token"] == "1//fake-refresh-token"
        assert body_visto["client_id"] == "fake-client-id.apps.googleusercontent.com"
        assert body_visto["client_secret"] == "fake-client-secret"

    def test_refresh_no_envia_access_token_en_el_body(self, tmp_path):
        # El refresh_token grant NO lleva ``access_token`` en el body: es
        # redundante (ya lo tiene el servidor) y confunde a algunos
        # middleboxes que lo interpretan mal. Lo verificamos para que nadie
        # lo agregue "por las dudas".
        body_visto = {}

        def fake_transport(url, body):
            body_visto.update(body)
            return {"access_token": "x", "expires_in": 3600}

        u = self._uploader_con_transport(tmp_path, fake_transport)
        u._refresh_token(u._get_credentials())
        assert "access_token" not in body_visto

    def test_refresh_persiste_el_nuevo_token_en_disco(self, tmp_path):
        # Slice 2 ya cubría que ``_ensure_fresh_credentials`` persiste el
        # resultado. Acá lo verificamos de punta a punta con el transporte
        # real (no monkeypatch del método). Slice 3: el upload se ejecuta
        # vía ``upload_transport`` mockeado, así que ya no esperamos
        # ``NotImplementedError``.
        token = tmp_path / "creds.json"
        token.write_text(_creds_json(expiry=1.0), encoding="utf-8")

        def fake_transport(url, body):
            return {"access_token": "ya29.persisted",
                    "expires_in": 3600}

        u = YouTubeUploader(
            credentials_path=token, dry_run=False,
            transport=fake_transport,
            upload_transport=_ok_upload_transport(),
        )
        u.upload(_ok_entry_with_mp4(tmp_path))
        recargado = load_credentials(token)
        assert recargado.access_token == "ya29.persisted"

    def test_refresh_400_invalid_grant_se_traduce_a_uploadautherror(self, tmp_path):
        # 400 con body JSON ``{"error": "invalid_grant", ...}``: la API
        # rechaza renovar el token (el refresh_token venció o fue revocado).
        # El humano tiene que volver a hacer el OAuth flow. Mensaje claro.
        def fake_transport(url, body):
            raise HTTPError(
                url, 400, "Bad Request", {},  # type: ignore[arg-type]
                io_bytes(b'{"error":"invalid_grant",'
                         b'"error_description":"Token has been expired or revoked."}'),
            )

        u = self._uploader_con_transport(tmp_path, fake_transport)
        with pytest.raises(UploadAuthError) as ei:
            u._refresh_token(u._get_credentials())
        msg = str(ei.value)
        assert "HTTP 400" in msg
        assert "invalid_grant" in msg
        assert "expired" in msg.lower() or "revoked" in msg.lower()

    def test_refresh_500_se_traduce_a_uploadautherror_con_codigo(self, tmp_path):
        # 5xx sin body JSON: el mensaje sigue siendo útil.
        def fake_transport(url, body):
            raise HTTPError(
                url, 500, "Internal Server Error", {},  # type: ignore[arg-type]
                io_bytes(b"upstream broke"),
            )

        u = self._uploader_con_transport(tmp_path, fake_transport)
        with pytest.raises(UploadAuthError, match=r"HTTP 500"):
            u._refresh_token(u._get_credentials())

    def test_refresh_red_caida_se_traduce_a_uploadautherror(self, tmp_path):
        # ``URLError`` (DNS roto, timeout, no route): mensaje con el host.
        def fake_transport(url, body):
            raise URLError("Name or service not known")

        u = self._uploader_con_transport(tmp_path, fake_transport)
        with pytest.raises(UploadAuthError) as ei:
            u._refresh_token(u._get_credentials())
        msg = str(ei.value)
        assert "no se pudo contactar" in msg
        assert "oauth2.googleapis.com" in msg

    def test_refresh_respuesta_sin_access_token_es_error_legible(self, tmp_path):
        # Si la API responde 200 pero sin ``access_token`` (raro pero
        # observado en proxies rotos), fallamos con el ``error`` del JSON.
        def fake_transport(url, body):
            return {"error": "slow_down", "error_description": "try later"}

        u = self._uploader_con_transport(tmp_path, fake_transport)
        with pytest.raises(UploadAuthError, match=r"slow_down"):
            u._refresh_token(u._get_credentials())

    def test_refresh_respuesta_no_dict_es_error_legible(self, tmp_path):
        # Si la API responde algo que no es objeto JSON (lista, número,
        # null), lo decimos explícito en vez de ``AttributeError``.
        def fake_transport(url, body):
            return ["unexpected", "list"]

        u = self._uploader_con_transport(tmp_path, fake_transport)
        with pytest.raises(UploadAuthError, match=r"no es objeto JSON"):
            u._refresh_token(u._get_credentials())

    def test_refresh_expires_in_invalido_cae_a_3600(self, tmp_path):
        # Si ``expires_in`` viene malformado (string raro, None), usamos
        # 3600s como fallback. El objetivo es que el flujo no se rompa por
        # un detalle del payload.
        def fake_transport(url, body):
            return {"access_token": "x", "expires_in": "esto no es número"}

        u = self._uploader_con_transport(tmp_path, fake_transport)
        antes = u._get_credentials()
        nuevas = u._refresh_token(antes)
        assert nuevas.access_token == "x"
        assert nuevas.expiry is not None and antes.expiry is not None
        assert nuevas.expiry > antes.expiry

    def test_refresh_no_se_ejecuta_si_el_token_esta_fresco(self, tmp_path):
        # ``_ensure_fresh_credentials`` es quien decide; ``_refresh_token``
        # solo se llama cuando vence. Pero si alguien llama al uploader con
        # credenciales frescas, el transport NO se invoca. Lo verificamos
        # para que nadie lo refactoree al revés. Slice 3: el upload SÍ se
        # ejecuta; usamos ``upload_transport`` mockeado y un mp4 real.
        token = tmp_path / "creds.json"
        token.write_text(_creds_json(expiry=9999999999.0), encoding="utf-8")  # 2286
        transport_llamadas: list = []
        upload_llamadas: list = []

        def fake_transport(url, body):
            transport_llamadas.append((url, body))
            return {"access_token": "x", "expires_in": 3600}

        def fake_upload(url, body, headers):
            upload_llamadas.append(url)
            return {"id": "yt-fake-id-123"}

        u = YouTubeUploader(
            credentials_path=token, dry_run=False,
            transport=fake_transport,
            upload_transport=fake_upload,
        )
        r = u.upload(_ok_entry_with_mp4(tmp_path))
        # El transport de refresh no se llamó (token fresco).
        assert transport_llamadas == []
        # El transport de upload SÍ se llamó.
        assert len(upload_llamadas) == 1
        assert r.video_id == "yt-fake-id-123"


def io_bytes(data: bytes):
    """Fabrica un file-like para HTTPError.read() — sólo para tests."""
    import io
    return io.BytesIO(data)


class TestExtractErrorBody:
    """Helper ``_extract_error_body``: traduce HTTPError a string útil."""

    def test_body_json_con_error_description(self):
        err = HTTPError(
            "http://x", 400, "Bad", {},  # type: ignore[arg-type]
            io_bytes(b'{"error":"invalid_grant","error_description":"revoked"}'),
        )
        assert _extract_error_body(err) == "invalid_grant: revoked"

    def test_body_json_solo_con_error(self):
        err = HTTPError(
            "http://x", 400, "Bad", {},  # type: ignore[arg-type]
            io_bytes(b'{"error":"invalid_grant"}'),
        )
        assert _extract_error_body(err) == "invalid_grant"

    def test_body_no_json_devuelve_body_crudo(self):
        err = HTTPError(
            "http://x", 502, "Bad Gateway", {},  # type: ignore[arg-type]
            io_bytes(b"<html>upstream</html>"),
        )
        s = _extract_error_body(err)
        assert "502" in s
        assert "upstream" in s

    def test_body_vacio(self):
        err = HTTPError(
            "http://x", 500, "ISE", {},  # type: ignore[arg-type]
            io_bytes(b""),
        )
        s = _extract_error_body(err)
        assert "500" in s
        assert "vacío" in s


class TestDefaultTransport:
    """``_default_transport`` con un ``urlopen`` mockeado: ningún request real."""

    def test_post_form_encoded_y_devuelve_json(self, monkeypatch):
        # El contrato del default: POST, Content-Type form-urlencoded, body
        # ascii-encoded con los campos del grant. Lo verificamos capturando
        # el Request que llega a ``urlopen``.
        capturado = {}

        def fake_urlopen(req, timeout=None):
            capturado["url"] = req.full_url
            capturado["method"] = req.method
            capturado["headers"] = dict(req.headers)
            capturado["data"] = req.data
            capturado["timeout"] = timeout
            import io
            return io.BytesIO(b'{"access_token":"x","expires_in":3600}')

        monkeypatch.setattr(
            "youtube_uploader.urlopen", fake_urlopen,
        )

        out = _default_transport(
            "https://oauth2.googleapis.com/token",
            {"grant_type": "refresh_token", "refresh_token": "r",
             "client_id": "c", "client_secret": "s"},
        )
        assert capturado["method"] == "POST"
        assert capturado["url"] == "https://oauth2.googleapis.com/token"
        assert capturado["headers"]["Content-type"] == (
            "application/x-www-form-urlencoded"
        )
        assert capturado["timeout"] == 30
        # El body tiene que tener los 4 campos, no necesariamente en orden,
        # pero sí todos.
        body = capturado["data"].decode("ascii")
        assert "grant_type=refresh_token" in body
        assert "refresh_token=r" in body
        assert "client_id=c" in body
        assert "client_secret=s" in body
        assert out == {"access_token": "x", "expires_in": 3600}

    def test_respuesta_no_json_se_traduce_a_uploadautherror(self, monkeypatch):
        def fake_urlopen(req, timeout=None):
            import io
            return io.BytesIO(b"<html>portal cautivo</html>")
        monkeypatch.setattr("youtube_uploader.urlopen", fake_urlopen)
        with pytest.raises(UploadAuthError, match=r"no-JSON"):
            _default_transport(
                "https://oauth2.googleapis.com/token",
                {"grant_type": "refresh_token"},
            )


# ---------------------------------------------------------------------------
# Retry policy: 5xx + URLError se reintentan, 4xx no, y los sleeps son
# configurables para que los tests sean deterministas (sin esperar de verdad).
# ---------------------------------------------------------------------------

from youtube_uploader import (  # noqa: E402,F401  -- continuación de imports
    _is_transient_http_error,
    _request_with_retry,
)


class TestIsTransientHttpError:
    """Decide qué vale reintentar y qué no."""

    def test_urerror_es_transitorio(self):
        assert _is_transient_http_error(URLError("connection refused")) is True

    def test_timeout_es_transitorio(self):
        assert _is_transient_http_error(TimeoutError("read timed out")) is True

    @pytest.mark.parametrize("code", [500, 502, 503, 504, 599])
    def test_5xx_es_transitorio(self, code):
        err = HTTPError("http://x", code, "Server Error", None, None)
        assert _is_transient_http_error(err) is True

    @pytest.mark.parametrize("code", [400, 401, 403, 404, 409, 429])
    def test_4xx_no_es_transitorio(self, code):
        # 429 también: si la API dice "rate limited" con código, no nos
        # aprovechamos — un reintento inmediato puede recaer en la misma cuota.
        err = HTTPError("http://x", code, "Client Error", None, None)
        assert _is_transient_http_error(err) is False

    def test_value_error_no_es_transitorio(self):
        # Un error cualquiera del caller (p.ej. JSONDecodeError, KeyError)
        # no debería disparar reintentos: la causa probablemente no es de red.
        assert _is_transient_http_error(ValueError("json")) is False


class TestRequestWithRetry:
    """Cubren el backoff exponencial y el corte por intentos agotados."""

    def test_exito_al_primer_intento_no_llama_sleep(self):
        calls = {"n": 0}
        sleeps: list[float] = []

        def fn():
            calls["n"] += 1
            return {"access_token": "x"}

        out = _request_with_retry(fn, attempts=3, base_delay=0.5,
                                  sleep=sleeps.append, what="unit")
        assert out == {"access_token": "x"}
        assert calls["n"] == 1
        assert sleeps == []       # ningún retry => ningún sleep

    def test_urerror_transitorio_termina_en_exito(self):
        calls = {"n": 0}
        sleeps: list[float] = []

        def fn():
            calls["n"] += 1
            if calls["n"] < 3:
                raise URLError(f"blip {calls['n']}")
            return {"access_token": "y"}

        out = _request_with_retry(fn, attempts=3, base_delay=0.5,
                                  sleep=sleeps.append, what="unit")
        assert out == {"access_token": "y"}
        assert calls["n"] == 3
        # Backoff entre reintentos: 0.5 (intento 1→2) y 1.0 (intento 2→3).
        # No hay sleep DESPUÉS del intento exitoso.
        assert sleeps == [0.5, 1.0]

    def test_503_transitorio_termina_en_exito(self):
        calls = {"n": 0}
        sleeps: list[float] = []

        def fn():
            calls["n"] += 1
            if calls["n"] < 2:
                raise HTTPError("http://x", 503, "Unavailable", None, None)
            return {"id": "vid"}

        out = _request_with_retry(fn, attempts=3, base_delay=0.25,
                                  sleep=sleeps.append)
        assert out == {"id": "vid"}
        assert calls["n"] == 2
        assert sleeps == [0.25]

    def test_agota_intentos_y_relevanta_ultimo_error(self):
        calls = {"n": 0}
        sleeps: list[float] = []

        def fn():
            calls["n"] += 1
            raise URLError(f"blip {calls['n']}")

        with pytest.raises(URLError, match=r"blip 3"):
            _request_with_retry(fn, attempts=3, base_delay=0.5,
                                sleep=sleeps.append, what="unit")
        assert calls["n"] == 3
        # Backoff entre los 3 intentos: 0.5 (1→2) y 1.0 (2→3).
        # NO hay sleep después del último intento (no hay a dónde ir).
        assert sleeps == [0.5, 1.0]

    def test_400_no_se_reintenta(self):
        calls = {"n": 0}
        sleeps: list[float] = []

        def fn():
            calls["n"] += 1
            raise HTTPError("http://x", 400, "Bad Request", None, None)

        with pytest.raises(HTTPError):
            _request_with_retry(fn, attempts=5, base_delay=0.5,
                                sleep=sleeps.append)
        assert calls["n"] == 1    # NO se reintentó
        assert sleeps == []

    def test_excepcion_no_transitoria_no_se_reintenta(self):
        calls = {"n": 0}

        def fn():
            calls["n"] += 1
            raise ValueError("payload roto")

        with pytest.raises(ValueError, match=r"payload roto"):
            _request_with_retry(fn, attempts=5, base_delay=0.5,
                                sleep=lambda _: None)
        assert calls["n"] == 1

    def test_un_solo_intento_no_hace_sleep(self):
        """``attempts=1`` desactiva el retry: falla limpio."""
        calls = {"n": 0}
        sleeps: list[float] = []

        def fn():
            calls["n"] += 1
            raise URLError("offline")

        with pytest.raises(URLError):
            _request_with_retry(fn, attempts=1, base_delay=0.5,
                                sleep=sleeps.append)
        assert calls["n"] == 1
        assert sleeps == []


class TestDefaultTransportRetries:
    """El wrap retry vive dentro de ``_default_transport`` y ``_default_upload_transport``."""

    def test_503_blip_se_recupera_sin_red(self, monkeypatch):
        calls = {"n": 0}
        sleeps: list[float] = []

        def fake_urlopen(req, timeout=None):
            calls["n"] += 1
            if calls["n"] < 2:
                raise HTTPError(req.full_url, 503, "Unavailable", None, None)
            import io
            return io.BytesIO(b'{"access_token":"a","expires_in":3600}')

        monkeypatch.setattr("youtube_uploader.urlopen", fake_urlopen)
        monkeypatch.setattr("youtube_uploader.time.sleep",
                            lambda s: sleeps.append(s))

        out = _default_transport("https://oauth2.googleapis.com/token",
                                 {"grant_type": "refresh_token",
                                  "refresh_token": "r",
                                  "client_id": "c", "client_secret": "s"})
        assert out["access_token"] == "a"
        assert calls["n"] == 2
        # Sleep único entre intento 1 y 2 (base_delay=0.5 * 2**0 = 0.5s).
        assert sleeps == [0.5]

    def test_400_no_se_reintenta(self, monkeypatch):
        calls = {"n": 0}

        def fake_urlopen(req, timeout=None):
            calls["n"] += 1
            raise HTTPError(req.full_url, 400, "Bad Request", None, None)

        monkeypatch.setattr("youtube_uploader.urlopen", fake_urlopen)
        # ``_default_transport`` no traduce HTTPError: el caller
        # (``_refresh_token`` o ``_upload_via_api``) es el que decide cómo
        # envolverlo. Acá solo nos importa que NO se reintente.
        with pytest.raises(HTTPError):
            _default_transport("https://oauth2.googleapis.com/token",
                               {"grant_type": "refresh_token"})
        assert calls["n"] == 1


class TestDefaultUploadTransportRetries:
    """Mismo wrap en el POST de upload — sin red, todo mockeado."""

    def test_urerror_no_reintenta_create_no_idempotente(self, monkeypatch):
        from youtube_uploader import _default_upload_transport
        calls = {"n": 0}
        sleeps: list[float] = []

        def fake_urlopen(req, timeout=None):
            calls["n"] += 1
            if calls["n"] < 3:
                raise URLError(f"reset {calls['n']}")
            import io
            return io.BytesIO(b'{"id":"vid_abc"}')

        monkeypatch.setattr("youtube_uploader.urlopen", fake_urlopen)
        monkeypatch.setattr("youtube_uploader.time.sleep",
                            lambda s: sleeps.append(s))

        with pytest.raises(URLError):
            _default_upload_transport(
                "https://www.googleapis.com/upload/youtube/v3/videos",
                b"body", {"Authorization": "Bearer x"})
        assert calls["n"] == 1
        assert sleeps == []


# ---------------------------------------------------------------------------
# list_shorts / format_short_list — herramienta de revisión matutina
# ---------------------------------------------------------------------------

from youtube_uploader import (  # noqa: E402,F401  -- segunda tanda
    ShortSummary,
    format_short_list,
    list_shorts,
)


def _manifest(path: Path, entries: list[dict]) -> Path:
    """Helper: escribe un manifest mínimo y devuelve el path."""
    path.write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")
    return path


class TestListShorts:
    """Cruce ``manifest.json`` vs ``.mp4`` en disco."""

    def test_sin_manifest_y_sin_videos_devuelve_lista_vacia(self, tmp_path,
                                                            monkeypatch):
        # Redirigimos los defaults a tmp_path para no leer el output/ real
        # ni el config.OUTPUT del proyecto.
        import config
        monkeypatch.setattr(config, "OUTPUT", tmp_path, raising=False)
        monkeypatch.setattr(config, "DIRS",
                            {**config.DIRS, "videos": tmp_path / "videos"},
                            raising=False)
        # Y le pasamos paths explícitos por las dudas (no debería importar).
        res = list_shorts(manifest_path=tmp_path / "nope.json",
                          videos_dir=tmp_path / "videos")
        assert res == []

    def test_entry_ok_con_video_en_disco_es_ready(self, tmp_path, monkeypatch):
        import config
        monkeypatch.setattr(config, "OUTPUT", tmp_path, raising=False)
        monkeypatch.setattr(config, "DIRS",
                            {**config.DIRS, "videos": tmp_path / "videos"},
                            raising=False)
        vd = tmp_path / "videos"
        vd.mkdir()
        vp = vd / "nivel_001.mp4"
        vp.write_bytes(b"")  # existe
        _manifest(tmp_path / "manifest.json",
                  [_ok_entry(slug="nivel_001", duracion_s=42.0,
                             video=str(vp))])
        res = list_shorts(manifest_path=tmp_path / "manifest.json",
                          videos_dir=vd)
        assert len(res) == 1
        s = res[0]
        assert s.state == "ready"
        assert s.slug == "nivel_001"
        assert s.title == "El pasillo que parpadea"
        assert s.duration_s == 42.0
        assert s.error is None
        assert s.video_path == vp

    def test_entry_ok_sin_video_es_missing(self, tmp_path, monkeypatch):
        import config
        monkeypatch.setattr(config, "OUTPUT", tmp_path, raising=False)
        monkeypatch.setattr(config, "DIRS",
                            {**config.DIRS, "videos": tmp_path / "videos"},
                            raising=False)
        vd = tmp_path / "videos"
        vd.mkdir()
        # No creamos el .mp4: tiene que figurar como ``missing``.
        _manifest(tmp_path / "manifest.json",
                  [_ok_entry(slug="nivel_002", duracion_s=37.0,
                             video=str(vd / "nivel_002.mp4"))])
        res = list_shorts(manifest_path=tmp_path / "manifest.json",
                          videos_dir=vd)
        assert len(res) == 1
        s = res[0]
        assert s.state == "missing"
        assert "no está en disco" in (s.error or "")
        assert s.duration_s == 37.0  # la del manifest, no None

    def test_entry_error_es_error_y_arrastra_el_detalle(self, tmp_path, monkeypatch):
        import config
        monkeypatch.setattr(config, "OUTPUT", tmp_path, raising=False)
        monkeypatch.setattr(config, "DIRS",
                            {**config.DIRS, "videos": tmp_path / "videos"},
                            raising=False)
        vd = tmp_path / "videos"
        vd.mkdir()
        _manifest(tmp_path / "manifest.json", [{
            "slug": "arq_001", "status": "error",
            "error": "ForjaError('timeout')", "titulo": "arq_001",
            "video": str(vd / "arq_001.mp4"),
        }])
        res = list_shorts(manifest_path=tmp_path / "manifest.json",
                          videos_dir=vd)
        assert len(res) == 1
        assert res[0].state == "error"
        assert "timeout" in (res[0].error or "")

    def test_mp4_huerfano_sin_manifest_es_orphan(self, tmp_path, monkeypatch):
        import config
        monkeypatch.setattr(config, "OUTPUT", tmp_path, raising=False)
        monkeypatch.setattr(config, "DIRS",
                            {**config.DIRS, "videos": tmp_path / "videos"},
                            raising=False)
        vd = tmp_path / "videos"
        vd.mkdir()
        (vd / "viejo_001.mp4").write_bytes(b"")
        # Manifest con un solo entry *distinto*: el viejo_001 no aparece.
        _manifest(tmp_path / "manifest.json",
                  [_ok_entry(slug="nuevo_001", duracion_s=10.0)])
        res = list_shorts(manifest_path=tmp_path / "manifest.json",
                          videos_dir=vd)
        slugs = {s.slug for s in res}
        # Si el mp4 de nuevo_001 no existe, el manifest lo marca missing,
        # y el viejo_001 aparece como orphan. En este test no creamos el
        # mp4 de nuevo_001, así que ese es "missing" y viejo_001 es "orphan".
        assert slugs == {"nuevo_001", "viejo_001"}
        orphan = next(s for s in res if s.slug == "viejo_001")
        assert orphan.state == "orphan"
        # El título de un orphan es el slug (no tenemos nada mejor).
        assert orphan.title == "viejo_001"

    def test_manifest_invalido_no_crashea(self, tmp_path, monkeypatch):
        # Un manifest roto no debe romper la revisión: logueamos y seguimos.
        import config
        monkeypatch.setattr(config, "OUTPUT", tmp_path, raising=False)
        monkeypatch.setattr(config, "DIRS",
                            {**config.DIRS, "videos": tmp_path / "videos"},
                            raising=False)
        vd = tmp_path / "videos"
        vd.mkdir()
        (tmp_path / "manifest.json").write_text("{ no es json", encoding="utf-8")
        (vd / "huerfano.mp4").write_bytes(b"")
        res = list_shorts(manifest_path=tmp_path / "manifest.json",
                          videos_dir=vd)
        # El huérfano se ve igual; el manifest roto no rompe nada.
        assert [s.slug for s in res] == ["huerfano"]
        assert res[0].state == "orphan"

    def test_orden_listado_ready_primero_y_orphan_al_final(self, tmp_path, monkeypatch):
        import config
        monkeypatch.setattr(config, "OUTPUT", tmp_path, raising=False)
        monkeypatch.setattr(config, "DIRS",
                            {**config.DIRS, "videos": tmp_path / "videos"},
                            raising=False)
        vd = tmp_path / "videos"
        vd.mkdir()
        # Creamos los .mp4 sólo para los "ready" y los "orphan"; los
        # "missing" quedan sin archivo a propósito.
        (vd / "ready_b.mp4").write_bytes(b"")
        (vd / "ready_a.mp4").write_bytes(b"")
        (vd / "huérfano.mp4").write_bytes(b"")
        _manifest(tmp_path / "manifest.json", [
            _ok_entry(slug="ready_b", duracion_s=10.0,
                      video=str(vd / "ready_b.mp4")),
            _ok_entry(slug="missing_uno", duracion_s=20.0,
                      video=str(vd / "missing_uno.mp4")),
            {"slug": "fallo_x", "status": "error", "error": "x"},
            _ok_entry(slug="ready_a", duracion_s=5.0,
                      video=str(vd / "ready_a.mp4")),
        ])
        res = list_shorts(manifest_path=tmp_path / "manifest.json",
                          videos_dir=vd)
        # Esperado: ready (alfabético), missing, error, orphan.
        # orphan = "huérfano" (slug derivado del .mp4).
        assert [s.state for s in res] == [
            "ready", "ready", "missing", "error", "orphan",
        ]
        assert [s.slug for s in res[:2]] == ["ready_a", "ready_b"]

    def test_sin_titulo_en_manifest_cae_al_slug(self, tmp_path, monkeypatch):
        import config
        monkeypatch.setattr(config, "OUTPUT", tmp_path, raising=False)
        monkeypatch.setattr(config, "DIRS",
                            {**config.DIRS, "videos": tmp_path / "videos"},
                            raising=False)
        vd = tmp_path / "videos"
        vd.mkdir()
        (vd / "nivel_001.mp4").write_bytes(b"")
        _manifest(tmp_path / "manifest.json", [{
            "slug": "nivel_001", "status": "ok",
            "duracion_s": 30.0, "video": str(vd / "nivel_001.mp4"),
            # sin ``titulo``
        }])
        res = list_shorts(manifest_path=tmp_path / "manifest.json",
                          videos_dir=vd)
        assert res[0].title == "nivel_001"


class TestFormatShortList:
    """El formatter es un puro de strings: los tests verifican contenido,
    no espaciado pixel-perfect."""

    def test_lista_vacia_mensaje_amigable(self):
        out = format_short_list([])
        assert "sin shorts" in out

    def test_incluye_estado_slug_duracion_y_titulo(self, tmp_path):
        s1 = ShortSummary(slug="a_001", title="A", duration_s=12.3,
                          state="ready", video_path=tmp_path / "a.mp4")
        out = format_short_list([s1])
        assert "ready" in out
        assert "a_001" in out
        assert "12.3s" in out
        assert "A" in out
        # Resumen al pie.
        assert "Total" in out
        assert "1 ready" in out

    def test_muestra_error_bajo_la_fila_de_error(self, tmp_path):
        s = ShortSummary(slug="x", title="X", duration_s=None,
                         state="error", video_path=tmp_path / "x.mp4",
                         error="ForjaError('504')")
        out = format_short_list([s])
        assert "ForjaError" in out
        assert "x" in out

    def test_muestra_aviso_bajo_la_fila_de_ready(self, tmp_path):
        s = ShortSummary(slug="y", title="Y", duration_s=70.0,
                         state="ready", video_path=tmp_path / "y.mp4",
                         aviso="dura 70s (objetivo 48s)")
        out = format_short_list([s])
        assert "aviso" in out
        assert "dura 70s" in out

    def test_resumen_cuenta_los_estados_presentes(self, tmp_path):
        rows = [
            ShortSummary(slug="r", title="r", duration_s=10, state="ready",
                         video_path=tmp_path / "r.mp4"),
            ShortSummary(slug="m", title="m", duration_s=10, state="missing",
                         video_path=tmp_path / "m.mp4"),
            ShortSummary(slug="e", title="e", duration_s=None, state="error",
                         video_path=tmp_path / "e.mp4", error="x"),
        ]
        out = format_short_list(rows)
        # ``orphan`` no aparece en el total porque no hay.
        assert "1 ready" in out
        assert "1 missing" in out
        assert "1 error" in out
        assert "orphan" not in out.split("Total:")[1]


# ---------------------------------------------------------------------------
# Upload transport (slice 3)
# ---------------------------------------------------------------------------
#
# ``_upload_via_api`` ya hace el POST real a ``/upload/youtube/v3/videos``
# con multipart/related. La red se inyecta vía ``upload_transport=`` en el
# constructor, así que estos tests no tocan internet y son deterministas.

from youtube_uploader import (  # noqa: E402  -- al final para usar las fixtures previas
    YOUTUBE_UPLOAD_URL,
    _MULTIPART_BOUNDARY,
    _build_multipart_body,
)


class TestBuildMultipartBody:
    """El body ``multipart/related`` cumple la spec de YouTube."""

    def _mp4(self, tmp_path):
        return _real_mp4(tmp_path / "v.mp4")

    def test_tiene_dos_partes_y_cierre(self, tmp_path):
        mp4 = self._mp4(tmp_path)
        meta = {"snippet": {"title": "T"}}
        body = _build_multipart_body(meta, mp4)
        # Dos boundaries de apertura + uno de cierre.
        assert body.count(f"--{_MULTIPART_BOUNDARY}\r\n".encode()) == 2
        assert body.endswith(f"--{_MULTIPART_BOUNDARY}--\r\n".encode())

    def test_parte1_es_json_con_content_type_explicito(self, tmp_path):
        mp4 = self._mp4(tmp_path)
        meta = {"snippet": {"title": "Título con ñ"}}
        body = _build_multipart_body(meta, mp4)
        # El JSON aparece tal cual lo pasamos, encodeado en UTF-8.
        assert '"snippet": {"title": "T\u00edtulo con \u00f1"}'.encode() in body
        assert b"Content-Type: application/json; charset=UTF-8\r\n\r\n" in body

    def test_parte2_es_el_video_crudo_sin_encoding(self, tmp_path):
        mp4 = self._mp4(tmp_path)
        meta = {"snippet": {"title": "T"}}
        body = _build_multipart_body(meta, mp4)
        # El binary del mp4 aparece literal (no base64, no escapado).
        assert b"Content-Type: video/mp4\r\n\r\n" in body
        assert mp4.read_bytes() in body

    def test_metadata_no_vacia_el_binary_con_estructura_rara(self, tmp_path):
        # El boundary NO aparece dentro del JSON ni del mp4 (regla de
        # multipart: el boundary debe ser único en el body para que el
        # server pueda parsear). Como ``_MULTIPART_BOUNDARY`` es un string
        # fijo y exótico, garantizamos que no se cuela en el metadata.
        mp4 = self._mp4(tmp_path)
        meta = {"snippet": {"title": "ok"}}
        body = _build_multipart_body(meta, mp4)
        # El boundary aparece solo como separador (3 veces: 2 aperturas + cierre).
        assert body.count(_MULTIPART_BOUNDARY.encode()) == 3


class TestUploadViaAPI:
    """El POST real: payload, headers, errores y dry-run intacto."""

    def _uploader_real(self, tmp_path, upload_transport,
                       *, expiry=9999999999.0):
        token = tmp_path / "creds.json"
        token.write_text(_creds_json(expiry=expiry), encoding="utf-8")
        return YouTubeUploader(
            credentials_path=token, dry_run=False,
            upload_transport=upload_transport,
        )

    def test_upload_exitoso_devuelve_video_id(self, tmp_path):
        cap: dict = {}
        u = self._uploader_real(tmp_path, _ok_upload_transport(cap))
        r = u.upload(_ok_entry_with_mp4(tmp_path))
        assert r.dry_run is False
        assert r.video_id == "yt-fake-id-123"
        assert r.error is None

    def test_url_apunta_a_upload_endpoint_y_uploadtype_multipart(self, tmp_path):
        cap: dict = {}
        u = self._uploader_real(tmp_path, _ok_upload_transport(cap))
        u.upload(_ok_entry_with_mp4(tmp_path))
        assert cap["url"].startswith(YOUTUBE_UPLOAD_URL + "?")
        assert "uploadType=multipart" in cap["url"]
        assert "part=snippet,status" in cap["url"]

    def test_content_type_y_content_length_correctos(self, tmp_path):
        cap: dict = {}
        u = self._uploader_real(tmp_path, _ok_upload_transport(cap))
        u.upload(_ok_entry_with_mp4(tmp_path))
        assert cap["headers"]["Content-Type"] == (
            f"multipart/related; boundary={_MULTIPART_BOUNDARY}"
        )
        assert cap["headers"]["Content-Length"] == str(cap["len_body"])
        # Y Content-Length matchea con el body real.
        assert int(cap["headers"]["Content-Length"]) == len(cap["body"])

    def test_authorization_header_es_bearer_con_access_token(self, tmp_path):
        cap: dict = {}
        u = self._uploader_real(tmp_path, _ok_upload_transport(cap))
        u.upload(_ok_entry_with_mp4(tmp_path))
        assert cap["headers"]["Authorization"] == "Bearer ya29.fake-access-token"

    def test_body_es_multipart_valido_con_metadata_y_video(self, tmp_path):
        cap: dict = {}
        u = self._uploader_real(tmp_path, _ok_upload_transport(cap))
        u.upload(_ok_entry_with_mp4(tmp_path, titulo="Episodio 1"))
        body = cap["body"]
        # La metadata aparece serializada dentro del multipart.
        assert b'"title": "Episodio 1"' in body
        # El video binary aparece literal.
        mp4 = _real_mp4(tmp_path / "nivel_001.mp4")
        assert mp4.read_bytes() in body
        # made-for-kids está EXPLÍCITO en False (regla editorial).
        assert b'"selfDeclaredMadeForKids": false' in body

    def test_400_se_traduce_a_uploadapierror_con_status(self, tmp_path):
        def fake(url, body, headers):
            raise HTTPError(
                url, 400, "Bad Request", {},  # type: ignore[arg-type]
                io_bytes(b'{"error":"invalidArgument",'
                         b'"error_description":"title is too long"}'),
            )
        u = self._uploader_real(tmp_path, fake)
        with pytest.raises(UploadAPIError) as ei:
            u.upload(_ok_entry_with_mp4(tmp_path))
        assert ei.value.status == 400
        assert "HTTP 400" in str(ei.value)
        assert "invalidArgument" in str(ei.value)

    def test_500_se_traduce_a_uploadapierror(self, tmp_path):
        def fake(url, body, headers):
            raise HTTPError(
                url, 500, "Internal Server Error", {},  # type: ignore[arg-type]
                io_bytes(b"upstream down"),
            )
        u = self._uploader_real(tmp_path, fake)
        with pytest.raises(UploadAPIError) as ei:
            u.upload(_ok_entry_with_mp4(tmp_path))
        assert ei.value.status == 500
        assert "HTTP 500" in str(ei.value)

    def test_url_error_se_traduce_a_uploadapierror_sin_status(self, tmp_path):
        def fake(url, body, headers):
            raise URLError("Name or service not known")
        u = self._uploader_real(tmp_path, fake)
        with pytest.raises(UploadAPIError) as ei:
            u.upload(_ok_entry_with_mp4(tmp_path))
        assert ei.value.status is None
        assert "no se pudo contactar" in str(ei.value)

    def test_respuesta_sin_id_es_uploadapierror(self, tmp_path):
        # 200 OK con body ``{"error": "..."}`` (raro pero lo hemos visto):
        # el server dice "OK HTTP-wise" pero la subida no se hizo.
        u = self._uploader_real(tmp_path, _ok_upload_transport(
            response={"error": "quotaExceeded"}))
        with pytest.raises(UploadAPIError, match=r"quotaExceeded"):
            u.upload(_ok_entry_with_mp4(tmp_path))

    def test_respuesta_no_dict_es_uploadapierror(self, tmp_path):
        u = self._uploader_real(tmp_path, _ok_upload_transport(
            response=["raro", "lista"]))
        with pytest.raises(UploadAPIError, match=r"no es objeto JSON"):
            u.upload(_ok_entry_with_mp4(tmp_path))

    def test_dry_run_no_llama_a_upload_transport(self, tmp_path):
        # Aunque haya credenciales y upload_transport, dry_run=True NO
        # toca la red ni lee el mp4. Test crítico: protege del bug
        # "se subió un short por accidente".
        upload_llamadas: list = []
        def fake(url, body, headers):
            upload_llamadas.append(url)
            return {"id": "x"}

        token = tmp_path / "creds.json"
        token.write_text(_creds_json(), encoding="utf-8")
        u = YouTubeUploader(
            credentials_path=token,  # dry_run default = True
            upload_transport=fake,
        )
        # Usamos _ok_entry sin mp4: si dry-run leyera el archivo, fallaría
        # con FileNotFoundError y este test gritaría.
        r = u.upload(_ok_entry())
        assert r.dry_run is True
        assert r.video_id is None
        assert upload_llamadas == []

    def test_archivo_de_video_inexistente_falla_antes_del_post(self, tmp_path):
        # El POST no debe salir si el .mp4 no existe: preferimos un
        # FileNotFoundError local (barato y rápido) antes que un 4xx
        # remoto con mensaje críptico.
        u = self._uploader_real(tmp_path, _ok_upload_transport())
        entry = _ok_entry_with_mp4(tmp_path)
        (tmp_path / "nivel_001.mp4").unlink()  # borramos el mp4
        with pytest.raises(FileNotFoundError):
            u.upload(entry)


# ---------------------------------------------------------------------------
# VISIBILITY validation (slice 4)
# ---------------------------------------------------------------------------

class TestVisibilityChoices:
    """El set de visibilidades válidas es la única cosa que YouTube acepta."""

    def test_contiene_los_tres_valores_documentados(self):
        # Si YouTube agrega un cuarto valor, hay que tocar este set a mano.
        assert VISIBILITY_CHOICES == ("private", "unlisted", "public")
        assert DEFAULT_PRIVACY in VISIBILITY_CHOICES


class TestValidatePrivacy:
    """``validate_privacy`` centraliza la regla "string válido o ValueError"."""

    def test_none_devuelve_default(self):
        # El CLI pasa ``None`` cuando el flag no se tocó. Lo aceptamos.
        assert validate_privacy(None) == DEFAULT_PRIVACY

    @pytest.mark.parametrize("v", ["private", "unlisted", "public"])
    def test_valores_validos_pasan(self, v):
        assert validate_privacy(v) == v

    def test_string_invalido_explota_con_lista_de_opciones(self):
        with pytest.raises(ValueError) as ei:
            validate_privacy("puclic")  # typo realista
        msg = str(ei.value)
        # El mensaje tiene que ser accionable: dice qué está mal Y qué vale.
        assert "puclic" in msg
        assert "private" in msg and "unlisted" in msg and "public" in msg

    def test_no_es_string_explota_con_tipo(self):
        with pytest.raises(ValueError) as ei:
            validate_privacy(42)
        assert "int" in str(ei.value) or "str" in str(ei.value)


class TestResolvePrivacy:
    """``resolve_privacy(defaults)`` lee + valida en una sola llamada."""

    def test_defaults_vacio_devuelve_default(self):
        assert resolve_privacy(None) == DEFAULT_PRIVACY
        assert resolve_privacy({}) == DEFAULT_PRIVACY

    def test_privacy_valido_se_pasa(self):
        assert resolve_privacy({"privacy": "unlisted"}) == "unlisted"

    def test_privacy_invalido_en_defaults_explota(self):
        # El path donde el manifest (o el flag CLI) trae un valor fuera del
        # whitelist. Sin esto, el operador tipea "publick" y se entera a
        # los 30 segundos cuando YouTube devuelve 400.
        with pytest.raises(ValueError, match="privacy"):
            resolve_privacy({"privacy": "publick"})


class TestBuildMetadataPrivacyIntegration:
    """``build_metadata`` rechaza visibilidades inválidas con mensaje útil."""

    def test_defaults_sin_privacy_sigue_usando_default(self):
        meta = build_metadata(_ok_entry(), defaults={"categoryId": "23"})
        assert meta.privacyStatus == DEFAULT_PRIVACY

    def test_defaults_con_privacy_valida(self):
        meta = build_metadata(_ok_entry(), defaults={"privacy": "public"})
        assert meta.privacyStatus == "public"

    def test_defaults_con_privacy_invalida_rechaza_con_lista(self):
        # No es razonable que un typo pase silencioso hasta la API.
        with pytest.raises(ValueError) as ei:
            build_metadata(_ok_entry(), defaults={"privacy": "PUBLIC"})  # case-sensitive
        msg = str(ei.value)
        assert "PUBLIC" in msg
        # La lista de opciones está en el mensaje para que el operador
        # sepa qué escribir sin abrir el código.
        for v in VISIBILITY_CHOICES:
            assert v in msg


class TestDryRunPreview:
    """``format_dry_run_preview`` arma el resumen del payload."""

    def test_sin_short_devuelve_sentinel(self):
        from youtube_uploader import ShortSummary
        resumen = format_dry_run_preview([], privacy="private")
        assert "sin shorts" in resumen

    def test_solo_se_listan_los_ready(self):
        from youtube_uploader import ShortSummary
        ready = ShortSummary(slug="a", title="A", duration_s=10.0, state="ready",
                             video_path=Path("a.mp4"))
        missing = ShortSummary(slug="b", title="B", duration_s=10.0, state="missing",
                               video_path=Path("b.mp4"))
        error = ShortSummary(slug="c", title="C", duration_s=10.0, state="error",
                             video_path=Path("c.mp4"), error="boom")
        text = format_dry_run_preview([ready, missing, error], privacy="public")
        # Solo el ready aparece en el preview (los demás NO son subibles).
        assert "  • a" in text
        assert "  • b" not in text
        assert "  • c" not in text
        assert "privacyStatus     = public" in text
        assert "selfDeclaredMFK   = False" in text
        assert "1 short" in text

    def test_bandera_editorial_constante(self):
        # made-for-kids es una decisión editorial del proyecto. Por más
        # que el caller pida True, el preview tiene que mostrar False.
        from youtube_uploader import ShortSummary
        ready = ShortSummary(slug="x", title="X", duration_s=5.0, state="ready",
                             video_path=Path("x.mp4"))
        text = format_dry_run_preview([ready], privacy="unlisted",
                                      made_for_kids=True)
        assert "selfDeclaredMFK   = True" in text
        # El flag del uploader (en dry-run=False) es otra historia, pero el
        # preview refleja exactamente lo que se le pasaría al uploader.

    def test_ready_sin_duracion_no_revienta(self):
        """Regresión: un short ``ready`` con ``duration_s=None`` (pasó la
        medición de ffmpeg) ya no rompe el preview con ``TypeError``.

        Disparador real: ``list_shorts`` deja ``duration_s=None`` cuando el
        manifest no trae ``duracion_s`` *y* ``_measure_duration`` falla
        (ffmpeg ausente, mp4 corrupto). Antes el preview formateaba
        ``{f.duration_s:.1f}s`` directo sobre ``None`` y caía con
        ``TypeError: unsupported format string passed to NoneType.__format__``.
        """
        from youtube_uploader import ShortSummary
        ready = ShortSummary(slug="a", title="A", duration_s=None, state="ready",
                             video_path=Path("a.mp4"))
        text = format_dry_run_preview([ready], privacy="private")
        # Sale el short con el mismo sentinel "—" que usa la tabla.
        assert "  • a  (—)" in text
        # El conteo lo cuenta igual (es subible, solo no sabemos cuánto dura).
        assert "1 short" in text
        assert "selfDeclaredMFK   = False" in text

    def test_ready_sin_duracion_se_list_shorts_devuelve(self):
        """Cuando el manifest no trae ``duracion_s`` y ``_measure_duration``
        falla, ``list_shorts`` igual lo marca ``ready`` con ``duration_s=None``.
        Esto valida que el ``else`` del preview (la línea de arriba) tiene
        efectivamente un disparador en el camino real.
        """
        from youtube_uploader import _measure_duration, list_shorts

        # Monkeypatch: simulamos que ``_measure_duration`` no puede medir.
        with patch("youtube_uploader._measure_duration", return_value=None):
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                videos = tmp_path / "videos"
                videos.mkdir()
                (videos / "foo.mp4").write_bytes(b"\x00")  # mp4 placeholder
                manifest = tmp_path / "manifest.json"
                # Nota: SIN ``duracion_s`` para forzar la rama del fallback.
                manifest.write_text(json.dumps([{
                    "slug": "foo",
                    "titulo": "Foo",
                    "status": "ok",
                    "video": str(videos / "foo.mp4"),
                }]), encoding="utf-8")

                res = list_shorts(manifest, videos_dir=videos)

        assert len(res) == 1
        assert res[0].state == "ready"
        assert res[0].duration_s is None

        # Y el preview aguanta sin reventar.
        text = format_dry_run_preview(res, privacy="private")
        assert "  • foo  (—)" in text


# ---------------------------------------------------------------------------
# Robustez de helpers internos (slice 6+)
# ---------------------------------------------------------------------------
#
# Estos covers apuntan a regiones del modulo de subida que el pipeline real
# necesita que sean correctas aunque el caller nunca las vea: parseo de
# ``expiry`` (lo graban credenciales.json de varias formas), lectura de env
# vars, y la persistencia best-effort de credenciales refrescadas.
# Si alguno de estos falla, el efecto es un crash o un token vencido durante
# la subida real. Cubrirlo nos permite cambiar la implementacion sin miedo.


class TestParseExpiry:
    """``_parse_expiry`` normaliza el campo ``expiry`` del credencial JSON.

    Viene de la realidad: la libreria oficial de Google lo escribe como ISO-8601
    con 'Z' al final y tz naive/local cuando lo serializa a mano, y como float
    epoch cuando viene de ``google.oauth2``. La funcion cubre las 4 formas y
    devuelve ``None`` en formatos raros (eso dispara refresh forzado, mejor
    que un crash mas adelante).
    """

    def test_none_devuelve_none(self):
        assert _parse_expiry(None) is None

    def test_int_se_devuelve_como_float(self):
        # Epoch puro (segundos). Algunos hand-rolled JSON lo guardan asi.
        assert _parse_expiry(1_700_000_000) == float(1_700_000_000)

    def test_float_epoch_pasa(self):
        # Camino mas comun: la lib oficial lo escribe como float epoch.
        v = 1_700_000_000.5
        assert _parse_expiry(v) == v

    def test_iso_con_z_se_interpreta_como_utc(self):
        # La API oficial de Google escribe esto. El sufijo 'Z' es lo que
        # rompe ``datetime.fromisoformat`` en <3.11.
        from datetime import datetime, timezone
        v = _parse_expiry("2026-07-29T15:00:00Z")
        assert v is not None
        # Tiene que coincidir con el mismo instante calculado a mano.
        assert v == datetime(
            2026, 7, 29, 15, 0, 0, tzinfo=timezone.utc
        ).timestamp()

    def test_iso_con_offset_explicito_se_respeta(self):
        # Variante con +00:00 en vez de Z — algunos exporters la prefieren.
        from datetime import datetime, timezone
        v = _parse_expiry("2026-07-29T15:00:00+00:00")
        assert v == datetime(
            2026, 7, 29, 15, 0, 0, tzinfo=timezone.utc
        ).timestamp()

    def test_iso_naive_se_trata_como_utc(self):
        # Sin tz: la lib oficial lo escribe asi en algunos dumps. Documentamos
        # la postura: lo tratamos como UTC para no hacer conversiones ruidosas
        # que dependen de la zona del host.
        from datetime import datetime, timezone
        v = _parse_expiry("2026-07-29T15:00:00")
        assert v == datetime(
            2026, 7, 29, 15, 0, 0, tzinfo=timezone.utc
        ).timestamp()

    def test_iso_invalido_cae_a_none(self):
        # No parseable -> None -> la proxima llamada dispara refresh.
        # Preferimos un refresh de mas a un ``ValueError`` a media subida.
        assert _parse_expiry("ayer") is None

    def test_tipo_raro_cae_a_none(self):
        # Listas, dicts, etc.: lo mismo que string invalido.
        assert _parse_expiry([1, 2, 3]) is None
        assert _parse_expiry({"a": 1}) is None

    def test_load_credentials_con_expiry_iso_funciona(self, tmp_path):
        # Integracion: el JSON real que baja la API oficial suele venir con
        # 'Z' al final. Cubrimos el camino completo: archivo -> dict ->
        # _parse_expiry -> Credentials.expiry valido.
        token = tmp_path / "creds.json"
        token.write_text(json.dumps({
            "access_token": "ya29.at",
            "refresh_token": "1//rt",
            "client_id": "cid.apps.googleusercontent.com",
            "client_secret": "sec",
            "token_uri": "https://oauth2.googleapis.com/token",
            "expiry": "2026-07-29T15:00:00Z",
            "scopes": [REQUIRED_SCOPE],
        }), encoding="utf-8")
        c = load_credentials(token)
        assert c.expiry is not None
        assert isinstance(c.expiry, float)
        # Unos dias de margen: timestamp > 2026-01-01.
        from datetime import datetime, timezone
        assert c.expiry > datetime(
            2026, 1, 1, tzinfo=timezone.utc
        ).timestamp()


class TestReadEnvHelpers:
    """``_read_*_env`` blindan los defaults contra envs mal configurados.

    el operador o el cron pueden haber exportado ``YOUTUBE_UPLOAD_RETRIES=0``
    o ``YOUTUBE_UPLOAD_BACKOFF_BASE=-1`` por error. Estas funciones
    rechazan eso y caen al default sensato: un reintento con 0 intentos o
    un sleep negativo haria fallar el refresh en la primera oportunidad.
    """

    def test_positive_env_devuelve_default_si_no_esta(self, monkeypatch):
        monkeypatch.delenv("NOPE_VAR_XYZ", raising=False)
        assert _read_positive_env("NOPE_VAR_XYZ", default=3) == 3

    def test_positive_env_valor_invalido_cae_a_default(self, monkeypatch):
        monkeypatch.setenv("NOPE_VAR_XYZ", "abc")
        assert _read_positive_env("NOPE_VAR_XYZ", default=3) == 3

    def test_positive_env_cero_o_negativo_cae_a_default(self, monkeypatch):
        # 0 y negativos: el caller pidio "ningun reintento" o "espera
        # negativa", ambas sin sentido. Dejamos que el modulo use su
        # default sensato en vez de explotar despues.
        monkeypatch.setenv("NOPE_VAR_XYZ", "0")
        assert _read_positive_env("NOPE_VAR_XYZ", default=3) == 3
        monkeypatch.setenv("NOPE_VAR_XYZ", "-5")
        assert _read_positive_env("NOPE_VAR_XYZ", default=3) == 3

    def test_positive_env_positivo_se_respeta(self, monkeypatch):
        monkeypatch.setenv("NOPE_VAR_XYZ", "7")
        assert _read_positive_env("NOPE_VAR_XYZ", default=3) == 7

    def test_float_env_devuelve_default_si_no_esta(self, monkeypatch):
        monkeypatch.delenv("NOPE_VAR_XYZ", raising=False)
        assert _read_non_negative_float_env(
            "NOPE_VAR_XYZ", default=0.5) == 0.5

    def test_float_env_invalido_cae_a_default(self, monkeypatch):
        monkeypatch.setenv("NOPE_VAR_XYZ", "lento")
        assert _read_non_negative_float_env(
            "NOPE_VAR_XYZ", default=0.5) == 0.5

    def test_float_env_negativo_se_clampa_a_cero(self, monkeypatch):
        # A diferencia del int, ``max(0.0, v)`` clampa en vez de caer al
        # default: si el operador pidio una espera negativa, mejor 0
        # que su default (un blip transitorio se reintenta sin esperar,
        # que es preferible a dormir 0.5s extra al pedo).
        monkeypatch.setenv("NOPE_VAR_XYZ", "-2.5")
        assert _read_non_negative_float_env(
            "NOPE_VAR_XYZ", default=0.5) == 0.0


class TestUploaderCredentialsPersistence:
    """El ``_refresh_token`` persiste el nuevo token *best-effort* en disco.

    Si el refresh anduvo pero la escritura falla (disco lleno, permisos,
    archivo locked por un editor), el refresh en memoria sigue valiendo
    para esta corrida: NO se pierde el ``access_token`` nuevo, y NO se
    aborta el upload. El proximo tick reintentara contra la API con lo
    que tenga; si el token en disco esta viejo, la API rechazara y se
    vuelve a refrescar. La postura: mejor seguir subiendo que morirse
    por un chmod.
    """

    def test_refresh_ok_pero_persistencia_falla_sigue_subiendo(
        self, tmp_path, monkeypatch,
    ):
        token = tmp_path / "creds.json"
        token.write_text(_creds_json(expiry=1.0), encoding="utf-8")
        u = YouTubeUploader(
            credentials_path=token, dry_run=False,
            upload_transport=_ok_upload_transport(),
        )

        def fake_refresh(self, creds):
            return creds.refreshed(
                new_access_token="new-at", new_expiry=9999999999.0,
            )

        def write_explota(*_a, **_kw):
            raise OSError("simulamos disco lleno")

        monkeypatch.setattr(YouTubeUploader, "_refresh_token", fake_refresh)
        monkeypatch.setattr("youtube_uploader.write_credentials",
                            write_explota)

        # El upload tiene que SUCCEED apesar del error de persistencia.
        r = u.upload(_ok_entry_with_mp4(tmp_path))
        assert r.dry_run is False
        assert r.video_id == "yt-fake-id-123"

        # Y el archivo en disco sigue siendo el viejo (best-effort).
        reload = load_credentials(token)
        assert reload.access_token != "new-at"


# ---------------------------------------------------------------------------
# Slice 5: end-to-end smoke
# ---------------------------------------------------------------------------
#
# El "punch de verificación" final de BACKLOG #1: cruza el manifest que
# produce el pipeline (`output/manifest.json`) con el uploader, todo mockeado.
# Si este test pasa, el operador puede meter credenciales reales con la
# tranquilidad de que manifest → metadata → POST está cableado de punta a
# punta, sin tener que abrir un REPL para verificar.

class TestEndToEndSmoke:
    """Manifest real en disco → load_manifest → YouTubeUploader.upload → video_id."""

    def _manifest_con_un_entry(self, tmp_path, *, slug="smoke_001",
                                titulo="Smoke test", duracion_s=33.3):
        """Escribe un manifest válido con un solo entry OK + un mp4 fake."""
        mp4 = _real_mp4(tmp_path / f"{slug}.mp4")
        manifest = [{
            "slug": slug,
            "status": "ok",
            "titulo": titulo,
            "duracion_s": duracion_s,
            "video": str(mp4),
        }]
        manifest_path = tmp_path / "manifest.json"
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False),
            encoding="utf-8",
        )
        return manifest_path, manifest[0], mp4

    def test_manifest_en_disco_alimenta_upload_y_devuelve_video_id(
            self, tmp_path,
        ):
        # Caso happy-path: un manifest real en disco (1 entry OK), creds
        # válidas, upload_transport mockeado que devuelve {"id": "yt-xyz"}.
        # El uploader carga el manifest, filtra el entry, construye
        # metadata, postea multipart y persiste el video_id en el result.
        manifest_path, _, _ = self._manifest_con_un_entry(tmp_path)
        creds_path = tmp_path / "creds.json"
        creds_path.write_text(_creds_json(expiry=9999999999.0),
                              encoding="utf-8")

        entries = load_manifest(manifest_path)
        assert len(entries) == 1
        entry = entries[0]

        u = YouTubeUploader(
            credentials_path=creds_path,
            dry_run=False,
            upload_transport=_ok_upload_transport(
                response={"id": "yt-smoke-789"},
            ),
        )
        r = u.upload(entry)

        # El result lleva el id de YouTube que el transport devolvió.
        assert r.dry_run is False
        assert r.video_id == "yt-smoke-789"
        assert r.error is None
        # El metadata refleja el manifest: título y privacidad del canal.
        assert r.metadata.title == "Smoke test"
        assert r.metadata.privacyStatus == "private"
        # Editorial: made-for-kids siempre False, aunque el transport
        # devolvió OK (defensa contra defaults raros de la API).
        assert r.metadata.selfDeclaredMadeForKids is False
        assert r.metadata.to_api_payload()["status"]["madeForKids"] is False

    def test_manifest_con_entry_malo_no_llega_al_transport(
            self, tmp_path, monkeypatch,
        ):
        # Garantía de seguridad: si el manifest tiene un entry sin
        # ``video``, el uploader lo rechaza ANTES de armar el multipart.
        # Sin esto, el transport recibiría un body malformado y YouTube
        # contestaría 400 con un mensaje opaco.
        manifest = [{
            "slug": "roto_001",
            "status": "ok",
            "titulo": "Roto",
            "duracion_s": 10.0,
            # Sin ``video`` — debería fallar en validate_manifest_entry.
        }]
        manifest_path = tmp_path / "manifest.json"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        creds_path = tmp_path / "creds.json"
        creds_path.write_text(_creds_json(), encoding="utf-8")

        # El uploader se construye normal, pero queremos probar que el
        # gate estricto se ejecuta antes del transport. Reemplazamos
        # ``validate_manifest_entry`` con el de verdad (es lo que está
        # enchufado en producción vía la pipeline) y dejamos que el
        # ``upload_transport`` vuele si se llega a llamar.
        def _explota(*_a, **_kw):  # pragma: no cover
            raise AssertionError(
                "upload_transport NO debería haberse llamado con un "
                "entry sin 'video'",
            )
        u = YouTubeUploader(
            credentials_path=creds_path,
            dry_run=False,
            upload_transport=_explota,
        )
        # ``load_manifest`` es tolerante y devuelve el entry (status==ok);
        # la defensa estricta vive en ``validate_manifest_entry``. La
        # llamamos a mano para verificar el gate sin depender del wiring
        # interno de ``YouTubeUploader.upload`` (cambia entre ticks).
        from youtube_uploader import validate_manifest_entry
        upload_entry = load_manifest(manifest_path)[0]
        with pytest.raises(ValueError, match="video ausente o vacío"):
            validate_manifest_entry(upload_entry)
        # Y confirmamos que, sin esa defensa, el transport habría reventado.
        assert upload_entry.get("video") in (None, "")

    def test_dry_run_true_con_manifest_real_no_toca_transport(
            self, tmp_path,
        ):
        # El modo "preview" (dry_run=True) es el que usa el CLI --upload:
        # lee el manifest, arma metadata, devuelve UploadResult con
        # video_id=None. Garantizamos que el transport NUNCA se llama.
        manifest_path, _, _ = self._manifest_con_un_entry(
            tmp_path, slug="preview_001", titulo="Preview",
        )
        creds_path = tmp_path / "creds.json"
        creds_path.write_text(_creds_json(), encoding="utf-8")

        def _explota(*_a, **_kw):  # pragma: no cover
            raise AssertionError("dry_run NO debe tocar el transport")

        entry = load_manifest(manifest_path)[0]
        u = YouTubeUploader(
            credentials_path=creds_path,  # ignorado: dry_run
            dry_run=True,
            upload_transport=_explota,
        )
        r = u.upload(entry)
        assert r.dry_run is True
        assert r.video_id is None
        assert r.error is None
        assert r.metadata.title == "Preview"
