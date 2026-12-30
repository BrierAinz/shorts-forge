"""Construye un archivo ASS (una palabra centrada, estilo brainrot) desde timestamps."""
from pathlib import Path

_ASS_HEADER = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Brainrot, Impact, 150, &H0000FFFF, &H000000FF, &H00000000, &H80000000, -1, 0, 0, 0, 100, 100, 0, 0, 1, 7, 4, 5, 60, 60, 0, 1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def _t(sec: float) -> str:
    cs = int(round(sec * 100))
    h, rem = divmod(cs, 360000)
    m, rem = divmod(rem, 6000)
    s, c = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{c:02d}"


def build_ass(words: list[dict], out_ass: str | Path, *, exact: bool = False) -> str | Path:
    lines = [_ASS_HEADER]
    for i, w in enumerate(words):
        start = w["start"]
        siguiente = words[i + 1]["start"] if i + 1 < len(words) else None
        end = siguiente if siguiente is not None else w["end"] + 0.20
        if end - start > 0.55:                      # no dejar una palabra clavada en un silencio
            recorte = w["end"] + 0.15
            # Nunca pisar el arranque de la palabra siguiente: si el recorte se
            # pasa, se ven DOS subtítulos encimados (visto en produccion:
            # "DE" sobre "CONFUNDIDO").
            end = min(recorte, siguiente) if siguiente is not None else recorte
        if exact and siguiente is None:
            end = w["end"]
        if end <= start:                            # degenerado: dale un mínimo visible
            end = start + 0.12
        fx = r"{\fad(30,0)\fscx112\fscy112\t(0,90,\fscx100\fscy100)}"   # pop de escala
        lines.append(f"Dialogue: 0,{_t(start)},{_t(end)},Brainrot,,0,0,0,,{fx}{w['word'].upper()}")
    Path(out_ass).parent.mkdir(parents=True, exist_ok=True)
    Path(out_ass).write_text("\n".join(lines), encoding="utf-8", newline="\n")
    return out_ass
