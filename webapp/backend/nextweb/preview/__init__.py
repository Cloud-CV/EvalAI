"""Draw a link preview for a challenge without a usable image of its own.

background.jpg is the site's own preview, public/link-preview.jpg, without its
headline. The challenge's title goes there. Chat apps show the middle square only.
"""

from functools import lru_cache
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).parent
INK = "#202124"
WIDTH, TOP, BOTTOM = 1140, 200, 610


def wrap(text, limit, length):
    lines = [""]
    for word in text.split():
        line = (lines[-1] + " " + word).strip()
        if lines[-1] and length(line) > limit:
            lines.append(word)
        else:
            lines[-1] = line
    return lines


@lru_cache(maxsize=32)
def draw_title(title):
    """Return a JPEG, or None if the font lacks a letter or the title cannot fit."""
    title = " ".join(title.split())
    for size in range(176, 63, -8):
        font = ImageFont.truetype(BytesIO(font_file()), size)
        font.set_variation_by_axes([560])
        missing = bytes(font.getmask("\uffff"))
        if not title or any(
            bytes(font.getmask(letter)) == missing
            for letter in set(title) - {" "}
        ):
            return None
        # Large letters sit closer together, as in the site's headings.
        tight = -0.03 * size

        def length(text):
            return sum(font.getlength(x) + tight for x in text) - tight

        lines = wrap(title, WIDTH, length)
        step = round(size * 1.04)
        if (
            len(lines) * step <= BOTTOM - TOP
            and max(map(length, lines)) <= WIDTH
        ):
            break
    else:
        return None
    with Image.open(HERE / "background.jpg") as image:
        image = image.convert("RGB")
    pen = ImageDraw.Draw(image)
    y = (TOP + BOTTOM - len(lines) * step) / 2
    for line in lines:
        x = (image.width - length(line)) / 2
        for letter in line:
            pen.text((x, y + step / 2), letter, INK, font, anchor="lm")
            x += font.getlength(letter) + tight
        y += step
    picture = BytesIO()
    image.save(picture, "JPEG", quality=88, progressive=True)
    return picture.getvalue()


@lru_cache(maxsize=1)
def font_file():
    return (HERE / "geist.woff2").read_bytes()
