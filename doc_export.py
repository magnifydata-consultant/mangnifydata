"""
doc_export.py: the PDF and Word EXPORTS of a stored lifecycle document.

PURE COMPUTATION: bytes in memory from the structured master (doc_model.py) -- no database, no network, no
browser, no HTML-to-PDF converter. Like doc_render.py these are VIEWS of the one stored document, so HTML, Markdown,
PDF and Word always say the same thing (statement text, numbers and labels come from doc_render's own helpers).

Both formats are laid out as real documents:
  cover          document id, title, phase, the control block, the approval state ("Draft, not approved" until an
                 approval record exists) and what the eight labels mean
  contents       the numbered sections in workbench order (the titles carry the workbench numbering)
  sections       each statement with its label in the brand colours and its evidence references [E-n]; tables with
                 a header row that repeats on every page; questions as a register; Enterprise documents as a boxed
                 locked preview; Enterprise-only sections as writes them (purpose + "Not assessed")
  appendix       every fact used: reference, value and unit, source with run / rules version / record, time,
                 formula, limitations -- one row per distinct fact, referenced from the statements
  every page     document id, version, page X of Y, evidence hash

  render_pdf(doc) reportlab (already a base library); fonts embedded: DejaVu Sans when the system has it,
                    else Bitstream Vera (ships with reportlab); a character the font lacks becomes "?" (never a box).
  render_docx(doc)  python-docx (requirements-added.txt, MIT); Word's own Title / Heading / List Bullet / Table Grid
                    styles, so the file stays editable; PAGE and NUMPAGES fields in the footer.
"""
from __future__ import annotations

import io
import json
import os
import re
from dataclasses import asdict
from typing import Any, Dict, List, Tuple

import doc_model as dm
import doc_render as R

LABEL_COLOURS = {  # (text, background) -- the app's tokens (ui/templates/base.html), as in the reading view
    "Observed": ("#287A52", "#E8F4EC"), "Customer-confirmed": ("#287A52", "#E8F4EC"),
    "Measured": ("#167C78", "#E4F2F0"),
    "Derived": ("#53636B", "#F0F2F3"), "Recommendation": ("#53636B", "#F0F2F3"),
    "Assumption": ("#9A6500", "#FFF4D8"), "Decision required": ("#9A6500", "#FFF4D8"),
    "Not assessed": ("#74828A", "#FFFFFF"),
}
LABEL_MEANING = [   # plain words for a non-technical reader
    ("Observed", "Read directly from the database, as it is."),
    ("Measured", "Counted by MagnifyData when it measured the data; the appendix says when."),
    ("Customer-confirmed", "Confirmed by a person on your side."),
    ("Derived", "Worked out from other figures; the appendix says how."),
    ("Assumption", "Taken as true until someone confirms it."),
    ("Recommendation", "Suggested from the evidence; a person decides."),
    ("Decision required", "A question for you; the questions are listed at the end."),
    ("Not assessed", "Not covered yet, or not available in this version."),
]
ACCENT, TEXT, MUTED, BORDER, SOFT = "#167C78", "#182329", "#74828A", "#DCE1E4", "#E4F2F0"
APPENDIX_TITLE = R.APPENDIX_TITLE   # "Where each statement comes from"
CONTENTS_TITLE = "Contents"
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


# ------------------------------------------------------------------ shared: the evidence index and the cells

evidence_index = R.evidence_index   # one index for all four formats


def _claims_in_order(doc: dm.Document):
    for s in doc.sections:
        for b in s.blocks:
            for c in b.claims:
                yield s, b, c


def _clean(v: Any) -> str:
    return _CTRL.sub("", R.number(v) if not isinstance(v, str) else v)


def _control_rows(doc: dm.Document) -> List[Tuple[str, str]]:
    return [("Document", f"{doc.document_id} {doc.title}"), ("Phase", doc.phase), ("Version", doc.version),
            ("Status", doc.status), ("Readiness", doc.readiness), ("Owner", doc.owner_role),
            ("Approver", doc.approver_role), ("Evidence cut-off", R.human_time(doc.source_cutoff_at)),
            ("Evidence hash", doc.fact_store_version), ("Template", doc.template_version),
            ("Related documents", ", ".join(doc.related_documents) or "none")]


def _confirm_rows(items: List[Dict[str, Any]], doc: dm.Document) -> List[List[Any]]:
    return [[it.get("question_id"), it.get("question"), it.get("why") or "", it.get("owner_role") or "",
             R.section_names(doc, it.get("affects")), R.answer_line(it)] for it in items]


