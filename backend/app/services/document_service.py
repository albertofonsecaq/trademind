"""
A PDF or PowerPoint file → sections of its text, each with its page or slide
range (#159, spec #158).

Shared by every path a document arrives by: a file posted to a Telegram
channel, a link to one. A long document is split like a video transcript: each
section is its own message through relevance and distillation, its own
evidence item. Sections are DOCUMENT_PDF_SECTION_PAGES pages of a PDF, or
DOCUMENT_PPTX_SECTION_SLIDES slides of a PowerPoint.

A file that cannot be read raises DocumentNotExtractable with one of the
FailureReason values, and the pipeline records it as a failed message with that
reason (ADR 0005): nothing is dropped silently.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Literal

from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE
from pypdf import PdfReader

from app.core.config import settings
from app.core.content_unavailable import ContentUnavailable


class FailureReason(str, Enum):
    UNSUPPORTED_TYPE = "unsupported_type"  # not a PDF or a .pptx; legacy .ppt included
    TOO_BIG = "too_big"                    # over DOCUMENT_MAX_BYTES
    UNREADABLE = "unreadable"              # damaged, cut short, or not what it claims to be
    ENCRYPTED = "encrypted"                # a PDF that opens only with a password
    TOO_MANY_PAGES = "too_many_pages"      # over DOCUMENT_MAX_PAGES: never truncated
    NO_TEXT_LAYER = "no_text_layer"        # a scan, or slides of pictures: no OCR, no vision


class DocumentNotExtractable(ContentUnavailable):
    """
    A document whose text cannot be had, and why. Its message is the reason a
    failed message shows.

    Given up at once (ADR 0012): the same file gives the same answer every
    time — an encrypted one included, as nobody here will ever have its
    password. All but an unreadable one, which may be a download cut short and
    is retried like any failure.
    """

    def __init__(self, reason: FailureReason, message: str):
        super().__init__(message)
        self.reason = reason

    def can_never_succeed(self) -> bool:
        return self.reason != FailureReason.UNREADABLE


@dataclass(frozen=True)
class DocumentSection:
    """
    Pages (or slides) `first` to `last` of a document, both counted from 1 and
    both included. `index` counts sections from 0, and is the n of the
    section's stable id, `...:document:section_{n}`.
    """
    index: int
    first: int
    last: int
    text: str


@dataclass(frozen=True)
class ExtractedDocument:
    unit: Literal["page", "slide"]
    page_count: int
    sections: list[DocumentSection]


def extract_document(
    path: str | Path,
    *,
    mime_type: str | None = None,
    file_name: str | None = None,
) -> ExtractedDocument:
    """
    The text of the document at `path`, in sections, or DocumentNotExtractable
    saying why not. `file_name` is the name it was posted under, when the path
    is a temp file's; it decides the type when the mime type does not, and it
    is what a failure's reason names.

    Synchronous and CPU-bound: call it from async code through
    asyncio.to_thread.
    """
    name = file_name or Path(path).name
    kind = document_kind(mime_type, name)
    if kind is None:
        raise unsupported_type(name, mime_type)
    size = os.path.getsize(path)
    if size > settings.DOCUMENT_MAX_BYTES:
        raise too_big(name, size)
    if kind == "pdf":
        unit, section_size = "page", settings.DOCUMENT_PDF_SECTION_PAGES
        open_pages, text_of = _pdf_pages, _pdf_page_text
    else:
        unit, section_size = "slide", settings.DOCUMENT_PPTX_SECTION_SLIDES
        open_pages, text_of = _pptx_slides, _slide_text

    try:
        pages = open_pages(path, name)
        # Counted before any text is read: the cap is there to stop the cost.
        if len(pages) > settings.DOCUMENT_MAX_PAGES:
            raise DocumentNotExtractable(
                FailureReason.TOO_MANY_PAGES,
                f"Document {name} has {len(pages)} {unit}s, over the limit of "
                f"{settings.DOCUMENT_MAX_PAGES}",
            )
        texts = [text_of(page) for page in pages]
    except DocumentNotExtractable:
        raise
    except Exception as exc:
        # Whatever pypdf or python-pptx make of a damaged file, or of a page
        # served in place of one: the libraries raise a dozen kinds of error.
        raise DocumentNotExtractable(
            FailureReason.UNREADABLE,
            f"Document {name} cannot be read as a {kind.upper()}: "
            f"{type(exc).__name__}: {exc}",
        ) from exc
    if not any(t.strip() for t in texts):
        raise DocumentNotExtractable(
            FailureReason.NO_TEXT_LAYER,
            f"Document {name} has no text to read in any of its {len(pages)} {unit}s: "
            "a scan or pictures only, and nothing here reads images of text",
        )
    return ExtractedDocument(unit, len(pages), _sections(texts, section_size))


PDF_MIME = "application/pdf"
PPTX_MIME = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
_KIND_BY_MIME = {PDF_MIME: "pdf", PPTX_MIME: "pptx"}
_KIND_BY_EXTENSION = {".pdf": "pdf", ".pptx": "pptx"}


def document_kind(mime_type: str | None, file_name: str) -> str | None:
    """
    "pdf" or "pptx", from the mime type when it names one, else from the file
    name's extension: Telegram and web servers both send documents as
    application/octet-stream often enough.
    """
    mime = (mime_type or "").split(";")[0].strip().lower()
    if mime in _KIND_BY_MIME:
        return _KIND_BY_MIME[mime]
    return _KIND_BY_EXTENSION.get(Path(file_name).suffix.lower())


def unsupported_type(name: str, mime_type: str | None) -> DocumentNotExtractable:
    """
    Why a document of this type is not read. Also for a connector that can
    tell before downloading it, so nothing is downloaded to be turned away.
    """
    return DocumentNotExtractable(
        FailureReason.UNSUPPORTED_TYPE,
        f"Unsupported document type: {name} ({mime_type or 'no mime type'}); "
        "only PDF and PowerPoint .pptx are read",
    )


def too_big(name: str, size: int) -> DocumentNotExtractable:
    """Why a document this size is not read; as unsupported_type, for a connector too."""
    return DocumentNotExtractable(
        FailureReason.TOO_BIG,
        f"Document {name} is {_mb(size)}, over the {_mb(settings.DOCUMENT_MAX_BYTES)} limit",
    )


def _mb(size: int) -> str:
    return f"{size / 1024 / 1024:.1f} MB"


def _pdf_pages(path: str | Path, name: str) -> list:
    reader = PdfReader(str(path))
    # A PDF locked only against editing opens with the empty password, and is
    # read like any other; one that needs a password to open is not.
    if reader.is_encrypted and not reader.decrypt(""):
        raise DocumentNotExtractable(
            FailureReason.ENCRYPTED,
            f"Document {name} is encrypted: it opens only with a password",
        )
    return list(reader.pages)


def _pdf_page_text(page) -> str:
    return page.extract_text() or ""


def _pptx_slides(path: str | Path, name: str) -> list:
    # An encrypted .pptx is not a zip at all, so it fails to open as damaged:
    # unreadable, not encrypted, as nothing tells the two apart.
    return list(Presentation(str(path)).slides)


def _slide_text(slide) -> str:
    texts = [t for shape in slide.shapes for t in _shape_texts(shape)]
    if slide.has_notes_slide:
        # None, not empty, on a notes page whose text box was deleted.
        notes = slide.notes_slide.notes_text_frame
        if notes is not None:
            texts.append(notes.text)
    return "\n".join(t.strip() for t in texts if t.strip())


def _shape_texts(shape) -> list[str]:
    """Every piece of text a shape shows: its own, a table's cells, a group's members."""
    if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
        return [t for member in shape.shapes for t in _shape_texts(member)]
    if shape.has_table:
        return [cell.text for row in shape.table.rows for cell in row.cells]
    if shape.has_text_frame:
        return [shape.text_frame.text]
    return []


def _sections(pages: list[str], size: int) -> list[DocumentSection]:
    """
    Every `size` pages, one section. A section with no text at all is left
    out, and the rest keep the number their pages give them, so a section's
    stable id never depends on what its neighbours held.
    """
    sections = []
    for index, start in enumerate(range(0, len(pages), size)):
        chunk = pages[start:start + size]
        text = "\n\n".join(p.strip() for p in chunk if p.strip())
        if text:
            sections.append(DocumentSection(index, start + 1, start + len(chunk), text))
    return sections
