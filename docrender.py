"""docrender -- markdown -> a well-designed .docx (real Word styles, editable).

House style: Calibri 11pt body (LibreOffice substitutes metric-identical Carlito), dark slate headings
with a teal accent rule under the title, generous spacing, tables with a shaded
header row and light horizontal rules, blockquotes as tinted callout boxes,
images scaled to the text width with italic captions, page numbers in the
footer. Supports: # .. ####, paragraphs, **bold**, *italic*, `code`,
[links](url), -/* bullets and 1. numbers (two levels), | tables |, ![cap](img),
> callouts, ``` code blocks, and --- (page break when alone between sections).
"""

from __future__ import annotations

import os
import re
from datetime import date
from pathlib import Path

from docx import Document

import site_conf
from docx.enum.section import WD_ORIENT  # noqa: F401
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

INK = RGBColor(0x1F, 0x29, 0x37)      # body text
HEAD = RGBColor(0x0F, 0x2A, 0x3F)     # headings
ACCENT = "0E7C7B"                     # teal rule / callout bar
MUTED = RGBColor(0x5B, 0x67, 0x75)
TABLE_HEAD_FILL = "E6EEF2"
CALLOUT_FILL = "EEF6F6"
BODY_FONT = "Calibri"
HEAD_FONT = "Calibri"
MONO = "Liberation Mono"


# ------------------------------------------------------------------ low-level helpers

def _shade(cell_or_par, fill):
    pr = cell_or_par._tc.get_or_add_tcPr() if hasattr(cell_or_par, "_tc") else cell_or_par._p.get_or_add_pPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), fill)
    pr.append(shd)


def _border(par, side="bottom", color=ACCENT, size=12, space=4):
    ppr = par._p.get_or_add_pPr()
    bdr = ppr.find(qn("w:pBdr"))
    if bdr is None:
        bdr = OxmlElement("w:pBdr")
        ppr.append(bdr)
    el = OxmlElement(f"w:{side}")
    el.set(qn("w:val"), "single")
    el.set(qn("w:sz"), str(size))
    el.set(qn("w:space"), str(space))
    el.set(qn("w:color"), color)
    bdr.append(el)


def _table_borders(table):
    tbl = table._tbl
    pr = tbl.tblPr
    borders = OxmlElement("w:tblBorders")
    for side in ("top", "bottom", "insideH"):
        el = OxmlElement(f"w:{side}")
        el.set(qn("w:val"), "single")
        el.set(qn("w:sz"), "4")
        el.set(qn("w:color"), "C9D3DB")
        borders.append(el)
    for side in ("left", "right", "insideV"):
        el = OxmlElement(f"w:{side}")
        el.set(qn("w:val"), "nil")
        borders.append(el)
    pr.append(borders)


def _page_number(par):
    run = par.add_run()
    for kind, text in (("begin", None), (None, "PAGE"), ("end", None)):
        if kind:
            fc = OxmlElement("w:fldChar")
            fc.set(qn("w:fldCharType"), kind)
            run._r.append(fc)
        else:
            it = OxmlElement("w:instrText")
            it.set(qn("xml:space"), "preserve")
            it.text = text
            run._r.append(it)


def _hyperlink(par, url, text):
    part = par.part
    r_id = part.relate_to(url, "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink",
                          is_external=True)
    link = OxmlElement("w:hyperlink")
    link.set(qn("r:id"), r_id)
    r = OxmlElement("w:r")
    rpr = OxmlElement("w:rPr")
    color = OxmlElement("w:color")
    color.set(qn("w:val"), ACCENT)
    u = OxmlElement("w:u")
    u.set(qn("w:val"), "single")
    rpr.append(color)
    rpr.append(u)
    r.append(rpr)
    t = OxmlElement("w:t")
    t.text = text
    t.set(qn("xml:space"), "preserve")
    r.append(t)
    link.append(r)
    par._p.append(link)


# ------------------------------------------------------------------ styles

