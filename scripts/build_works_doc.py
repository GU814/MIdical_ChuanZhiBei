# -*- coding: utf-8 -*-
"""将作品介绍文档.md 构建为带内嵌图片的 .docx（A4，中文排版）。"""
import os
import re
import sys

from docx import Document
from docx.enum.section import WD_SECTION
from docx.enum.table import WD_ALIGN_VERTICAL, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_LINE_SPACING
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOCS = os.path.join(BASE, "docs")
MD_PATH = os.path.join(DOCS, "作品介绍文档.md")
OUT_PATH = os.path.join(BASE, "知况——智能医疗问诊小程序 作品介绍文档.docx")

PRIMARY = RGBColor(0x2A, 0x5D, 0x7C)      # 墨蓝
DARK = RGBColor(0x2B, 0x27, 0x23)         # 暖墨
MUTED = RGBColor(0x6B, 0x62, 0x59)        # 灰褐
ACCENT = RGBColor(0x4E, 0x8C, 0x8A)       # 青

SANS = "微软雅黑"
SERIF = "宋体"


def set_run_font(run, name, size=None, bold=None, color=None, italic=None):
    run.font.name = name
    rpr = run._element.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        rfonts = OxmlElement("w:rFonts")
        rpr.append(rfonts)
    rfonts.set(qn("w:eastAsia"), name)
    rfonts.set(qn("w:ascii"), name)
    rfonts.set(qn("w:hAnsi"), name)
    if size is not None:
        run.font.size = Pt(size)
    if bold is not None:
        run.bold = bold
    if italic is not None:
        run.italic = italic
    if color is not None:
        run.font.color.rgb = color


def shade(el, hex_fill):
    """给段落或单元格加底纹。"""
    pr = el._element.get_or_add_tcPr() if hasattr(el._element, "get_or_add_tcPr") else el._element.get_or_add_pPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), hex_fill)
    pr.append(shd)


def para_border(p, edge="bottom", color="2A5D7C", sz=6, space=4):
    ppr = p._element.get_or_add_pPr()
    pbdr = ppr.find(qn("w:pBdr"))
    if pbdr is None:
        pbdr = OxmlElement("w:pBdr")
        ppr.append(pbdr)
    el = OxmlElement(f"w:{edge}")
    el.set(qn("w:val"), "single")
    el.set(qn("w:sz"), str(sz))
    el.set(qn("w:space"), str(space))
    el.set(qn("w:color"), color)
    pbdr.append(el)


def add_field(paragraph, instr):
    r = paragraph.add_run()
    fld_begin = OxmlElement("w:fldChar")
    fld_begin.set(qn("w:fldCharType"), "begin")
    r._element.append(fld_begin)
    r2 = paragraph.add_run()
    it = OxmlElement("w:instrText")
    it.set(qn("xml:space"), "preserve")
    it.text = instr
    r2._element.append(it)
    r3 = paragraph.add_run()
    fld_sep = OxmlElement("w:fldChar")
    fld_sep.set(qn("w:fldCharType"), "separate")
    r3._element.append(fld_sep)
    r4 = paragraph.add_run("1")
    r5 = paragraph.add_run()
    fld_end = OxmlElement("w:fldChar")
    fld_end.set(qn("w:fldCharType"), "end")
    r5._element.append(fld_end)
    for run in (r4,):
        set_run_font(run, SANS, 8.5, color=MUTED)


INLINE_RE = re.compile(r"(\*\*.+?\*\*|`[^`]+`)")


def add_inline(paragraph, text, size=10.5, color=DARK, base_font=SERIF, bold=False):
    """处理 **加粗** 与 `代码`。"""
    for piece in INLINE_RE.split(text):
        if not piece:
            continue
        if piece.startswith("**") and piece.endswith("**") and len(piece) > 4:
            run = paragraph.add_run(piece[2:-2])
            set_run_font(run, SANS, size, bold=True, color=color)
        elif piece.startswith("`") and piece.endswith("`") and len(piece) > 2:
            run = paragraph.add_run(piece[1:-1])
            set_run_font(run, "Consolas", size - 0.7, color=RGBColor(0x8A, 0x4F, 0x2D))
        else:
            run = paragraph.add_run(piece)
            set_run_font(run, base_font, size, bold=bold or None, color=color)


def body_para(doc, text, indent=True, size=10.5, color=DARK, space_after=6):
    p = doc.add_paragraph()
    pf = p.paragraph_format
    pf.line_spacing = 1.6
    pf.space_after = Pt(space_after)
    pf.space_before = Pt(0)
    if indent:
        pf.first_line_indent = Cm(0.74)
    add_inline(p, text, size=size, color=color)
    return p


