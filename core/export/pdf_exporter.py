"""
core/export/pdf_exporter.py
============================
Builds the forensic PDF report (fpdf2, fully offline).

Page 1:      case information, evidence file, summary of findings
Next pages:  every question with its answer and all of its exhibits
Last part:   notes and limitations, signature lines
"""

from __future__ import annotations

import io
import logging
from datetime import datetime, timezone
from pathlib import Path

import cv2
from PIL import Image

import config
from core.evidence_image import exhibit_frame
from dto.entities import ChatRecord

logger = logging.getLogger("querycam.export.pdf_exporter")

try:
    from fpdf import FPDF
except ImportError as e:  # pragma: no cover
    raise RuntimeError("fpdf2 is not installed.") from e

REPORTS_DIR = config.DATA_DIR / "reports"
REPORTS_DIR.mkdir(parents=True, exist_ok=True)
LOGO_PATH = Path(__file__).resolve().parents[2] / "assets" / "logo.ico"

# Colours (RGB): the same dark and yellow as the app.
DARK = (32, 35, 39)
YELLOW = (244, 196, 48)
WHITE = (255, 255, 255)
TEXT = (28, 31, 35)
GREY = (98, 103, 109)
PALE = (190, 194, 199)
LINE = (200, 203, 207)
SOFT = (243, 244, 245)

# Layout in mm (A4 is 210 x 297).
LEFT, RIGHT = 20, 190
WIDTH = RIGHT - LEFT
PAGE_BOTTOM = 277          # content stops here, the footer is below
EXHIBIT_W = 82             # two exhibits per row
EXHIBIT_MAX_H = 84         # keeps portrait videos from filling the page
CAPTION_H = 11
COLOUR_LINE_H = 4.6        # extra caption line, only when the question asked for a colour

NOTES = (
    # The first note is about the pictures, so it is left out of a report without them.
    "In each exhibit the yellow box marks the object that matched. Red boxes are other objects "
    "detected in the same frame.",
    f"At most {config.PIPELINE.rag_top_k} exhibits are shown for each question. "
    "The object can also appear at other times in the video.",
    "Times are measured from the start of the video file. They are not the clock time shown in the picture.",
    '"Nothing found" means that no saved description matched the question. It does not prove that the '
    "object is absent from the video.",
    "The detector can miss objects or give a wrong label. Detection confidence is not the probability "
    "that an exhibit answers the question.",
    "Colours are estimated and can be wrong in dark or unevenly lit footage. \"Confirmed\" means that two "
    "automatic colour checks agreed. It does not mean that a person checked the colour.",
)


class NoInteractionsSelectedError(ValueError):
    pass


# The built-in Helvetica font only knows Latin-1 characters. Qwen often writes
# typographic quotes and dashes, which would crash pdf.output(). Map the common
# ones to plain ASCII and replace anything else with '?'.
_PLAIN_TEXT = {"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
               "\u2013": "-", "\u2014": "-", "\u2026": "...", "\u00a0": " "}


def _safe(text) -> str:
    text = str(text)
    for fancy, plain in _PLAIN_TEXT.items():
        text = text.replace(fancy, plain)
    return text.encode("latin-1", errors="replace").decode("latin-1")


def _local_time(utc_time) -> str:
    """The database stores UTC. The report shows the computer's local time."""
    if isinstance(utc_time, str):
        utc_time = datetime.fromisoformat(utc_time)
    local = utc_time.replace(tzinfo=timezone.utc).astimezone()
    offset = local.strftime("%z")
    return f"{local:%d %B %Y, %H:%M} (UTC{offset[:3]}:{offset[3:]})"


def _exact_fps(video: dict) -> float:
    """The database stores FPS as a whole number (29.97 becomes 29), which would
    make the duration of a long video wrong by minutes. The file has the exact value."""
    capture = cv2.VideoCapture(video["video_path"])
    fps = capture.get(cv2.CAP_PROP_FPS)  # 0 if the file is missing
    capture.release()
    return fps or max(1, video["fps"])


def _duration(video: dict) -> str:
    seconds = int(video["total_frames"] / video["fps"])
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def _file_size(video_path: str) -> str:
    path = Path(video_path)
    return f"{path.stat().st_size / 1024 ** 2:.1f} MB" if path.exists() else "File not available"


