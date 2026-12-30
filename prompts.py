from pathlib import Path

SYSTEM_PROMPT = (Path(__file__).resolve().parent / "prompt_f1.txt").read_text(encoding="utf-8")
