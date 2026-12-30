import io
import os
import secrets
from datetime import datetime

import qrcode
from flask import current_app
from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.utils import ImageReader, simpleSplit
from reportlab.pdfgen import canvas

NAVY = HexColor("#1B2A5C")
GOLD = HexColor("#B8912F")
RED = HexColor("#B3262E")
GREY = HexColor("#4B5563")
CREAM = HexColor("#FBF8F1")


def new_certificate_id(year):
    return f"COREX-{year}-{secrets.token_hex(4).upper()}"


def _logo_path(filename):
    path = os.path.join(current_app.root_path, "static", "img", filename)
    return path if os.path.exists(path) else None


def _qr_image(data):
    buffer = io.BytesIO()
    qrcode.make(data).save(buffer, format="PNG")
    buffer.seek(0)
    return ImageReader(buffer)


def _draw_corner(pdf, x, y, flip_x, flip_y):
    size = 26
    dx = size if flip_x else -size
    dy = size if flip_y else -size
    pdf.setStrokeColor(GOLD)
    pdf.setLineWidth(1.4)
    pdf.line(x, y, x + dx, y)
    pdf.line(x, y, x, y + dy)
    pdf.setFillColor(GOLD)
    pdf.circle(x, y, 3, stroke=0, fill=1)


def _fit_font(pdf, text, font, max_size, min_size, max_width):
    size = max_size
    while size > min_size and pdf.stringWidth(text, font, size) > max_width:
        size -= 1
    pdf.setFont(font, size)


