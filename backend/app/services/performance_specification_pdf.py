"""Selectable-text PDF with source reviews, 18 ordered CAD fields and separate request notes.

CAD import reads each field as one ``Label: value`` text line in FIELD_NAMES order, followed by its
own ``Source:`` line. Styling may change fonts and colours, but the header, status banner and notes
must never begin a line with a field label followed by a colon. All text starts on one inset column
(only fills and rules reach the content edge): extractors such as pypdf prefix a space to a line
that starts right of the line before it, which would break ``^Label:`` matching.
"""

from datetime import datetime, timezone
from functools import partial
import io
from pathlib import Path
import re
from xml.sax.saxutils import escape

from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import HRFlowable, Paragraph, SimpleDocTemplate, Table, TableStyle

from .performance_specification_contract import (
    CADTranslation, FIELD_NAMES, NOT_PROVIDED, SpecificationPublication, pdf_values,
)


TITLE = "Project Performance Specification Details"
# Part of each publication revision. Changing it republishes existing items once,
# and their approvals carry forward (see retain_approval_for_layout_rerender).
LAYOUT_VERSION = "specification-pdf-layout-v2"
REVIEW_PREFIX = "Review required - "
PLACEHOLDER_VALUES = frozenset({NOT_PROVIDED, "Not yet assigned"})
# Contiguous runs of FIELD_NAMES. Fields always render in FIELD_NAMES order.
FIELD_SECTIONS = (
    ("Drawing", ("Scale", "Page Size", "Drawing Reference", "Drawing Title")),
    ("Request details", ("Bauder Contract Number", "Bauder Roof Num", "Incoming Information",
                         "Revision", "Date Received")),
    ("Client", ("Company", "Contact", "Surveyor")),
    ("Thermal performance", ("Target U Value", "Target Min U Value")),
    ("Roof build-up", ("Membrane", "Tapered Insulation", "VCL", "Decking")),
)
_SECTION_OF = {label: section for section, labels in FIELD_SECTIONS for label in labels}
_CAD_LINE_START = re.compile(r"^\s*(?:" + "|".join(re.escape(label) for label in FIELD_NAMES) + r")\s*:")
NOTE_CATEGORIES = {"constraint": "Constraint", "option": "Option", "exclusion": "Exclusion",
                   "source_link": "External link"}

# Source Sans 3 (SIL OFL 1.1; licence alongside) covers Latin-1 and Latin Extended-A
# names. Embedding provides the ToUnicode map read by the CAD text extractor.
FONT_DIRECTORY = Path(__file__).parent / "fonts" / "source-sans-3"
FONT = "PerformanceSpecificationSourceSans"
SEMIBOLD = f"{FONT}-Semibold"
ITALIC = f"{FONT}-Italic"
_FONT_FILES = {FONT: "SourceSans3-Regular.ttf", SEMIBOLD: "SourceSans3-Semibold.ttf",
               ITALIC: "SourceSans3-It.ttf"}

NAVY, INK, MUTED, PLACEHOLDER = "#17324D", "#1F2933", "#5F6F80", "#8795A3"
BAND_LABEL_INK, BAND_META_INK, WHITE = "#A9BED3", "#D6E0EA", "#FFFFFF"
ROW_RULE, SECTION_RULE = "#E1E6EC", "#B8C4D0"
AMBER_INK, GREEN_INK = "#744500", "#1E5A38"
AMBER = ("#FFF4DC", "#D99A1E")  # (fill, accent bar)
GREEN = ("#EAF5EE", "#2E7D4F")
NEUTRAL = ("#F3F6F9", "#8DA2B8")

EDGE = 18 * mm  # page edge to content, both sides
FRAME_PADDING = 6  # SimpleDocTemplate's frame insets its content by 6pt
INSET = 10  # text column inset from the content edge; band, card fills and rules span it
ACCENT = 3
TOP_MARGIN, BOTTOM_MARGIN = 12 * mm, 19 * mm
RUNNING_HEADER_Y, RUNNING_RULE_Y = A4[1] - 8 * mm, A4[1] - 9.8 * mm
FOOTER_RULE_Y, FOOTER_TEXT_Y = 12.5 * mm, 8.5 * mm