CONFIRM_HEAD = ["Id", "Question", "Why it matters", "Who answers", "Affects", "Answer"]  # + the answer
APPENDIX_HEAD = R.APPENDIX_HEAD


_appendix_rows = R.appendix_rows   # plain source, human date, technical reference last


def weights(head: List[str], rows: List[List[Any]]) -> List[float]:
    """Column widths in proportion to what the column usually holds (90th percentile of the first 300 rows, at least
    the header's longest word, at most 36 characters) -- so one long value does not squeeze every other column."""
    out = []
    for i, h in enumerate(head):
        lens = sorted(len(_clean(r[i])) for r in rows[:300] if i < len(r)) or [0]
        usual = lens[min(len(lens) - 1, int(len(lens) * 0.9))]
        word = max(len(x) for x in str(h).split() or [""])
        out.append(min(max(usual, word, 6), 36) + 3)   # short id columns no longer break mid-id
    return out


def _footer_text(doc: dm.Document) -> str:
    return f"{doc.document_id} version {doc.version}  |  Evidence hash {doc.fact_store_version}"


def file_name(doc: dm.Document, ext: str) -> str:
    return f"{doc.document_id}_v{doc.version}.{ext}"


# ------------------------------------------------------------------ PDF (reportlab)

FONT_CANDIDATES = [  # (regular, bold) -- first pair found wins; Vera ships with reportlab, so one always exists
    ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    ("/usr/share/fonts/dejavu/DejaVuSans.ttf", "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf"),
]
_FONT: Dict[str, Any] = {}


def _pdf_font():
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    import reportlab
    pairs = list(FONT_CANDIDATES)
    rl = os.path.join(os.path.dirname(reportlab.__file__), "fonts")
    pairs.append((os.path.join(rl, "Vera.ttf"), os.path.join(rl, "VeraBd.ttf")))
    for reg, bold in pairs:
        if os.path.exists(reg) and os.path.exists(bold):
            if _FONT.get("path") != reg:
                name = "MDDoc-" + os.path.splitext(os.path.basename(reg))[0]
                pdfmetrics.registerFont(TTFont(name, reg))
                pdfmetrics.registerFont(TTFont(name + "-B", bold))
                pdfmetrics.registerFontFamily(name, normal=name, bold=name + "-B", italic=name, boldItalic=name + "-B")
                face = pdfmetrics.getFont(name).face
                _FONT.update(path=reg, name=name, glyphs=set(face.charToGlyph.keys()))
            return _FONT["name"], _FONT["glyphs"]
    raise RuntimeError("No font for the PDF export.")  # unreachable: reportlab ships Vera