def _setup(doc: Document):
    sec = doc.sections[0]
    sec.page_width, sec.page_height = Cm(21.59), Cm(27.94)      # US Letter
    sec.left_margin = sec.right_margin = Cm(2.3)
    sec.top_margin, sec.bottom_margin = Cm(2.2), Cm(2.0)

    st = doc.styles
    normal = st["Normal"]
    normal.font.name = BODY_FONT
    normal.element.rPr.rFonts.set(qn("w:eastAsia"), BODY_FONT)
    normal.font.size = Pt(11)
    normal.font.color.rgb = INK
    pf = normal.paragraph_format
    pf.space_after = Pt(7)
    pf.line_spacing = 1.18

    for lvl, size, before, after in ((1, 16, 18, 6), (2, 13, 14, 4), (3, 11.5, 10, 3), (4, 11, 8, 2)):
        h = st[f"Heading {lvl}"]
        h.font.name = HEAD_FONT
        h.font.size = Pt(size)
        h.font.bold = True
        h.font.italic = False
        h.font.color.rgb = HEAD if lvl < 4 else MUTED
        h.paragraph_format.space_before = Pt(before)
        h.paragraph_format.space_after = Pt(after)
        h.paragraph_format.keep_with_next = True
        rpr = h.element.get_or_add_rPr()
        fonts = rpr.find(qn("w:rFonts"))
        if fonts is not None:
            for k in ("w:asciiTheme", "w:hAnsiTheme", "w:eastAsiaTheme", "w:cstheme"):
                fonts.attrib.pop(qn(k), None)

    title = st["Title"]
    title.font.name = HEAD_FONT
    title.font.size = Pt(26)
    title.font.bold = True
    title.font.color.rgb = HEAD
    title.paragraph_format.space_after = Pt(2)
    tpr = title.element.get_or_add_pPr()
    for b in tpr.findall(qn("w:pBdr")):
        tpr.remove(b)

    for name in ("List Bullet", "List Bullet 2", "List Number", "List Number 2"):
        st[name].font.name = BODY_FONT
        st[name].paragraph_format.space_after = Pt(3)

    foot = sec.footer.paragraphs[0]
    foot.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    foot.style.font.size = Pt(9)
    _page_number(foot)


# ------------------------------------------------------------------ inline markdown

_INLINE = re.compile(r"(\*\*[^*]+\*\*|__[^_]+__|\*[^*\s][^*]*\*|_[^_\s][^_]*_|`[^`]+`|\[[^\]]+\]\([^)\s]+\))")


def _inline(par, text, bold=False, size=None, color=None):
    for piece in _INLINE.split(text):
        if not piece:
            continue
        if piece.startswith(("**", "__")) and len(piece) > 4:
            r = par.add_run(piece[2:-2])
            r.bold = True
        elif piece.startswith("`"):
            r = par.add_run(piece[1:-1])
            r.font.name = MONO
            r.font.size = Pt(9.5)
        elif piece.startswith("[") and "](" in piece:
            label, url = piece[1:].split("](", 1)
            _hyperlink(par, url[:-1], label)
            continue
        elif piece[0] in "*_" and piece[-1] == piece[0] and len(piece) > 2:
            r = par.add_run(piece[1:-1])
            r.italic = True
        else:
            r = par.add_run(piece)
        if bold:
            r.bold = True
        if size:
            r.font.size = Pt(size)
        if color is not None:
            r.font.color.rgb = color


# ------------------------------------------------------------------ blocks

def _table(doc, rows):
    cells = [[c.strip() for c in r.strip().strip("|").split("|")] for r in rows]
    cells = [r for r in cells if not all(re.fullmatch(r":?-{2,}:?", c) for c in r)]
    if not cells:
        return
    ncol = max(len(r) for r in cells)
    t = doc.add_table(rows=len(cells), cols=ncol)
    t.alignment = WD_TABLE_ALIGNMENT.CENTER
    _table_borders(t)
    numeric = re.compile(r"^[\s$€£%()+\-.,0-9]+$")
    # a column is numeric when all its body cells are; its header aligns with it
    num_col = [all(numeric.match((r[j] if j < len(r) else "") or "x") for r in cells[1:]) and len(cells) > 1
               for j in range(ncol)]
    for i, row in enumerate(cells):
        for j in range(ncol):
            text = row[j] if j < len(row) else ""
            cell = t.cell(i, j)
            p = cell.paragraphs[0]
            p.paragraph_format.space_after = Pt(2)
            p.paragraph_format.space_before = Pt(2)
            if num_col[j]:
                p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
            _inline(p, text, bold=(i == 0), size=10)
            if i == 0:
                _shade(cell, TABLE_HEAD_FILL)
    doc.add_paragraph().paragraph_format.space_after = Pt(2)


def _image(doc, alt, src, max_width_cm=14.5):
    p = Path(os.path.expanduser(src))
    if not p.is_file():
        para = doc.add_paragraph()
        _inline(para, f"[missing image: {src}]", color=MUTED)
        return
    para = doc.add_paragraph()
    para.alignment = WD_ALIGN_PARAGRAPH.CENTER
    para.add_run().add_picture(str(p), width=Cm(max_width_cm))
    para.paragraph_format.keep_with_next = bool(alt)
    if alt:
        cap = doc.add_paragraph()
        cap.alignment = WD_ALIGN_PARAGRAPH.CENTER
        r = cap.add_run(alt)
        r.italic = True
        r.font.size = Pt(9.5)
        r.font.color.rgb = MUTED


