"""Regenerate the two editable, black-and-white SVG architecture diagrams.

Technology icons were cropped from the group's original proposal diagrams and
are kept in docs/icons/. The SVGs embed them, so each diagram is self-contained.
"""
from __future__ import annotations

import base64
from pathlib import Path
from xml.sax.saxutils import escape

HERE = Path(__file__).resolve().parent


class Diagram:
    def __init__(self, width: int, height: int, title: str, subtitle: str):
        self.width, self.height = width, height
        self.items = [
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
            f'viewBox="0 0 {width} {height}">',
            '<defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" '
            'markerWidth="9" markerHeight="9" orient="auto-start-reverse">'
            '<path d="M 1 1 L 9 5 L 1 9" fill="none" stroke="#171717" '
            'stroke-width="1.5"/></marker></defs>',
            '<rect width="100%" height="100%" fill="white"/>',
        ]
        self.text(72, 68, title, size=34, weight=700, anchor="start")
        self.text(72, 101, subtitle, size=18, anchor="start")
        self.line([(72, 122), (width - 72, 122)], arrow=False, width=2)

    def raw(self, value: str):
        self.items.append(value)

    def text(self, x, y, value, *, size=24, weight=400, anchor="middle"):
        self.raw(f'<text x="{x}" y="{y}" text-anchor="{anchor}" '
                 f'font-family="Arial, Helvetica, sans-serif" font-size="{size}" '
                 f'font-weight="{weight}" fill="#171717">{escape(value)}</text>')

    def line(self, points, *, arrow=True, width=2.6, dash=False):
        path = " ".join(("M" if i == 0 else "L") + f" {x} {y}"
                        for i, (x, y) in enumerate(points))
        marker = ' marker-end="url(#arrow)"' if arrow else ""
        dashed = ' stroke-dasharray="8 7"' if dash else ""
        self.raw(f'<path d="{path}" fill="none" stroke="#171717" '
                 f'stroke-width="{width}" stroke-linecap="round" '
                 f'stroke-linejoin="round"{marker}{dashed}/>')

    def icon(self, name, cx, cy, max_w=86, max_h=58):
        from PIL import Image
        path = HERE / "icons" / f"{name}.png"
        w, h = Image.open(path).size
        scale = min(max_w / w, max_h / h)
        w, h = round(w * scale), round(h * scale)
        data = base64.b64encode(path.read_bytes()).decode("ascii")
        self.raw(f'<image x="{cx-w/2:.1f}" y="{cy-h/2:.1f}" width="{w}" '
                 f'height="{h}" href="data:image/png;base64,{data}"/>')

    def telegram_icon(self, cx, cy):
        self.raw(f'<circle cx="{cx}" cy="{cy}" r="33" fill="#2AABEE"/>')
        self.raw(f'<path d="M {cx-20} {cy-3} L {cx+20} {cy-19} '
                 f'L {cx+10} {cy+21} L {cx-3} {cy+9} L {cx-11} {cy+15} '
                 f'L {cx-9} {cy+3} Z" fill="white"/>')
        self.raw(f'<path d="M {cx-3} {cy+9} L {cx+12} {cy-11}" '
                 f'fill="none" stroke="#2AABEE" stroke-width="2"/>')

    def box(self, x, y, w, h, title, *, subtitle=None, icon=None, font=23):
        self.raw(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="19" '
                 'fill="white" stroke="#171717" stroke-width="2.5"/>')
        cx = x + w / 2
        if icon:
            if icon == "telegram":
                self.telegram_icon(cx, y + 47)
            else:
                self.icon(icon, cx, y + 48)
            self.text(cx, y + 104, title, size=font, weight=600)
            if subtitle:
                self.text(cx, y + 132, subtitle, size=17)
        else:
            self.text(cx, y + h / 2 + (0 if not subtitle else -8), title,
                      size=font, weight=600)
            if subtitle:
                self.text(cx, y + h / 2 + 23, subtitle, size=17)

    def section(self, y, number, title):
        self.text(72, y, f"{number}  {title}", size=19, weight=700, anchor="start")

    def save(self, name):
        self.raw("</svg>")
        (HERE / name).write_text("\n".join(self.items) + "\n", encoding="utf-8")