def heading(doc, text, level):
    p = doc.add_paragraph()
    pf = p.paragraph_format
    pf.keep_with_next = True
    if level == 2:
        pf.space_before = Pt(18)
        pf.space_after = Pt(8)
        pf.line_spacing = 1.3
        add_inline(p, text, size=15, color=PRIMARY, base_font=SANS, bold=True)
        para_border(p, "bottom", "D9D2C6", 6, 4)
    else:
        pf.space_before = Pt(12)
        pf.space_after = Pt(5)
        pf.line_spacing = 1.3
        add_inline(p, text, size=12, color=DARK, base_font=SANS, bold=True)
    return p


def quote_para(doc, text):
    p = doc.add_paragraph()
    pf = p.paragraph_format
    pf.left_indent = Cm(0.5)
    pf.line_spacing = 1.5
    pf.space_before = Pt(2)
    pf.space_after = Pt(8)
    pf.keep_together = True
    para_border(p, "left", "C9B79C", 12, 6)
    add_inline(p, text, size=9.5, color=MUTED)
    return p


def set_cell_borders(cell, color="DCD5C9"):
    tcPr = cell._element.get_or_add_tcPr()
    borders = OxmlElement("w:tcBorders")
    for edge in ("top", "left", "bottom", "right"):
        el = OxmlElement(f"w:{edge}")
        el.set(qn("w:val"), "single")
        el.set(qn("w:sz"), "4")
        el.set(qn("w:space"), "0")
        el.set(qn("w:color"), color)
        borders.append(el)
    tcPr.append(borders)


def add_table(doc, rows):
    header, body = rows[0], rows[1:]
    ncol = len(header)
    table = doc.add_table(rows=len(rows), cols=ncol)
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    table.autofit = True
    # 列宽：首列窄一点，其余均分
    usable = 16.2
    if ncol == 2:
        widths = [4.2, usable - 4.2]
    else:
        widths = [usable / ncol] * ncol

    for ci, txt in enumerate(header):
        cell = table.cell(0, ci)
        cell.width = Cm(widths[ci])
        cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
        p = cell.paragraphs[0]
        p.paragraph_format.space_before = Pt(3)
        p.paragraph_format.space_after = Pt(3)
        p.paragraph_format.line_spacing = 1.25
        add_inline(p, txt, size=9.5, color=RGBColor(0xFF, 0xFF, 0xFF), base_font=SANS, bold=True)
        shade(cell, "2A5D7C")
        set_cell_borders(cell, "2A5D7C")

    for ri, row in enumerate(body, start=1):
        for ci in range(ncol):
            cell = table.cell(ri, ci)
            cell.width = Cm(widths[min(ci, len(widths) - 1)])
            cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
            p = cell.paragraphs[0]
            p.paragraph_format.space_before = Pt(3)
            p.paragraph_format.space_after = Pt(3)
            p.paragraph_format.line_spacing = 1.3
            txt = row[ci] if ci < len(row) else ""
            add_inline(p, txt, size=9.5, base_font=SANS)
            if ri % 2 == 0:
                shade(cell, "F7F4EF")
            set_cell_borders(cell)

    # 表格后留白
    tail = doc.add_paragraph()
    tail.paragraph_format.space_after = Pt(2)
    tail.paragraph_format.line_spacing = 0.6
    return table


def add_image(doc, rel_path, alt):
    abs_path = os.path.join(DOCS, rel_path.replace("/", os.sep))
    if not os.path.exists(abs_path):
        print(f"[WARN] 图片缺失: {abs_path}")
        return
    from PIL import Image

    w, h = Image.open(abs_path).size
    ratio = w / h

    # 超长图（如整页长截图）分两栏排版，避免被压得过窄而看不清文字
    if ratio < 0.36:
        add_split_image(doc, abs_path)
        return

    max_h = 21.0
    width_cm = 8.8
    if width_cm / ratio > max_h:
        width_cm = max_h * ratio
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.paragraph_format.space_before = Pt(6)
    p.paragraph_format.space_after = Pt(4)
    p.paragraph_format.keep_with_next = True
    run = p.add_run()
    run.add_picture(abs_path, width=Cm(width_cm))
    # 细边框
    ppr = p._element.get_or_add_pPr()
    pbdr = OxmlElement("w:pBdr")
    for edge, c in (("top", "ECE6DA"), ("left", "ECE6DA"), ("bottom", "ECE6DA"), ("right", "ECE6DA")):
        el = OxmlElement(f"w:{edge}")
        el.set(qn("w:val"), "single")
        el.set(qn("w:sz"), "4")
        el.set(qn("w:space"), "6")
        el.set(qn("w:color"), c)
        pbdr.append(el)
    ppr.append(pbdr)


