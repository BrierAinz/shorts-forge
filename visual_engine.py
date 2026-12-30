"""Cliente de las secuencias visuales de la Yggdrasil Forge.

Toda la especialidad visual (prompting SDXL, generación, Ken Burns, fundidos,
caché de imágenes) vive en la Forja: acá solo se traduce el capítulo a lo que
la Forja necesita —la escena en inglés y los planos del guion— y se descarga
el clip ya montado.

Requiere la Forja corriendo (``scripts\\forja.ps1 start``) y ``FORJA_AGENT_TOKEN``.
"""
import math
import os
import time
from pathlib import Path
from typing import Callable

import requests

import config
from retry import retry_with_backoff


class ForjaError(RuntimeError):
    """Error operativo al hablar con la Yggdrasil Forge."""


def _headers() -> dict:
    if not config.FORJA_AGENT_TOKEN:
        raise ForjaError(
            "Falta FORJA_AGENT_TOKEN (BACKGROUND_MODE=ai lo requiere). "
            "Es el mismo token de la API de agentes de la Forja."
        )
    return {"X-Forja-Token": config.FORJA_AGENT_TOKEN}


def _url(path: str) -> str:
    return config.FORJA_API_URL.rstrip("/") + path


def forja_health(timeout: float = 5.0) -> bool:
    """Salud autenticada de la API de agentes (no gasta generación)."""
    try:
        r = requests.get(_url("/api/v1/agent/health"), headers=_headers(), timeout=timeout)
        return r.ok and bool(r.json().get("ok"))
    except (requests.RequestException, ValueError, ForjaError):
        return False


def scene_from_canon(canon: dict) -> str:
    """Escena EN INGLÉS del nivel: es lo que la Forja pone al frente del prompt.

    El canon guarda ``estetica_en`` justamente para esto; sin ella el modelo
    ignora la descripción en español y degrada a un pasillo genérico.
    """
    nivel = canon.get("nivel", {})
    return (nivel.get("estetica_en") or nivel.get("estetica") or "").strip()


def _http_budget(duration: float, seconds_per_image: float, por_imagen: float) -> float:
    """Cuánto esperar la respuesta: la secuencia son N generaciones, no una.

    Presupuestar solo el timeout de UNA imagen cortaba el pedido a la mitad
    (visto en producción: el cliente abandonó tras 720s con 6 de 8 imágenes
    hechas, tirando el trabajo de GPU ya pagado).
    """
    n = max(1, math.ceil(duration / max(seconds_per_image, 0.1)))
    # 120s de margen para el montaje del clip y la descarga.
    return n * por_imagen + 120


def build_ai_background(canon: dict, guion: dict | None, duration: float, slug: str,
                        force: bool = False) -> Path:
    """Pide a la Forja el fondo del short y devuelve el MP4 ya descargado."""
    seconds_per_image = float(os.environ.get("SECONDS_PER_IMAGE", "5"))
    # Timeout POR IMAGEN que respeta el servidor (no el de la secuencia entera).
    # 300s y no 180: si la GPU está compartida (un juego, OBS, VTubing) una
    # imagen que normalmente sale en 22s puede irse a varios minutos. Mejor
    # lenta que un job perdido.
    por_imagen = float(os.environ.get("FORJA_IMAGE_TIMEOUT", "300"))
    payload = {
        "force": bool(force),
        "scene": scene_from_canon(canon),
        "beats": [b.strip() for b in (guion or {}).get("visual_beats") or [] if b.strip()],
        "duration_s": round(float(duration), 3),
        "seconds_per_image": seconds_per_image,
        "crossfade_s": float(os.environ.get("CROSSFADE_SECONDS", "0.6")),
        "dim": float(os.environ.get("BACKGROUND_DIM", "0.15")),
        "cache_key": slug,
        "timeout": por_imagen,
    }
    if os.environ.get("FORJA_MODEL"):
        payload["model"] = os.environ["FORJA_MODEL"]
    for env, campo in (("FORJA_IMAGE_W", "width"), ("FORJA_IMAGE_H", "height"),
                       ("FORJA_STEPS", "steps")):
        if os.environ.get(env):
            payload[campo] = int(os.environ[env])

    presupuesto = _http_budget(duration, seconds_per_image, por_imagen)
    try:
        r = requests.post(_url("/api/v1/agent/sequence"), json=payload,
                          headers=_headers(), timeout=presupuesto)
    except requests.ConnectionError as e:
        raise ForjaError(
            f"No se pudo conectar a la Forja en {config.FORJA_API_URL} "
            "(¿scripts\\forja.ps1 start?)"
        ) from e
    except requests.RequestException as e:
        raise ForjaError(f"Error de red hablando con la Forja: {e}") from e

    if r.status_code in (401, 403):
        raise ForjaError("La Forja rechazó el token (401/403): revisá FORJA_AGENT_TOKEN.")
    if r.status_code == 503:
        raise ForjaError("La Forja está arriba pero ComfyUI no responde (503).")
    if r.status_code == 504:
        raise ForjaError("La secuencia superó el timeout de la Forja (504).")
    if not r.ok:
        raise ForjaError(f"Forja respondió {r.status_code}: {r.text[:300]}")

    data = r.json()
    print(f"    [visual] {data['n_images']} imagenes "
          f"({data['reused']} reusadas) en {data['elapsed_s']:.1f}s")
    return _download_video(data["video_url"], slug)


def _download_video(
    video_url: str,
    slug: str,
    *,
    attempts: int = 3,
    backoff_base: float = 0.5,
    sleep: Callable[[float], None] = time.sleep,
) -> Path:
    """Baja el clip y reintenta cortes de red/5xx sin repetir la generación."""
    dest = config.OUTPUT / "video_bg" / f"{slug}_bg.mp4"
    dest.parent.mkdir(parents=True, exist_ok=True)

    def _fetch():
        response = requests.get(
            _url(video_url), headers=_headers(), stream=True, timeout=120,
        )
        if 500 <= response.status_code < 600:
            raise requests.HTTPError(
                f"Descarga del fondo falló con {response.status_code}",
                response=response,
            )
        return response

    def _is_transient(exc: BaseException) -> bool:
        if isinstance(exc, requests.HTTPError):
            response = exc.response
            return response is not None and 500 <= response.status_code < 600
        return isinstance(exc, (requests.ConnectionError, requests.Timeout))

    try:
        r = retry_with_backoff(
            _fetch,
            is_transient=_is_transient,
            attempts=attempts,
            base_delay=backoff_base,
            sleep=sleep,
            what="GET fondo de la Forja",
        )
        with r:
            if not r.ok:
                raise ForjaError(f"Descarga del fondo falló con {r.status_code}.")
            with open(dest, "wb") as fh:
                for chunk in r.iter_content(chunk_size=1 << 20):
                    fh.write(chunk)
    except requests.RequestException as e:
        raise ForjaError(f"No se pudo descargar el fondo de la Forja: {e}") from e
    return dest
