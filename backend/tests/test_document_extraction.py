"""
A PDF or PowerPoint is read into sections of text with their page or slide
range, or a reason it cannot be (#159, spec #158).

The fixtures under tests/fixtures/documents are written by make_documents.py
there; each test says what its file holds.
"""
from pathlib import Path

import pytest

from app.core.config import settings
from app.services.document_service import (
    DocumentNotExtractable, FailureReason, document_kind, extract_document,
)

DOCUMENTS = Path(__file__).parent / "fixtures" / "documents"
PDF = "application/pdf"
PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"


@pytest.mark.parametrize("mime_type, file_name, kind", [
    (PDF, "anything", "pdf"),
    ("application/pdf; charset=binary", "anything", "pdf"),
    (PPTX, "anything", "pptx"),
    ("application/octet-stream", "Deck.PPTX", "pptx"),
    (None, "report.pdf", "pdf"),
    ("application/vnd.ms-powerpoint", "old.ppt", None),
    ("application/octet-stream", "notes.docx", None),
    (None, "", None),
])
def test_what_kind_of_document_a_mime_type_and_file_name_make(mime_type, file_name, kind):
    assert document_kind(mime_type, file_name) == kind


def test_a_pdf_is_split_into_sections_of_the_configured_number_of_pages(monkeypatch):
    monkeypatch.setattr(settings, "DOCUMENT_PDF_SECTION_PAGES", 10)

    document = extract_document(DOCUMENTS / "report.pdf", mime_type=PDF)

    assert document.unit == "page"
    assert document.page_count == 12
    assert [(s.index, s.first, s.last) for s in document.sections] == [(0, 1, 10), (1, 11, 12)]
    assert "Page 1 says support holds at 10 dollars" in document.sections[0].text
    assert "Page 10 says" in document.sections[0].text
    assert "Page 11 says" not in document.sections[0].text
    assert "Page 12 says support holds at 120 dollars" in document.sections[1].text


def test_a_powerpoint_is_split_into_sections_of_slides_with_its_tables_and_notes(monkeypatch):
    # deck.pptx: a title and body, then a table, then a slide with only notes.
    monkeypatch.setattr(settings, "DOCUMENT_PPTX_SECTION_SLIDES", 2)

    document = extract_document(DOCUMENTS / "deck.pptx", mime_type=PPTX)

    assert document.unit == "slide"
    assert document.page_count == 3
    assert [(s.index, s.first, s.last) for s in document.sections] == [(0, 1, 2), (1, 3, 3)]
    first, second = document.sections
    for words in ("Breakout setups", "Volume confirms the breakout", "AAPL", "182"):
        assert words in first.text
    assert "Risk one percent per trade" in second.text


def test_a_notes_page_without_a_notes_box_is_read_for_the_slide_alone(tmp_path):
    # A deck saved by some tools has a notes page whose body placeholder was
    # deleted: python-pptx then gives no notes text frame at all, not an empty one.
    from pptx import Presentation
    from pptx.util import Inches

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    slide.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(1)).text_frame.text = "NVDA holds 900"
    notes = slide.notes_slide
    body = notes.notes_placeholder
    body._element.getparent().remove(body._element)
    assert notes.notes_text_frame is None
    path = tmp_path / "no notes box.pptx"
    deck.save(path)

    document = extract_document(path, mime_type=PPTX)

    assert "NVDA holds 900" in document.sections[0].text


def test_a_short_document_is_one_section_numbered_zero():
    document = extract_document(DOCUMENTS / "deck.pptx", mime_type=PPTX)

    assert [(s.index, s.first, s.last) for s in document.sections] == [(0, 1, 3)]


def test_a_section_with_no_text_is_left_out_and_the_others_keep_their_numbers(monkeypatch):
    # gaps.pdf: 12 pages, with text on pages 1, 2, 11 and 12 only.
    monkeypatch.setattr(settings, "DOCUMENT_PDF_SECTION_PAGES", 5)

    document = extract_document(DOCUMENTS / "gaps.pdf", mime_type=PDF)

    assert document.page_count == 12
    assert [(s.index, s.first, s.last) for s in document.sections] == [(0, 1, 5), (2, 11, 12)]


def test_without_a_telling_mime_type_the_file_name_says_what_the_document_is(tmp_path):
    named = tmp_path / "upload.bin"
    named.write_bytes((DOCUMENTS / "report.pdf").read_bytes())

    document = extract_document(
        named, mime_type="application/octet-stream", file_name="Weekly Report.PDF",
    )

    assert document.unit == "page"


@pytest.mark.parametrize("mime_type, file_name", [
    ("application/vnd.ms-powerpoint", "old deck.ppt"),  # legacy binary PowerPoint
    ("application/octet-stream", "old deck.ppt"),
    ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", "notes.docx"),
    ("application/zip", "charts.zip"),
    (None, "no extension"),
])
def test_anything_but_a_pdf_or_a_pptx_is_an_unsupported_document_type(tmp_path, mime_type, file_name):
    path = tmp_path / file_name
    path.write_bytes(b"\xd0\xcf\x11\xe0 not something we read")

    with pytest.raises(DocumentNotExtractable) as failure:
        extract_document(path, mime_type=mime_type, file_name=file_name)

    assert failure.value.reason == FailureReason.UNSUPPORTED_TYPE
    assert file_name in str(failure.value)


