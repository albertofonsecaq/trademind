"""
Tests for #162 (spec #158, Decision 6) — a link to a PDF or PowerPoint file is
ingested like a document posted to the channel.

url_service no longer skips `.pdf` and `.pptx` links, nor a link whose response
says it is one. It downloads the file under DOCUMENT_MAX_BYTES — enforced while
the body streams in, not only by the Content-Length it announces — and the
pipeline reads it into sections exactly as it reads a posted document. A
section's stable id is the link's, then `:document:section_{n}`.

The files are served from this process on the loopback interface, so the real
HTTP client and its streaming run without leaving the machine.
"""
import shutil
import threading
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from app.connectors.base import RawMessage
from app.core.config import settings
from app.models.evidence_item import EvidenceItem
from app.services import ingestion_pipeline, url_service
from app.services.document_service import DocumentNotExtractable, FailureReason
from tests.conftest import FakeSession

DOCUMENTS = Path(__file__).parent / "fixtures" / "documents"
PDF = "application/pdf"
PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
_NOON = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
_ARTICLE = "EURUSD broke above the weekly range on the ECB decision. " * 5
_PAGE = f"<html><head><title>ECB decision</title></head><body><article><p>{_ARTICLE}</p></article></body></html>"


@pytest.fixture(autouse=True)
def usage_log(offline_pipeline):
    return offline_pipeline


def _link(url: str) -> RawMessage:
    """A link exactly as the Telegram connector hands it over."""
    return RawMessage(
        stable_id="telegram:@chan:42:url:0",
        source_config_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        text=None,
        author="someone",
        channel="@chan",
        timestamp=_NOON,
        source_type="telegram",
        content_type="url",
        metadata={"message_id": 42, "url": url},
    )


def _evidence(db: FakeSession) -> list[EvidenceItem]:
    return [e for e in db.added if isinstance(e, EvidenceItem)]


# ── the pipeline, with the download faked ────────────────────────────────────

@pytest.fixture
def downloads(tmp_path, monkeypatch):
    """
    url_service.extract faked: a link downloads the fixture it names to a temp
    file, when documents are asked for; otherwise it is skipped, as url_service
    skips it.
    """
    made: list[Path] = []

    async def _extract(url, *, documents=False):
        if not documents:
            return None
        name = url.rsplit("/", 1)[-1]
        path = tmp_path / f"download-{len(made)}"
        shutil.copy(DOCUMENTS / name, path)
        made.append(path)
        mime = PDF if name.endswith(".pdf") else PPTX
        return url_service.LinkedDocument(path=str(path), mime_type=mime, file_name=name)

    monkeypatch.setattr(ingestion_pipeline.url_service, "extract", _extract)
    return made


class TestALinkedDocumentBecomesEvidenceSectionBySection:
    async def test_each_section_is_its_own_evidence_under_the_links_id(self, downloads, monkeypatch):
        monkeypatch.setattr(settings, "DOCUMENT_PDF_SECTION_PAGES", 10)
        db = FakeSession()

        item = await ingestion_pipeline.process_message(
            db, _link("https://example.com/files/report.pdf"), "stocks", read_documents=True
        )

        items = _evidence(db)
        assert [e.stable_id for e in items] == [
            "telegram:@chan:42:url:0:document:section_0",
            "telegram:@chan:42:url:0:document:section_1",
        ]
        assert item is items[0]
        assert {e.type for e in items} == {"document"}
        assert "Page 12 says support holds at 120 dollars" in items[1].content
        meta = items[1].source_metadata
        assert meta["url"] == "https://example.com/files/report.pdf"
        assert meta["file_name"] == "report.pdf"
        assert (meta["unit"], meta["first"], meta["last"]) == ("page", 11, 12)

    async def test_the_downloaded_file_is_deleted(self, downloads):
        await ingestion_pipeline.process_message(
            FakeSession(), _link("https://example.com/deck.pptx"), "stocks", read_documents=True
        )

        (path,) = downloads
        assert not path.exists()

    async def test_one_that_cannot_be_read_is_a_failed_message_and_its_file_deleted(
        self, downloads
    ):
        db = FakeSession()

        with pytest.raises(DocumentNotExtractable) as failure:
            await ingestion_pipeline.process_message(
                db, _link("https://example.com/scanned.pdf"), "stocks", read_documents=True
            )

        assert failure.value.reason == FailureReason.NO_TEXT_LAYER
        assert _evidence(db) == []
        (path,) = downloads
        assert not path.exists()


