"""Módulo 3: ElevenLabs turbo_v2_5 con timestamps -> audio_meta.json."""
import json
import base64

import config


def _headers():
    if not config.ELEVENLABS_API_KEY:
        raise RuntimeError("Falta ELEVENLABS_API_KEY")
    return {"xi-api-key": config.ELEVENLABS_API_KEY}


def _group_chars_to_words(chars, starts, ends) -> list[dict]:
    words, cur, w_start, w_end = [], "", None, None
    for c, s, e in zip(chars, starts, ends):
        if c.isspace():
            if cur:
                words.append({"word": cur, "start": round(w_start, 3), "end": round(w_end, 3)})
                cur, w_start = "", None
            continue
        if not cur:
            w_start = s
        cur, w_end = cur + c, e
    if cur:
        words.append({"word": cur, "start": round(w_start, 3), "end": round(w_end, 3)})
    return words


def generate_voice(guion: dict, slug: str, use_cache=True) -> dict:
    import requests
    meta_path = config.DIRS["meta"] / f"{slug}.audio.json"
    if use_cache and meta_path.exists():
        return json.loads(meta_path.read_text(encoding="utf-8"))
    if not config.ELEVENLABS_VOICE_ID:
        raise RuntimeError("Falta ELEVENLABS_VOICE_ID")

    url = f"https://api.elevenlabs.io/v1/text-to-speech/{config.ELEVENLABS_VOICE_ID}/with-timestamps"
    body = {"text": guion["narration_ai"], "model_id": config.ELEVEN_MODEL,
            "output_format": "mp3_44100_128",
            "voice_settings": {"stability": 0.4, "similarity_boost": 0.8, "style": 0.35}}
    r = requests.post(url, headers=_headers(), json=body, timeout=90)
    r.raise_for_status()
    data = r.json()

    mp3 = config.DIRS["audio"] / f"{slug}.mp3"
    mp3.write_bytes(base64.b64decode(data["audio_base64"]))
    al = data["alignment"]
    words = _group_chars_to_words(al["characters"],
                                  al["character_start_times_seconds"],
                                  al["character_end_times_seconds"])
    meta = {"slug": slug, "audio_file_path": str(mp3), "model": config.ELEVEN_MODEL,
            "word_timestamps": words}
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return meta


def generate_intro(text: str, slug: str) -> str:
    """PLACEHOLDER TTS de la intro. Reemplázalo por tu grabación real en assets/intros/{slug}.mp3."""
    import requests
    if not config.ELEVENLABS_VOICE_ID:
        raise RuntimeError("Falta ELEVENLABS_VOICE_ID")
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{config.ELEVENLABS_VOICE_ID}"
    body = {"text": text, "model_id": config.ELEVEN_MODEL, "output_format": "mp3_44100_128",
            "voice_settings": {"stability": 0.5, "similarity_boost": 0.8}}
    r = requests.post(url, headers=_headers(), json=body, timeout=90)
    r.raise_for_status()
    out = config.BASE_DIR / "assets" / "intros" / f"{slug}.placeholder.mp3"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(r.content)
    return str(out)