def render_pdf(doc: dm.Document) -> bytes:
    from xml.sax.saxutils import escape
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.pdfgen import canvas as rl_canvas
    from reportlab.platypus import (BaseDocTemplate, CondPageBreak, Frame, KeepTogether, LongTable, NextPageTemplate, PageBreak,
                                    PageTemplate, Paragraph, Spacer, Table, TableStyle)
    from reportlab.platypus.tableofcontents import TableOfContents

    font, glyphs = _pdf_font()
    bold = font + "-B"

    def plain(v: Any) -> str:  # text the font can draw ("?" for a character it lacks, never a black box)
        return "".join(ch if (ord(ch) in glyphs or ch == "\n") else "?" for ch in _clean(v))

    def t(v: Any) -> str:  # the same, escaped for a Paragraph
        return escape(plain(v)).replace("\n", "<br/>")

    st = {
        "body": ParagraphStyle("body", fontName=font, fontSize=9.5, leading=13.5, textColor=colors.HexColor(TEXT)),
        "lead": ParagraphStyle("lead", fontName=font, fontSize=11, leading=15.5, textColor=colors.HexColor(TEXT),
                               spaceAfter=5),
        "bullet": ParagraphStyle("bullet", fontName=font, fontSize=9.5, leading=13.5, leftIndent=12, bulletIndent=2,
                                 spaceAfter=4, textColor=colors.HexColor(TEXT)),
        "h1": ParagraphStyle("h1", fontName=bold, fontSize=14, leading=18, spaceBefore=12, spaceAfter=6,
                             textColor=colors.HexColor(TEXT)),
        "cell": ParagraphStyle("cell", fontName=font, fontSize=7.5, leading=9.5, textColor=colors.HexColor(TEXT)),
        "head": ParagraphStyle("head", fontName=bold, fontSize=7.5, leading=9.5, textColor=colors.HexColor(TEXT)),
        "id": ParagraphStyle("id", fontName=bold, fontSize=13, leading=16, textColor=colors.HexColor(ACCENT)),
        "title": ParagraphStyle("title", fontName=bold, fontSize=24, leading=29, spaceBefore=4, spaceAfter=6,
                                textColor=colors.HexColor(TEXT)),
        "muted": ParagraphStyle("muted", fontName=font, fontSize=9, leading=12, textColor=colors.HexColor(MUTED)),
        "toc": ParagraphStyle("toc", fontName=font, fontSize=10, leading=15, textColor=colors.HexColor(TEXT)),
        "small": ParagraphStyle("small", fontName=bold, fontSize=10, leading=13, spaceBefore=10, spaceAfter=4,
                                textColor=colors.HexColor(TEXT)),
    }
    entries, refs = evidence_index(doc)
    page_w, page_h = A4
    margin = 18 * mm
    width = page_w - 2 * margin

    def chip(label: str) -> str:
        fg, bg = LABEL_COLOURS[label]
        return f'<font name="{bold}" size="7.5" color="{fg}" backColor="{bg}">&nbsp;{t(label)}&nbsp;</font>'

    def claim_para(c: dm.Claim, style: str) -> Paragraph:
        ref = ", ".join(refs.get(c.claim_id) or [])
        tail = f' <font size="7.5" color="{MUTED}">[{ref}]</font>' if ref else ""
        bullet = "\u2022" if style == "bullet" and 0x2022 in glyphs else ("-" if style == "bullet" else None)
        return Paragraph(f"{t(R.claim_text(c))} {chip(c.label)}{tail}", st[style], bulletText=bullet)

    def grid(head: List[str], rows: List[List[Any]], ws: List[float] = None) -> LongTable:
        ws = ws or weights(head, rows)
        total = sum(ws)
        data = [[Paragraph(t(h), st["head"]) for h in head]]
        data += [[Paragraph(t(R.EMPTY if v is None else v), st["cell"]) for v in r] for r in rows]
        tbl = LongTable(data, colWidths=[width * x / total for x in ws], repeatRows=1)
        tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(SOFT)),
            ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor(BORDER)),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 2.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
        ]))
        return tbl

    class Doc(BaseDocTemplate):
        def afterFlowable(self, flowable):
            if isinstance(flowable, Paragraph) and flowable.style.name == "h1":
                self.notify("TOCEntry", (0, flowable.getPlainText(), self.page))

    def header_footer(c, d):
        c.saveState()
        c.setFont(font, 7.5)
        c.setFillColor(colors.HexColor(MUTED))
        if d.page > 1:
            c.drawString(margin, page_h - 11 * mm, plain(f"{doc.document_id} {doc.title}"))
            c.drawRightString(page_w - margin, page_h - 11 * mm, plain(f"{doc.status}, {doc.readiness}"))
            c.setStrokeColor(colors.HexColor(BORDER))
            c.line(margin, page_h - 12.5 * mm, page_w - margin, page_h - 12.5 * mm)
        c.drawString(margin, 10 * mm, plain(_footer_text(doc)))
        c.restoreState()

    class NumberedCanvas(rl_canvas.Canvas):  # "Page X of Y": the total is known only after the last page
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self._pages = []

        def showPage(self):
            self._pages.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            total = len(self._pages)
            for state in self._pages:
                self.__dict__.update(state)
                self.setFont(font, 7.5)
                self.setFillColor(colors.HexColor(MUTED))
                self.drawRightString(page_w - margin, 10 * mm, f"Page {self._pageNumber} of {total}")
                super().showPage()
            super().save()

    buf = io.BytesIO()
    d = Doc(buf, pagesize=A4, leftMargin=margin, rightMargin=margin, topMargin=20 * mm, bottomMargin=18 * mm,
            title=f"{doc.document_id} {doc.title}", author="MagnifyData", subject=f"{doc.phase}, version {doc.version}",
            creator="MagnifyData", invariant=1)
    frame = Frame(margin, 18 * mm, width, page_h - 38 * mm, id="body")
    d.addPageTemplates([PageTemplate(id="cover", frames=[frame], onPage=header_footer),
                        PageTemplate(id="body", frames=[frame], onPage=header_footer)])

    story: List[Any] = [NextPageTemplate("body"), Spacer(1, 30 * mm), Paragraph(t(doc.document_id), st["id"]),
                        Paragraph(t(doc.title), st["title"]),
                        Paragraph(t(f"{doc.phase}. Version {doc.version}, {doc.readiness}."), st["muted"]),
                        Spacer(1, 10 * mm)]
    ctrl = Table([[Paragraph(t(k), st["head"]), Paragraph(t(v), st["cell"])] for k, v in _control_rows(doc)],
                 colWidths=[38 * mm, width - 38 * mm])
    ctrl.setStyle(TableStyle([("LINEBELOW", (0, 0), (-1, -1), 0.4, colors.HexColor(BORDER)),
                              ("VALIGN", (0, 0), (-1, -1), "TOP")]))
    approval = Table([[Paragraph(t(R._approval(doc)), st["body"])]], colWidths=[width])
    approval.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), 0.8, colors.HexColor(ACCENT if doc.approval_ref else "#9A6500")),
                                  ("BACKGROUND", (0, 0), (-1, -1),
                                   colors.HexColor(SOFT if doc.approval_ref else "#FFF4D8")),
                                  ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6)]))
    legend = Table([[Paragraph(chip(lbl), st["cell"]), Paragraph(t(m), st["cell"])] for lbl, m in LABEL_MEANING],
                   colWidths=[38 * mm, width - 38 * mm])
    legend.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("TOPPADDING", (0, 0), (-1, -1), 1.5),
                                ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5)]))
    guide = [Paragraph(t(R.READING_GUIDE_TITLE), st["small"])] + [Paragraph(t(x), st["cell"]) for x in R.READING_GUIDE]
    story += [ctrl, Spacer(1, 6 * mm), approval, Spacer(1, 4 * mm)] + guide + \
             [Spacer(1, 3 * mm), Paragraph("The labels", st["small"]), legend, PageBreak()]

    toc = TableOfContents()
    toc.levelStyles = [st["toc"]]
    toc.dotsMinLevel = 0
    story += [Paragraph(CONTENTS_TITLE, ParagraphStyle("contents", parent=st["h1"])), toc, PageBreak()]

    v2 = getattr(doc, "style", "v1") == "v2"      # the writing layer

    def claim_para2(c: dm.Claim, style: str = "body", lead: str = "") -> Paragraph:
        ref = ", ".join(refs.get(c.claim_id) or [])
        tail = f' <font size="6.5" color="{MUTED}"><super>{t(ref)}</super></font>' if ref else ""
        return Paragraph(f"{lead}{t(R.claim_text(c))}{tail}", st[style])

    def v2_block(b: dm.Block):
        from reportlab.graphics.charts.barcharts import HorizontalBarChart
        from reportlab.graphics.shapes import Drawing
        by_id = {c.claim_id: c for c in b.claims}
        if b.type == "ai_paragraph":
            it = (b.items or [{}])[0]
            box = Table([[[Paragraph(t(dm.AI_NOTE), st["muted"]), Paragraph(t(it.get("text") or ""), st["body"])]]],
                        colWidths=[width])
            box.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#FDF6DC")),
                                     ("BOX", (0, 0), (-1, -1), 0.6, colors.HexColor("#E6D48A")),
                                     ("LEFTPADDING", (0, 0), (-1, -1), 6), ("RIGHTPADDING", (0, 0), (-1, -1), 6)]))
            return [box, Spacer(1, 4)]
        if b.type == "figures":
            big = ParagraphStyle("fig", parent=st["body"], fontName=bold, fontSize=17, leading=20,
                                 textColor=colors.HexColor(ACCENT))
            n = max(1, len(b.claims))
            # each figure ONE cell -- its number, then its own caption (reading order: never number of one
            # figure followed by the caption of the next -- "1 tables")
            tb = Table([[[Paragraph(t(R.figure_number(b, c)), big), claim_para2(c, "cell")] for c in b.claims]],
                       colWidths=[width / n] * n)
            tb.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(SOFT)),
                                    ("LINEABOVE", (0, 0), (-1, 0), 2, colors.HexColor(ACCENT)),
                                    ("VALIGN", (0, 0), (-1, -1), "TOP"), ("TOPPADDING", (0, 0), (-1, -1), 6),
                                    ("BOTTOMPADDING", (0, 0), (-1, -1), 6)]))
            return [tb]
        if b.type == "findings" and not b.items:
            return [Paragraph(R.NO_FINDING, st["muted"])]
        if b.type == "findings":
            out = []
            h3 = ParagraphStyle("fh", parent=st["body"], fontName=bold, fontSize=11, spaceBefore=4, spaceAfter=2)
            for n, it in enumerate(b.items, start=1):
                out.append(KeepTogether([Paragraph(t(f"{n}. {it['title']}"), h3),
                                         claim_para2(by_id[it["found"]], "body", f'<font name="{bold}">What we found.</font> '),
                                         claim_para2(by_id[it["why"]], "body", f'<font name="{bold}">Why it matters.</font> '),
                                         claim_para2(by_id[it["todo"]], "body", f'<font name="{bold}">What to do.</font> '),
                                         Spacer(1, 4)]))
            return out
        if b.type == "chart":
            items = list(reversed(b.items))
            d = Drawing(width, 16 * len(items) + 16)
            ch = HorizontalBarChart()
            ch.x, ch.y, ch.width, ch.height = 105, 8, width - 150, 16 * len(items)
            ch.data = [[float(i["value"]) for i in items]]
            ch.categoryAxis.categoryNames = [str(i["label"]) for i in items]
            ch.categoryAxis.labels.fontSize = 7.5
            ch.categoryAxis.labels.dx = -3
            ch.valueAxis.valueMin = 0
            ch.valueAxis.labels.fontSize = 7
            ch.bars[0].fillColor = colors.HexColor(ACCENT)
            ch.bars[0].strokeColor = None
            d.add(ch)
            cap = [Paragraph(t(b.columns[0]), st["muted"])] if b.columns and b.columns[0] else []
            return cap + [d]
        if b.type in ("not_covered", "lead", "sentence", "narrative"):
            return [claim_para2(c, "body") for c in b.claims]
        return None

    for s in doc.sections:
        story += [CondPageBreak(45 * mm), Paragraph(t(s.title), st["h1"])]
        for b in s.blocks:
            drawn = v2_block(b) if v2 else None
            if drawn is not None:
                story += drawn
            elif b.type == "table":
                if b.items:
                    cols = dm.table_columns(b)
                    story.append(grid(cols, [[r.get(k) for k in cols] for r in b.items]))
                else:
                    story.append(Paragraph("Nothing to list.", st["muted"]))
            elif b.type == "confirm_list":
                if b.items:
                    story.append(grid(CONFIRM_HEAD, _confirm_rows(b.items, doc), [9, 22, 20, 12, 15, 22]))
                else:
                    story.append(Paragraph("The evidence raises no question for this document.", st["muted"]))
            elif b.type == "locked_preview":
                inner = [Paragraph(f'<font name="{bold}">{t(b.document_id or "")}</font> '
                                   f'<font color="{MUTED}">Not available in this version</font>', st["body"])]
                inner += [claim_para(c, "body") for c in b.claims]
                box = Table([[inner]], colWidths=[width])
                box.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), 0.8, colors.HexColor("#C4CDD2"), None, (3, 2)),
                                         ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6)]))
                story.append(KeepTogether(box))
            elif b.type == "lead":
                story += [claim_para(c, "lead") for c in b.claims]
            else:
                story += [claim_para(c, "bullet") for c in b.claims]
            story.append(Spacer(1, 3))

    story += [CondPageBreak(45 * mm), Paragraph(APPENDIX_TITLE, st["h1"])]
    if entries:
        story.append(Paragraph("Every number in this document, where it came from and when.", st["muted"]))
        story.append(Spacer(1, 3))
        story.append(grid(APPENDIX_HEAD, _appendix_rows(entries), [6, 12, 24, 14, 22, 22]))
    else:
        story.append(Paragraph("This document uses no measured or observed number.", st["muted"]))
    story.append(Spacer(1, 6 * mm))
    story.append(Paragraph(t(f"{R._approval(doc)} Evidence hash {doc.fact_store_version}, template "
                             f"{doc.template_version}."), st["muted"]))
    d.multiBuild(story, canvasmaker=NumberedCanvas)
    return buf.getvalue()