BAND_LABEL = ParagraphStyle("SpecificationBandLabel", fontName=SEMIBOLD, fontSize=8.5, leading=11,
                            textColor=HexColor(BAND_LABEL_INK), spaceAfter=2)
BAND_TITLE = ParagraphStyle("SpecificationBandTitle", fontName=SEMIBOLD, fontSize=17, leading=20.5,
                            textColor=HexColor(WHITE), spaceAfter=2)
BAND_META = ParagraphStyle("SpecificationBandMeta", fontName=FONT, fontSize=9, leading=12,
                           textColor=HexColor(BAND_META_INK))
SECTION = ParagraphStyle("SpecificationSection", fontName=SEMIBOLD, fontSize=10.5, leading=13,
                         textColor=HexColor(NAVY), leftIndent=INSET, rightIndent=INSET,
                         spaceBefore=7, spaceAfter=1, keepWithNext=1)
INTRO = ParagraphStyle("SpecificationIntro", fontName=FONT, fontSize=8.5, leading=11.5,
                       textColor=HexColor(INK), leftIndent=INSET, rightIndent=INSET,
                       spaceBefore=3, spaceAfter=3, keepWithNext=1)
FIELD = ParagraphStyle("SpecificationField", fontName=FONT, fontSize=9.5, leading=12,
                       textColor=HexColor(INK), leftIndent=INSET, rightIndent=INSET,
                       spaceBefore=2.5, spaceAfter=2.5)
# A source line belongs to its field, including across page breaks.
FIELD_WITH_SOURCE = ParagraphStyle("SpecificationFieldWithSource", parent=FIELD, spaceAfter=0.5, keepWithNext=1)
SOURCE = ParagraphStyle("SpecificationSource", fontName=FONT, fontSize=7.5, leading=9,
                        textColor=HexColor(MUTED), leftIndent=INSET, rightIndent=INSET, spaceAfter=2.5)
CARD_FIELD = ParagraphStyle("SpecificationCardField", parent=FIELD, leftIndent=0, rightIndent=0,
                            spaceBefore=0, spaceAfter=0.5)
CARD_SOURCE = ParagraphStyle("SpecificationCardSource", parent=SOURCE, leftIndent=0, rightIndent=0, spaceAfter=0)
CARD_ITEM = ParagraphStyle("SpecificationCardItem", fontName=FONT, fontSize=9, leading=12,
                           textColor=HexColor(INK), spaceAfter=2)
CARD_TEXT = ParagraphStyle("SpecificationCardText", parent=CARD_ITEM, spaceAfter=0)
BANNER_TITLE = ParagraphStyle("SpecificationBannerTitle", fontName=SEMIBOLD, fontSize=9.5, leading=12.5,
                              spaceAfter=1)
BANNER_ITEM = ParagraphStyle("SpecificationBannerItem", parent=CARD_ITEM, fontSize=8.5, leading=11.5,
                             leftIndent=10, bulletIndent=0, spaceAfter=1)
NOTE_TEXT = ParagraphStyle("SpecificationNote", parent=CARD_TEXT, leftIndent=16, bulletIndent=0,
                           bulletFontName=SEMIBOLD, bulletFontSize=9, bulletColor=HexColor(NAVY))
NOTE_SOURCE = ParagraphStyle("SpecificationNoteSource", parent=SOURCE, leftIndent=16, rightIndent=0,
                             spaceBefore=2, spaceAfter=0)


