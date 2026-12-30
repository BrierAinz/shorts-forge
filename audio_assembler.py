"""Módulo audio: mide duraciones, une intro humana + narración IA, aplica offset."""
import subprocess
from pathlib import Path


def _run(cmd):
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"Comando falló: {' '.join(map(str, cmd))}\n{p.stderr[-1500:]}")
    return p


def media_duration(path) -> float:
    p = _run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
              "-of", "default=nk=1:nw=1", str(path)])
    return float(p.stdout.strip())


def assemble_audio(intro_mp3: str, narration_mp3: str, out_mp3: str) -> tuple[str, float]:
    """Concatena intro humana + narración IA. Devuelve (ruta_final, duracion_intro)."""
    intro_dur = media_duration(intro_mp3)
    Path(out_mp3).parent.mkdir(parents=True, exist_ok=True)
    _run(["ffmpeg", "-y", "-i", intro_mp3, "-i", narration_mp3,
          "-filter_complex", "[0:a][1:a]concat=n=2:v=0:a=1[a]",
          "-map", "[a]", "-c:a", "libmp3lame", "-q:a", "2", out_mp3])
    return out_mp3, round(intro_dur, 3)


def offset_timestamps(words: list[dict], offset: float) -> list[dict]:
    return [{"word": w["word"],
             "start": round(w["start"] + offset, 3),
             "end": round(w["end"] + offset, 3)} for w in words]
