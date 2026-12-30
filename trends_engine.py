"""Módulo 1: scraper de tendencias -> keywords para alimentar los jobs.

Fuentes conectables (``SOURCES``); hoy hay una real y verificada:
  - ``google_trends``: RSS público de Google Trends por país, sin API key.

Sobre el filtrado: las tendencias de un país traen sobre todo noticias, y
mucho de eso es tragedia, política o crimen. Un canal de comedia para
audiencia teen NO puede construir un capítulo sobre un accidente o un
femicidio, así que ``is_safe_topic`` descarta esos temas ANTES de que lleguen
al guionista. Es un filtro editorial, no una lista de palabras prohibidas:
ante la duda, se descarta.
"""
import logging
import re
import time
import xml.etree.ElementTree as ET
from typing import Callable

import requests

from retry import retry_with_backoff

USER_AGENT = "Shorts Forge/0.1 (+trend scraper)"
log = logging.getLogger("shorts_forge.trends")

# Temas sobre los que el canal no hace comedia. Se comparan por substring en
# minúsculas y sin acentos, así que basta la raíz de la palabra.
BLOCKED_PATTERNS = (
    # muerte / tragedia
    "muert", "fallec", "murio", "asesin", "homicid", "femicid", "feminicid",
    "suicid", "cadaver", "luto", "funeral", "rip", "death", "died", "kill",
    # violencia / crimen
    "violac", "abuso", "secuestr", "balac", "tirote", "masacre", "atentad",
    "narco", "carte", "extorsion", "shooting", "stabbed", "attack",
    # desastres
    "sismo", "terremoto", "huracan", "incendi", "inundac", "derrumbe",
    "accidente", "choque", "explosion", "earthquake", "crash", "wildfire",
    # salud / guerra / política dura
    "cancer", "hospital", "guerra", "war", "bombard", "misil", "ucrania",
    "gaza", "israel", "elecc", "presidente", "senad", "diputad", "partido pri",
    # adulto
    "porn", "onlyfans", "nsfw", "xxx", "desnud", "nude",
)

_ACCENTS = str.maketrans("áéíóúüñ", "aeiouun")


def _normalize(text: str) -> str:
    return text.lower().translate(_ACCENTS)


def is_safe_topic(keyword: str) -> bool:
    """False si la tendencia toca un tema sobre el que no se hace comedia."""
    norm = _normalize(keyword)
    return not any(bad in norm for bad in BLOCKED_PATTERNS)


def google_trends(
    geo: str = "MX",
    timeout: float = 15.0,
    *,
    attempts: int = 3,
    backoff_base: float = 0.5,
    sleep: Callable[[float], None] = time.sleep,
) -> list[dict]:
    """Tendencias del RSS público de Google Trends.

    Devuelve ``[{"keyword", "traffic", "source"}]`` en el orden del feed (el
    feed ya viene ordenado por relevancia). Reintenta errores de red y 5xx con
    backoff; ante fallo persistente o RSS inválido devuelve lista vacía para
    que una fuente caída no tumbe el pipeline. Los 4xx no se reintentan.
    """
    url = f"https://trends.google.com/trending/rss?geo={geo}"

    def _fetch():
        response = requests.get(
            url, headers={"User-Agent": USER_AGENT}, timeout=timeout,
        )
        if 500 <= response.status_code < 600:
            raise requests.HTTPError(
                f"Google Trends respondió HTTP {response.status_code}",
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
            what=f"GET Google Trends ({geo})",
            logger=log,
        )
        if not r.ok:
            return []
        root = ET.fromstring(r.content)
    except (requests.RequestException, ET.ParseError):
        return []

    out: list[dict] = []
    for item in root.iterfind(".//item"):
        title = (item.findtext("title") or "").strip()
        if not title:
            continue
        traffic = ""
        for child in item:
            if child.tag.endswith("approx_traffic"):
                traffic = (child.text or "").strip()
                break
        out.append({"keyword": title, "traffic": traffic, "source": f"google:{geo}"})
    return out


SOURCES = {"google": google_trends}


def fetch_trends(geo: str = "MX", limit: int = 8, sources: list[str] | None = None,
                 safe_only: bool = True) -> list[dict]:
    """Junta las fuentes pedidas, filtra y deduplica. Devuelve hasta ``limit``."""
    picked = sources or list(SOURCES)
    collected: list[dict] = []
    for name in picked:
        fn = SOURCES.get(name)
        if fn is None:
            continue
        collected.extend(fn(geo) if name == "google" else fn())

    seen: set[str] = set()
    out: list[dict] = []
    for item in collected:
        kw = item["keyword"].strip()
        norm = _normalize(kw)
        if not kw or norm in seen:
            continue
        if safe_only and not is_safe_topic(kw):
            continue
        seen.add(norm)
        out.append(item)
        if len(out) >= limit:
            break
    return out


def build_jobs(trends: list[dict], count: int = 2, prefix: str = "short",
               trends_per_job: int = 3, background: str | None = None) -> list[dict]:
    """Arma la lista de jobs repartiendo las tendencias en grupos.

    Cada job recibe ``trends_per_job`` keywords distintas; si no alcanzan, los
    jobs sobrantes se omiten en vez de repetir tendencias (mejor menos shorts
    que dos shorts con el mismo material).
    """
    keywords = [t["keyword"] for t in trends]
    jobs: list[dict] = []
    for i in range(count):
        chunk = keywords[i * trends_per_job:(i + 1) * trends_per_job]
        if not chunk:
            break
        job = {"slug": f"{prefix}_{i + 1:03d}", "trends": chunk, "modo_semilla": True}
        if background:
            job["background"] = background
        jobs.append(job)
    return jobs