# ------------------------------------------------------------------ Word (python-docx)

def render_docx(doc: dm.Document) -> bytes:
    """Needs python-docx (requirements-added.txt). Raises ImportError where the image predates it."""
    from docx import Document as WordDocument
    from docx.enum.table import WD_TABLE_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Mm, Pt, RGBColor

    def rgb(hexstr: str) -> RGBColor:
        return RGBColor.from_string(hexstr.lstrip("#"))

    def shade(el, fill: str) -> None:  # cell or run shading -- CLEAR, never SOLID
        shd = OxmlElement("w:shd")
        shd.set(qn("w:val"), "clear")
        shd.set(qn("w:color"), "auto")
        shd.set(qn("w:fill"), fill.lstrip("#"))
        el.append(shd)

    def field(par, instr: str) -> None:
        for kind, text in (("begin", None), (None, instr), ("separate", None), (None, "1"), ("end", None)):
            run = par.add_run()
            if kind:
                fc = OxmlElement("w:fldChar")
                fc.set(qn("w:fldCharType"), kind)
                run._r.append(fc)
            elif text == instr:
                it = OxmlElement("w:instrText")
                it.set(qn("xml:space"), "preserve")
                it.text = f" {instr} "
                run._r.append(it)
            else:
                run.text = text
            run.font.size = Pt(7.5)
            run.font.color.rgb = rgb(MUTED)

    entries, refs = evidence_index(doc)
    w = WordDocument()
    sec = w.sections[0]
    sec.page_width, sec.page_height = Mm(210), Mm(297)
    sec.left_margin = sec.right_margin = Mm(18)
    sec.top_margin, sec.bottom_margin = Mm(20), Mm(18)
    sec.different_first_page_header_footer = True
    normal = w.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = Pt(10)

    w.styles["Heading 1"].font.color.rgb = rgb(TEXT)
    cp = w.core_properties
    cp.title, cp.author, cp.subject = f"{doc.document_id} {doc.title}", "MagnifyData", f"{doc.phase}, version {doc.version}"
    cp.comments = R._approval(doc)

    def label_run(par, label: str) -> None:
        fg, bg = LABEL_COLOURS[label]
        r = par.add_run(f" {label} ")
        r.font.size, r.font.bold, r.font.color.rgb = Pt(7.5), True, rgb(fg)
        shade(r._r.get_or_add_rPr(), bg)

    def claim_par(c: dm.Claim, style: str, size: float = None):
        par = w.add_paragraph(style=style)
        r = par.add_run(_clean(R.claim_text(c)) + " ")
        if size:
            r.font.size = Pt(size)
        label_run(par, c.label)
        ids = refs.get(c.claim_id) or []
        if ids:
            rr = par.add_run(f" [{', '.join(ids)}]")
            rr.font.size, rr.font.color.rgb = Pt(7.5), rgb(MUTED)
        return par

    usable = Mm(210 - 36)

    def compact(cell) -> None:
        for par in cell.paragraphs:
            par.paragraph_format.space_after = Pt(0)
            par.paragraph_format.space_before = Pt(0)

    def grid(head: List[str], rows: List[List[Any]], ws: List[float] = None):
        ws = ws or weights(head, rows)
        widths = [int(usable * x / sum(ws)) for x in ws]
        tbl = w.add_table(rows=1, cols=len(head))
        tbl.autofit = False
        tbl.style = w.styles["Table Grid"]
        tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
        hdr = tbl.rows[0]
        trpr = hdr._tr.get_or_add_trPr()
        rep = OxmlElement("w:tblHeader")
        rep.set(qn("w:val"), "true")
        trpr.append(rep)
        for cell, h, cw in zip(hdr.cells, head, widths):
            cell.width = cw
            compact(cell)
            run = cell.paragraphs[0].add_run(_clean(h))
            run.font.bold, run.font.size = True, Pt(8)
            shade(cell._tc.get_or_add_tcPr(), SOFT)
        for r in rows:
            cells = tbl.add_row().cells
            for cell, v, cw in zip(cells, r, widths):
                cell.width = cw
                compact(cell)
                run = cell.paragraphs[0].add_run(_clean(R.EMPTY if v is None else v))
                run.font.size = Pt(8)
        w.add_paragraph()
        return tbl

    def muted(text: str):
        p = w.add_paragraph()
        r = p.add_run(text)
        r.font.color.rgb = rgb(MUTED)
        return p

    # cover
    for _ in range(4):
        w.add_paragraph()
    p = w.add_paragraph()
    r = p.add_run(doc.document_id)
    r.font.bold, r.font.size, r.font.color.rgb = True, Pt(14), rgb(ACCENT)
    w.add_paragraph(_clean(doc.title), style="Title")
    muted(_clean(f"{doc.phase}. Version {doc.version}, {doc.readiness}."))
    ctrl = w.add_table(rows=0, cols=2)
    ctrl.style = w.styles["Table Grid"]
    ctrl.autofit = False
    for k, v in _control_rows(doc):
        a, b = ctrl.add_row().cells
        a.width, b.width = Mm(45), usable - Mm(45)
        compact(a), compact(b)
        ra = a.paragraphs[0].add_run(k)
        ra.font.bold, ra.font.size = True, Pt(9)
        b.paragraphs[0].add_run(_clean(v)).font.size = Pt(9)
    w.add_paragraph()
    ap = w.add_paragraph()
    ar = ap.add_run(R._approval(doc))
    ar.font.bold = True
    ar.font.color.rgb = rgb(ACCENT if doc.approval_ref else "#9A6500")
    gp = w.add_paragraph()
    gr = gp.add_run(R.READING_GUIDE_TITLE)
    gr.font.bold = True
    for x in R.READING_GUIDE:
        w.add_paragraph(x, style="List Bullet").runs[0].font.size = Pt(9)
    hp = w.add_paragraph()
    hr = hp.add_run("The labels")
    hr.font.bold = True
    leg = w.add_table(rows=0, cols=2)
    leg.autofit = False
    for lbl, meaning in LABEL_MEANING:
        a, b = leg.add_row().cells
        a.width, b.width = Mm(45), usable - Mm(45)
        compact(a), compact(b)
        label_run(a.paragraphs[0], lbl)
        b.paragraphs[0].add_run(meaning).font.size = Pt(8.5)
    w.add_paragraph().add_run().add_break(WD_BREAK.PAGE)

    # contents: Word's own TOC field (right-click > Update field adds page numbers); its cached text already lists
    # every section, so the contents read correctly before any update
    cpar = w.add_paragraph()
    cr = cpar.add_run(CONTENTS_TITLE)
    cr.font.bold, cr.font.size = True, Pt(14)
    titles = [s.title for s in doc.sections] + [APPENDIX_TITLE]
    first = w.add_paragraph()
    for kind in ("begin",):
        fc = OxmlElement("w:fldChar")
        fc.set(qn("w:fldCharType"), kind)
        first.add_run()._r.append(fc)
    it = OxmlElement("w:instrText")
    it.set(qn("xml:space"), "preserve")
    it.text = ' TOC \\o "1-1" \\h \\z \\u '
    first.add_run()._r.append(it)
    fc = OxmlElement("w:fldChar")
    fc.set(qn("w:fldCharType"), "separate")
    first.add_run()._r.append(fc)
    first.add_run(_clean(titles[0]))
    last = first
    for title in titles[1:]:
        last = w.add_paragraph(_clean(title))
    fc = OxmlElement("w:fldChar")
    fc.set(qn("w:fldCharType"), "end")
    last.add_run()._r.append(fc)
    w.add_paragraph().add_run().add_break(WD_BREAK.PAGE)

    v2 = getattr(doc, "style", "v1") == "v2"      # the writing layer

    def claim_par2(c: dm.Claim, lead: str = ""):
        par = w.add_paragraph()
        if lead:
            lr = par.add_run(lead)
            lr.font.bold = True
        par.add_run(_clean(R.claim_text(c)))
        ids = refs.get(c.claim_id) or []
        if ids:
            rr = par.add_run(" " + ", ".join(ids))
            rr.font.size, rr.font.superscript, rr.font.color.rgb = Pt(7), True, rgb(MUTED)
        return par

    def v2_block(b: dm.Block) -> bool:
        by_id = {c.claim_id: c for c in b.claims}
        if b.type == "ai_paragraph":
            it = (b.items or [{}])[0]
            note = w.add_paragraph()
            nr = note.add_run(dm.AI_NOTE)
            nr.font.size, nr.font.italic, nr.font.color.rgb = Pt(8.5), True, rgb(MUTED)
            w.add_paragraph(_clean(it.get("text") or ""))
            return True
        if b.type == "figures":
            tb = w.add_table(rows=1, cols=max(1, len(b.claims)))   # one cell per figure, number then caption
            for i, c in enumerate(b.claims):
                cell = tb.rows[0].cells[i]
                big = cell.paragraphs[0].add_run(R.figure_number(b, c))
                big.font.size, big.font.bold, big.font.color.rgb = Pt(18), True, rgb(ACCENT)
                cell.add_paragraph().add_run(_clean(R.claim_text(c))).font.size = Pt(9)
            w.add_paragraph()
            return True
        if b.type == "findings" and not b.items:
            muted(R.NO_FINDING)
            return True
        if b.type == "findings":
            for n, it in enumerate(b.items, start=1):
                w.add_heading(_clean(f"{n}. {it['title']}"), level=2)
                claim_par2(by_id[it["found"]], "What we found. ")
                claim_par2(by_id[it["why"]], "Why it matters. ")
                claim_par2(by_id[it["todo"]], "What to do. ")
            return True
        if b.type == "chart":
            if b.columns and b.columns[0]:
                muted(_clean(b.columns[0]))
            top = max(float(i["value"]) for i in b.items) or 1.0
            tb = w.add_table(rows=len(b.items), cols=2)
            for k, it in enumerate(b.items):
                tb.rows[k].cells[0].paragraphs[0].add_run(_clean(str(it["label"]))).font.size = Pt(9)
                bar = tb.rows[k].cells[1].paragraphs[0].add_run("\u2588" * max(1, round(28 * float(it["value"]) / top)))
                bar.font.size, bar.font.color.rgb = Pt(8), rgb(ACCENT)
                tb.rows[k].cells[1].paragraphs[0].add_run("  " + R.number(it["value"])).font.size = Pt(9)
            w.add_paragraph()
            return True
        if b.type in ("not_covered", "lead", "sentence", "narrative"):
            for c in b.claims:
                claim_par2(c)
            return True
        return False

    # sections
    for s in doc.sections:
        w.add_heading(_clean(s.title), level=1)
        for b in s.blocks:
            if v2 and v2_block(b):
                continue
            if b.type == "table":
                if b.items:
                    cols = dm.table_columns(b)
                    grid(cols, [[row.get(k) for k in cols] for row in b.items])
                else:
                    muted("Nothing to list.")
            elif b.type == "confirm_list":
                if b.items:
                    grid(CONFIRM_HEAD, _confirm_rows(b.items, doc), [9, 22, 20, 12, 15, 22])
                else:
                    muted("The evidence raises no question for this document.")
            elif b.type == "locked_preview":
                box = w.add_table(rows=1, cols=1)
                box.style = w.styles["Table Grid"]
                cell = box.rows[0].cells[0]
                hp = cell.paragraphs[0]
                hrun = hp.add_run(_clean(b.document_id or "") + "  ")
                hrun.font.bold = True
                lr = hp.add_run("Not available in this version")
                lr.font.color.rgb = rgb(MUTED)
                for c in b.claims:
                    par = cell.add_paragraph(_clean(R.claim_text(c)) + " ")
                    label_run(par, c.label)
                    ids = refs.get(c.claim_id) or []
                    if ids:
                        rr = par.add_run(f" [{', '.join(ids)}]")
                        rr.font.size, rr.font.color.rgb = Pt(7.5), rgb(MUTED)
                w.add_paragraph()
            elif b.type == "lead":
                for c in b.claims:
                    claim_par(c, "Normal", 11.5)
            else:
                for c in b.claims:
                    claim_par(c, "List Bullet")

    w.add_heading(APPENDIX_TITLE, level=1)
    if entries:
        muted("Every number in this document, where it came from and when.")
        grid(APPENDIX_HEAD, _appendix_rows(entries), [6, 12, 24, 14, 22, 22])
    else:
        muted("This document uses no measured or observed number.")
    muted(_clean(f"{R._approval(doc)} Evidence hash {doc.fact_store_version}, template {doc.template_version}."))

    # header (not on the cover) and footer (every page, the cover included): id, version, page X of Y, hash
    hpar = sec.header.paragraphs[0]
    hrun = hpar.add_run(_clean(f"{doc.document_id} {doc.title}  |  {doc.status}, {doc.readiness}"))
    hrun.font.size, hrun.font.color.rgb = Pt(7.5), rgb(MUTED)
    for footer in (sec.footer, sec.first_page_footer):
        fp = footer.paragraphs[0]
        fr = fp.add_run(_clean(_footer_text(doc)) + "  |  Page ")
        fr.font.size, fr.font.color.rgb = Pt(7.5), rgb(MUTED)
        field(fp, "PAGE")
        of = fp.add_run(" of ")
        of.font.size, of.font.color.rgb = Pt(7.5), rgb(MUTED)
        field(fp, "NUMPAGES")
        fp.alignment = WD_ALIGN_PARAGRAPH.LEFT

    buf = io.BytesIO()
    w.save(buf)
    return buf.getvalue()
