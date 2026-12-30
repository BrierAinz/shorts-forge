"""Módulo de subida a YouTube Data API v3 (Shorts).

Pipeline end-to-end: este módulo es lo ÚNICO que falta. Por reglas del proyecto:

- **No se ejecuta desde el cron ni en CI.** Solo el operador lo activa a mano.
- **Dry-run por defecto.** ``YouTubeUploader(...).upload(...)`` no llama a la API
  salvo que se pida ``dry_run=False``. Esto deja los tests deterministas y permite
  previsualizar el payload sin gastar cuota.
- **OAuth flow documentado pero no implementado en este tick.** El método
  ``_upload_via_api`` aún lanza ``NotImplementedError``; ver el docstring para el
  contrato esperado (token por archivo, scope ``youtube.upload``,
  ``videos.insert`` con ``mediaBody``).
- **Made-for-kids siempre False.** La audiencia es teen 13+; made-for-kids mata la
  monetización (COPPA / Made-for-Kids) y se respeta la línea editorial del canal.

La API vive detrás de esta clase para que el resto del pipeline (manifest,
título, descripción, tags) sea puro y testeable, y la subida real sea una
dependencia explícita que solo se materializa cuando alguien la pide.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from retry import retry_with_backoff

log = logging.getLogger("shorts_forge.youtube_uploader")

# Nombre de la variable de entorno que apaga el dry-run.
# NO se activa por default — el operador la prende a mano cuando ya cargó las
# credenciales vía ``python main.py upload --auth``. La razón de que viva acá
# y no en ``config.py``: es estrictamente del módulo de subida y ponerla en
# config la haría "fácil de activar por accidente" (regla 5/6).
YOUTUBE_DRY_RUN_ENV = "YOUTUBE_DRY_RUN"  # "0" / "false" => ejecutar de verdad

# Política de reintentos para los POSTs reales (refresh token + upload). Solo
# se ejerce cuando ``dry_run=False`` (path real, no se toca desde el cron).
# Es transitorio-de-verdad: 5xx, ``URLError`` y ``TimeoutError`` se reintentan;
# 4xx NO (es un payload/permiso malo, no se va a arreglar con backoff). El
# default (3 intentos, 0.5s base) cubre el caso típico de un 503 blip de
# un proxy/WAF y se rinde rápido si la API está realmente caída. ``base=0``
# desactiva el sleep entre intentos (útil en tests deterministas).
YOUTUBE_UPLOAD_RETRIES_ENV = "YOUTUBE_UPLOAD_RETRIES"   # default "3"
YOUTUBE_UPLOAD_BACKOFF_ENV = "YOUTUBE_UPLOAD_BACKOFF_BASE"  # default "0.5" (segundos)

# Category fija para Shorts de entretenimiento/cultura-internet.
# 24 = Entertainment. IDs de YouTube:
#   https://developers.google.com/youtube/v3/docs/videoCategories/list
YOUTUBE_CATEGORY_ENTERTAINMENT = "24"

# Tope duro de tags: la API ignora silenciosamente todo lo que exceda el límite
# y es un bug silencioso muy molesto de diagnosticar.
YOUTUBE_MAX_TAGS = 500  # el límite real; lo dejamos cómodo.

# Audience explícita: NO made-for-kids. Importante porque el default de la API
# cuando se omite ``selfDeclaredMadeForKids`` es ``False``, pero queremos dejarlo
# *explícito* en el manifest para no depender del default.
MADE_FOR_KIDS = False

# Visibilidad por defecto. el operador suele publicar privado para revisar antes
# de hacer público; esto es lo que respeta la herramienta.
DEFAULT_PRIVACY = "private"

# Valores permitidos de ``privacyStatus`` (ver
# https://developers.google.com/youtube/v3/docs/videos#status). La API
# ignora silenciosamente cualquier valor fuera de este set (responde 200
# con la visibilidad por default), así que se valida del lado del cliente
# para no engañar al operador con un "sí subió" cuando en realidad quedó
# privado de nuevo.
VISIBILITY_CHOICES: tuple[str, ...] = ("private", "unlisted", "public")
TRUSTED_TOKEN_URI = "https://oauth2.googleapis.com/token"


def _validate_token_uri(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or parsed.hostname != "oauth2.googleapis.com"
        or parsed.port not in (None, 443)
        or parsed.path != "/token"
        or parsed.query
        or parsed.fragment
        or parsed.username
        or parsed.password
    ):
        raise UploadAuthError("token_uri is not the trusted Google OAuth endpoint")
    return TRUSTED_TOKEN_URI


# ---------------------------------------------------------------------------
# Datatypes
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class UploadMetadata:
    """Payload que se mandaría a ``videos.insert``.

    Los nombres coinciden 1:1 con los campos del ``Video`` resource de la API
    v3 (https://developers.google.com/youtube/v3/docs/videos) para que el día
    que se enchufe el transporte, la traducción sea mecánica.
    """

    title: str
    description: str
    tags: tuple[str, ...]
    categoryId: str = YOUTUBE_CATEGORY_ENTERTAINMENT
    privacyStatus: str = DEFAULT_PRIVACY
    selfDeclaredMadeForKids: bool = MADE_FOR_KIDS  # noqa: N815 -- casing del API
    # Shorts no necesita flags extra: la API detecta el formato por la duración
    # del video (≤60s verticales). Documentado por si alguien busca.

    def to_api_payload(self) -> dict[str, Any]:
        """Devuelve el body que se mandaría a ``POST /youtube/v3/videos``."""
        return {
            "snippet": {
                "title": self.title,
                "description": self.description,
                "tags": list(self.tags),
                "categoryId": self.categoryId,
                "selfDeclaredMadeForKids": self.selfDeclaredMadeForKids,
            },
            "status": {
                "privacyStatus": self.privacyStatus,
                "selfDeclaredMadeForKids": self.selfDeclaredMadeForKids,
                "embeddable": True,
                "madeForKids": False,
                "publishAt": None,  # explícito: no programado al subir
            },
        }


@dataclass(frozen=True)
class UploadResult:
    """Lo que devolvemos al caller (humano o test)."""

    slug: str
    video_path: Path
    metadata: UploadMetadata
    dry_run: bool
    video_id: str | None = None  # None en dry-run o si la API falla
    error: str | None = None     # string con la causa si algo va mal
    extra: dict[str, Any] = field(default_factory=dict)


class SubmissionUnknownError(RuntimeError):
    """Raised when an earlier create may have been accepted without a response."""


class UploadAttemptLedger:
    """Atomic local ledger for the non-idempotent YouTube create boundary."""

    SCHEMA = "shorts_forge-upload-attempts/v1"

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.lock_path = self.path.with_name(f".{self.path.name}.lock")

    @contextlib.contextmanager
    def _locked(self):
        """Hold an interprocess byte-range lock for one ledger transaction."""
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a+b") as handle:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            deadline = time.monotonic() + 15.0
            while True:
                try:
                    handle.seek(0)
                    if os.name == "nt":
                        import msvcrt

                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    else:  # pragma: no cover - Windows is the production host
                        import fcntl

                        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise SubmissionUnknownError("timed out acquiring upload ledger lock")
                    time.sleep(0.025)
            try:
                yield
            finally:
                handle.seek(0)
                if os.name == "nt":
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:  # pragma: no cover
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"schema": self.SCHEMA, "attempts": {}}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SubmissionUnknownError(f"upload ledger is unreadable: {exc}") from exc
        if data.get("schema") != self.SCHEMA or not isinstance(data.get("attempts"), dict):
            raise SubmissionUnknownError("upload ledger schema is unsupported")
        return data

    def _write(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        staging = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex}.tmp")
        try:
            with staging.open("w", encoding="utf-8", newline="\n") as handle:
                json.dump(data, handle, indent=2, ensure_ascii=False, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            staging.replace(self.path)
        finally:
            staging.unlink(missing_ok=True)

    def prepare(self, attempt: dict[str, Any]) -> str:
        with self._locked():
            data = self._load()
            attempt_id = str(attempt["attempt_id"])
            existing = data["attempts"].get(attempt_id)
            if existing and existing.get("state") in {
                "prepared",
                "started",
                "submission_unknown",
            }:
                raise SubmissionUnknownError(
                    f"attempt {attempt_id} is {existing.get('state')}; reconcile before retry"
                )
            if existing and existing.get("state") == "confirmed":
                raise SubmissionUnknownError(f"attempt {attempt_id} is already confirmed")
            attempt = dict(attempt)
            attempt["state"] = "prepared"
            attempt["prepared_by_pid"] = os.getpid()
            attempt["updated_at"] = datetime.now(timezone.utc).isoformat()
            data["attempts"][attempt_id] = attempt
            self._write(data)
            return attempt_id

    def transition(self, attempt_id: str, state: str, **fields: Any) -> None:
        if state not in {"started", "confirmed", "submission_unknown", "failed_before_send"}:
            raise ValueError(f"invalid upload attempt state: {state}")
        with self._locked():
            data = self._load()
            attempt = data["attempts"].get(attempt_id)
            if not attempt:
                raise SubmissionUnknownError(f"upload attempt not found: {attempt_id}")
            current = attempt.get("state")
            allowed = {
                "prepared": {"started", "failed_before_send"},
                "started": {"confirmed", "submission_unknown", "failed_before_send"},
            }
            if state not in allowed.get(current, set()):
                raise SubmissionUnknownError(
                    f"invalid upload transition for {attempt_id}: {current} -> {state}"
                )
            attempt.update(fields)
            attempt["state"] = state
            attempt["updated_at"] = datetime.now(timezone.utc).isoformat()
            self._write(data)

    def get(self, attempt_id: str) -> dict[str, Any] | None:
        with self._locked():
            attempt = self._load()["attempts"].get(attempt_id)
            return dict(attempt) if attempt else None


def _upload_fingerprint(video_path: Path, metadata: UploadMetadata) -> tuple[str, str, str]:
    digest = hashlib.sha256()
    with video_path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    video_hash = digest.hexdigest()
    metadata_bytes = json.dumps(
        metadata.to_api_payload(), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    metadata_hash = hashlib.sha256(metadata_bytes).hexdigest()
    attempt_id = hashlib.sha256(f"{video_hash}:{metadata_hash}".encode("ascii")).hexdigest()[:24]
    return attempt_id, video_hash, metadata_hash


# ---------------------------------------------------------------------------
# Metadata builder
# ---------------------------------------------------------------------------

# Tags que el canal siempre quiere, independientemente del capítulo.
DEFAULT_TAGS: tuple[str, ...] = (
    "shorts", "starfield", "bitácora orbital", "creepypasta",
    "español", "humor", "looper", "lore",
)


def _slug_to_tags(slug: str) -> tuple[str, ...]:
    """Tags derivados del slug (separado por ``_`` y guiones).

    Sirve para que cada short sea buscable por nombre sin tener que mantener
    tags a mano. No agrega nada redundante con ``DEFAULT_TAGS``.
    """
    partes = re.split(r"[_]+", slug.strip().lower())
    return tuple(p for p in partes if p)


def _clean_title(titulo: str) -> str:
    """Sanitiza títulos antes de mandarlos a YouTube.

    La API rechaza titles > 100 chars y se porta mal con caracteres de control.
    No traducimos ni cambiamos el casing — eso lo hace el guionista.
    """
    titulo = titulo.strip()
    # YouTube acepta saltos de línea en el título pero no es lo que queremos
    # para un Short. Si el guionista los metió, los colapsamos.
    titulo = re.sub(r"\s+", " ", titulo)
    return titulo[:100] if len(titulo) > 100 else titulo


def validate_privacy(value: Any) -> str:
    """Valida ``value`` como un ``privacyStatus`` válido.

    Acepta ``None`` (devuelve ``DEFAULT_PRIVACY``) — útil para la CLI, que
    suele traer ``None`` cuando el flag no se pasó. Cualquier otro string
    fuera de ``VISIBILITY_CHOICES`` levanta ``ValueError`` con un mensaje
    accionable que lista los valores válidos.
    """
    if value is None:
        return DEFAULT_PRIVACY
    if not isinstance(value, str):
        raise ValueError(
            f"privacy debe ser str (no {type(value).__name__}); "
            f"valores válidos: {', '.join(VISIBILITY_CHOICES)}"
        )
    if value not in VISIBILITY_CHOICES:
        raise ValueError(
            f"privacy inválido: {value!r}; "
            f"valores válidos: {', '.join(VISIBILITY_CHOICES)}"
        )
    return value


def resolve_privacy(defaults: dict | None) -> str:
    """Lee ``defaults['privacy']`` (si existe) y lo valida.

    Helper para ``build_metadata`` y para la CLI — centraliza la regla
    "el JSON puede traer ``privacy`` o no, si lo trae debe ser válido".
    Devuelve el valor resuelto (siempre uno de ``VISIBILITY_CHOICES``).
    """
    if not defaults:
        return DEFAULT_PRIVACY
    return validate_privacy(defaults.get("privacy"))


def build_metadata(entry: dict, defaults: dict | None = None) -> UploadMetadata:
    """Convierte una fila del ``output/manifest.json`` en ``UploadMetadata``.

    El manifest del pipeline guarda ``titulo``, ``slug``, ``duracion_s`` y el
    path al ``.mp4``. Con eso alcanza para armar un payload presentable sin
    tener que volver a abrir el guion: la descripción cita el slug y la
    duración, y los tags vienen del slug + un set fijo del canal.

    ``defaults`` permite pisar campos (por ejemplo, forzar ``public`` en un
    upload manual). Cualquier campo ausente usa el default del canal.
    """
    if entry.get("status") != "ok":
        raise ValueError(f"el short {entry.get('slug')!r} no está 'ok' (status={entry.get('status')!r})")

    defaults = defaults or {}
    slug = entry["slug"]
    titulo = entry.get("titulo") or slug
    duracion = entry.get("duracion_s")

    tags: list[str] = list(DEFAULT_TAGS)
    for t in _slug_to_tags(slug):
        if t and t not in tags:
            tags.append(t)

    # Descripción corta, sin boilerplate que YouTube penalice como spam.
    descripcion_lineas = [
        f"Capítulo '{titulo}' del formato F1 — Bitácora Orbital.",
    ]
    if duracion is not None:
        descripcion_lineas.append(f"Duración: {duracion:.1f}s.")
    descripcion_lineas.append("#shorts #starfield #lore")
    description = "\n\n".join(
        re.sub(r"\s+", " ", ln).strip() for ln in descripcion_lineas
    )

    meta = UploadMetadata(
        title=_clean_title(titulo),
        description=description[:5000],  # tope real de la API
        tags=tuple(tags[:YOUTUBE_MAX_TAGS]),
        categoryId=defaults.get("categoryId", YOUTUBE_CATEGORY_ENTERTAINMENT),
        privacyStatus=resolve_privacy(defaults),
        # ``selfDeclaredMadeForKids`` es una decisión editorial, no una opción
        # del caller. La regla del proyecto (audiencia teen 13+, COPPA off,
        # monetización viva) hace que True sea un foot-gun; si algún día
        # queremos permitirla, va detrás de un flag explícito y por encima
        # de este módulo.
        selfDeclaredMadeForKids=MADE_FOR_KIDS,
    )
    return meta


# ---------------------------------------------------------------------------
# Manifest helpers
# ---------------------------------------------------------------------------

def load_manifest(path: Path | str) -> list[dict]:
    """Carga ``output/manifest.json`` y devuelve solo los entries ``status == "ok"``.

    Los entries con ``status == "error"`` no son subibles: les falta el video.
    Filtramos en la entrada para que el resto del módulo pueda iterar ciegamente.

    Versión TOLERANTE: no chequea campos esenciales. Si el caller quiere la
    postura estricta (rechazar entries mal formados antes de intentar
    subirlos), está ``validate_manifest``. ``list_shorts`` usa esta función
    a propósito para no romper la revisión matutina con un manifest flojo.
    """
    p = Path(path)
    raw = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError(f"manifest en {p} no es una lista (es {type(raw).__name__})")
    return [e for e in raw if isinstance(e, dict) and e.get("status") == "ok"]


# ---------------------------------------------------------------------------
# Manifest validation (strict posture, used by the upload pipeline)
# ---------------------------------------------------------------------------
#
# ``load_manifest`` arriba es la postura TOLERANTE (pierde entries malos pero
# no crashea) — la usa ``list_shorts`` porque la revisión matutina prefiere
# mostrar "este short está roto" a cortar antes de tiempo. La SUBIDA real
# necesita la postura ESTRICTA: si un entry pasa el filtro de status==ok
# pero le falta el ``titulo``, el ``video``, el ``slug`` o la ``duracion_s``
# termina fallando tarde, en ``build_metadata`` o en ``_upload_via_api``, con
# un error oscuro. ``validate_manifest_entry`` y ``validate_manifest`` lo
# atrapan acá con mensajes accionables.
#
# Decisión: NO tocar ``load_manifest``. Agregar un surface paralelo evita
# romper los 57+ tests existentes (algunos llaman ``load_manifest`` con
# entries intencionalmente incompletos para verificar que el código que la
# consume degrada con elegancia).
#


# Campos que la línea de subida NECESITA del manifest. La clave coincide 1:1
# con los nombres que escribe ``main._produce_one``.
REQUIRED_MANIFEST_FIELDS: tuple[str, ...] = (
    "slug",      # string no-vacío — es el ID humano del short
    "titulo",    # string — '' está OK ('' no es título útil pero YouTube acepta)
    "video",     # path al mp4 — string no-vacío (la existencia se chequea aparte)
    "duracion_s",  # number (int/float) o None — la descripción lo cita si está
)


def _check_required_manifest_fields(entry: dict) -> list[str]:
    """Devuelve la lista de campos esenciales que faltan o son inválidos.

    Pura (no toca disco), iterable (acumula todos los problemas antes de
    reportarlos — el caller decide si raise inmediato o batch).
    """
    problems: list[str] = []
    slug = entry.get("slug")
    if not isinstance(slug, str) or not slug.strip():
        problems.append("slug ausente o vacío (esperaba str no-vacía)")

    titulo = entry.get("titulo")
    # ``titulo=None`` está OK — ``build_metadata`` cae al slug como fallback.
    # ``titulo=""`` también está OK — la API lo acepta.
    # Lo que NO está OK es que sea un tipo no-string (ej. ``titulo=123``).
    if titulo is not None and not isinstance(titulo, str):
        problems.append(f"titulo debe ser str o None (recibido {type(titulo).__name__})")

    video = entry.get("video")
    if not isinstance(video, str) or not video.strip():
        problems.append("video ausente o vacío (esperaba path al .mp4 como str)")

    dur = entry.get("duracion_s")
    # ``None`` y numérico son válidos; cualquier otro tipo (str, list, bool)
    # es problema. bool es subclase de int en Python — aceptamos True/False
    # solamente si el campo es bool, no si viene mezclado como duración.
    if dur is not None:
        if isinstance(dur, bool) or not isinstance(dur, (int, float)):
            problems.append(
                f"duracion_s debe ser number o None (recibido {type(dur).__name__}={dur!r})"
            )
        elif dur < 0:
            problems.append(f"duracion_s negativo ({dur!r}); ¿se calculó mal la duración?")

    return problems


def validate_manifest_entry(entry: dict) -> dict:
    """Valida que ``entry`` tenga todo lo que la subida necesita. Raise ``ValueError``.

    Pura, sin tocar disco. Devuelve el mismo ``entry`` (el dataclass
    ``UploadMetadata`` se arma a partir de él sin tener que re-leer nada).

    Mensaje de error: lista TODOS los problemas que el entry tiene, no solo
    el primero. Más útil para el operador que está depurando un short que
    salió mal: ve de un golpe qué le falta, en vez de ir arreglando uno a
    uno y re-corrigiendo.

    NO chequea que el archivo del ``video`` exista en disco — eso es tarea
    de ``list_shorts`` (clasificación ``ready``/``missing``) y de la API
    call. Acá solo verificamos la FORMA del entry.
    """
    if not isinstance(entry, dict):
        raise ValueError(
            f"entry del manifest debe ser dict (recibido {type(entry).__name__})"
        )
    if entry.get("status") != "ok":
        # No es estrictamente "inválido" — es un status distinto al que la
        # subida quiere. La consistencia la maneja load_manifest; si llegamos
        # acá, es porque alguien saltó el filtro (ej. armado a mano en test).
        slug = entry.get("slug", "<sin slug>")
        raise ValueError(
            f"entry {slug!r}: status={entry.get('status')!r} (subida quiere 'ok')"
        )

    problems = _check_required_manifest_fields(entry)
    if problems:
        slug = entry.get("slug") or "<sin slug>"
        bullets = "\n  - ".join(problems)
        raise ValueError(
            f"entry {slug!r} del manifest tiene {len(problems)} problema(s):\n  - {bullets}"
        )

    return entry


def validate_manifest(path: Path | str) -> list[dict]:
    """Carga el manifest (postura estricta) y valida cada entry OK.

    Versión ESTRICTA de ``load_manifest``:

    - Lee el JSON, exige que sea lista.
    - Filtra los ``status == "ok"`` (igual que ``load_manifest``).
    - Pasa cada uno por ``validate_manifest_entry``.
    - Detecta slugs duplicados (un mismo slug dos veces en el mismo archivo
      es casi seguro un bug del pipeline que produjo el manifest).

    Raise ``ValueError`` con todos los problemas encontrados (uno por entry
    malo + la lista de duplicados), para que el operador vea el panorama
    completo en vez de arreglar uno y descubrir el siguiente al rato.

    Devuelve la lista de entries válidos en el orden en que aparecieron. La
    lista puede ser más corta que el total de entries del JSON: los que
    fallen no entran.
    """
    raw_path = Path(path)
    # Cargamos sin filtrar por status para inspeccionar duplicados; el filtro
    # de status va adentro del loop para que un duplicado entre un "ok" y un
    # "error" también se reporte (es bug del pipeline).
    try:
        raw = json.loads(raw_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ValueError(f"manifest en {raw_path}: JSON inválido ({e.msg})") from e

    if not isinstance(raw, list):
        raise ValueError(
            f"manifest en {raw_path} no es una lista (es {type(raw).__name__})"
        )

    ok_entries: list[dict] = []
    problems: list[str] = []
    slugs_vistos: dict[str, int] = {}  # slug -> cantidad de veces visto

    for idx, e in enumerate(raw):
        if not isinstance(e, dict):
            problems.append(f"  - entry[{idx}]: no es dict (es {type(e).__name__})")
            continue
        slug = e.get("slug")
        if isinstance(slug, str) and slug:
            slugs_vistos[slug] = slugs_vistos.get(slug, 0) + 1

    duplicados = sorted(s for s, n in slugs_vistos.items() if n > 1)
    if duplicados:
        problems.append(
            f"  - {len(duplicados)} slug(s) duplicado(s) en el manifest: "
            f"{', '.join(duplicados)}"
        )

    for idx, e in enumerate(raw):
        if not isinstance(e, dict):
            continue
        if e.get("status") != "ok":
            continue
        try:
            validate_manifest_entry(e)
        except ValueError as err:
            problems.append(f"  - entry[{idx}] ({e.get('slug') or '<sin slug>'}): {err}")
            continue
        ok_entries.append(e)

    if problems:
        joined = "\n".join(problems)
        raise ValueError(
            f"manifest en {raw_path}: {len(problems)} problema(s):\n{joined}"
        )

    return ok_entries


# ---------------------------------------------------------------------------
# Credentials (OAuth token plumbing)
# ---------------------------------------------------------------------------
#
# El shape del JSON es el que exporta el OAuth flow de Google:
#   https://developers.google.com/youtube/v3/guides/auth/installed-apps
#
# Campos mínimos que necesitamos para ``videos.insert``:
#   - access_token: bearer token con scope ``youtube.upload``
#   - refresh_token: para renovar sin volver a pedir consentimiento
#   - client_id / client_secret: de la app de Google Cloud Console
#   - token_uri: normalmente ``https://oauth2.googleapis.com/token``
#
# ``expiry`` lo toleramos en epoch-seconds (lo que escribe ``google.oauth2``)
# o ISO-8601 (lo que escriben otras librerías). ``is_expired`` normaliza ambos.
#
# Por qué NO importamos ``google.oauth2.credentials`` directamente acá: el
# proyecto todavía no tiene la dep en ``requirements.txt`` (se agrega cuando
# se enchufe el transporte real en el slice 3). Mientras tanto, este dataclass
# cumple el mismo contrato observable: ``to_authorization_header()`` y
# ``refreshed()``. Tests cubren las dos funciones sin red.

_CREDENTIAL_REQUIRED_FIELDS = (
    "access_token", "refresh_token", "client_id", "client_secret", "token_uri",
)


# Scope mínimo que la API de upload exige. Si el JSON tiene otros (o ninguno)
# lo aceptamos pero avisamos — el refresh token puede tener más permisos
# (útil si el operador después quiere subir a su propio canal Drive, etc.).
REQUIRED_SCOPE = "https://www.googleapis.com/auth/youtube.upload"


@dataclass(frozen=True)
class Credentials:
    """Bearer token + metadata necesaria para refresh.

    Inmutable: ``refreshed()`` devuelve una copia nueva con el ``access_token``
    y ``expiry`` actualizados. Esto hace que sea seguro compartirlas entre
    threads (el uploader se va a usar desde ``ThreadPoolExecutor``).
    """

    access_token: str
    refresh_token: str
    client_id: str
    client_secret: str
    token_uri: str
    # Epoch-seconds de cuándo vence el access_token. None => lo tratamos como
    # vencido en el primer uso (ser conservador).
    expiry: float | None = None
    scopes: tuple[str, ...] = (REQUIRED_SCOPE,)

    # ------------------------------------------------------------------
    # Serialización
    # ------------------------------------------------------------------

    def to_json(self) -> str:
        """Serializa al shape que ``google.oauth2`` acepta como ``Credentials``.

        El campo ``expiry`` lo emitimos en epoch-seconds (formato canónico de
        la librería oficial). ``scopes`` lo emitimos como lista (no tupla).
        """
        data = {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "token_uri": self.token_uri,
            "scopes": list(self.scopes),
        }
        if self.expiry is not None:
            data["expiry"] = self.expiry
        return json.dumps(data, ensure_ascii=False)

    # ------------------------------------------------------------------
    # HTTP helpers (puros, sin red)
    # ------------------------------------------------------------------

    def to_authorization_header(self) -> str:
        """Devuelve el header listo para ``Authorization: Bearer <token>``."""
        if not self.access_token:
            raise UploadAuthError("access_token vacío")
        return f"Bearer {self.access_token}"

    def is_expired(self, now: float | None = None) -> bool:
        """True si el token ya venció (o nunca tuvo ``expiry``).

        ``now`` es inyectable para tests; default es ``time.time()``.
        """
        if self.expiry is None:
            return True
        # Margen de 30s: la API rechaza tokens que vencen durante el request.
        margen = 30.0
        return (now if now is not None else time.time()) >= (self.expiry - margen)

    # ------------------------------------------------------------------
    # Refresh
    # ------------------------------------------------------------------

    def refreshed(self, *, new_access_token: str, new_expiry: float | None) -> "Credentials":
        """Devuelve una copia con el access_token y expiry actualizados.

        NO toca la red — el caller pasa los valores que obtuvo del endpoint
        de token (o de un mock en los tests). El transporte real se enchufa
        en el slice 3; este método queda como contrato puro y testeable.
        """
        return Credentials(
            access_token=new_access_token,
            refresh_token=self.refresh_token,
            client_id=self.client_id,
            client_secret=self.client_secret,
            token_uri=self.token_uri,
            expiry=new_expiry,
            scopes=self.scopes,
        )


def load_credentials(path: Path | str) -> Credentials:
    """Lee el JSON de credenciales de disco y valida los campos mínimos.

    El path es donde ``google.oauth2.tools.run_flow`` (o el flow que el operador
    ejecute a mano) deja el token. Si falta un campo obligatorio o el JSON
    está malformado, levantamos ``UploadAuthError`` con un mensaje accionable
    — NO ``KeyError`` pelado, porque el caller (humano o test) tiene que
    entender qué falta sin abrir el stack trace.

    Soporta BOM (utf-8-sig) por la misma razón que el resto del proyecto:
    un JSON guardado desde Notepad trae BOM y rompe ``json.loads``.
    """
    p = Path(path)
    if not p.exists():
        raise UploadAuthError(f"no existe el archivo de credenciales: {p}")
    try:
        raw = json.loads(p.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as e:
        raise UploadAuthError(f"JSON inválido en {p}: {e}") from e
    if not isinstance(raw, dict):
        raise UploadAuthError(
            f"credenciales en {p} no son un objeto JSON (es {type(raw).__name__})"
        )

    faltantes = [k for k in _CREDENTIAL_REQUIRED_FIELDS if not raw.get(k)]
    if faltantes:
        raise UploadAuthError(
            f"credenciales en {p} incompletas; faltan: {', '.join(faltantes)}. "
            f"Volvé a correr el OAuth flow (lo hace el operador a mano)."
        )

    expiry = _parse_expiry(raw.get("expiry"))
    scopes_raw = raw.get("scopes") or [REQUIRED_SCOPE]
    if isinstance(scopes_raw, str):
        scopes = tuple(scopes_raw.split())
    else:
        scopes = tuple(scopes_raw)

    if REQUIRED_SCOPE not in scopes:
        # No es fatal en sí, pero si definitivamente no está, fallamos en seco
        # para no engañar al usuario con un "sí subió" cuando la API va a
        # responder 403 por scope insuficiente.
        raise UploadAuthError(
            f"credenciales en {p} no incluyen el scope {REQUIRED_SCOPE!r}; "
            f"scopes presentes: {list(scopes)}. Regenerá el token con el scope correcto."
        )

    return Credentials(
        access_token=raw["access_token"],
        refresh_token=raw["refresh_token"],
        client_id=raw["client_id"],
        client_secret=raw["client_secret"],
        token_uri=_validate_token_uri(raw["token_uri"]),
        expiry=expiry,
        scopes=scopes,
    )


def _parse_expiry(value: Any) -> float | None:
    """Normaliza ``expiry`` a epoch-seconds. Acepta float, ISO-8601 o None."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        # ISO-8601 (con o sin 'Z'): ``2026-07-29T15:00:00Z`` o
        # ``2026-07-29T15:00:00.123456+00:00``. ``fromisoformat`` de 3.11+
        # acepta 'Z' como sufijo (PEP-678).
        try:
            iso = value.replace("Z", "+00:00") if value.endswith("Z") else value
            dt = datetime.fromisoformat(iso)
        except ValueError:
            # Si no se puede parsear, lo tratamos como si ya hubiera vencido:
            # preferimos un refresh forzado a un fallo silencioso más adelante.
            return None
        # ``datetime`` sin tz es naive; lo tratamos como UTC (lo que usa la
        # librería oficial por default). Si trae tz, va a ``timestamp()``.
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc).timestamp()
        return dt.timestamp()
    return None


