"""Módulo 2: OpenAI -> guion.json. Con caché por hash y saneo anti-menores."""
import re
import json
import hashlib

import config
from prompts import SYSTEM_PROMPT

# Heurística barata para no vocalizar nombres que parezcan de menores / datos personales.
_KID_SIGNALS = re.compile(r"(20(1[2-9]|2[0-9])|xd+|kids?|ni[nñ]o|baby|\b\d{2}\b)", re.I)


def _client():
    """Cliente del guionista.

    Acepta cualquier endpoint compatible con OpenAI (``OPENAI_BASE_URL``): así
    el guion puede generarse con un proveedor ya contratado o con un modelo
    local, sin pagar OpenAI aparte.
    """
    if not config.OPENAI_API_KEY:
        raise RuntimeError("Falta OPENAI_API_KEY")
    from openai import OpenAI
    if config.OPENAI_BASE_URL:
        return OpenAI(api_key=config.OPENAI_API_KEY, base_url=config.OPENAI_BASE_URL)
    return OpenAI(api_key=config.OPENAI_API_KEY)


def sanitize_audience_input(username, comment, modo_semilla) -> tuple[str, bool]:
    """Devuelve (audience_input, modo_semilla_final). Si huele a menor o trae datos
    personales, cae a modo_semilla para no exponerlo."""
    if modo_semilla or not username:
        return "", True
    safe = re.sub(r"[^A-Za-z0-9_]", "", username)[:20]
    if not safe or _KID_SIGNALS.search(username) or _KID_SIGNALS.search(comment or ""):
        return "", True
    return safe, False


def _key(payload: dict) -> str:
    """Hash del payload + del system prompt.

    Incluir el prompt hace que al editarlo la caché se invalide sola: si no,
    guiones viejos seguirían sirviéndose con el formato anterior (p. ej. sin
    ``visual_beats``).
    """
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    prompt_sig = hashlib.sha256(SYSTEM_PROMPT.encode("utf-8")).hexdigest()[:8]
    return hashlib.sha256(raw).hexdigest()[:16] + "-" + prompt_sig


def _validate(g: dict) -> None:
    for f in ("meta", "human_voice_intro", "narration_ai", "loop_close_phrase",
              "subtitle_emphasis", "cta_comentario"):
        if f not in g:
            raise ValueError(f"Guion inválido: falta '{f}'")
    n = len(g["narration_ai"].split())
    if not (95 <= n <= 150):
        raise ValueError(f"narration_ai fuera de rango ({n} palabras)")
    # visual_beats es opcional (los guiones cacheados antes del fondo IA no lo
    # traen), pero si viene tiene que ser usable por visual_engine.
    beats = g.get("visual_beats")
    if beats is not None and not (isinstance(beats, list)
                                  and all(isinstance(b, str) and b.strip() for b in beats)):
        raise ValueError("visual_beats debe ser una lista de strings no vacíos")


def generate_script(canon, trend_keywords, username=None, comment=None,
                    modo_semilla=True, use_cache=True, max_retries=2) -> dict:
    """Genera el guion del capítulo, reintentando si no pasa validación.

    Los modelos se pasan de largo con el conteo de palabras a menudo (y cada
    proveedor a su manera). En vez de tumbar el job, se le devuelve el error
    concreto al modelo y se le pide el JSON corregido.
    """
    audience_input, seed = sanitize_audience_input(username, comment, modo_semilla)
    payload = {"trend_keywords": trend_keywords, "canon": canon,
               "audience_input": audience_input, "modo_semilla": seed}
    cache_file = config.DIRS["cache_scripts"] / f"{_key(payload)}.json"
    if use_cache and cache_file.exists():
        return json.loads(cache_file.read_text(encoding="utf-8"))

    client = _client()
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
    ]
    ultimo_error: Exception | None = None
    for intento in range(max_retries + 1):
        resp = client.chat.completions.create(
            model=config.OPENAI_MODEL,
            temperature=config.OPENAI_TEMPERATURE,
            response_format={"type": "json_object"},
            messages=messages,
        )
        crudo = resp.choices[0].message.content
        try:
            guion = json.loads(crudo)
            _validate(guion)
        except (ValueError, json.JSONDecodeError) as exc:
            ultimo_error = exc
            if intento == max_retries:
                break
            print(f"    [guion] intento {intento + 1} rechazado ({exc}); corrigiendo...")
            messages += [
                {"role": "assistant", "content": crudo},
                {"role": "user", "content":
                    f"El guion no pasó la validación: {exc}. Corregilo respetando la "
                    f"anatomía y devolvé SOLO el JSON completo otra vez."},
            ]
            continue
        cache_file.write_text(json.dumps(guion, ensure_ascii=False, indent=2), encoding="utf-8")
        return guion

    raise RuntimeError(f"El guion no pasó la validación tras {max_retries + 1} intentos: {ultimo_error}")
