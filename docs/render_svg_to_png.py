"""Render the simple SVG diagrams to PNG with Pillow (no browser required)."""
from __future__ import annotations

import base64
import io
import math
import re
from pathlib import Path
from xml.etree import ElementTree as ET

from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).resolve().parent
SCALE = 2


def font_path(bold):
    names = ([r"C:\Windows\Fonts\arialbd.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"]
             if bold else [r"C:\Windows\Fonts\arial.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"])
    return next((name for name in names if Path(name).is_file()), names[0])


def points_of(path):
    tokens = re.findall(r"[MLZ]|-?\d+(?:\.\d+)?", path)
    points = []
    i = 0
    while i < len(tokens):
        if tokens[i] in ("M", "L"):
            points.append((float(tokens[i + 1]), float(tokens[i + 2])))
            i += 3
        else:
            i += 1
    return points


def render(name):
    root = ET.parse(HERE / (name + ".svg")).getroot()
    width, height = int(root.attrib["width"]), int(root.attrib["height"])
    im = Image.new("RGB", (width * SCALE, height * SCALE), "white")
    draw = ImageDraw.Draw(im)
    for item in root:
        tag = item.tag.rsplit("}", 1)[-1]
        a = item.attrib
        if tag == "rect":
            x = float(a.get("x", 0)) * SCALE
            y = float(a.get("y", 0)) * SCALE
            w = width * SCALE if a.get("width") == "100%" else float(a["width"]) * SCALE
            h = height * SCALE if a.get("height") == "100%" else float(a["height"]) * SCALE
            stroke = a.get("stroke")
            draw.rounded_rectangle((x, y, x + w, y + h),
                                   radius=float(a.get("rx", 0)) * SCALE,
                                   fill=a.get("fill"), outline=stroke,
                                   width=round(float(a.get("stroke-width", 1)) * SCALE))
        elif tag == "circle":
            cx, cy, r = (float(a[k]) * SCALE for k in ("cx", "cy", "r"))
            draw.ellipse((cx-r, cy-r, cx+r, cy+r), fill=a.get("fill"))
        elif tag == "path":
            pts = points_of(a["d"])
            pts = [(x * SCALE, y * SCALE) for x, y in pts]
            fill = a.get("fill")
            if fill and fill != "none" and len(pts) >= 3:
                draw.polygon(pts, fill=fill)
            stroke = a.get("stroke")
            if stroke and len(pts) >= 2:
                sw = round(float(a.get("stroke-width", 2)) * SCALE)
                for start, end in zip(pts, pts[1:]):
                    if "stroke-dasharray" in a:
                        dx, dy = end[0]-start[0], end[1]-start[1]
                        length = math.hypot(dx, dy)
                        t = 0
                        while t < length:
                            stop = min(t + 8*SCALE, length)
                            p = (start[0] + dx*t/length, start[1] + dy*t/length)
                            q = (start[0] + dx*stop/length, start[1] + dy*stop/length)
                            draw.line((p, q), fill=stroke, width=sw)
                            t += 15*SCALE
                    else:
                        draw.line((start, end), fill=stroke, width=sw)
                if a.get("marker-end") and len(pts) >= 2:
                    start, end = pts[-2], pts[-1]
                    angle = math.atan2(end[1]-start[1], end[0]-start[0])
                    for delta in (-0.52, 0.52):
                        side = (end[0] - 14*SCALE*math.cos(angle + delta),
                                end[1] - 14*SCALE*math.sin(angle + delta))
                        draw.line((end, side), fill=stroke, width=sw)
        elif tag == "image":
            href = a.get("href") or a.get("{http://www.w3.org/1999/xlink}href")
            data = base64.b64decode(href.split(",", 1)[1])
            icon = Image.open(io.BytesIO(data)).convert("RGBA")
            size = (round(float(a["width"]) * SCALE), round(float(a["height"]) * SCALE))
            icon = icon.resize(size, Image.Resampling.LANCZOS)
            x, y = round(float(a["x"]) * SCALE), round(float(a["y"]) * SCALE)
            im.paste(icon, (x, y), icon)
        elif tag == "text":
            x, y = float(a["x"]) * SCALE, float(a["y"]) * SCALE
            size = round(float(a.get("font-size", 20)) * SCALE)
            bold = int(a.get("font-weight", 400)) >= 600
            font = ImageFont.truetype(font_path(bold), size)
            anchor = "ms" if a.get("text-anchor") == "middle" else "ls"
            draw.text((x, y), item.text or "", font=font, fill=a.get("fill", "#171717"),
                      anchor=anchor)
    im.resize((width, height), Image.Resampling.LANCZOS).save(HERE / (name + ".png"))


if __name__ == "__main__":
    for stem in ("workflow", "system_architecture"):
        render(stem)
        print("Created", stem + ".png")