class TestTheDocumentFilterDecides:
    """A link to a document is read only by a source whose `document` filter is on, not by its `url` one."""

    @pytest.fixture
    def fetch(self, monkeypatch):
        from types import SimpleNamespace

        async def run(filters: dict, link: RawMessage) -> FakeSession:
            class _Connector:
                async def fetch_new(self, position):
                    yield link

                def repaired_position(self):
                    return None

            monkeypatch.setattr(ingestion_pipeline, "_build_connector", lambda source: _Connector())
            source = SimpleNamespace(
                id=link.source_config_id, content_filters=filters,
                last_fetched_id=None, last_fetched_item_at=None, platform_connection_id=uuid.uuid4(),
            )
            db = FakeSession()
            await ingestion_pipeline.run_fetch_pipeline(
                db, source=source, workspace=SimpleNamespace(topic_scope="stocks")
            )
            return db

        return run

    @pytest.mark.parametrize("filters", [
        {"url": True},                      # a source saved before documents: off
        {"url": True, "document": False},
    ])
    async def test_off_the_link_is_skipped_as_before(self, downloads, fetch, filters):
        db = await fetch(filters, _link("https://example.com/files/report.pdf"))

        assert _evidence(db) == []
        assert downloads == []

    async def test_on_the_link_is_read(self, downloads, fetch):
        db = await fetch({"url": True, "document": True}, _link("https://example.com/files/report.pdf"))

        assert {e.type for e in _evidence(db)} == {"document"}

    async def test_a_page_is_read_whatever_it_says(self, fetch, monkeypatch):
        asked: list = []

        async def _extract(url, *, documents=False):
            asked.append(documents)
            return {"url": url, "title": "ECB decision", "text": _ARTICLE}

        monkeypatch.setattr(ingestion_pipeline.url_service, "extract", _extract)

        db = await fetch({"url": True}, _link("https://example.com/ecb"))

        assert [e.type for e in _evidence(db)] == ["url"]
        assert asked == [False]


# ── url_service, against a site on the loopback interface ────────────────────

class _Site(BaseHTTPRequestHandler):
    """Serves `routes`: path → (content type, body, whether to announce its length)."""
    routes: dict[str, tuple[str, bytes, bool]] = {}
    requested: list[str] = []

    def do_GET(self):
        self.requested.append(self.path)
        content_type, body, announce = self.routes[self.path]
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        if announce:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass    # the client stopped reading, as it should over the cap

    def log_message(self, *args):
        pass


@pytest.fixture
def site(tmp_path, monkeypatch):
    """A site serving whatever a test puts in its routes; temp files land in tmp_path."""
    import tempfile
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    routes: dict = {}
    requested: list = []
    handler = type("Handler", (_Site,), {"routes": routes, "requested": requested})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    yield routes, requested, base
    server.shutdown()
    server.server_close()


def _fixture_bytes(name: str) -> bytes:
    return (DOCUMENTS / name).read_bytes()