def render_performance_specification_pdf(
    translation: CADTranslation, *, item_id: str, revision: str,
) -> bytes:
    _register_fonts()
    publication = translation if isinstance(translation, SpecificationPublication) else None
    values = pdf_values(translation)
    reviews = publication.field_reviews if publication else {}
    source_reviews = publication.source_reviews if publication else []
    field_sources = publication.field_sources if publication else {}
    mapping_issues = publication.mapping_issues if publication else {}
    request_notes = publication.request_notes if publication else []
    project = _project_title(values, reviews, item_id)

    story = [_brand_band(project, _summary(values, reviews, item_id,
                                           publication.review_version if publication else None))]
    story.append(_status_banner([label for label in FIELD_NAMES if label in reviews],
                                len(source_reviews), len(mapping_issues), bool(request_notes)))
    if source_reviews:
        story += _section_heading("Source information")
        story.append(Paragraph("Review required: source information is missing or could not be read. "
                               "Check the source details below before relying on these values.", INTRO))
        story += [_card([Paragraph(escape(note), CARD_TEXT)], AMBER) for note in source_reviews]
    story += _field_sections(values, reviews, field_sources)
    if mapping_issues:
        story += _section_heading("CAD mapping requires review")
        story.append(_card([Paragraph(f"<b>{escape(label)}</b> - {escape(detail)}", CARD_ITEM)
                            for label, detail in mapping_issues.items()], AMBER))
    if request_notes:
        story += _section_heading("Request constraints and context")
        story.append(Paragraph("Source excerpts for design review. Confirm scope and any superseded "
                               "instructions before use. External linked documents are not verified by these excerpts.",
                               INTRO))
        notes = publication.request_note_details or request_notes
        story += [_card(_note_content(number, note), NEUTRAL) for number, note in enumerate(notes, 1)]

    stream = io.BytesIO()
    document = SimpleDocTemplate(
        stream, pagesize=A4, leftMargin=EDGE - FRAME_PADDING, rightMargin=EDGE - FRAME_PADDING,
        topMargin=TOP_MARGIN - FRAME_PADDING, bottomMargin=BOTTOM_MARGIN - FRAME_PADDING,
        title=TITLE, author="TaperedPlus", invariant=1,
    )
    document.build(story, canvasmaker=partial(
        _PageCanvas, header=project, footer=f"Holding item {item_id} | Specification {revision[:16]}",
    ))
    return stream.getvalue()


class _PageCanvas(Canvas):
    """Holds pages until save so each footer can state the page total."""

    def __init__(self, *args, header, footer, **kwargs):
        super().__init__(*args, **kwargs)
        self._header = header
        self._footer = footer
        self._held_pages = []

    def showPage(self):
        self._held_pages.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        total = len(self._held_pages)
        for state in self._held_pages:
            self.__dict__.update(state)
            self._decorate(total)
            super().showPage()
        super().save()

    def _decorate(self, total):
        left, right = EDGE + INSET, A4[0] - EDGE - INSET
        self.saveState()
        self.setStrokeColor(HexColor(ROW_RULE))
        self.setLineWidth(0.5)
        self.line(EDGE, FOOTER_RULE_Y, A4[0] - EDGE, FOOTER_RULE_Y)
        self.setFont(FONT, 7.5)
        self.setFillColor(HexColor(MUTED))
        self.drawString(left, FOOTER_TEXT_Y, self._footer)
        self.drawRightString(right, FOOTER_TEXT_Y, f"Page {self.getPageNumber()} of {total}")
        if self.getPageNumber() > 1:
            self.line(EDGE, RUNNING_RULE_Y, A4[0] - EDGE, RUNNING_RULE_Y)
            self.drawRightString(right, RUNNING_HEADER_Y, TITLE)
            room = right - left - pdfmetrics.stringWidth(TITLE, FONT, 7.5) - 24
            self.setFont(SEMIBOLD, 7.5)
            self.setFillColor(HexColor(NAVY))
            self.drawString(left, RUNNING_HEADER_Y, _fit(self._header, SEMIBOLD, 7.5, room))
        self.restoreState()