class _ReportPDF(FPDF):
    """FPDF with the QueryCam page header, footer and drawing helpers."""

    def __init__(self, report_no: str, total_pages: int | None) -> None:
        super().__init__(orientation="P", unit="mm", format="A4")
        self.report_no = report_no
        self.total_pages = total_pages
        self.logo = Image.open(LOGO_PATH).convert("RGBA")
        self.set_title(f"QueryCam Forensic Video Analysis Report {report_no}")
        self.set_margins(LEFT, 20, LEFT)
        self.set_auto_page_break(True, 297 - PAGE_BOTTOM)
        self.c_margin = 2

    # Called by fpdf2 on every new page.
    def header(self) -> None:
        if self.page_no() == 1:
            return  # the first page has its own large header
        self.box(0, 0, 210, 15, DARK)
        self.box(0, 15, 210, 1.2, YELLOW)
        self.image(self.logo, LEFT, 3, 9)
        self.text_at(LEFT + 11, 5, 85, "Forensic Video Analysis Report", "B", 9, WHITE)
        self.text_at(RIGHT - 70, 5, 70, self.report_no, "", 8.5, PALE, align="R")
        self.set_y(25)

    def footer(self) -> None:
        self.set_draw_color(*LINE)
        self.line(LEFT, 281, RIGHT, 281)
        self.text_at(LEFT, 283, 85, "Prepared offline with QueryCam", "", 8, GREY)
        self.text_at(LEFT + 85, 283, 85, f"Page {self.page_no()} of {self.total_pages}", "", 8, GREY, align="R")

    def font(self, style: str = "", size: float = 10, colour=TEXT) -> None:
        self.set_font("Helvetica", style, size)
        self.set_text_color(*colour)

    def box(self, x, y, w, h, colour) -> None:
        self.set_fill_color(*colour)
        self.rect(x, y, w, h, "F")

    def text_at(self, x, y, w, text, style="", size=10, colour=TEXT, align="L", h=5) -> None:
        self.font(style, size, colour)
        self.set_xy(x, y)
        self.cell(w, h, _safe(text), align=align)

    def paragraph(self, text, size=10, colour=TEXT, indent=0, h=5.2) -> None:
        self.font("", size, colour)
        self.set_x(LEFT + indent)
        self.multi_cell(WIDTH - indent, h, _safe(text), align="L", new_x="LMARGIN", new_y="NEXT")

    def keep_together(self, height: float) -> None:
        """Starts a new page if the next `height` mm do not fit on this one."""
        if self.get_y() + height > PAGE_BOTTOM:
            self.add_page()

    def section(self, number: int, title: str, height: float = 30) -> None:
        self.keep_together(height)
        y = self.get_y()
        self.box(LEFT, y, 7, 7, YELLOW)
        self.text_at(LEFT, y, 7, number, "B", 11, align="C", h=7)
        self.text_at(LEFT + 7, y, 100, title, "B", 13, h=7)
        self.box(LEFT, y + 8, WIDTH, 0.5, YELLOW)
        self.set_y(y + 11)

    def table(self, rows: list[tuple], widths: tuple, has_heading: bool = False) -> None:
        self.set_draw_color(*LINE)
        for i, row in enumerate(rows):
            heading = has_heading and i == 0
            self.set_x(LEFT)
            for k, (value, width) in enumerate(zip(row, widths)):
                if heading:
                    fill = DARK
                elif has_heading:
                    fill = SOFT if i % 2 == 0 else WHITE   # striped rows
                else:
                    fill = SOFT if k == 0 else WHITE       # shaded name column
                self.font("B" if heading or k == 0 else "", 9.5, WHITE if heading else TEXT)
                self.set_fill_color(*fill)
                self.cell(width, 7.4, self._shorten(_safe(value), width - 4), border="B", fill=True)
            self.ln(7.4)

    def _shorten(self, text: str, width: float) -> str:
        if self.get_string_width(text) <= width:
            return text
        while text and self.get_string_width(text + "...") > width:
            text = text[:-1]
        return text + "..."