def write_credentials(path: Path | str, creds: Credentials) -> None:
    """Escribe credenciales a disco (chmod 0o600 en sistemas POSIX).

    Se usa cuando el refresh devuelve un nuevo access_token: queremos
    persistirlo para no refrescar cada vez que arranca el uploader. El path
    viene del caller — no creamos directorios para no contaminar el árbol.

    En Windows, ``os.chmod`` es no-op para los bits POSIX; el ACL lo maneja
    el SO. El comentario está para que un día, si el operador migra a Linux,
    los bits ya estén bien seteados.
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    staging = p.with_name(f".{p.name}.{uuid.uuid4().hex}.tmp")
    try:
        with staging.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(creds.to_json())
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        staging.replace(p)
        os.chmod(p, 0o600)
    finally:
        staging.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Morning review: listar los shorts listos para subir
# ---------------------------------------------------------------------------
#
# Esta función es la herramienta de revisión matutina para el operador:
# cruza ``output/manifest.json`` con los ``.mp4`` realmente presentes en
# disco y devuelve una vista presentable (título, duración, estado) que el
# humano usa para decidir qué subir. Es deliberadamente *pura* (sin
# argparse, sin prints) para que los tests puedan ejercitarla y para que
# mañana se le enchufe un ``--json`` o un ``--filter ready`` sin tocar
# la lógica.
#
# Decisiones de diseño:
#   - Si un entry del manifest dice ``status == "ok"`` pero el ``.mp4`` no
#     está en disco, lo marcamos como ``missing`` (no es subible). Esto
#     protege del bug "el manifest quedó OK pero el render falló a medias".
#   - Si hay ``.mp4`` en disco pero el manifest no lo menciona, lo listamos
#     como ``orphan`` con duración leída con ``ffprobe``/``media_duration``.
#     Son shorts viejos o de runs anteriores que el humano puede revisar.
#   - Nunca levanta excepciones por datos faltantes: un manifest roto no
#     debe romper la revisión matutina. Logueamos y seguimos.

@dataclass(frozen=True)
class ShortSummary:
    """Una fila presentable de la revisión matutina.

    ``state`` resume el cruce entre manifest y disco:

      - ``ready``   : manifest OK y ``.mp4`` existe en disco → subible.
      - ``missing`` : manifest OK pero el ``.mp4`` no está (render roto).
      - ``error``   : manifest ``status == "error"`` con ``error`` no vacío.
      - ``orphan``  : hay ``.mp4`` en disco pero el manifest no lo lista.

    El resto de los campos son lo que el humano necesita para decidir sin
    tener que abrir cada short: ``title``, ``duration_s`` (o ``None`` si no
    se pudo medir), ``slug`` y ``video_path``.
    """

    slug: str
    title: str
    duration_s: float | None
    state: str
    video_path: Path
    error: str | None = None  # poblado cuando state == "error"
    aviso: str | None = None  # poblado si el manifest trae ``aviso`` (excede formato)


def _measure_duration(path: Path) -> float | None:
    """Devuelve la duración del ``.mp4`` en segundos, o ``None`` si falla.

    Importamos ``media_duration`` localmente para no arrastrar la dependencia
    (que tira de ffmpeg) cuando solo se está probando la lógica de listado.
    """
    try:
        from audio_assembler import media_duration  # type: ignore
    except Exception:  # pragma: no cover -- import defensivo
        return None
    try:
        return float(media_duration(str(path)))
    except Exception:
        return None


def list_shorts(
    manifest_path: Path | str | None = None,
    *,
    videos_dir: Path | str | None = None,
) -> list[ShortSummary]:
    """Lista los shorts de ``output/`` cruzando manifest y videos en disco.

    ``manifest_path`` default: ``config.OUTPUT / "manifest.json"``.
    ``videos_dir``    default: ``config.DIRS["videos"]``.

    La función es pura (no toca red, no llama a la API), y devuelve una
    lista ordenada: primero los ``ready`` alfabéticamente, luego los
    ``missing``, después ``error``, y al final ``orphan``. Ese orden es
    el que conviene para una revisión humana: lo subible arriba, lo roto
    en el medio, lo huérfano al final.
    """
    # Import tardío de config: este módulo no debe depender de ``config``
    # al importarse (los tests importan ``youtube_uploader`` en limpio).
    import config as _cfg  # type: ignore

    mp = Path(manifest_path) if manifest_path else _cfg.OUTPUT / "manifest.json"
    vd = Path(videos_dir) if videos_dir else _cfg.DIRS["videos"]

    # Cargamos el manifest tolerando que no exista o esté corrupto: en la
    # revisión matutina, una lista vacía es preferible a un traceback.
    entries: list[dict] = []
    if mp.exists():
        try:
            raw = json.loads(mp.read_text(encoding="utf-8-sig"))
            if isinstance(raw, list):
                entries = [e for e in raw if isinstance(e, dict)]
        except (json.JSONDecodeError, OSError) as e:
            log.warning("manifest %s no se pudo leer (%s); sigo sin él", mp, e)

    # Construimos un dict por slug para que el cruce sea O(N) y no O(N*M).
    por_slug: dict[str, ShortSummary] = {}

    for e in entries:
        slug = e.get("slug")
        if not slug:
            continue
        status = e.get("status")
        titulo = e.get("titulo") or slug
        dur_manifest = e.get("duracion_s")
        video_str = e.get("video") or str(vd / f"{slug}.mp4")
        vp = Path(video_str)
        aviso = e.get("aviso")

        if status == "ok":
            if vp.exists():
                # Si el manifest no trae duración (raro pero tolerable),
                # la medimos nosotros para no devolver None en lo que es
                # lo más útil de la revisión.
                dur = float(dur_manifest) if dur_manifest is not None else _measure_duration(vp)
                state = "ready"
                por_slug[slug] = ShortSummary(
                    slug=slug, title=titulo, duration_s=dur, state=state,
                    video_path=vp, error=None, aviso=aviso,
                )
            else:
                # Manifest dice OK pero el mp4 no está. Reportamos la
                # duración que diga el manifest (puede ser útil para
                # detectar runs viejos donde se borraron videos).
                por_slug[slug] = ShortSummary(
                    slug=slug, title=titulo, duration_s=dur_manifest,
                    state="missing", video_path=vp,
                    error="manifest 'ok' pero el .mp4 no está en disco",
                    aviso=aviso,
                )
        elif status == "error":
            err = str(e.get("error") or "error desconocido")
            por_slug[slug] = ShortSummary(
                slug=slug, title=titulo, duration_s=dur_manifest,
                state="error", video_path=vp,
                error=err, aviso=None,
            )
        # status desconocido: lo ignoramos (manifest viejo / entry a medio
        # escribir). El humano verá el "orphan" en disco si existe.

    # Cruzamos con los .mp4 que están en disco y NO están en el manifest.
    if vd.exists():
        for mp4 in sorted(vd.glob("*.mp4")):
            slug = mp4.stem
            if slug in por_slug:
                continue
            dur = _measure_duration(mp4)
            por_slug[slug] = ShortSummary(
                slug=slug, title=slug, duration_s=dur,
                state="orphan", video_path=mp4,
                error=None, aviso=None,
            )

    # Orden: ready → missing → error → orphan; dentro de cada grupo, slug.
    _estado_orden = {"ready": 0, "missing": 1, "error": 2, "orphan": 3}
    res = sorted(por_slug.values(), key=lambda s: (_estado_orden.get(s.state, 9), s.slug))
    return res


def format_short_list(summaries: Iterable[ShortSummary]) -> str:
    """Devuelve una tabla de texto lista para imprimir.

    Es deliberadamente un *formatter* puro: el caller lo pasa al stdout
    (CLI), a un log, o lo guarda en un archivo. Los tests verifican el
    contenido, no los espacios exactos.
    """
    filas = list(summaries)
    if not filas:
        return "(sin shorts en output/)\n"

    # Ancho de columnas: lo derivamos del contenido para que títulos largos
    # no rompan la tabla (hasta un tope razonable).
    def _w(*vals: str, default: int = 8, cap: int = 60) -> int:
        return min(max((len(v) for v in vals), default=default), cap)

    w_state = _w(*(f.state for f in filas), default=8)
    w_slug = _w(*(f.slug for f in filas), default=10)
    w_dur = 8  # " 999.9s" o " —      "
    w_title = _w(*(f.title for f in filas), default=20)

    lineas = []
    header = (f"{'estado':<{w_state}}  {'slug':<{w_slug}}  "
              f"{'duración':>{w_dur}}  {'título':<{w_title}}")
    sep = "-" * len(header)
    lineas.append(header)
    lineas.append(sep)

    for f in filas:
        dur = "—" if f.duration_s is None else f"{f.duration_s:.1f}s"
        titulo = f.title[:w_title]
        lineas.append(
            f"{f.state:<{w_state}}  {f.slug:<{w_slug}}  "
            f"{dur:>{w_dur}}  {titulo:<{w_title}}"
        )
        if f.aviso:
            lineas.append(f"{'':<{w_state}}  {'':<{w_slug}}  "
                          f"{'':>{w_dur}}    └ aviso: {f.aviso}")
        if f.state == "error" and f.error:
            lineas.append(f"{'':<{w_state}}  {'':<{w_slug}}  "
                          f"{'':>{w_dur}}    └ error: {f.error}")
        if f.state == "missing":
            lineas.append(f"{'':<{w_state}}  {'':<{w_slug}}  "
                          f"{'':>{w_dur}}    └ {f.error}")

    # Resumen al pie: cuenta por estado. Sirve para que el operador vea de
    # un golpe si la corrida de la noche fue buena.
    counts: dict[str, int] = {}
    for f in filas:
        counts[f.state] = counts.get(f.state, 0) + 1
    partes = [f"{counts.get(k, 0)} {k}" for k in ("ready", "missing", "error", "orphan")
              if counts.get(k, 0)]
    if partes:
        lineas.append("")
        lineas.append("Total: " + ", ".join(partes))
    lineas.append("")
    return "\n".join(lineas)


def format_dry_run_preview(
    summaries: Iterable[ShortSummary],
    *,
    privacy: str,
    made_for_kids: bool = MADE_FOR_KIDS,
) -> str:
    """Previsualiza el payload que el uploader mandaría a YouTube.

    Cada short se lista con el título limpio y los flags editoriales
    (``privacyStatus``, ``selfDeclaredMadeForKids``) que se aplicarían
    en una subida real. Es deliberadamente puro (sin red, sin argparse)
    para que los tests lo ejerzan directo y para que mañana se le
    enchufe un ``--json`` o un ``--filter ready`` sin tocar la lógica.

    ``privacy`` ya tiene que estar validado (uno de ``VISIBILITY_CHOICES``)
    — esta función NO valida de nuevo para evitar un mensaje doble; si
    llega un valor inválido el payload igual va a fallar en la API y el
    humano verá el rechazo real, no un warning nuestro.
    """
    filas = [s for s in summaries if s.state == "ready"]
    if not filas:
        return "(sin shorts 'ready' para previsualizar)\n"

    lineas = ["DRY RUN — no se está llamando a YouTube",
              f"  privacyStatus     = {privacy}",
              f"  selfDeclaredMFK   = {made_for_kids}  (siempre False por línea editorial)",
              ""]

    for f in filas:
        # Si la medición de duración falló (ffmpeg ausente, mp4 corrupto, o
        # el manifest no traía ``duracion_s`` y ``_measure_duration`` no pudo
        # recuperarla), caemos al mismo sentinel "—" que usa la tabla de
        # revisión. Antes esto reventaba con ``TypeError`` porque el
        # f-string formateaba ``None`` como float.
        dur = "—" if f.duration_s is None else f"{f.duration_s:.1f}s"
        lineas.append(f"  • {f.slug}  ({dur})")
        lineas.append(f"      título:  {f.title}")
        lineas.append(f"      video:   {f.video_path}")
        lineas.append("")

    lineas.append(f"Total: {len(filas)} short(s) listos para subir")
    lineas.append("")
    return "\n".join(lineas)


# ---------------------------------------------------------------------------
# Uploader class
# ---------------------------------------------------------------------------

class YouTubeUploader:
    """Cliente de subida.

    Por reglas del proyecto:
      - ``dry_run=True`` por defecto. No toca la red.
      - Si ``dry_run=False`` *y* no hay credenciales configuradas, falla con
        ``UploadAuthError`` en vez de colgar a Google con un token vacío.
      - La llamada real a la API está delegada en ``_upload_via_api``, que en
        este tick ``raise NotImplementedError``. Así los tests pueden ejercitar
        el camino feliz (dry-run + construcción del payload) sin tocar OAuth.

    Slice 2 (este tick): ``credentials_path`` opcional. Si se pasa, ``upload``
    con ``dry_run=False`` carga las credenciales vía ``load_credentials`` y las
    guarda en ``self._credentials``. La renovación (``refreshed``) queda
    cableada en ``_ensure_fresh_credentials``, que se llama antes del POST
    real. El POST en sí sigue siendo ``NotImplementedError`` hasta el slice 3.
    """

    def __init__(
        self,
        credentials_path: Path | str | None = None,
        *,
        defaults: dict | None = None,
        dry_run: bool = True,
        transport: Callable[[str, dict[str, str]], dict[str, Any]] | None = None,
        upload_transport: Callable[[str, bytes, dict[str, str]],
                                   dict[str, Any]] | None = None,
        attempt_ledger_path: Path | str | None = None,
    ):
        self.credentials_path = Path(credentials_path) if credentials_path else None
        self.defaults = dict(defaults or {})
        # Forzamos el ``dry_run`` desde el __init__: una vez creado el uploader,
        # olvidarse del flag no debería llamar a la API.
        self.dry_run = bool(dry_run)
        default_ledger = (
            self.credentials_path.with_name("youtube-upload-attempts.json")
            if self.credentials_path is not None
            else None
        )
        ledger_path = Path(attempt_ledger_path) if attempt_ledger_path else default_ledger
        self._attempt_ledger = UploadAttemptLedger(ledger_path) if ledger_path else None
        # Cache de credenciales (se carga en la primera subida real, no acá,
        # para no tocar disco en dry-run).
        self._credentials: Credentials | None = None
        # Transporte HTTP inyectable: default es ``urllib.request.urlopen`` y
        # los tests lo monkeypatchean. El contrato es: ``transport(url, body)``
        # devuelve un dict con la respuesta (parsed JSON) o levanta
        # ``urllib.error.HTTPError``/``URLError`` si algo va mal. Mantener el
        # transporte inyectable evita que un test tenga que patchear
        # ``urllib`` globalmente.
        self._transport = transport if transport is not None else _default_transport
        # Transporte del POST de upload (slice 3). Mismo patrón que el de
        # refresh: default ``urllib`` (stdlib), inyectable en tests. Mantener
        # los dos transportes separados deja claro que el refresh y el upload
        # pegan contra endpoints distintos (oauth2 vs. /upload/) y pueden
        # tener políticas de reintento/timeout distintas a futuro.
        self._upload_transport = (
            upload_transport if upload_transport is not None
            else _default_upload_transport
        )

    # ------------------------------------------------------------------
    # API pública
    # ------------------------------------------------------------------

    def upload(
        self,
        entry: dict,
        video_path: Path | str | None = None,
        *,
        dry_run: bool | None = None,
    ) -> UploadResult:
        """Sube un short a YouTube.

        ``entry`` es una fila del manifest (obligatorio tener ``status == "ok"``,
        ``titulo``, ``slug``). ``video_path`` es opcional si el entry ya trae
        el campo ``"video"``.

        Si ``dry_run`` se deja en None se respeta el del constructor.
        """
        validate_manifest_entry(entry)
        slug = entry["slug"]
        meta = build_metadata(entry, defaults=self.defaults)

        # Resolución del path: el manifest manda. Si el caller trae uno nuevo
        # (ej. reprocesó el video), gana el explícito. ``Path("")`` resuelve
        # a ``Path(".")`` que no es lo que queremos detectar.
        vp_candidate = video_path if video_path is not None else entry.get("video")
        vp = Path(vp_candidate) if vp_candidate else None
        if vp is None or str(vp) == "" or str(vp) == ".":
            raise FileNotFoundError(
                f"el entry {slug!r} no tiene 'video' ni se pasó video_path explícito"
            )

        if self.dry_run and dry_run is False:
            raise UploadAuthError(
                "a preview uploader cannot escalate to live upload per call"
            )
        es_dry_run = self.dry_run if dry_run is None else bool(dry_run)

        if es_dry_run:
            return UploadResult(
                slug=slug,
                video_path=vp,
                metadata=meta,
                dry_run=True,
                # video_id=None: no hubo subida. Tests assertan que
                # ``result.video_id is None`` para distinguir el camino.
            )

        # Camino real. Carga credenciales (lazy: solo cuando hace falta) y
        # refresca si están vencidas. Cortamos en seco en lugar de lanzar 401
        # a Google si el archivo no existe o está incompleto.
        creds = self._get_credentials()
        creds = self._ensure_fresh_credentials(creds)
        if self._attempt_ledger is None:
            raise UploadAuthError("live upload requires a durable attempt ledger")
        attempt_id, video_hash, metadata_hash = _upload_fingerprint(vp, meta)
        self._attempt_ledger.prepare(
            {
                "attempt_id": attempt_id,
                "slug": slug,
                "video_sha256": video_hash,
                "metadata_sha256": metadata_hash,
                "privacy": meta.privacyStatus,
                "video_path": str(vp),
            }
        )

        return self._upload_via_api(slug, vp, meta, creds, attempt_id=attempt_id)

    def upload_all(
        self,
        entries: Iterable[dict],
        *,
        dry_run: bool | None = None,
    ) -> list[UploadResult]:
        """Convenience: sube una lista y devuelve un ``UploadResult`` por entry."""
        return [self.upload(e, dry_run=dry_run) for e in entries]

    # ------------------------------------------------------------------
    # Credentials plumbing (slice 2)
    # ------------------------------------------------------------------

    def _get_credentials(self) -> Credentials:
        """Devuelve las credenciales cacheadas o las carga del disco.

        ``load_credentials`` ya levanta ``UploadAuthError`` con un mensaje
        accionable, así que acá no nos preocupamos por mensajes amigables:
        propagamos.
        """
        if self._credentials is not None:
            return self._credentials
        if self.credentials_path is None:
            raise UploadAuthError(
                "no se pasó credentials_path al uploader; "
                "corré `python main.py upload --auth` para autorizar (lo hace el operador a mano)"
            )
        creds = load_credentials(self.credentials_path)
        self._credentials = creds
        return creds

    def _ensure_fresh_credentials(self, creds: Credentials) -> Credentials:
        """Refresca el access_token si está vencido y persiste el cambio.

        El transporte real (``POST oauth2.googleapis.com/token``) vive en el
        slice 3. Acá dejamos el contrato: ``creds.refreshed(...)`` devuelve
        una ``Credentials`` nueva y ``write_credentials`` la guarda. Si el
        transporte todavía no está enchufado, ``_refresh_token`` queda como
        método a overridear (en tests se hace monkeypatch).

        La razón de NO romper si vence: el caller puede haber autorizador hace
        años. El contrato del proyecto es "renovación transparente" — si
        falla, devolvemos ``UploadAuthError`` con detalle (no ``UploadError``
        genérico) para que el mensaje diga "refresh falló, reautorizá".
        """
        if not creds.is_expired():
            return creds
        nuevos = self._refresh_token(creds)
        # Persistimos el nuevo access_token para que el próximo arranque no
        # tenga que refrescar. La operación es best-effort: si falla el
        # chmod/escritura, seguimos con las credenciales en memoria (el
        # refresh en sí sí funcionó).
        if self.credentials_path is not None:
            try:
                write_credentials(self.credentials_path, nuevos)
            except OSError as e:
                log.warning("no pude persistir credenciales refrescadas en %s: %s",
                            self.credentials_path, e)
        self._credentials = nuevos
        return nuevos

    def _refresh_token(self, creds: Credentials) -> Credentials:
        """POST a ``oauth2.googleapis.com/token`` para renovar el access_token.

        Implementa el flujo "refresh_token grant" del OAuth 2.0 (RFC 6749 §6):
        ``grant_type=refresh_token&refresh_token=...&client_id=...&client_secret=...``.
        La respuesta es JSON con, al menos:

          - ``access_token``: el nuevo bearer token
          - ``expires_in``: segundos hasta que vence (típicamente 3600)

        Si la API devuelve un error HTTP (4xx/5xx) o la red se cae, lo
        traducimos a ``UploadAuthError`` con la causa exacta (status, body,
        mensaje de URL) para que el humano sepa qué pasó sin abrir el
        stack trace.

        El transporte (``self._transport``) es inyectable: los tests le pasan
        un callable que devuelve el JSON o levanta ``HTTPError``/``URLError``
        sin tocar la red. La implementación default usa ``urllib.request``,
        que es stdlib — no agrega dependencias al proyecto.

        No se ejecuta desde el cron ni desde CI: este método solo se llama
        cuando ``dry_run=False`` y el operador activa la subida a mano. Las
        pruebas usan transporte mockeado.
        """
        # RFC 6749 §6: el ``refresh_token`` grant pide estos campos. NO
        # incluimos ``access_token`` en el body — sería redundante y
        # confunde a algunos servidores. ``Content-Type`` debe ser
        # ``application/x-www-form-urlencoded`` (la API lo exige; si no,
        # contesta 400 con "invalid_request").
        token_uri = _validate_token_uri(creds.token_uri)
        body = {
            "grant_type": "refresh_token",
            "refresh_token": creds.refresh_token,
            "client_id": creds.client_id,
            "client_secret": creds.client_secret,
        }
        try:
            data = self._transport(token_uri, body)
        except HTTPError as e:
            # Google contesta con ``{"error": "...", "error_description": "..."}``
            # cuando el refresh falla. Lo leemos si podemos para no perder
            # la causa; si no, devolvemos el código.
            detalle = _extract_error_body(e)
            raise UploadAuthError(
                f"refresh HTTP {e.code}: {detalle}"
            ) from e
        except URLError as e:
            # Red rota, DNS falla, timeout, etc. No es recuperable sin
            # intervención; lo decimos explícito.
            raise UploadAuthError(
                f"refresh: no se pudo contactar {creds.token_uri}: {e.reason}"
            ) from e

        if not isinstance(data, dict):
            raise UploadAuthError(
                f"refresh: respuesta inesperada (no es objeto JSON): {type(data).__name__}"
            )

        new_access = data.get("access_token")
        if not new_access:
            err = data.get("error") or "respuesta sin access_token"
            raise UploadAuthError(
                f"refresh: la API rechazó la renovación: {err}"
            )

        # ``expires_in`` viene en segundos. La API de Google lo devuelve
        # siempre; si no, asumimos 1h (default de la spec) para no quedar
        # con ``expiry=None`` (que ``is_expired`` trata como vencido).
        try:
            expires_in = float(data.get("expires_in", 3600))
        except (TypeError, ValueError):
            expires_in = 3600.0
        new_expiry = time.time() + expires_in

        log.info("refresh OK (vence en %.0fs)", expires_in)
        return creds.refreshed(new_access_token=new_access, new_expiry=new_expiry)

    # ------------------------------------------------------------------
    # API privada: POST real a /upload/youtube/v3/videos (slice 3)
    # ------------------------------------------------------------------

    def _upload_via_api(
        self,
        slug: str,
        video_path: Path,
        meta: UploadMetadata,
        creds: Credentials,
        *,
        attempt_id: str,
    ) -> UploadResult:
        """POST el ``.mp4`` + metadata a YouTube y devuelve el ``video_id``.

        Endpoint: ``https://www.googleapis.com/upload/youtube/v3/videos``
        (URL completa en ``YOUTUBE_UPLOAD_URL``). Usamos ``uploadType=multipart``
        (no resumible): para Shorts de ≤60s es suficiente y nos ahorra
        manejar chunks, session URLs y reintentos parciales. Si un día hace
        falta subir videos de varios MB, se enchufa ``uploadType=resumable``
        en otro slice sin tocar este método.

        Contrato:

          - ``meta`` ya viene saneado por ``build_metadata`` (title≤100,
            description≤5000, tags≤500, made-for-kids False, etc.).
          - ``creds`` ya viene fresco gracias a ``_ensure_fresh_credentials``.
          - Si la API responde 2xx con ``{"id": "abc"}`` → ``UploadResult``
            con ``video_id="abc"``.
          - Si la API responde 4xx/5xx o la red se cae → ``UploadAPIError``
            con ``status`` y ``body`` populados para que el caller sepa qué
            pasó sin abrir el stack trace.

        No se ejecuta desde el cron ni desde CI: este método solo se llama
        cuando ``dry_run=False`` y el operador activó la subida a mano. Los
        tests inyectan un transporte mockeado (un callable cualquiera que
        reciba ``(url, body_bytes, headers)`` y devuelva un dict).
        """
        # ``parts`` del recurso Video que pedimos. ``snippet`` (título,
        # descripción, tags, categoría, made-for-kids) y ``status``
        # (privacidad). NO pedimos ``localizations`` ni ``recordingDetails``
        # porque ``to_api_payload()`` no las emite y la API rechazaría el
        # request si las pidiéramos vacías.
        parts = "snippet,status"
        url = (
            f"{YOUTUBE_UPLOAD_URL}"
            f"?part={parts}&uploadType=multipart"
        )

        api_body = meta.to_api_payload()
        body_bytes = _build_multipart_body(api_body, video_path)
        headers = {
            "Authorization": creds.to_authorization_header(),
            "Content-Type": f"multipart/related; boundary={_MULTIPART_BOUNDARY}",
            "Content-Length": str(len(body_bytes)),
        }

        assert self._attempt_ledger is not None
        self._attempt_ledger.transition(attempt_id, "started")
        try:
            data = self._upload_transport(url, body_bytes, headers)
        except HTTPError as e:
            detalle = _extract_error_body(e)
            state = "failed_before_send" if 400 <= e.code < 500 else "submission_unknown"
            self._attempt_ledger.transition(
                attempt_id, state, http_status=e.code, error=detalle[:500]
            )
            raise UploadAPIError(
                f"upload HTTP {e.code}: {detalle}",
                status=e.code,
                body=detalle,
            ) from e
        except (URLError, TimeoutError) as e:
            reason = e.reason if isinstance(e, URLError) else str(e)
            self._attempt_ledger.transition(
                attempt_id, "submission_unknown", error=str(reason)[:500]
            )
            raise UploadAPIError(
                f"upload: no se pudo contactar YouTube: {reason}",
                status=None,
            ) from e

        if not isinstance(data, dict):
            self._attempt_ledger.transition(
                attempt_id, "submission_unknown", error="non-dict response"
            )
            raise UploadAPIError(
                f"upload: respuesta inesperada (no es objeto JSON): {type(data).__name__}",
            )

        video_id = data.get("id")
        if not video_id:
            # Algunas respuestas de error vienen como 200 con cuerpo
            # ``{"error": {...}}``; las tratamos igual que un 4xx.
            err = data.get("error") or "respuesta sin 'id'"
            self._attempt_ledger.transition(
                attempt_id, "submission_unknown", error=str(err)[:500]
            )
            raise UploadAPIError(
                f"upload: la API no devolvió 'id': {err}",
            )

        log.info("upload OK slug=%s video_id=%s", slug, video_id)
        self._attempt_ledger.transition(
            attempt_id, "confirmed", video_id=str(video_id)
        )
        return UploadResult(
            slug=slug,
            video_path=video_path,
            metadata=meta,
            dry_run=False,
            video_id=str(video_id),
            extra={"attempt_id": attempt_id},
        )


# ---------------------------------------------------------------------------
# Retry policy (transient HTTP errors)
# ---------------------------------------------------------------------------
#
# Para no devolver errores espurios en un blip de red/WAF/proxy, los dos POSTs
# reales (refresh token y upload) reintentan con backoff exponencial. NO se
# reintenta en 4xx: esos son problemas de payload/permiso que no se arreglan
# con tiempo. ``sleep`` es inyectable para que los tests no esperen de verdad.

def _read_positive_env(name: str, default: int) -> int:
    """Lee un entero positivo de ``os.environ``; si falta/inválido, devuelve default."""
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        v = int(raw)
    except ValueError:
        return default
    return v if v > 0 else default


def _read_non_negative_float_env(name: str, default: float) -> float:
    """Lee un float >= 0 de ``os.environ``; si falta/inválido, devuelve default."""
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        v = float(raw)
    except ValueError:
        return default
    return max(0.0, v)


def _is_transient_http_error(err: BaseException) -> bool:
    """Decide si un error de red/HTTP vale la pena reintentar.

    True: ``URLError`` pura (DNS, conexión rechazada, reset, etc.),
    ``TimeoutError``, ``HTTPError`` con código 5xx (server-side blip, throttle,
    deploy en curso). False: ``HTTPError`` 4xx (payload malo, sin permisos,
    sin cuota) — reintentar solo va a gastar cuota y devolver lo mismo.
    ``ValueError`` u otras excepciones del caller tampoco son transitorias.

    OJO: ``HTTPError`` en stdlib HEREDA de ``URLError``, así que el orden
    importa: chequeamos el código HTTP primero y solo caemos al fallback de
    ``URLError`` si NO es un ``HTTPError``.
    """
    if isinstance(err, HTTPError):
        return 500 <= int(err.code) < 600
    if isinstance(err, (URLError, TimeoutError)):
        return True
    return False


def _request_with_retry(
    fn: Callable[[], Any],
    *,
    attempts: int | None = None,
    base_delay: float | None = None,
    sleep: Callable[[float], None] | None = None,
    what: str = "request",
) -> Any:
    """Ejecuta ``fn()`` reintentando ante errores transitorios.

    ``attempts`` default: ``YOUTUBE_UPLOAD_RETRIES_ENV`` o 3. ``base_delay``
    default: ``YOUTUBE_UPLOAD_BACKOFF_ENV`` o 0.5s. El sleep entre intentos
    es ``base_delay * 2 ** (intento - 1)``: 0.5s, 1s, 2s, 4s...

    Devuelve lo que devuelva ``fn()`` en el primer intento exitoso. Si se
    agotan los intentos, re-levanta la última ``URLError``/``HTTPError``/
    ``TimeoutError`` para que el caller la traduzca (``_refresh_token`` y
    ``_upload_via_api`` ya lo hacen). Si ``fn()`` levanta algo que NO es
    transitorio (p.ej. un ``UploadAuthError`` propio), NO se reintenta: pasa
    tal cual.
    """
    n = attempts if attempts is not None else _read_positive_env(
        YOUTUBE_UPLOAD_RETRIES_ENV, 3)
    base = base_delay if base_delay is not None else _read_non_negative_float_env(
        YOUTUBE_UPLOAD_BACKOFF_ENV, 0.5)
    sleeper = sleep if sleep is not None else time.sleep
    return retry_with_backoff(
        fn,
        is_transient=_is_transient_http_error,
        attempts=n,
        base_delay=base,
        sleep=sleeper,
        what=what,
        logger=log,
    )


# ---------------------------------------------------------------------------
# Transport: el HTTP por default (slice 2.5)
# ---------------------------------------------------------------------------
#
# ``_refresh_token`` no enchufa ``google.oauth2`` ni ``requests`` a propósito:
# son deps que solo se justifican cuando se enchufe el ``videos().insert()``.
# Mientras tanto, ``urllib.request`` de la stdlib alcanza para hacer un POST
# form-encoded con auth Bearer contra ``oauth2.googleapis.com/token``. Es
# trivial de mockear (los tests le inyectan un callable), no requiere
# dependencias, y mantiene el árbol chico.
#
# Esta función NO se llama en dry-run, en CI ni en el cron: solo desde
# ``_refresh_token``, y solo si el operador activó ``dry_run=False`` a mano.
# En producción real, el refresh sale una vez por sesión (los tokens de
# YouTube duran ~1h). Se reintenta ante 5xx/URLError (lo más común: un blip
# transitorio del proxy/WAF); 4xx NO — payload malo, no se va a arreglar
# con backoff.

def _default_transport(url: str, body: dict[str, str]) -> dict[str, Any]:
    """POST form-encoded a ``url`` con ``body`` y devuelve el JSON parseado.

    Implementación default para ``YouTubeUploader._transport``. Lanza
    ``HTTPError`` si la API responde con 4xx/5xx (consistente con la API de
    ``urlopen``); ``URLError`` si no se puede alcanzar el host. Esos casos
    los traduce ``_refresh_token`` a ``UploadAuthError`` con contexto.

    Los errores transitorios (5xx, ``URLError``, ``TimeoutError``) se
    reintentan con backoff exponencial según ``YOUTUBE_UPLOAD_RETRIES_ENV``
    y ``YOUTUBE_UPLOAD_BACKOFF_ENV`` (defaults: 3 intentos, 0.5s base).
    """
    encoded = urlencode(body).encode("ascii")
    headers = {"Content-Type": "application/x-www-form-urlencoded",
               "Accept": "application/json"}

    def _do() -> dict[str, Any]:
        req = Request(url, data=encoded, method="POST", headers=dict(headers))
        with urlopen(req, timeout=30) as resp:  # 30s: el endpoint de OAuth responde en ms
            raw = resp.read()
        try:
            return json.loads(raw)
        except json.JSONDecodeError as e:
            # Si la API responde HTML o texto plano (página de error, captive
            # portal, etc.), lo devolvemos como string para que el mensaje de
            # UploadAuthError sea útil.
            raise UploadAuthError(
                f"refresh: respuesta no-JSON de {url}: {raw[:200]!r}"
            ) from e

    return _request_with_retry(_do, what=f"POST {url}")


def _extract_error_body(http_err: HTTPError) -> str:
    """Lee el body de un ``HTTPError`` y devuelve un string útil.

    Google devuelve ``{"error": "invalid_grant", "error_description": "..."}``.
    Si el body es JSON, devolvemos ``error: error_description``; si no,
    devolvemos el texto crudo (recortado para no explotar logs).
    """
    try:
        raw = http_err.read()
    except Exception:  # pragma: no cover -- defensivo
        return f"HTTP {http_err.code} (no se pudo leer el body)"
    if not raw:
        return f"HTTP {http_err.code} (body vacío)"
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return f"HTTP {http_err.code} body={raw[:200]!r}"
    if not isinstance(data, dict):
        return f"HTTP {http_err.code} body={raw[:200]!r}"
    err = data.get("error") or "?"
    desc = data.get("error_description")
    if desc:
        return f"{err}: {desc}"
    return err


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class UploadError(RuntimeError):
    """Cualquier fallo de subida. Las subclases ayudan a que el caller reaccione."""


class UploadAuthError(UploadError):
    """Faltan credenciales, token vencido, scopes insuficientes. Reintentar no ayuda."""


class UploadAPIError(UploadError):
    """La API de YouTube rechazó la subida o no pudimos hablarle.

    Distinto de ``UploadAuthError``: este NO es un problema de credenciales,
    es un problema del POST (payload malformado, cuota excedida, server
    caído, red cortada, etc.). El caller puede decidir si reintenta o no
    mirando ``status`` (``None`` si la red se cayó; un int si la API
    respondió).
    """

    def __init__(self, message: str, *, status: int | None = None,
                 body: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.body = body


# ---------------------------------------------------------------------------
# Upload transport (slice 3)
# ---------------------------------------------------------------------------
#
# El POST real a ``/upload/youtube/v3/videos`` va multipart/related (RFC 2387):
# una parte JSON con metadata + una parte binaria con el mp4. Lo construimos
# a mano con stdlib en vez de sumar ``google-api-python-client`` (que trae
# httplib2 + uritemplate + six como transitivas) por las mismas razones que
# el transporte de refresh:
#
#   - Mantiene el árbol de deps chico (regla del proyecto).
#   - Para Shorts de ≤60s, ``uploadType=multipart`` es suficiente. La opción
#     resumible es útil para videos grandes; si un día hace falta, se enchufa
#     en otro slice sin tocar este código.
#   - El transporte (``_default_upload_transport``) es inyectable: los tests
#     le pasan un callable cualquiera que reciba ``(url, body_bytes, headers)``
#     y devuelva un dict con la respuesta (parsed JSON) o levante
#     ``HTTPError``/``URLError`` sin tocar la red.
#
# NO se llama desde el cron ni desde CI: solo desde ``_upload_via_api``, y
# solo si el operador activó ``dry_run=False`` a mano.

# Endpoint oficial para ``videos.insert``. Distinto de
# ``https://www.googleapis.com/youtube/v3/videos`` (que es para listar/get):
# la API de upload vive bajo ``/upload/...``.
YOUTUBE_UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"

# Boundary para ``multipart/related``. No aparece en metadata ni en mp4
# (los nombres de archivo ``boundary`` válidos son cualquier string sin
# espacios ni ``-``). Fijarlo acá lo hace determinista para los tests.
_MULTIPART_BOUNDARY = "shorts_forge_boundary_x9k3mQ7v"

# Tipo MIME del Short. La API acepta ``video/mp4`` (lo que produce ffmpeg).
_UPLOAD_VIDEO_MIMETYPE = "video/mp4"


def _build_multipart_body(
    metadata: dict[str, Any], video_path: Path | str
) -> bytes:
    """Arma el body ``multipart/related`` para ``videos.insert``.

    Estructura (RFC 2387 + spec de YouTube):

      --BOUNDARY
      Content-Type: application/json; charset=UTF-8

      {<metadata como JSON>}

      --BOUNDARY
      Content-Type: video/mp4

      <bytes del mp4>

      --BOUNDARY--

    NO se valida ``metadata`` acá — eso lo hace ``build_metadata`` antes.
    Si el JSON tiene un boundary adentro, la API devuelve 400
    ("required boundary parameter"). Como ``_MULTIPART_BOUNDARY`` es un
    string fijo y fuera del whitelist, esto es seguro.
    """
    path = Path(video_path)
    payload_bytes = json.dumps(metadata, ensure_ascii=False).encode("utf-8")

    parts: list[bytes] = []
    # Parte 1: metadata como JSON.
    parts.append(f"--{_MULTIPART_BOUNDARY}\r\n".encode("ascii"))
    parts.append(b"Content-Type: application/json; charset=UTF-8\r\n\r\n")
    parts.append(payload_bytes)
    parts.append(b"\r\n")
    # Parte 2: el mp4 como bytes. NO se encodea en base64: la spec dice que
    # el binary va crudo (es ``multipart/related``, no ``multipart/form-data``).
    parts.append(f"--{_MULTIPART_BOUNDARY}\r\n".encode("ascii"))
    parts.append(f"Content-Type: {_UPLOAD_VIDEO_MIMETYPE}\r\n\r\n".encode("ascii"))
    parts.append(path.read_bytes())
    parts.append(b"\r\n")
    # Cierre.
    parts.append(f"--{_MULTIPART_BOUNDARY}--\r\n".encode("ascii"))
    return b"".join(parts)


class _UploadTransport(Protocol):
    """Contrato del transporte de upload (inyectable en tests).

    Implementa ``_default_upload_transport`` (urllib, stdlib). Los tests
    pasan un callable cualquiera que cumpla el mismo shape.
    """

    def __call__(
        self, url: str, body: bytes, headers: dict[str, str]
    ) -> dict[str, Any]: ...


def _default_upload_transport(
    url: str, body: bytes, headers: dict[str, str]
) -> dict[str, Any]:
    """POST con ``urllib`` al endpoint de upload de YouTube.

    Devuelve el JSON parseado. Levanta ``HTTPError`` si la API responde
    con 4xx/5xx, ``URLError`` si no se puede alcanzar el host (ambos
    los traduce ``_upload_via_api`` a ``UploadAPIError`` con contexto).

    Misma política de reintentos que ``_default_transport``: 5xx y errores
    de red se reintentan con backoff exponencial (transitorio de verdad);
    4xx NO se reintenta. La justificación es idéntica — son problemas de
    payload o permisos que el backoff no resuelve — y acá todavía más
    importante: un upload de video gaste cuota de API, así que solo
    reintentamos cuando la falla parece transitoria.
    """
    def _do() -> dict[str, Any]:
        req = Request(url, data=body, method="POST", headers=dict(headers))
        with urlopen(req, timeout=120) as resp:  # 2min: Shorts pesan poco, pero holgura
            raw = resp.read()
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as e:
            raise UploadAPIError(
                f"upload: respuesta no-JSON de {url}: {raw[:200]!r}",
            ) from e
        if not isinstance(data, dict):
            # Algunas responses de error de Google vienen como listas. Las
            # envolvemos para que el caller siempre vea un dict.
            return {"_non_dict_response": data}
        return data

    # videos.insert is non-idempotent. Once bytes may have crossed the
    # transport boundary, only ledger reconciliation can authorize another
    # attempt; a blind retry could create a duplicate video.
    return _do()
