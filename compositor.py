"""Módulo 4: fondo dinámico + subtítulos ASS quemados + encode NVENC."""
import random
import subprocess
from pathlib import Path

import config
from audio_assembler import media_duration

_ENCODER_ARGS = (["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "23", "-b:v", "6M"]
                 if config.VIDEO_ENCODER == "h264_nvenc"
                 else ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20"])


def _esc(p) -> str:
    # FFmpeg en Windows: colon de unidad debe escaparse dentro del filtergraph.
    return str(Path(p).as_posix()).replace(":", "\\:")


def pick_background(duration: float) -> tuple[Path, float]:
    """Clip real aleatorio + punto de inicio aleatorio. Variedad genuina, no anti-detección."""
    clips = list(config.GAMEPLAY_DIR.glob("*.mp4"))
    random.shuffle(clips)
    for clip in clips:
        d = media_duration(clip)
        if d >= duration + 0.2:
            return clip, round(random.uniform(0, d - duration - 0.1), 2)
    raise RuntimeError(f"Ningún clip en {config.GAMEPLAY_DIR} es más largo que {duration:.1f}s.")


def assemble_short(final_audio: str, ass_path: str, slug: str,
                   background: str | Path | None = None) -> Path:
    """Quema los subtítulos sobre el fondo y encodea el short final.

    ``background`` permite inyectar un fondo ya renderizado (p. ej. el video
    Ken Burns de ``visual_engine``); se consume desde el segundo 0 porque ya
    viene con la duración exacta. Sin él se elige un clip de gameplay al azar.
    """
    dur = media_duration(final_audio)
    if background is not None:
        bg, start = Path(background), 0.0
    else:
        bg, start = pick_background(dur)
    out = config.DIRS["videos"] / f"{slug}.mp4"

    sub = f"subtitles='{_esc(ass_path)}'"
    if config.FONTS_DIR.exists() and any(config.FONTS_DIR.glob("*")):
        sub += f":fontsdir='{_esc(config.FONTS_DIR)}'"
    vf = (f"[0:v]scale=1080:1920:force_original_aspect_ratio=increase,"
          f"crop=1080:1920,setsar=1,{sub}[v]")

    cmd = ["ffmpeg", "-y",
           "-ss", str(start), "-i", str(bg),
           "-i", str(final_audio),
           "-t", f"{dur:.3f}",
           "-filter_complex", vf,
           "-map", "[v]", "-map", "1:a",
           *_ENCODER_ARGS,
           "-c:a", "aac", "-b:a", "128k",
           "-shortest", str(out)]
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError("FFmpeg render falló:\n" + p.stderr[-1800:])
    return out


def assemble_frames(frames, size, fps, sound, target):
    """Stream generated RGB frames with local audio through the portable CPU encoder."""
    from imageio_ffmpeg import get_ffmpeg_exe
    command = [
        get_ffmpeg_exe(),
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{size[0]}x{size[1]}",
        "-r",
        str(fps),
        "-i",
        "pipe:0",
        "-i",
        str(sound),
        "-map_metadata",
        "-1",
        "-c:v",
        "libx264",
        "-threads",
        "2",
        "-preset",
        "veryfast",
        "-crf",
        "18",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-movflags",
        "+faststart",
        str(target),
    ]
    with subprocess.Popen(command, stdin=subprocess.PIPE) as proc:
        try:
            for picture in frames:
                proc.stdin.write(picture)
        finally:
            proc.stdin.close()
        if proc.wait():
            raise ValueError("FFmpeg failed to encode the movie")
