"""Configuración central de Shorts Forge. Todos los módulos leen de aquí."""
import os
from pathlib import Path

# .env es opcional: si no está python-dotenv instalado, seguimos con os.environ.
try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

BASE_DIR = Path(__file__).resolve().parent
OUTPUT = BASE_DIR / "output"
DIRS = {
    "cache_scripts": OUTPUT / "cache" / "scripts",
    "audio": OUTPUT / "audio",
    "meta": OUTPUT / "meta",
    "videos": OUTPUT / "videos",
}
for _d in DIRS.values():
    _d.mkdir(parents=True, exist_ok=True)

ASSETS = BASE_DIR / "assets"
GAMEPLAY_DIR = Path(os.environ.get("GAMEPLAY_DIR", ASSETS / "gameplay"))
FONTS_DIR = Path(os.environ.get("FONTS_DIR", ASSETS / "fonts"))

# --- APIs ---
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY")
OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
# Cualquier endpoint compatible con OpenAI sirve para el guionista: Kimi,
# MiniMax, LM Studio local... Vacío = la API de OpenAI.
OPENAI_BASE_URL = os.environ.get("OPENAI_BASE_URL") or None
# Algunos proveedores solo aceptan temperature=1 (Kimi k3, o1/o3 de OpenAI).
OPENAI_TEMPERATURE = float(os.environ.get("OPENAI_TEMPERATURE", "0.9"))
ELEVENLABS_API_KEY = os.environ.get("ELEVENLABS_API_KEY")
ELEVENLABS_VOICE_ID = os.environ.get("ELEVENLABS_VOICE_ID")
ELEVEN_MODEL = os.environ.get("ELEVEN_MODEL", "eleven_turbo_v2_5")  # español + 0.5 créditos/char

# Backend de voz: "elevenlabs" (calidad, de pago) o "edge" (Microsoft, gratis).
# Ambos devuelven timestamps por palabra, que es lo que exigen los subtítulos.
TTS_BACKEND = os.environ.get("TTS_BACKEND", "elevenlabs")
EDGE_VOICE = os.environ.get("EDGE_VOICE", "es-MX-JorgeNeural")
# +22% medido: un guion de ~130 palabras da ~52s (dentro del formato). A +8%
# el mismo guion se iba a 62s y pasaba el corte de Shorts.
EDGE_RATE = os.environ.get("EDGE_RATE", "+22%")

# Duración del formato F1. Pasarse de MAX no rompe nada, pero castiga la
# retención (y 60s es el corte clásico de Shorts): el pipeline avisa.
TARGET_SHORT_SECONDS = float(os.environ.get("TARGET_SHORT_SECONDS", "48"))
MAX_SHORT_SECONDS = float(os.environ.get("MAX_SHORT_SECONDS", "58"))

# --- Render ---
VIDEO_ENCODER = os.environ.get("VIDEO_ENCODER", "h264_nvenc")  # o "libx264" (CPU)

# --- Fondo del short ---
# "gameplay": clip real de assets/gameplay (comportamiento original).
# "ai": imágenes generadas con la Yggdrasil Forge + Ken Burns (visual_engine).
# "kinetic": tipografia local por CPU sincronizada con los timestamps de voz.
BACKGROUND_MODE = os.environ.get("BACKGROUND_MODE", "gameplay")

# --- Yggdrasil Forge (generación de fondos con IA) ---
# La Forja debe estar corriendo (scripts\forja.ps1 start en su repo) y el token
# es el mismo FORJA_AGENT_TOKEN de su API de agentes.
FORJA_API_URL = os.environ.get("FORJA_API_URL", "http://127.0.0.1:8000")
FORJA_AGENT_TOKEN = os.environ.get("FORJA_AGENT_TOKEN")