def _register_fonts():
    registered = pdfmetrics.getRegisteredFontNames()
    for name, filename in _FONT_FILES.items():
        if name not in registered:
            pdfmetrics.registerFont(TTFont(name, str(FONT_DIRECTORY / filename)))
    pdfmetrics.registerFontFamily(FONT, normal=FONT, bold=SEMIBOLD, italic=ITALIC, boldItalic=SEMIBOLD)


def _text(value):
    return escape(value).replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br/>")


def _folded(value):
    return " ".join(value.split()).casefold()


def _fit(text, font, size, width):
    if pdfmetrics.stringWidth(text, font, size) <= width:
        return text
    while text and pdfmetrics.stringWidth(text + "\u2026", font, size) > width:
        text = text[:-1]
    return text.rstrip() + "\u2026"


def _count(number, noun):
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _header_value(values, reviews, label, limit):
    """A resolved field value for the header, or None; header text never mimics a CAD line."""
    value = " ".join(values.get(label, "").split())
    if label in reviews or not value or value in PLACEHOLDER_VALUES or _CAD_LINE_START.match(value):
        return None
    return value if len(value) <= limit else value[:limit - 1].rstrip() + "\u2026"


def _project_title(values, reviews, item_id):
    return _header_value(values, reviews, "Drawing Title", 110) or f"Holding item {item_id}"


def _summary(values, reviews, item_id, review_version):
    parts = [_header_value(values, reviews, label, 60) for label in ("Company", "Contact")]
    received = _header_value(values, reviews, "Date Received", 40)
    parts += [received and f"Received {received}", f"Holding item {item_id}"]
    if review_version is not None:
        parts.append(f"Specification review version {review_version}")
    return " \u00b7 ".join(part for part in parts if part)


def _brand_band(project, summary):
    return Table([[[Paragraph(TITLE, BAND_LABEL), Paragraph(escape(project), BAND_TITLE),
                    Paragraph(escape(summary), BAND_META)]]],
                 colWidths=["*"], spaceAfter=5, style=TableStyle([
                     ("BACKGROUND", (0, 0), (-1, -1), HexColor(NAVY)),
                     ("LEFTPADDING", (0, 0), (-1, -1), INSET),
                     ("RIGHTPADDING", (0, 0), (-1, -1), INSET),
                     ("TOPPADDING", (0, 0), (-1, -1), 10),
                     ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
                 ]))


def _status_banner(review_labels, source_count, mapping_count, has_notes):
    findings = []
    if review_labels:
        findings.append(f"{_count(len(review_labels), 'field')} unresolved: {', '.join(review_labels)}. "
                        "Details are highlighted in each field below.")
    if source_count:
        findings.append(f"{_count(source_count, 'source note')} - source information is missing or "
                        "could not be read. See Source information below.")
    if mapping_count:
        findings.append(f"{_count(mapping_count, 'value')} without a verified CAD mapping. "
                        "See CAD mapping requires review below.")
    if findings:
        title, palette, ink = "Review required before use", AMBER, AMBER_INK
    else:
        title, palette, ink = "No unresolved fields", GREEN, GREEN_INK
        if has_notes:
            findings.append("Confirm the request constraints and context below before use.")
    content = [Paragraph(f'<font color="{ink}">{title}</font>', BANNER_TITLE)]
    content += [Paragraph(escape(finding), BANNER_ITEM, bulletText="\u2022") for finding in findings]
    return _card(content, palette)


def _section_heading(text):
    rule = HRFlowable(width="100%", thickness=0.75, color=HexColor(SECTION_RULE), spaceBefore=0, spaceAfter=1)
    rule.keepWithNext = 1
    return [Paragraph(escape(text), SECTION), rule]