@pytest.mark.parametrize("fixture, mime_type", [("report.pdf", PDF), ("deck.pptx", PPTX)])
def test_a_file_over_the_size_cap_is_too_big(monkeypatch, fixture, mime_type):
    size = (DOCUMENTS / fixture).stat().st_size
    monkeypatch.setattr(settings, "DOCUMENT_MAX_BYTES", size - 1)

    with pytest.raises(DocumentNotExtractable) as failure:
        extract_document(DOCUMENTS / fixture, mime_type=mime_type)

    assert failure.value.reason == FailureReason.TOO_BIG


def test_a_file_exactly_at_the_size_cap_is_read(monkeypatch):
    monkeypatch.setattr(settings, "DOCUMENT_MAX_BYTES", (DOCUMENTS / "report.pdf").stat().st_size)

    assert extract_document(DOCUMENTS / "report.pdf", mime_type=PDF).page_count == 12


@pytest.mark.parametrize("fixture, mime_type, count", [
    ("report.pdf", PDF, 12), ("deck.pptx", PPTX, 3),
])
def test_a_document_over_the_page_cap_has_too_many_pages_and_is_not_truncated(
    monkeypatch, fixture, mime_type, count,
):
    monkeypatch.setattr(settings, "DOCUMENT_MAX_PAGES", count - 1)

    with pytest.raises(DocumentNotExtractable) as failure:
        extract_document(DOCUMENTS / fixture, mime_type=mime_type)

    assert failure.value.reason == FailureReason.TOO_MANY_PAGES
    assert str(count) in str(failure.value)


def test_a_document_exactly_at_the_page_cap_is_read(monkeypatch):
    monkeypatch.setattr(settings, "DOCUMENT_MAX_PAGES", 12)

    assert extract_document(DOCUMENTS / "report.pdf", mime_type=PDF).page_count == 12


@pytest.mark.parametrize("fixture, mime_type", [
    ("scanned.pdf", PDF),      # rectangles drawn on the page, as a scan is to a text reader
    ("pictures.pptx", PPTX),   # slides holding only a shape without text
])
def test_a_document_with_no_text_to_read_has_no_text_layer(fixture, mime_type):
    with pytest.raises(DocumentNotExtractable) as failure:
        extract_document(DOCUMENTS / fixture, mime_type=mime_type)

    assert failure.value.reason == FailureReason.NO_TEXT_LAYER
    assert fixture in str(failure.value)


def test_an_encrypted_pdf_is_given_up_at_once_not_retried_as_unreadable():
    # encrypted.pdf opens only with the password "secret", which nobody gives us,
    # and nobody ever will: retrying it would only fail the same way each time.
    with pytest.raises(DocumentNotExtractable) as failure:
        extract_document(DOCUMENTS / "encrypted.pdf", mime_type=PDF)

    assert failure.value.reason == FailureReason.ENCRYPTED
    assert "encrypted" in str(failure.value)
    assert failure.value.can_never_succeed()


@pytest.mark.parametrize("file_name, mime_type, content", [
    ("broken.pdf", PDF, b"%PDF-1.4\nthis is where a document would be"),
    ("not really.pdf", PDF, b"<html>a login page served instead</html>"),
    ("broken.pptx", PPTX, b"PK\x03\x04 a zip cut short"),
    ("not really.pptx", PPTX, b"<html>a login page served instead</html>"),
    ("cut short.pdf", PDF, (DOCUMENTS / "report.pdf").read_bytes()[:600]),
])
def test_a_damaged_file_or_one_that_is_not_what_it_claims_is_unreadable(
    tmp_path, file_name, mime_type, content,
):
    path = tmp_path / file_name
    path.write_bytes(content)

    with pytest.raises(DocumentNotExtractable) as failure:
        extract_document(path, mime_type=mime_type)

    assert failure.value.reason == FailureReason.UNREADABLE
    assert file_name in str(failure.value)


@pytest.mark.parametrize("reason, fixture, mime_type, setting, value", [
    (FailureReason.UNSUPPORTED_TYPE, "report.pdf", "application/vnd.ms-powerpoint", None, None),
    (FailureReason.TOO_BIG, "report.pdf", PDF, "DOCUMENT_MAX_BYTES", 1),
    (FailureReason.TOO_MANY_PAGES, "report.pdf", PDF, "DOCUMENT_MAX_PAGES", 1),
    (FailureReason.NO_TEXT_LAYER, "scanned.pdf", PDF, None, None),
])
def test_a_failure_the_same_file_always_gives_is_given_up_at_once(
    monkeypatch, reason, fixture, mime_type, setting, value,
):
    if setting:
        monkeypatch.setattr(settings, setting, value)

    with pytest.raises(DocumentNotExtractable) as failure:
        extract_document(DOCUMENTS / fixture, mime_type=mime_type, file_name="deck.ppt")

    assert failure.value.reason == reason
    assert failure.value.can_never_succeed()


def test_an_unreadable_file_is_retried_as_it_may_be_a_download_cut_short(tmp_path):
    path = tmp_path / "broken.pdf"
    path.write_bytes(b"%PDF-1.4\n")

    with pytest.raises(DocumentNotExtractable) as failure:
        extract_document(path, mime_type=PDF)

    assert not failure.value.can_never_succeed()
    assert failure.value.counts_an_attempt()
