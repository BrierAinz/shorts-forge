"""Backend de voz gratuito: Edge TTS (Microsoft) con timestamps por palabra.

Alternativa sin costo a ElevenLabs. Devuelve exactamente el mismo shape que
``tts_engine.generate_voice`` (``audio_file_path`` + ``word_timestamps``), así
que el resto del pipeline no se entera de cuál se usó.

Notas de la librería (verificadas con edge-tts 7.2.7):
  - Hay que pedir ``boundary="WordBoundary"``: el default es SentenceBoundary
    y entonces NO llegan timestamps por palabra.
  - Los offsets vienen en unidades de 100 ns.
  - Las voces se listan con ``edge_tts.list_voices()``; hay 45 en español.
    ``es-MX-JorgeNeural`` es masculina y neutra, sirve para el narrador.
"""
import asyncio
import json

import config

TICKS_PER_SECOND = 10_000_000


def _synth(text: str, voice: str, rate: str, dest) -> list[dict]:
    """Sintetiza ``text`` a ``dest`` y devuelve los timestamps por palabra."""
    import edge_tts

    async def _run() -> list[dict]:
        com = edge_tts.Communicate(text, voice, rate=rate, boundary="WordBoundary")
        palabras: list[dict] = []
        with open(dest, "wb") as fh:
            async for chunk in com.stream():
                if chunk["type"] == "audio":
                    fh.write(chunk["data"])
                elif chunk["type"] == "WordBoundary":
                    inicio = chunk["offset"] / TICKS_PER_SECOND
                    fin = (chunk["offset"] + chunk["duration"]) / TICKS_PER_SECOND
                    palabras.append({"word": chunk["text"],
                                     "start": round(inicio, 3),
                                     "end": round(fin, 3)})
        return palabras

    return asyncio.run(_run())


def generate_voice(guion: dict, slug: str, use_cache=True) -> dict:
    """Narración del capítulo con Edge TTS. Mismo contrato que el de ElevenLabs."""
    meta_path = config.DIRS["meta"] / f"{slug}.audio.json"
    if use_cache and meta_path.exists():
        return json.loads(meta_path.read_text(encoding="utf-8"))

    mp3 = config.DIRS["audio"] / f"{slug}.mp3"
    palabras = _synth(guion["narration_ai"], config.EDGE_VOICE, config.EDGE_RATE, mp3)
    if not palabras:
        raise RuntimeError(
            "Edge TTS no devolvió timestamps por palabra: sin ellos no hay subtítulos.")

    meta = {"slug": slug, "audio_file_path": str(mp3),
            "model": f"edge:{config.EDGE_VOICE}", "word_timestamps": palabras}
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return meta


def generate_intro(text: str, slug: str) -> str:
    """PLACEHOLDER de la intro. La voz real del gancho es la firma del canal."""
    out = config.BASE_DIR / "assets" / "intros" / f"{slug}.placeholder.mp3"
    out.parent.mkdir(parents=True, exist_ok=True)
    _synth(text, config.EDGE_VOICE, config.EDGE_RATE, out)
    return str(out)