def build_certificate_pdf(
    *,
    student_name,
    roll_no,
    event_title,
    department,
    organiser,
    venue,
    event_date,
    certificate_id,
    verify_url,
    signatory_name,
    signatory_designation,
    team_name="",
    verified_team_participants=None,
):
    buffer = io.BytesIO()
    width, height = landscape(A4)
    pdf = canvas.Canvas(buffer, pagesize=(width, height))
    pdf.setTitle(f"Certificate of Participation - {certificate_id}")
    pdf.setAuthor("COREX · SDNB Vaishnav College for Women")

    pdf.setFillColor(CREAM)
    pdf.rect(0, 0, width, height, stroke=0, fill=1)

    pdf.setStrokeColor(NAVY)
    pdf.setLineWidth(3)
    pdf.rect(22, 22, width - 44, height - 44, stroke=1, fill=0)
    pdf.setStrokeColor(GOLD)
    pdf.setLineWidth(1)
    pdf.rect(32, 32, width - 64, height - 64, stroke=1, fill=0)

    _draw_corner(pdf, 42, height - 42, True, False)
    _draw_corner(pdf, width - 42, height - 42, False, False)
    _draw_corner(pdf, 42, 42, True, True)
    _draw_corner(pdf, width - 42, 42, False, True)

    sdnb = _logo_path("sdnb_logo.png")
    facep = _logo_path("facep_logo.png")
    if sdnb:
        pdf.drawImage(sdnb, 70, height - 150, width=90, height=90, preserveAspectRatio=True, mask="auto")
    if facep:
        pdf.drawImage(facep, width - 70 - 150, height - 130, width=150, height=60, preserveAspectRatio=True, mask="auto")

    pdf.setFillColor(NAVY)
    pdf.setFont("Helvetica-Bold", 13)
    pdf.drawCentredString(width / 2, height - 80, "SHRIMATHI DEVKUNVAR NANALAL BHATT VAISHNAV COLLEGE FOR WOMEN")
    pdf.setFont("Helvetica", 11)
    pdf.drawCentredString(width / 2, height - 96, "(AUTONOMOUS) · COREX Campus Portal")

    pdf.setFillColor(RED)
    pdf.setFont("Times-Bold", 34)
    pdf.drawCentredString(width / 2, height - 165, "CERTIFICATE OF PARTICIPATION")
    pdf.setStrokeColor(GOLD)
    pdf.setLineWidth(1)
    pdf.line(width / 2 - 140, height - 178, width / 2 + 140, height - 178)

    pdf.setFillColor(GREY)
    pdf.setFont("Times-Italic", 16)
    pdf.drawCentredString(width / 2, height - 210, "This is to certify that")

    pdf.setFillColor(NAVY)
    _fit_font(pdf, student_name, "Times-Bold", 30, 16, 560)
    pdf.drawCentredString(width / 2, height - 250, student_name)

    pdf.setFillColor(GREY)
    pdf.setFont("Helvetica", 12)
    detail = f"Roll No. {roll_no}  ·  {department}" if roll_no else department
    pdf.drawCentredString(width / 2, height - 270, detail)

    body = (
        f"has actively participated in \u201c{event_title}\u201d, organised by {organiser} "
        f"in the department of {department}, held at {venue} on {event_date}. "
        "Attendance for this programme has been verified by the organising team."
    )
    body_font_size = 12 if team_name else 15
    body_width = width - 200 if team_name else width - 260
    pdf.setFont("Times-Roman", body_font_size)
    lines = simpleSplit(body, "Times-Roman", body_font_size, body_width)
    y = height - 305
    for line in lines:
        pdf.drawCentredString(width / 2, y, line)
        y -= body_font_size + 6

    if team_name:
        y -= 2
        pdf.setFillColor(NAVY)
        _fit_font(pdf, f"Team: {team_name}", "Helvetica-Bold", 10, 8, width - 160)
        pdf.drawCentredString(width / 2, y, f"Team: {team_name}")
        y -= 13
        pdf.setFillColor(GREY)
        pdf.setFont("Helvetica-Bold", 9)
        pdf.drawCentredString(width / 2, y, "Participation: Team Participant")
        y -= 13
        participants = verified_team_participants or []
        if participants:
            pdf.setFillColor(GREY)
            pdf.setFont("Helvetica-Bold", 8)
            pdf.drawCentredString(width / 2, y, "Individually verified team participants")
            y -= 12
            pdf.setFont("Helvetica", 8)
            column_width = (width - 150) / 3
            for index, name in enumerate(participants):
                column = index % 3
                row = index // 3
                x = 75 + column * column_width
                _fit_font(pdf, name, "Helvetica", 7, 5, column_width - 12)
                pdf.drawString(x, y - row * 8, name)
            y -= ((len(participants) + 2) // 3) * 8

    sig_x = width - 250
    sig_y = 118
    pdf.setStrokeColor(NAVY)
    pdf.setLineWidth(1)
    pdf.line(sig_x - 110, sig_y, sig_x + 110, sig_y)
    pdf.setFillColor(NAVY)
    pdf.setFont("Helvetica-Bold", 12)
    pdf.drawCentredString(sig_x, sig_y - 16, signatory_name or " ")
    pdf.setFont("Helvetica", 11)
    pdf.setFillColor(GREY)
    pdf.drawCentredString(sig_x, sig_y - 31, signatory_designation or "Authorised Signatory")

    qr = _qr_image(verify_url)
    pdf.drawImage(qr, 60, 58, width=72, height=72, mask="auto")
    pdf.setFillColor(NAVY)
    pdf.setFont("Helvetica-Bold", 10)
    pdf.drawString(145, 112, f"Certificate ID: {certificate_id}")
    pdf.setFont("Helvetica", 9)
    pdf.setFillColor(GREY)
    pdf.drawString(145, 98, "Scan the QR code to verify this certificate.")
    pdf.drawString(145, 85, f"Issued on {datetime.now().strftime('%d-%m-%Y')}")

    pdf.setFont("Helvetica", 8)
    pdf.drawCentredString(width / 2, 40, "Issued through COREX · SDNB Vaishnav College for Women, Chennai")

    pdf.showPage()
    pdf.save()
    buffer.seek(0)
    return buffer