def _find_split_row(img):
    """在图片中部附近找一条空白行作为切分点，避免切断文字。"""
    gray = img.convert("L")
    w, h = gray.size
    import statistics

    lo, hi = int(h * 0.42), int(h * 0.58)
    best_y, best_score = h // 2, 1e9
    for y in range(lo, hi, 2):
        row = [gray.getpixel((x, y)) for x in range(0, w, 6)]
        var = statistics.pstdev(row)
        # 空白行优先，同时尽量靠近中线，保证上下两栏高度接近
        score = var * 2 + abs(y - h / 2) / h * 40
        if score < best_score:
            best_score, best_y = score, y
    return best_y


def add_split_image(doc, abs_path):
    """长图在中部空白处切成上下两半，左右分栏插入。"""
    from PIL import Image

    img = Image.open(abs_path)
    w, h = img.size
    cut = _find_split_row(img)
    tmp_dir = os.path.join(DOCS, "images", "作品介绍", "_split")
    os.makedirs(tmp_dir, exist_ok=True)
    stem = os.path.splitext(os.path.basename(abs_path))[0]
    parts = []
    for idx, box in enumerate(((0, 0, w, cut), (0, cut, w, h)), start=1):
        part = img.crop(box)
        out = os.path.join(tmp_dir, f"{stem}-part{idx}.png")
        part.save(out)
        parts.append((out, part.size))

    col_w = 7.6
    table = doc.add_table(rows=1, cols=2)
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    for ci, (path, (pw, ph)) in enumerate(parts):
        cell = table.cell(0, ci)
        cell.width = Cm(col_w + 0.6)
        p = cell.paragraphs[0]
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p.paragraph_format.space_before = Pt(4)
        p.paragraph_format.space_after = Pt(2)
        run = p.add_run()
        width = col_w
        if width / (pw / ph) > 19.5:
            width = 19.5 * (pw / ph)
        run.add_picture(path, width=Cm(width))
    print(f"[INFO] 长图分栏: {os.path.basename(abs_path)} cut@{cut}/{h}")


# ---------------- 解析 markdown ----------------
def parse_md(path):
    with open(path, encoding="utf-8") as f:
        lines = f.read().splitlines()

    blocks = []
    i = 0
    while i < len(lines):
        line = lines[i]
        s = line.strip()
        if not s:
            i += 1
            continue
        if s.startswith("|"):
            table_rows = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                raw = lines[i].strip()
                if not re.fullmatch(r"\|[\s:\-|]+\|", raw):
                    cells = [c.strip() for c in raw.strip("|").split("|")]
                    table_rows.append(cells)
                i += 1
            blocks.append(("table", table_rows))
            continue
        m = re.match(r"^(#{1,4})\s+(.*)$", s)
        if m:
            blocks.append((f"h{len(m.group(1))}", m.group(2).strip()))
            i += 1
            continue
        m = re.match(r"^!\[(.*?)\]\((.*?)\)$", s)
        if m:
            blocks.append(("img", (m.group(2), m.group(1))))
            i += 1
            continue
        if s.startswith(">"):
            quote_lines = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                quote_lines.append(lines[i].strip().lstrip(">").strip())
                i += 1
            blocks.append(("quote", " ".join(x for x in quote_lines if x)))
            continue
        if re.fullmatch(r"-{3,}", s):
            blocks.append(("hr", ""))
            i += 1
            continue
        m = re.match(r"^[-*]\s+(.*)$", s)
        if m:
            blocks.append(("bullet", m.group(1)))
            i += 1
            continue
        m = re.match(r"^(\d+)\.\s+(.*)$", s)
        if m:
            blocks.append(("num", (m.group(1), m.group(2))))
            i += 1
            continue
        blocks.append(("p", s))
        i += 1
    return blocks