def workflow():
    d = Diagram(1800, 980, "CURRENT WORKFLOW", "EVE-NG monitoring and grounded assistant")
    d.section(167, "01", "MONITORING")
    xs = [75, 363, 651, 939, 1227, 1515]
    labels = [
        ("EVE-NG", "Lab topology", "eve"),
        ("LiveMonitor", "Python collector", "python"),
        ("JSON snapshots", "Observed state", None),
        ("Rule Engine", "Compare baseline", None),
        ("Incident Manager", "Lifecycle + alerts", None),
        ("Dashboard", "React", "react"),
    ]
    for x, (title, subtitle, icon) in zip(xs, labels):
        d.box(x, 208, 210, 155, title, subtitle=subtitle, icon=icon,
              font=21 if len(title) > 15 else 23)
    for x in xs[:-1]:
        d.line([(x + 210, 285), (x + 288, 285)])
    d.box(939, 412, 210, 74, "Baseline", subtitle="Expected design", font=22)
    d.line([(1044, 412), (1044, 363)])
    d.box(1227, 412, 210, 155, "Telegram", subtitle="Optional alerts", icon="telegram")
    d.line([(1332, 363), (1332, 412)])
    d.section(623, "02", "ASK THE ASSISTANT")
    lower = [150, 500, 850, 1200]
    d.box(lower[0], 665, 245, 150, "Question", subtitle="from dashboard")
    d.box(lower[1], 665, 245, 150, "Chat context", subtitle="live evidence + RAG", icon="python")
    d.box(lower[2], 665, 245, 150, "OpenAI API", subtitle="answer grounded", icon="openai")
    d.box(lower[3], 665, 245, 150, "Answer", subtitle="shown in React", icon="react")
    for x in lower[:-1]:
        d.line([(x + 245, 740), (x + 350, 740)])
    d.box(500, 857, 245, 70, "RAG catalog", subtitle="troubleshooting reference", font=21)
    d.line([(622, 857), (622, 815)])
    d.line([(756, 363), (756, 591), (622, 591), (622, 665)], dash=True)
    d.text(784, 577, "current data", size=16, anchor="start")
    d.save("workflow.svg")


def architecture():
    d = Diagram(1800, 1010, "SYSTEM ARCHITECTURE", "Implemented components and data paths")
    d.section(168, "01", "DATA SOURCE")
    d.box(70, 315, 265, 170, "EVE-NG", subtitle="API + device CLI/SSH", icon="eve")

    d.raw('<rect x="410" y="170" width="875" height="745" rx="27" '
          'fill="white" stroke="#171717" stroke-width="2.5"/>')
    d.text(440, 212, "02  PYTHON BACKEND", size=20, weight=700, anchor="start")
    d.box(450, 265, 230, 150, "LiveMonitor", subtitle="collect + observe", icon="python")
    d.box(730, 265, 230, 150, "Rule Engine", subtitle="baseline compare")
    d.box(1010, 265, 230, 150, "Incident Manager", subtitle="lifecycle + alerts", font=20)
    d.box(450, 515, 230, 150, "JSON / SQLite", subtitle="state + history")
    d.box(730, 515, 230, 150, "HTTP API", subtitle="/api/live · /api/chat")
    d.box(1010, 515, 230, 150, "Chat + RAG", subtitle="select evidence", icon="python")
    d.box(730, 435, 230, 60, "Baseline", subtitle="approved design", font=21)
    d.box(1010, 738, 230, 82, "RAG catalog", subtitle="reference only", font=22)

    d.line([(335, 400), (450, 340)])
    d.line([(680, 340), (730, 340)])
    d.line([(960, 340), (1010, 340)])
    d.line([(565, 415), (565, 515)])
    d.line([(680, 590), (730, 590)])
    d.line([(960, 590), (1010, 590)])
    d.line([(1125, 415), (1125, 515)])
    d.line([(845, 435), (845, 415)])
    d.line([(1125, 738), (1125, 665)])

    d.text(1410, 168, "03  INTERFACES / SERVICES", size=20,
           weight=700, anchor="start")
    d.box(1410, 230, 295, 160, "Dashboard", subtitle="React + TypeScript", icon="react")
    d.box(1410, 490, 295, 160, "OpenAI API", subtitle="GPT assistant", icon="openai")
    d.box(1410, 750, 295, 160, "Telegram", subtitle="optional alerts", icon="telegram")
    d.line([(1285, 310), (1410, 310)])
    d.line([(1240, 590), (1410, 570)])
    d.line([(1285, 830), (1410, 830)])
    d.text(1295, 817, "alerts", size=16, anchor="start")
    d.save("system_architecture.svg")


if __name__ == "__main__":
    workflow()
    architecture()
    print("Created workflow.svg and system_architecture.svg")
