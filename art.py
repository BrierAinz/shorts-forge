"""Hand-built layers for a small space travelogue."""

from functools import lru_cache
from math import cos, sin
from random import Random

from PIL import Image, ImageDraw, ImageFont

SIZE = (540, 960)
STARS = [(Random(i).randrange(540), Random(i + 500).randrange(960)) for i in range(155)]
INK = "#061526"
GOLD = "#ffcc74"
ICE = "#9ce8ee"
CREAM = "#fff4d7"


@lru_cache
def sky(scene):
    image = Image.new("RGB", SIZE)
    draw = ImageDraw.Draw(image)
    end = {"launch": (241, 120, 75), "climb": (39, 135, 160), "orbit": (54, 43, 111)}[
        scene
    ]
    for y in range(960):
        k = (y / 960) ** 1.7
        draw.line(
            (0, y, 540, y),
            tuple(int(a + (b - a) * k) for a, b in zip((6, 14, 35), end)),
        )
    return image


@lru_cache
def font(size):
    return ImageFont.load_default(size=size)


def ship(pen, x, y, t, scale):
    def shape(points, fill):
        pen.polygon([(x + a * scale, y + b * scale) for a, b in points], fill)

    flame = 95 + sin(85 * t) * 10
    shape([(-13, 36), (0, flame), (13, 36)], "#ff633a")
    shape([(-8, 36), (0, flame * 0.81), (8, 36)], GOLD)
    for side in (-1, 1):
        shape(
            [(14 * side, 5), (31 * side, 28), (32 * side, 46), (13 * side, 32)],
            "#f35836",
        )
    shape(
        [(-15, 35), (-18, -13), (-12, -34), (0, -54), (12, -34), (18, -13), (15, 35)],
        CREAM,
    )
    shape([(0, -54), (12, -34), (18, -13), (15, 35), (5, 35), (8, -10)], "#82baca")
    shape([(-12, -34), (0, -54), (12, -34)], "#ff6c43")
    shape([(-15, 31), (15, 31), (13, 40), (-13, 40)], INK)
    for radius, color in [(11, INK), (7, ICE)]:
        r = radius * scale
        pen.ellipse((x - r, y - r - 7 * scale, x + r, y + r - 7 * scale), color)


def frame(scene, t, word, index, count):
    image = sky(scene).copy()
    p = ImageDraw.Draw(image)
    for i, (x, y) in enumerate(STARS):
        y = (y + t * {"launch": 18, "climb": 570, "orbit": 34}[scene]) % 960
        p.line(
            (x, y, x, y + (i % 16 if scene == "climb" else 1)),
            ICE if i % 3 else CREAM,
            width=1 + i % 2,
        )
    if scene == "launch":
        p.ellipse((94, 249, 446, 601), GOLD)
        for layer, color in enumerate(("#b14c41", "#572d49", INK)):
            ridge = [
                (x, 515 + 80 * layer + 56 * sin(x * 0.014 + layer) + 16 * cos(x * 0.06))
                for x in range(0, 550, 5)
            ]
            p.polygon([*ridge, (540, 960), (0, 960)], color)
        ship(p, 270, 530 - 284 * t * t, t, 2)
        for i in range(18):
            x = 270 + (1 if i % 2 else -1) * (i * 15 + t * 32)
            y = 690 + 28 * cos(i * 33 + t * 4)
            p.ellipse(
                (x - 63, y - 60 * t, x + 63, y + 96), "#e59662" if i % 3 else "#ffd492"
            )
    elif scene == "climb":
        for i in range(7):
            x = 42 if i % 2 else 500
            y = (i * 191 + 610 * t) % 1250 - 170
            for j in range(3):
                p.ellipse(
                    (x - 142 + j * 48, y - 35 * j, x + 48 + j * 48, y + 105), "#87c8d3"
                )
        ship(p, 270 + sin(6 * t) * 21, 507 - 170 * t, t, 2.45)
    else:
        y = 650 - 184 * t
        for r, c in [(462, ICE), (454, "#51aaba"), (427, "#226786"), (380, "#124363")]:
            p.ellipse((270 - r, y + 462 - r, 270 + r, y + 462 + r), c)
        p.ellipse((351, 177, 457, 283), CREAM)
        p.ellipse((374, 170, 463, 259), "#cec0ba")
        ship(p, 173 + 106 * t, 419 - 162 * t, t, 1.3 - 0.55 * t)
    p.rounded_rectangle((36, 60, 504, 116), radius=25, fill=INK)
    p.text(
        (58, 88),
        f"{index + 1:02}   /   {scene.upper()}",
        anchor="lm",
        font=font(22),
        fill=ICE,
    )
    p.line((322, 88, 477, 88), "#294b60", 5)
    p.line((322, 88, 322 + 155 * (index + t) / count, 88), GOLD, 5)
    size = 65
    while p.textlength(word, font=font(size)) > 454 and size > 12:
        size -= 1
    p.rounded_rectangle((22, 766, 518, 878), radius=24, fill=INK)
    p.text((270, 819), word, font=font(size), anchor="mm", fill=CREAM, stroke_width=1)
    p.rounded_rectangle((213, 866, 327, 870), radius=2, fill=GOLD)
    return image
