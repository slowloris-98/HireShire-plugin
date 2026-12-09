"""Draw a one-page resume PDF from master entries, in the single-column Google-Docs style.

Liberation Sans is bundled (SIL OFL, metric-compatible with Arial) because fpdf2's
core fonts are Latin-1 only: no bullet, no en dash, no non-Latin name.
"""
from __future__ import annotations

import re
from pathlib import Path

from hireshire.tuner.master import Bullet, Entry, Master, SkillRow

FONTS = Path(__file__).parent / "fonts"
SIZE = 10.0
LH = 11.6  # line height, pt
BLUE = (17, 85, 204)

Picks = list[tuple[Entry, list[Bullet]]]


def _new_pdf():
    from fpdf import FPDF

    pdf = FPDF(unit="pt", format="letter")
    pdf.set_margins(36, 28, 36)
    pdf.set_auto_page_break(True, 28)
    for style, face in (("", "Regular"), ("B", "Bold"), ("I", "Italic"), ("BI", "BoldItalic")):
        pdf.add_font("Lib", style, str(FONTS / f"LiberationSans-{face}.ttf"))
    pdf.add_page()
    return pdf


def _rich(pdf, text: str) -> None:
    """Write wrapping text with `**bold**` spans, continuing from the cursor.

    Word by word: `write()` splits a call's first word mid-word when it starts near
    the line end, which a bold span often does."""
    for i, part in enumerate(text.split("**")):
        pdf.set_font("Lib", "B" if i % 2 else "", SIZE)
        for word in re.findall(r"\s*\S+", part):
            if pdf.x + pdf.get_string_width(word) > pdf.w - pdf.r_margin and pdf.x > pdf.l_margin:
                pdf.ln(LH)
                word = word.lstrip()
            pdf.write(LH, word)
        if part[-1:].isspace():
            pdf.write(LH, " ")


def _link(pdf, text: str, url: str) -> None:
    pdf.set_text_color(*BLUE)
    pdf.set_font("Lib", "U", SIZE)
    pdf.cell(pdf.get_string_width(text), LH, text, link=url)
    pdf.set_text_color(0, 0, 0)


def _heading(pdf, title: str) -> None:
    pdf.ln(5)
    pdf.set_font("Lib", "B", SIZE + 1)
    pdf.cell(0, LH + 1, title.upper(), new_x="LMARGIN", new_y="NEXT")
    y = pdf.get_y() + 0.5
    pdf.set_line_width(0.6)
    pdf.line(pdf.l_margin, y, pdf.w - pdf.r_margin, y)
    pdf.ln(3)


def _row(pdf, left: list[tuple[str, str]], right: str, link: str = "") -> None:
    """Left-aligned styled segments with a right-aligned date (and link) on one line."""
    label = "GitHub" if "github.com" in link else "Link"
    pdf.set_font("Lib", "", SIZE)
    rw = pdf.get_string_width(right) + (pdf.get_string_width(f" [{label}]") if link else 0)
    # shortcut: an over-long left side runs under the date rather than wrapping; titles are short.
    for text, style in left:
        if text:
            pdf.set_font("Lib", style, SIZE)
            pdf.cell(pdf.get_string_width(text), LH, text)
    pdf.set_x(pdf.w - pdf.r_margin - rw)
    pdf.set_font("Lib", "", SIZE)
    pdf.cell(pdf.get_string_width(right), LH, right)
    if link:
        pdf.cell(pdf.get_string_width(" ["), LH, " [")
        _link(pdf, label, link)
        pdf.set_font("Lib", "", SIZE)
        pdf.cell(pdf.get_string_width("]"), LH, "]")
    pdf.ln(LH)


def _bullet(pdf, text: str) -> None:
    margin = pdf.l_margin
    pdf.set_font("Lib", "", SIZE)
    pdf.set_x(margin + 4)
    pdf.cell(10, LH, "•")
    pdf.set_left_margin(margin + 14)  # wrapped lines hang under the text, not the bullet
    pdf.set_x(margin + 14)
    _rich(pdf, text)
    pdf.ln(LH)
    pdf.set_left_margin(margin)


def _draw(master: Master, picks: Picks, skills: list[SkillRow]):
    pdf = _new_pdf()
    pdf.set_font("Lib", "B", SIZE + 5)
    pdf.cell(0, LH + 5, master.name, align="C", new_x="LMARGIN", new_y="NEXT")

    if master.contact:
        sep = " | "
        pdf.set_font("Lib", "", SIZE)
        width = pdf.get_string_width(sep.join(c.text for c in master.contact))
        pdf.set_x((pdf.w - width) / 2)
        for i, c in enumerate(master.contact):
            if i:
                pdf.set_font("Lib", "", SIZE)
                pdf.cell(pdf.get_string_width(sep), LH, sep)
            if c.url:
                _link(pdf, c.text, c.url)
            else:
                pdf.set_font("Lib", "", SIZE)
                pdf.cell(pdf.get_string_width(c.text), LH, c.text)
        pdf.ln(LH)

    if master.summary:
        _heading(pdf, "Summary")
        _rich(pdf, master.summary)
        pdf.ln(LH)

    for title, kind in (("Work Experience", "work"), ("Project Experience", "project")):
        group = [(e, bs) for e, bs in picks if e.kind == kind]
        if not group:
            continue
        _heading(pdf, title)
        for n, (e, bullets) in enumerate(group):
            if n:
                pdf.ln(3)
            if kind == "work":
                left = [(e.title, "B"), (f", {e.org}" if e.org else "", ""),
                        (f", {e.location}" if e.location else "", "")]
            else:
                left = [(e.title, "B"), (f" ({e.tech})" if e.tech else "", "I")]
            _row(pdf, left, e.dates, e.link)
            for b in bullets:
                _bullet(pdf, b.text)

    if skills:
        _heading(pdf, "Technical Skills")
        for r in skills:
            pdf.set_x(pdf.l_margin)
            _rich(pdf, f"**{r.label}:** {', '.join(r.items)}")
            pdf.ln(LH)

    if master.education:
        _heading(pdf, "Education")
        for d in master.education:
            where = ", ".join(x for x in (d.school, d.location) if x)
            _row(pdf, [(d.degree, "B"), (f" ({where})" if where else "", "I")], d.dates)
    return pdf


def _trim(picks: Picks) -> bool:
    """Shed one thing to make room: a project bullet, then a work bullet, then a project."""
    for kind in ("project", "work"):
        for e, bullets in reversed(picks):
            if e.kind == kind and len(bullets) > 2:
                bullets.pop()
                return True
    projects = [i for i, (e, _) in enumerate(picks) if e.kind == "project"]
    if len(projects) > 1:
        del picks[projects[-1]]
        return True
    return False


def render(master: Master, picks: Picks, skills: list[SkillRow]) -> bytes:
    """The resume as PDF bytes, trimmed (no LLM) until it fits one page or cannot shrink."""
    picks = [(e, list(bs)) for e, bs in picks]
    while True:
        pdf = _draw(master, picks, skills)
        if pdf.pages_count <= 1 or not _trim(picks):
            return bytes(pdf.output())