class TestALinkToADocumentIsDownloaded:
    async def test_a_pdf_link(self, site):
        routes, _, base = site
        routes["/files/report.pdf"] = (PDF, _fixture_bytes("report.pdf"), True)

        fetched = await url_service.extract(f"{base}/files/report.pdf", documents=True)

        assert isinstance(fetched, url_service.LinkedDocument)
        assert fetched.file_name == "report.pdf"
        assert fetched.mime_type == PDF
        assert Path(fetched.path).read_bytes() == _fixture_bytes("report.pdf")

    async def test_a_pptx_link_served_as_bytes_of_no_particular_type(self, site):
        routes, _, base = site
        routes["/deck.pptx"] = ("application/octet-stream", _fixture_bytes("deck.pptx"), True)

        fetched = await url_service.extract(f"{base}/deck.pptx", documents=True)

        assert isinstance(fetched, url_service.LinkedDocument)
        assert fetched.file_name == "deck.pptx"
        assert Path(fetched.path).read_bytes() == _fixture_bytes("deck.pptx")

    @pytest.mark.parametrize("mime", [PDF, PPTX, f"{PDF}; charset=binary"])
    async def test_a_link_whose_response_says_it_is_one(self, site, mime):
        routes, _, base = site
        routes["/download?id=7"] = (mime, b"%PDF-1.4 not really", True)

        fetched = await url_service.extract(f"{base}/download?id=7", documents=True)

        assert isinstance(fetched, url_service.LinkedDocument)
        assert Path(fetched.path).read_bytes() == b"%PDF-1.4 not really"

    async def test_a_pdf_link_that_answers_with_a_page_is_read_as_the_page(self, site):
        routes, _, base = site
        routes["/report.pdf"] = ("text/html; charset=utf-8", _PAGE.encode(), True)

        fetched = await url_service.extract(f"{base}/report.pdf", documents=True)

        assert fetched["title"] == "ECB decision"

    @pytest.mark.parametrize("path", ["/notes.docx", "/old.ppt", "/sheet.xlsx", "/clip.mp4"])
    async def test_other_files_are_still_skipped_without_a_request(self, site, path):
        routes, requested, base = site
        routes[path] = ("application/octet-stream", b"x" * 10, True)

        assert await url_service.extract(f"{base}{path}", documents=True) is None
        assert requested == []


class TestNotAskedForDocuments:
    """A source that does not read documents skips a link to one, as before #162, without downloading it."""

    @pytest.mark.parametrize("path", ["/files/report.pdf", "/deck.pptx"])
    async def test_a_document_link_by_its_name_is_skipped_without_a_request(self, site, path):
        routes, requested, base = site
        routes[path] = (PDF, _fixture_bytes("report.pdf"), True)

        assert await url_service.extract(f"{base}{path}") is None
        assert requested == []

    async def test_a_link_answering_with_a_document_is_skipped_without_downloading_it(
        self, site, tmp_path
    ):
        routes, _, base = site
        routes["/download?id=7"] = (PDF, _fixture_bytes("report.pdf"), True)

        assert await url_service.extract(f"{base}/download?id=7") is None
        assert list(tmp_path.iterdir()) == []

    async def test_a_page_is_still_read(self, site):
        routes, _, base = site
        routes["/ecb"] = ("text/html; charset=utf-8", _PAGE.encode(), True)

        fetched = await url_service.extract(f"{base}/ecb")

        assert fetched["title"] == "ECB decision"


class TestTheSizeCapHoldsWhileDownloading:
    @pytest.fixture(autouse=True)
    def small_cap(self, monkeypatch):
        monkeypatch.setattr(settings, "DOCUMENT_MAX_BYTES", 1000)

    async def test_a_file_announced_over_it_is_not_downloaded(self, site, tmp_path):
        routes, _, base = site
        routes["/big.pdf"] = (PDF, b"x" * 5000, True)

        with pytest.raises(DocumentNotExtractable) as failure:
            await url_service.extract(f"{base}/big.pdf", documents=True)

        assert failure.value.reason == FailureReason.TOO_BIG
        assert "big.pdf" in str(failure.value)
        assert list(tmp_path.iterdir()) == []

    async def test_a_file_that_does_not_announce_its_size_is_stopped_at_it(self, site, tmp_path):
        routes, _, base = site
        routes["/big.pdf"] = (PDF, b"x" * 50_000, False)

        with pytest.raises(DocumentNotExtractable) as failure:
            await url_service.extract(f"{base}/big.pdf", documents=True)

        assert failure.value.reason == FailureReason.TOO_BIG
        assert list(tmp_path.iterdir()) == []     # the part downloaded is gone

    async def test_a_file_exactly_at_it_is_downloaded(self, site):
        routes, _, base = site
        routes["/edge.pdf"] = (PDF, b"x" * 1000, False)

        fetched = await url_service.extract(f"{base}/edge.pdf", documents=True)

        assert Path(fetched.path).stat().st_size == 1000
