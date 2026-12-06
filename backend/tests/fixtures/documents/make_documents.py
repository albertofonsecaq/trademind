"""
Writes the document fixtures next to this file (#159). Run it again to
regenerate them; the tests read the committed files, so it is never run by
pytest:

    cd backend && python tests/fixtures/documents/make_documents.py

- report.pdf     12 pages, each with a line of text naming its page
- gaps.pdf       12 pages, with text on pages 1, 2, 11 and 12 only
- scanned.pdf    2 pages with a drawn rectangle and no text: no text layer
- encrypted.pdf  1 page, readable only with the password "secret"
- deck.pptx      3 slides: a title and body, a table, and speaker notes
- pictures.pptx  2 slides with nothing but a shape without text

The PDFs are written by hand, so they are byte-for-byte the same every run
except encrypted.pdf, whose encryption is pypdf's own.
"""
from __future__ import annotations

from pathlib import Path

HERE = Path(__file__).parent


def _pdf(page_streams: list[bytes]) -> bytes:
    """A minimal PDF: one page per content stream, Helvetica available to each."""
    n = len(page_streams)
    font_id = 3
    first_page_id = 4
    # Page k is object first_page_id + 2k, its content stream the one after it.
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids ["
        + b" ".join(f"{first_page_id + 2 * k} 0 R".encode() for k in range(n))
        + f"] /Count {n} >>".encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for k, stream in enumerate(page_streams):
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 {font_id} 0 R >> >> "
            f"/Contents {first_page_id + 2 * k + 1} 0 R >>".encode()
        )
        objects.append(
            f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream"
        )

    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref}\n%%EOF\n"
    ).encode()
    return bytes(out)


def _text_stream(text: str) -> bytes:
    return f"BT /F1 18 Tf 72 700 Td ({text}) Tj ET".encode()


def report_pdf() -> bytes:
    return _pdf([
        _text_stream(f"Page {n} says support holds at {n}0 dollars")
        for n in range(1, 13)
    ])


def gaps_pdf() -> bytes:
    return _pdf([
        _text_stream(f"Page {n} has words") if n in (1, 2, 11, 12) else b""
        for n in range(1, 13)
    ])


def scanned_pdf() -> bytes:
    # What a scan looks like to a text extractor: marks on the page, no text.
    return _pdf([b"0 0 0 RG 72 72 468 648 re S", b"0 0 0 RG 100 100 200 200 re S"])


def encrypted_pdf() -> bytes:
    from io import BytesIO

    from pypdf import PdfReader, PdfWriter

    writer = PdfWriter(clone_from=PdfReader(BytesIO(_pdf([_text_stream("A secret page")]))))
    writer.encrypt(user_password="secret", owner_password="secret")
    buffer = BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def deck_pptx(path: Path) -> None:
    from pptx import Presentation
    from pptx.util import Inches

    deck = Presentation()
    title_and_body = deck.slide_layouts[1]
    blank = deck.slide_layouts[6]

    slide = deck.slides.add_slide(title_and_body)
    slide.shapes.title.text = "Breakout setups"
    slide.placeholders[1].text = "Volume confirms the breakout"

    slide = deck.slides.add_slide(blank)
    table = slide.shapes.add_table(2, 2, Inches(1), Inches(1), Inches(4), Inches(1)).table
    table.cell(0, 0).text = "Ticker"
    table.cell(0, 1).text = "Stop"
    table.cell(1, 0).text = "AAPL"
    table.cell(1, 1).text = "182"

    slide = deck.slides.add_slide(blank)
    slide.notes_slide.notes_text_frame.text = "Risk one percent per trade"

    deck.save(path)


def pictures_pptx(path: Path) -> None:
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE
    from pptx.util import Inches

    deck = Presentation()
    for _ in range(2):
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(1), Inches(1), Inches(2), Inches(2))
    deck.save(path)


def main() -> None:
    (HERE / "report.pdf").write_bytes(report_pdf())
    (HERE / "gaps.pdf").write_bytes(gaps_pdf())
    (HERE / "scanned.pdf").write_bytes(scanned_pdf())
    (HERE / "encrypted.pdf").write_bytes(encrypted_pdf())
    deck_pptx(HERE / "deck.pptx")
    pictures_pptx(HERE / "pictures.pptx")


if __name__ == "__main__":
    main()