def build():
    doc = Document()

    # 默认样式
    style = doc.styles["Normal"]
    style.font.name = SERIF
    style.font.size = Pt(10.5)
    style.element.rPr.rFonts.set(qn("w:eastAsia"), SERIF)

    sec = doc.sections[0]
    sec.page_height = Cm(29.7)
    sec.page_width = Cm(21.0)
    sec.top_margin = Cm(2.2)
    sec.bottom_margin = Cm(2.0)
    sec.left_margin = Cm(2.4)
    sec.right_margin = Cm(2.4)

    # 页脚：文档名 + 页码
    footer_p = sec.footer.paragraphs[0]
    footer_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r = footer_p.add_run("知况——智能医疗问诊小程序 · 作品介绍文档　　")
    set_run_font(r, SANS, 8.5, color=MUTED)
    add_field(footer_p, " PAGE ")

    # ---------------- 封面 ----------------
    for _ in range(2):
        doc.add_paragraph()

    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.paragraph_format.space_after = Pt(30)
    r = p.add_run("第 九 届 传 智 杯  ·  A I  小 程 序 赛 道")
    set_run_font(r, SANS, 10.5, color=MUTED)

    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.paragraph_format.space_after = Pt(6)
    r = p.add_run("知况")
    set_run_font(r, SANS, 44, bold=True, color=PRIMARY)

    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.paragraph_format.space_after = Pt(28)
    r = p.add_run("智能医疗问诊小程序")
    set_run_font(r, SANS, 20, color=DARK)

    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.paragraph_format.space_after = Pt(4)
    r = p.add_run("作 品 介 绍 文 档")
    set_run_font(r, SANS, 22, bold=True, color=DARK)

    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.paragraph_format.space_after = Pt(60)
    para_border(p, "bottom", "2A5D7C", 10, 10)
    r = p.add_run("")
    set_run_font(r, SANS, 6)

    info = [
        ("作品名称", "知况 —— 智能医疗问诊小程序（后端服务名 medical_bot）"),
        ("参赛赛道", "AI 小程序赛道"),
        ("交付形态", "本地可运行完整源码包 + 微信小程序端"),
        ("技术构成", "Taro 4 小程序 + FastAPI 后端 + Ollama 本地大模型 + ChromaDB 知识库"),
        ("文档版本", "V1.0"),
    ]
    t = doc.add_table(rows=len(info), cols=2)
    t.alignment = WD_TABLE_ALIGNMENT.CENTER
    for ri, (k, v) in enumerate(info):
        c0, c1 = t.cell(ri, 0), t.cell(ri, 1)
        c0.width = Cm(3.4)
        c1.width = Cm(11.0)
        for c in (c0, c1):
            c.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
        p0 = c0.paragraphs[0]
        p0.paragraph_format.space_after = Pt(5)
        r0 = p0.add_run(k)
        set_run_font(r0, SANS, 10, color=MUTED)
        p1 = c1.paragraphs[0]
        p1.paragraph_format.space_after = Pt(5)
        r1 = p1.add_run(v)
        set_run_font(r1, SANS, 10, color=DARK)

    for _ in range(4):
        doc.add_paragraph()
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r = p.add_run("2026 年 11 月")
    set_run_font(r, SANS, 11, color=MUTED)

    doc.add_page_break()

    # ---------------- 正文 ----------------
    blocks = parse_md(MD_PATH)
    # 跳过开头的 H1 与引言 blockquote（封面已表达）
    started = False
    for kind, payload in blocks:
        if kind == "h1" and not started:
            continue
        if kind == "quote" and not started:
            continue
        if kind == "hr":
            continue
        if kind == "h2":
            started = True
            heading(doc, payload, 2)
        elif kind == "h3":
            heading(doc, payload, 3)
        elif kind == "p":
            # 图片说明行（"**图 1 · 首页**：..."）单独排版
            if re.match(r"^\*\*图\s*\d+", payload):
                p = doc.add_paragraph()
                pf = p.paragraph_format
                pf.space_before = Pt(2)
                pf.space_after = Pt(12)
                pf.line_spacing = 1.45
                pf.left_indent = Cm(0.2)
                add_inline(p, payload, size=9, color=MUTED, base_font=SANS)
            elif payload.startswith("*") and payload.endswith("*") and not payload.startswith("**"):
                p = doc.add_paragraph()
                p.paragraph_format.space_before = Pt(10)
                r = p.add_run(payload.strip("*"))
                set_run_font(r, SANS, 9, color=MUTED, italic=True)
            else:
                body_para(doc, payload)
        elif kind == "bullet":
            p = doc.add_paragraph()
            pf = p.paragraph_format
            pf.left_indent = Cm(0.9)
            pf.first_line_indent = Cm(-0.4)
            pf.line_spacing = 1.55
            pf.space_after = Pt(3)
            r = p.add_run("· ")
            set_run_font(r, SERIF, 10.5, bold=True, color=PRIMARY)
            add_inline(p, payload, size=10.5)
        elif kind == "num":
            n, text = payload
            p = doc.add_paragraph()
            pf = p.paragraph_format
            pf.left_indent = Cm(1.0)
            pf.first_line_indent = Cm(-0.5)
            pf.line_spacing = 1.55
            pf.space_after = Pt(4)
            r = p.add_run(f"{n}. ")
            set_run_font(r, SANS, 10, bold=True, color=PRIMARY)
            add_inline(p, text, size=10.5)
        elif kind == "table":
            add_table(doc, payload)
        elif kind == "img":
            rel, alt = payload
            add_image(doc, rel, alt)
        elif kind == "quote":
            quote_para(doc, payload)

    doc.save(OUT_PATH)
    print("SAVED:", OUT_PATH)


if __name__ == "__main__":
    build()
