"""Offline narration or procedural, non-musical launch sound effects."""

import shutil
import subprocess
import sys
import wave
from array import array
from math import exp, sin
from random import Random

from imageio_ffmpeg import get_ffmpeg_exe

RATE = 24000


def effect(scene, length, beats):
    rng = Random(scene)
    signal = array("h")
    low = 0
    for i in range(length):
        t = i / RATE
        phase = i / length
        low = 0.89 * low + 0.11 * rng.uniform(-1, 1)
        age = (i % (length / beats)) / RATE
        pulse = exp(-33 * age) * sin(3200 * age - 6500 * age**2)
        power = {"launch": 0.3 + phase, "climb": 0.83, "orbit": 0.38 * (1 - phase)}[
            scene
        ]
        rumble = power * (low + 0.13 * sin(t * (285 + 45 * phase)))
        fade = min(1, i / 240, (length - 1 - i) / 960)
        signal.append(round(15500 * fade * (rumble + 0.43 * pulse)))
    if sys.byteorder != "little":
        signal.byteswap()
    return signal.tobytes()


def speak(text, path, voice):
    if voice == "sapi":
        if sys.platform != "win32":
            raise ValueError("SAPI needs Windows")
        from win32com.client import Dispatch

        speaker = Dispatch("SAPI.SpVoice")
        stream = Dispatch("SAPI.SpFileStream")
        stream.Open(str(path), 3, False)
        try:
            speaker.AudioOutputStream = stream
            speaker.Speak(text, 16)  # SVSFIsNotXML
        finally:
            stream.Close()
    else:
        binary = shutil.which("espeak-ng")
        if not binary:
            raise ValueError("Install eSpeak NG and add espeak-ng to PATH")
        subprocess.run(
            [binary, "-w", str(path), "--stdin"],
            input=text.encode(),
            check=True,
            timeout=30,
        )
    return subprocess.check_output(
        [
            get_ffmpeg_exe(),
            "-loglevel",
            "error",
            "-i",
            str(path),
            "-ar",
            str(RATE),
            "-ac",
            "1",
            "-f",
            "s16le",
            "-",
        ],
        timeout=30,
    )


def soundtrack(scenes, voice, folder, fps):
    output = folder / "sound.wav"
    with wave.open(str(output), "wb") as track:
        track.setparams((1, 2, RATE, 0, "NONE", "uncompressed"))
        for i, scene in enumerate(scenes):
            length = scene["frames"] * RATE // fps
            if voice == "demo":
                data = effect(scene["scene"], length, len(scene["text"].split()))
            else:
                data = speak(scene["text"], folder / f"{i}.wav", voice)
                if len(data) > 2 * length:
                    raise ValueError(f"Allow more time for narration in scene {i + 1}")
            track.writeframes(data.ljust(2 * length, b"\0"))
    return output