def _field_sections(values, reviews, field_sources):
    story, section, follows_plain_row = [], None, False
    for label in FIELD_NAMES:
        heading = _SECTION_OF.get(label, "Other details")
        if heading != section:
            story += _section_heading(heading)
            section, follows_plain_row = heading, False
        review = label in reviews
        markup = f"<b>{escape(label)}:</b> {_value_markup(values[label], review=review)}"
        source = f"Source: {escape(field_sources[label])}" if label in field_sources else None
        if review:
            story.append(_card([Paragraph(markup, CARD_FIELD),
                                *([Paragraph(source, CARD_SOURCE)] if source else [])], AMBER))
        else:
            if follows_plain_row:
                story.append(HRFlowable(width="100%", thickness=0.5, color=HexColor(ROW_RULE),
                                        spaceBefore=0, spaceAfter=0))
            if source:
                story += [Paragraph(markup, FIELD_WITH_SOURCE), Paragraph(source, SOURCE)]
            else:
                story.append(Paragraph(markup, FIELD))
        follows_plain_row = not review
    return story


def _value_markup(value, *, review):
    if review and value.startswith(REVIEW_PREFIX):
        return (f'<font color="{AMBER_INK}"><b>Review required</b> - '
                f'{_text(value[len(REVIEW_PREFIX):])}</font>')
    if value in PLACEHOLDER_VALUES:
        return f'<font color="{PLACEHOLDER}"><i>{_text(value)}</i></font>'
    return _text(value)


def _note_content(number, note):
    # escape() keeps snippet line breaks collapsed, so no note line can start with a field label.
    if isinstance(note, str):  # Publications made before requestNoteDetails existed.
        return [Paragraph(escape(note), NOTE_TEXT, bulletText=f"{number}.")]
    scope = " ".join((note.scope or "").split())
    # A snippet often opens with its own scope; repeating it as a lead-in reads as a stutter.
    lead = f"<b>{escape(scope)}</b> \u2014 " if scope and not _folded(note.snippet).startswith(_folded(scope)) else ""
    citation = [f"Source: {escape(note.filename)}"]
    if note.observed_at:
        citation.append(escape(_readable_time(note.observed_at)))
    category = NOTE_CATEGORIES.get(note.category or "")
    tag = f'<font color="{NAVY}"><b>{category}</b></font> \u00b7 ' if category else ""
    return [Paragraph(lead + escape(note.snippet), NOTE_TEXT, bulletText=f"{number}."),
            Paragraph(tag + " \u00b7 ".join(citation), NOTE_SOURCE)]


def _card(content, palette, *, padding=5):
    fill, accent = palette
    return _Card([["", content]], colWidths=[ACCENT, "*"], splitInRow=1, spaceBefore=3, spaceAfter=3,
                 style=TableStyle([
                     ("BACKGROUND", (0, 0), (0, -1), HexColor(accent)),
                     ("BACKGROUND", (1, 0), (1, -1), HexColor(fill)),
                     ("LEFTPADDING", (0, 0), (0, -1), 0),
                     ("RIGHTPADDING", (0, 0), (0, -1), 0),
                     ("LEFTPADDING", (1, 0), (1, -1), INSET - ACCENT),
                     ("RIGHTPADDING", (1, 0), (1, -1), INSET),
                     ("TOPPADDING", (0, 0), (-1, -1), padding),
                     ("BOTTOMPADDING", (0, 0), (-1, -1), padding),
                     ("VALIGN", (0, 0), (-1, -1), "TOP"),
                 ]))


class _Card(Table):
    """A filled panel that moves to the next page whole unless it is taller than a page.

    Unlike KeepTogether, a Table can join a preceding keepWithNext heading group.
    """

    def split(self, availWidth, availHeight):
        frame = getattr(self, "_frame", None)
        _, height = self.wrap(availWidth, availHeight)
        if frame is not None and not getattr(frame, "_atTop", True) and height <= getattr(frame, "_aH", height):
            return []
        return super().split(availWidth, availHeight)


def _readable_time(value):
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return value
    if moment.tzinfo is None:
        return moment.strftime("%d %b %Y %H:%M")
    return moment.astimezone(timezone.utc).strftime("%d %b %Y %H:%M UTC")