def _callout(doc, lines):
    p = doc.add_paragraph()
    _shade(p, CALLOUT_FILL)
    _border(p, "left", ACCENT, size=24, space=8)
    p.paragraph_format.left_indent = Cm(0.3)
    p.paragraph_format.space_before = Pt(4)
    p.paragraph_format.space_after = Pt(10)
    _inline(p, " ".join(l.strip() for l in lines))


def _code(doc, lines):
    p = doc.add_paragraph()
    _shade(p, "F4F6F8")
    p.paragraph_format.space_after = Pt(8)
    for i, line in enumerate(lines):
        r = p.add_run(line)
        r.font.name = MONO
        r.font.size = Pt(9)
        if i < len(lines) - 1:
            r.add_break()


def render(md: str, out: Path, title: str, subtitle: str | None = None) -> Path:
    doc = Document()
    _setup(doc)
    lines = md.replace("\r\n", "\n").split("\n")

    # title block: the first "# " line is the title if present
    if lines and lines[0].startswith("# "):
        title = lines.pop(0)[2:].strip()
        while lines and not lines[0].strip():
            lines.pop(0)
        if lines and lines[0].startswith("*") and lines[0].endswith("*") and len(lines[0]) < 200:
            subtitle = lines.pop(0).strip("*_ ")
    tp = doc.add_paragraph(style="Title")
    _inline(tp, title)
    sub = doc.add_paragraph()
    _inline(sub, subtitle or date.today().strftime("%B %-d, %Y"), color=MUTED, size=11)
    _border(sub, "bottom", ACCENT, size=12, space=6)
    sub.paragraph_format.space_after = Pt(14)

    i = 0
    para_buf: list[str] = []

    def flush():
        if para_buf:
            p = doc.add_paragraph()
            # keep line breaks in sign-offs and address blocks ("Best,\nMerlin"); join prose lines
            if len(para_buf) > 1 and any(len(x.strip()) < 50 for x in para_buf[:-1]):
                for k, x in enumerate(para_buf):
                    _inline(p, x.strip())
                    if k < len(para_buf) - 1:
                        p.add_run().add_break()
            else:
                _inline(p, " ".join(x.strip() for x in para_buf))
            para_buf.clear()

    while i < len(lines):
        line = lines[i]
        s = line.strip()
        if not s:
            flush()
            i += 1
            continue
        if s.startswith("```"):
            flush()
            j = i + 1
            while j < len(lines) and not lines[j].strip().startswith("```"):
                j += 1
            _code(doc, lines[i + 1:j])
            i = j + 1
            continue
        m = re.match(r"^(#{1,4})\s+(.*)", s)
        if m:
            flush()
            lvl = min(len(m.group(1)), 4)
            h = doc.add_heading(level=lvl)
            _inline(h, m.group(2).strip("# "))
            i += 1
            continue
        if re.fullmatch(r"-{3,}|\*{3,}|_{3,}", s):
            flush()
            doc.add_paragraph().add_run().add_break(WD_BREAK.PAGE)
            i += 1
            continue
        if s.startswith("|"):
            flush()
            j = i
            while j < len(lines) and lines[j].strip().startswith("|"):
                j += 1
            _table(doc, lines[i:j])
            i = j
            continue
        m = re.fullmatch(r"!\[([^\]]*)\]\(([^)\s]+)\)", s)
        if m:
            flush()
            _image(doc, m.group(1), m.group(2))
            i += 1
            continue
        if s.startswith(">"):
            flush()
            j = i
            while j < len(lines) and lines[j].strip().startswith(">"):
                j += 1
            _callout(doc, [l.strip()[1:] for l in lines[i:j]])
            i = j
            continue
        m = re.match(r"^(\s*)([-*+]|\d+[.)])\s+(.*)", line)
        if m:
            flush()
            indent = len(m.group(1).replace("\t", "    "))
            numbered = m.group(2)[0].isdigit()
            style = ("List Number" if numbered else "List Bullet") + (" 2" if indent >= 2 else "")
            p = doc.add_paragraph(style=style)
            _inline(p, m.group(3))
            i += 1
            continue
        para_buf.append(line)
        i += 1
    flush()

    doc.core_properties.title = title
    doc.core_properties.author = str(site_conf.get("owner"))
    out.parent.mkdir(parents=True, exist_ok=True)
    doc.save(out)
    return out