class PDFExporter:
    def generate_report(self, session_id: str, chat_data: list[ChatRecord],
                        exhibits: dict[int, list[dict]], video: dict,
                        investigator_username: str | None = None,
                        include_pictures: bool = True) -> str:
        """exhibits: log_id -> the exhibits of that answer (controller.get_evidence).
        video: the row from SQLiteMetadataStore.get_report_info()."""
        if not chat_data:
            raise NoInteractionsSelectedError("Select at least one interaction.")

        video = {**video, "fps": _exact_fps(video)}
        now = datetime.utcnow()
        local_now = now.replace(tzinfo=timezone.utc).astimezone()
        report_no = f"QC-{local_now:%Y%m%d-%H%M%S}-{session_id[:4].upper()}"
        items = [(record, [self._with_picture(e, include_pictures) for e in exhibits.get(record.log_id, [])])
                 for record in chat_data]

        # Built twice: the first pass finds the page of every question and the
        # total number of pages, the second pass prints them.
        pages: dict[int, int] = {}
        total_pages = None
        for _ in range(2):
            pdf = _ReportPDF(report_no, total_pages)
            self._first_page(pdf, session_id, items, video, investigator_username, now, pages)
            pages = self._findings(pdf, items, include_pictures)
            self._notes_and_signature(pdf, NOTES if include_pictures else NOTES[1:])
            total_pages = pdf.pages_count

        output_path = REPORTS_DIR / f"querycam_report_{session_id}_{now:%Y%m%dT%H%M%S}.pdf"
        pdf.output(str(output_path))
        return str(output_path)

    @staticmethod
    def _with_picture(exhibit: dict, include_pictures: bool) -> dict:
        """Adds the frame with the yellow box as a JPEG, and its size in mm.
        A missing picture keeps an empty space, so the exhibit is still listed."""
        exhibit = {**exhibit, "jpeg": None, "w": EXHIBIT_W, "h": 20 if include_pictures else 0}
        if not include_pictures or not exhibit["frame_path"]:
            return exhibit
        frame = exhibit_frame(exhibit["frame_path"], exhibit["bbox"], exhibit["cell"], show_grid=False)
        if frame is None:
            logger.warning("Evidence picture is missing: %s", exhibit["frame_path"])
            return exhibit
        height_px, width_px = frame.shape[:2]
        scale = min(EXHIBIT_W / width_px, EXHIBIT_MAX_H / height_px)  # never stretched
        jpeg = io.BytesIO()
        Image.fromarray(frame).save(jpeg, "JPEG", quality=90)
        return {**exhibit, "jpeg": jpeg, "w": width_px * scale, "h": height_px * scale}

    def _first_page(self, pdf: _ReportPDF, session_id, items, video, investigator, now, pages) -> None:
        pdf.add_page()
        pdf.box(0, 0, 210, 48, DARK)
        pdf.box(0, 48, 210, 2, YELLOW)
        pdf.image(pdf.logo, LEFT, 12, 24)
        pdf.text_at(LEFT + 28, 13, 80, "QUERYCAM", "B", 10, YELLOW)
        pdf.text_at(LEFT + 28, 19, 130, "Forensic Video Analysis Report", "B", 21, WHITE, h=10)
        pdf.text_at(LEFT + 28, 31, 130, f"Report no. {pdf.report_no}", "", 9.5, PALE)

        # Four boxes with the main numbers.
        numbers = [(len(items), "Questions"),
                   (sum(1 for _, found in items if found), "Questions with evidence"),
                   (sum(len(found) for _, found in items), "Exhibits"),
                   (_duration(video), "Video duration")]
        width = (WIDTH - 9) / 4
        for k, (value, name) in enumerate(numbers):
            x = LEFT + k * (width + 3)
            pdf.box(x, 59, width, 18, SOFT)
            pdf.box(x, 59, 1.4, 18, YELLOW)
            pdf.text_at(x + 2, 61.5, width - 2, value, "B", 16, h=8)
            pdf.text_at(x + 2, 69.8, width - 2, name, "", 8.5, GREY)
        pdf.set_y(82)
        pdf.paragraph("The findings in this report were produced by automated analysis. They support an "
                      "investigation and must be confirmed by an investigator from the exhibits and the "
                      "original video.", 9, GREY, h=4.6)
        pdf.ln(4)

        pdf.section(1, "Case information")
        pdf.table([("Case number", ""),  # filled in by hand
                   ("Investigator", investigator or ""),
                   ("Report created", _local_time(now)),
                   ("Questions included", len(items))], (45, 125))
        pdf.ln(7)

        pdf.section(2, "Evidence file")
        pdf.table([("File name", Path(video["video_path"]).name),
                   ("File size", _file_size(video["video_path"])),
                   ("Duration", f"{_duration(video)}, {video['total_frames']} frames at {video['fps']:.2f} FPS"),
                   ("Added to QueryCam", _local_time(video["upload_time"])),
                   ("Detection model", video.get("detector") or "Not recorded (video added before this was saved)"),
                   ("Objects detected", f"{video['object_count']} objects in {video['frame_count']} frames"),
                   ("Session ID", session_id)], (45, 125))
        pdf.ln(7)

        pdf.section(3, "Summary of findings")
        rows = [("Ref.", "Question", "Result", "Page")]
        for number, (record, found) in enumerate(items, 1):
            result = f"{len(found)} exhibit{'s' if len(found) != 1 else ''}" if found else "Nothing found"
            rows.append((f"4.{number}", " ".join(record.query_text.split()), result, pages.get(number, "")))
        pdf.table(rows, (14, 108, 32, 16), has_heading=True)

    def _findings(self, pdf: _ReportPDF, items, include_pictures: bool) -> dict[int, int]:
        """Every question with its answer and exhibits. Returns question number -> page."""
        pages = {}
        pdf.add_page()
        pdf.section(4, "Findings")
        for number, (record, found) in enumerate(items, 1):
            if number > 1:
                pdf.ln(5)
                # Keep the question, its answer and the first row of pictures together.
                first_row = max((e["h"] for e in found[:2]), default=0)
                pdf.keep_together(50 + first_row)
            pages[number] = pdf.page_no()

            pdf.font("B", 11)
            pdf.set_fill_color(*SOFT)
            pdf.multi_cell(WIDTH, 8.5, _safe(f"4.{number}   {' '.join(record.query_text.split())}"),
                           align="L", fill=True, new_x="LMARGIN", new_y="NEXT")
            pdf.ln(1)
            pdf.paragraph(f"Question asked on {_local_time(record.timestamp)}", 8.5, GREY)
            pdf.ln(2)
            self._answer(pdf, record.answer_text, bool(found))
            for i in range(0, len(found), 2):
                self._exhibit_row(pdf, number, i + 1, found[i:i + 2], include_pictures)
        return pages

    @staticmethod
    def _answer(pdf: _ReportPDF, text: str, has_evidence: bool) -> None:
        # The app's hint for the user does not belong in a report.
        text = text.replace("No relevant timestamps found. Try different keywords.",
                            "No matching evidence was found for this question.")
        text = "\n".join(line.strip() for line in text.splitlines() if line.strip())
        page, top = pdf.page_no(), pdf.get_y()
        pdf.paragraph(text, indent=3)
        if pdf.page_no() == page:  # the side line cannot cross a page break
            pdf.box(LEFT, top, 1.2, pdf.get_y() - top, YELLOW if has_evidence else LINE)
        pdf.ln(4)

    @staticmethod
    def _exhibit_row(pdf: _ReportPDF, question: int, first: int, row: list[dict], include_pictures: bool) -> None:
        height = max(e["h"] for e in row)
        caption_h = CAPTION_H + (COLOUR_LINE_H if any(e["colour"] for e in row) else 0)
        pdf.keep_together(height + caption_h)
        y = pdf.get_y()
        for k, exhibit in enumerate(row):
            x = LEFT + k * (WIDTH - EXHIBIT_W)
            if exhibit["jpeg"]:
                pdf.image(exhibit["jpeg"], x + (EXHIBIT_W - exhibit["w"]) / 2, y, exhibit["w"], exhibit["h"])
            elif include_pictures:
                pdf.text_at(x, y + 7, EXHIBIT_W, "Picture not available", "I", 9, GREY, align="C")
            caption_y = y + height
            pdf.box(x, caption_y, EXHIBIT_W, caption_h, SOFT)
            pdf.box(x, caption_y, 24, 5.6, YELLOW)
            pdf.set_draw_color(*LINE)
            pdf.rect(x, y, EXHIBIT_W, height + caption_h)
            pdf.text_at(x, caption_y + 0.3, 24, f"Exhibit {question}.{first + k}", "B", 9, align="C")
            pdf.text_at(x + 24, caption_y + 0.3, EXHIBIT_W - 24, exhibit["timestamp"], "B", 9, align="R")
            pdf.text_at(x, caption_y + 5.7, EXHIBIT_W,
                        f"{exhibit['label'].capitalize()}, {exhibit['cell'] or 'position not saved'}, "
                        f"detection confidence {exhibit['confidence']:.0%}", "", 8.5, GREY)
            if exhibit["colour"]:
                pdf.text_at(x, caption_y + 5.7 + COLOUR_LINE_H, EXHIBIT_W,
                            exhibit["colour"].capitalize() if exhibit["colour"].startswith("colour")
                            else f"Colour: {exhibit['colour']}", "", 8.5, GREY)
        pdf.set_y(y + height + caption_h + 4)

    @staticmethod
    def _notes_and_signature(pdf: _ReportPDF, notes: tuple) -> None:
        pdf.ln(5)
        pdf.section(5, "Notes and limitations", height=125)  # room for section 6 on the same page
        for note in notes:
            pdf.font("", 9.5)
            pdf.cell(7, 5.2, "-")
            pdf.paragraph(note, 9.5, indent=7)
            pdf.ln(0.8)
        pdf.ln(5)

        pdf.section(6, "Review and signature")
        pdf.paragraph("To be completed by the investigator after checking the exhibits against the "
                      "original video.", 9.5, GREY)
        y = pdf.get_y() + 12
        pdf.set_draw_color(*GREY)
        for left_name, right_name in (("Name", "Signature"), ("Designation", "Date"), ("Remarks", None)):
            pdf.text_at(LEFT, y - 5, 26, left_name, "", 9.5)
            pdf.line(LEFT + 26, y, LEFT + 80 if right_name else RIGHT, y)
            if right_name:
                pdf.text_at(LEFT + 88, y - 5, 22, right_name, "", 9.5)
                pdf.line(LEFT + 110, y, RIGHT, y)
            y += 10
