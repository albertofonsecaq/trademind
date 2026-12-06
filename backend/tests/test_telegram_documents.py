"""
Tests for #161 (spec #158) — a PDF or PowerPoint posted to a Telegram channel
becomes evidence, section by section.

The connector downloads the file and hands it over as a `document` message;
the pipeline reads it into sections (document_service, #159), and each section
goes through relevance and distillation as its own message and its own
evidence item, `telegram:{channel}:{msg_id}:document:section_{n}`. A document
that cannot be read is a failed message with its reason, never dropped.
"""
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from telethon.tl.types import (
    Document, DocumentAttributeAudio, DocumentAttributeFilename, DocumentAttributeSticker,
    DocumentAttributeVideo, InputStickerSetEmpty, Message, MessageMediaDocument, PeerChannel,
)

from app.connectors.base import FetchPosition, RawMessage
from app.connectors.telegram import TelegramConnector
from app.core.config import settings
from app.models.evidence_item import EvidenceItem
from app.services import ingestion_pipeline
from app.services.document_service import DocumentNotExtractable, FailureReason
from tests.conftest import FakeSession
from tests.test_telegram_links import FakeWorkspace

DOCUMENTS = Path(__file__).parent / "fixtures" / "documents"
PDF = "application/pdf"
PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
_NOON = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def usage_log(offline_pipeline):
    return offline_pipeline


def _downloaded(tmp_path: Path, fixture: str) -> str:
    """A copy of a fixture where the connector would have downloaded it: the pipeline deletes it."""
    path = tmp_path / f"download-{fixture}"
    shutil.copy(DOCUMENTS / fixture, path)
    return str(path)


def _document(path: str, file_name: str, mime_type: str | None, **over) -> RawMessage:
    """A document exactly as the Telegram connector hands it over."""
    fields = {
        "stable_id": "telegram:@chan:42:document",
        "source_config_id": uuid.uuid4(),
        "workspace_id": uuid.uuid4(),
        "text": "Weekly levels, see attached",
        "author": "someone",
        "channel": "@chan",
        "timestamp": _NOON,
        "source_type": "telegram",
        "content_type": "document",
        "metadata": {
            "message_id": 42, "document_path": path,
            "file_name": file_name, "mime_type": mime_type,
        },
    }
    return RawMessage(**{**fields, **over})


def _evidence(db: FakeSession) -> list[EvidenceItem]:
    return [e for e in db.added if isinstance(e, EvidenceItem)]


class TestADocumentBecomesEvidenceSectionBySection:
    async def test_each_section_of_a_pdf_is_its_own_evidence(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "DOCUMENT_PDF_SECTION_PAGES", 10)
        db = FakeSession()

        await ingestion_pipeline.process_message(
            db, _document(_downloaded(tmp_path, "report.pdf"), "report.pdf", PDF), "stocks"
        )

        items = _evidence(db)
        assert [e.stable_id for e in items] == [
            "telegram:@chan:42:document:section_0",
            "telegram:@chan:42:document:section_1",
        ]
        assert {e.type for e in items} == {"document"}
        assert "Page 12 says support holds at 120 dollars" in items[1].content
        assert items[1].source_metadata["file_name"] == "report.pdf"
        assert (items[1].source_metadata["first"], items[1].source_metadata["last"]) == (11, 12)
        assert items[1].source_metadata["unit"] == "page"
        assert items[1].message_timestamp == _NOON

    async def test_a_powerpoint_records_its_slide_range(self, tmp_path):
        db = FakeSession()

        await ingestion_pipeline.process_message(
            db, _document(_downloaded(tmp_path, "deck.pptx"), "Deck.pptx", PPTX), "stocks"
        )

        (item,) = _evidence(db)
        assert item.stable_id == "telegram:@chan:42:document:section_0"
        meta = item.source_metadata
        assert (meta["unit"], meta["first"], meta["last"]) == ("slide", 1, 3)
        assert "Breakout setups" in item.content

    async def test_the_downloaded_file_is_deleted_and_its_path_not_kept(self, tmp_path):
        path = _downloaded(tmp_path, "report.pdf")
        db = FakeSession()

        await ingestion_pipeline.process_message(db, _document(path, "report.pdf", PDF), "stocks")

        assert not Path(path).exists()
        assert all("document_path" not in e.source_metadata for e in _evidence(db))

    async def test_a_section_already_held_is_not_paid_for_again(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "DOCUMENT_PDF_SECTION_PAGES", 10)
        db = FakeWorkspace(already_held=("telegram:@chan:42:document:section_0",))

        await ingestion_pipeline.process_message(
            db, _document(_downloaded(tmp_path, "report.pdf"), "report.pdf", PDF), "stocks"
        )

        assert [e.stable_id for e in _evidence(db)] == ["telegram:@chan:42:document:section_1"]


class TestTheDocumentFilterDecides:
    """A document is ingested only by a source whose `document` filter is on, never by its `text` one."""

    @pytest.mark.parametrize("filters, allowed", [
        ({"text": True, "document": True}, True),
        ({"text": True, "document": False}, False),
        ({"text": True}, False),            # a source saved before documents: off
        ({"text": False, "document": True}, True),
    ])
    def test_by_its_own_filter(self, filters, allowed):
        msg = _document("/nowhere", "report.pdf", PDF)

        assert ingestion_pipeline._content_type_allowed(msg, filters) is allowed

    def test_new_sources_start_with_it_off(self):
        from app.api.sources import SourceCreateRequest
        from app.models.source_config import SourceConfig

        assert SourceCreateRequest.model_fields["content_filters"].default["document"] is False
        default = SourceConfig.__table__.c.content_filters.default.arg
        assert default(None)["document"] is False


class TestASectionThatFails:
    @pytest.fixture
    def relevance_fails_on(self, monkeypatch):
        """The relevance check raises for any section containing one of these words."""
        failing: list[str] = []

        async def _on_topic(text, topic_scope):
            if any(word in text for word in failing):
                raise RuntimeError("relevance service unavailable")
            return True, "about a stock", {"input_tokens": 10, "output_tokens": 2}

        monkeypatch.setattr(ingestion_pipeline.relevance_service, "is_on_topic", _on_topic)
        monkeypatch.setattr(settings, "DOCUMENT_PDF_SECTION_PAGES", 10)
        return failing

    async def test_does_not_undo_the_others(self, tmp_path, relevance_fails_on):
        relevance_fails_on.append("Page 12")
        db = FakeSession()

        with pytest.raises(ingestion_pipeline.SectionsFailed):
            await ingestion_pipeline.process_message(
                db, _document(_downloaded(tmp_path, "report.pdf"), "report.pdf", PDF), "stocks"
            )

        assert db.savepoints == ["enter", "release", "enter", "rollback"]

    async def test_the_rest_are_read_and_then_the_document_fails(self, tmp_path, relevance_fails_on):
        # One failed section, and the rest stored, used to be only a line in the
        # log: the document was never retried and the section was lost (ADR 0005).
        relevance_fails_on.append("Page 10 says")     # section 0 only
        db = FakeSession()

        with pytest.raises(ingestion_pipeline.SectionsFailed, match="relevance service unavailable") as failure:
            await ingestion_pipeline.process_message(
                db, _document(_downloaded(tmp_path, "report.pdf"), "report.pdf", PDF), "stocks"
            )

        assert db.savepoints == ["enter", "rollback", "enter", "release"]
        assert "section_0" in str(failure.value)
        assert "report.pdf" in str(failure.value)

    async def test_when_every_section_fails_the_document_is_a_failed_message(
        self, tmp_path, relevance_fails_on
    ):
        relevance_fails_on.append("Page")

        with pytest.raises(ingestion_pipeline.SectionsFailed, match="relevance service unavailable"):
            await ingestion_pipeline.process_message(
                FakeSession(), _document(_downloaded(tmp_path, "report.pdf"), "report.pdf", PDF), "stocks"
            )

    async def test_a_failure_that_ends_the_run_is_raised_at_once(self, tmp_path, monkeypatch):
        import anthropic
        import httpx
        monkeypatch.setattr(settings, "DOCUMENT_PDF_SECTION_PAGES", 10)
        asked: list[str] = []

        async def _on_topic(text, topic_scope):
            asked.append(text)
            raise anthropic.AuthenticationError(
                "invalid x-api-key",
                response=httpx.Response(401, request=httpx.Request("POST", "https://api.anthropic.com")),
                body=None,
            )

        monkeypatch.setattr(ingestion_pipeline.relevance_service, "is_on_topic", _on_topic)

        with pytest.raises(anthropic.AuthenticationError):
            await ingestion_pipeline.process_message(
                FakeSession(), _document(_downloaded(tmp_path, "report.pdf"), "report.pdf", PDF), "stocks"
            )
        assert len(asked) == 1

    async def test_a_fetch_records_the_document_and_keeps_the_sections_it_stored(
        self, tmp_path, relevance_fails_on, monkeypatch
    ):
        """The fetch's own savepoint around the document is not rolled back: the next
        attempt finds the stored sections and skips them as duplicates."""
        from types import SimpleNamespace
        from app.models.failed_message import FailedMessage

        relevance_fails_on.append("Page 12")
        document = _document(_downloaded(tmp_path, "report.pdf"), "report.pdf", PDF)

        class _Connector:
            async def fetch_new(self, position):
                yield document

            def repaired_position(self):
                return None

        monkeypatch.setattr(ingestion_pipeline, "_build_connector", lambda source: _Connector())
        source = SimpleNamespace(
            id=document.source_config_id, content_filters={"document": True},
            last_fetched_id=None, last_fetched_item_at=None, platform_connection_id=uuid.uuid4(),
        )
        db = FakeSession()

        outcome = await ingestion_pipeline.run_fetch_pipeline(
            db, source=source, workspace=SimpleNamespace(topic_scope="stocks")
        )

        assert (outcome.ingested, outcome.failed) == (0, 1)
        (recorded,) = [r for r in db.added if isinstance(r, FailedMessage)]
        assert recorded.stable_id == "telegram:@chan:42:document"
        # The fetch's savepoint, then each section's: section_0 is kept, and
        # so is the fetch's savepoint around it.
        assert db.savepoints[:6] == ["enter", "enter", "release", "enter", "rollback", "release"]


class TestADocumentThatCannotBeReadIsAFailedMessage:
    @pytest.mark.parametrize("fixture, file_name, mime_type, reason", [
        ("scanned.pdf", "scanned.pdf", PDF, FailureReason.NO_TEXT_LAYER),
        ("report.pdf", "notes.docx", "application/octet-stream", FailureReason.UNSUPPORTED_TYPE),
        ("encrypted.pdf", "encrypted.pdf", PDF, FailureReason.ENCRYPTED),
    ])
    async def test_with_its_reason_and_its_file_deleted(
        self, tmp_path, fixture, file_name, mime_type, reason
    ):
        path = _downloaded(tmp_path, fixture)
        db = FakeSession()

        with pytest.raises(DocumentNotExtractable) as failure:
            await ingestion_pipeline.process_message(db, _document(path, file_name, mime_type), "stocks")

        assert failure.value.reason == reason
        assert _evidence(db) == []
        assert not Path(path).exists()

    async def test_over_the_page_cap(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "DOCUMENT_MAX_PAGES", 5)

        with pytest.raises(DocumentNotExtractable) as failure:
            await ingestion_pipeline.process_message(
                FakeSession(), _document(_downloaded(tmp_path, "report.pdf"), "report.pdf", PDF), "stocks"
            )

        assert failure.value.reason == FailureReason.TOO_MANY_PAGES


class TestRelevanceReadsTheWholeSection:
    """
    The relevance check reads at most 1500 characters of what it is given, and a
    section can hold twenty times that: a section is judged window by window,
    on topic if any window is.
    """

    _FILLER = "The committee met and discussed the agenda for next year. " * 30   # ~1800 chars

    @pytest.fixture
    def relevance(self, monkeypatch):
        """On topic for text naming AAPL; every text it was shown, which must fit what it reads."""
        shown: list[str] = []

        async def _on_topic(text, topic_scope):
            shown.append(text)
            if "AAPL" in text:
                return True, "about a stock", {"input_tokens": 10, "output_tokens": 2}
            return False, "not about trading", {"input_tokens": 10, "output_tokens": 2}

        monkeypatch.setattr(ingestion_pipeline.relevance_service, "is_on_topic", _on_topic)
        return shown

    def _deck(self, tmp_path: Path, text: str) -> str:
        from pptx import Presentation
        from pptx.util import Inches

        deck = Presentation()
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        slide.shapes.add_textbox(Inches(1), Inches(1), Inches(8), Inches(5)).text_frame.text = text
        path = tmp_path / "minutes.pptx"
        deck.save(path)
        return str(path)

    async def test_trading_content_past_the_first_window_is_found(self, tmp_path, relevance, usage_log):
        text = self._FILLER * 2 + "AAPL breaks out above 190 on volume."
        item = await ingestion_pipeline.process_message(
            FakeSession(), _document(self._deck(tmp_path, text), "minutes.pptx", PPTX), "stocks"
        )

        assert item.is_on_topic is True
        assert item.relevance_reason == "about a stock"
        assert all(len(shown) <= 1500 for shown in relevance)
        assert "AAPL" in relevance[-1]
        assert len(relevance) == 3
        assert [e.task_type for e in usage_log.added] == ["relevance_filter"] * 3

    async def test_it_stops_at_the_first_window_on_topic(self, tmp_path, relevance, usage_log):
        text = "AAPL breaks out above 190 on volume. " + self._FILLER * 2

        item = await ingestion_pipeline.process_message(
            FakeSession(), _document(self._deck(tmp_path, text), "minutes.pptx", PPTX), "stocks"
        )

        assert item.is_on_topic is True
        assert len(relevance) == 1

    async def test_a_section_with_nothing_on_topic_is_judged_off_topic(self, tmp_path, relevance):
        item = await ingestion_pipeline.process_message(
            FakeSession(), _document(self._deck(tmp_path, self._FILLER * 2), "minutes.pptx", PPTX), "stocks"
        )

        assert item.is_on_topic is False
        assert item.relevance_reason == "not about trading"
        assert len(relevance) == 3

    async def test_a_text_message_is_judged_as_before_in_one_call(self, relevance):
        text = self._FILLER * 2 + "AAPL breaks out above 190 on volume."
        message = RawMessage(
            stable_id="telegram:@chan:43", source_config_id=uuid.uuid4(), workspace_id=uuid.uuid4(),
            text=text, author="someone", channel="@chan", timestamp=_NOON,
            source_type="telegram", content_type="text",
        )

        await ingestion_pipeline.process_message(FakeSession(), message, "stocks")

        assert relevance == [text]


class TestProcessDocumentIsTheOneWayIn:
    """What a link to a document (#162) will call with the file it downloaded."""

    async def test_sections_take_the_stable_id_they_are_given(self, tmp_path):
        path = _downloaded(tmp_path, "deck.pptx")
        link = _document(path, "unused", None, stable_id="telegram:@chan:42:url:0:document",
                         content_type="url", metadata={"url": "https://example.com/deck.pptx"})
        db = FakeSession()

        item = await ingestion_pipeline.process_document(
            db, link, path, "stocks", mime_type=None, file_name="deck.pptx",
        )

        assert item.stable_id == "telegram:@chan:42:url:0:document:section_0"
        assert item.type == "document"
        assert item.source_metadata["url"] == "https://example.com/deck.pptx"
        assert item.source_metadata["file_name"] == "deck.pptx"
        assert Path(path).exists()      # deleted by whoever downloaded it


# ── the connector ────────────────────────────────────────────────────────────

class _FakeTelegramClient:
    """A channel holding some messages; a download writes the fixture a message's document stands for."""

    def __init__(self, held: dict[int, Message], files: dict[int, Path]):
        self._held = held
        self._files = files
        self.downloads: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get_messages(self, entity, ids):
        return self._held.get(ids)

    async def iter_messages(self, entity, **kwargs):
        for msg in self._held.values():
            yield msg

    async def download_media(self, media, path):
        doc_id = media.id
        self.downloads.append(path)
        shutil.copy(self._files[doc_id], path)
        return path


def _telegram_document(
    msg_id: int, file_name: str, mime_type: str, size: int, caption: str = "", attributes=()
) -> Message:
    document = Document(
        id=msg_id, access_hash=0, file_reference=b"", date=_NOON, mime_type=mime_type,
        size=size, dc_id=1,
        attributes=[DocumentAttributeFilename(file_name=file_name), *attributes],
    )
    msg = Message(
        id=msg_id, peer_id=PeerChannel(123), date=_NOON, message=caption,
        media=MessageMediaDocument(document=document),
    )
    msg._text = msg.message      # a detached Message resolves .text lazily via a client
    return msg


def _connector(filters: dict, held: list[Message], files: dict[int, Path]) -> TelegramConnector:
    c = TelegramConnector(
        source_config_id=uuid.uuid4(), workspace_id=uuid.uuid4(), channel_identifier="@chan",
        api_id=1, api_hash="x", session_string="x", content_filters=filters,
    )
    client = _FakeTelegramClient({m.id: m for m in held}, files)
    c._resolve_identifier = lambda: "entity"
    c._client = lambda: client
    c.fake_client = client
    return c


async def _fetched(connector: TelegramConnector) -> list[RawMessage]:
    return [raw async for raw in connector.fetch_new(FetchPosition())]


class TestTheConnectorHandsOverADocument:
    async def test_a_pdf_is_downloaded_and_handed_over(self):
        msg = _telegram_document(42, "report.pdf", PDF, size=2000, caption="Levels for the week")
        c = _connector({"document": True}, [msg], {42: DOCUMENTS / "report.pdf"})

        (raw,) = await _fetched(c)

        assert raw.stable_id == "telegram:@chan:42:document"
        assert raw.content_type == "document"
        assert raw.text == "Levels for the week"
        assert raw.fetch_failure is None
        assert raw.metadata["file_name"] == "report.pdf"
        assert raw.metadata["mime_type"] == PDF
        path = Path(raw.metadata["document_path"])
        assert path.read_bytes() == (DOCUMENTS / "report.pdf").read_bytes()
        path.unlink()

    async def test_not_when_the_document_filter_is_off(self):
        msg = _telegram_document(42, "report.pdf", PDF, size=2000)
        c = _connector({"text": True, "video": True}, [msg], {42: DOCUMENTS / "report.pdf"})

        assert await _fetched(c) == []
        assert c.fake_client.downloads == []

    @pytest.mark.parametrize("mime_type, attributes", [
        ("video/mp4", [DocumentAttributeVideo(duration=3, w=10, h=10)]),
        ("image/webp", [DocumentAttributeSticker(alt="", stickerset=InputStickerSetEmpty())]),
        ("audio/ogg", [DocumentAttributeAudio(duration=3, voice=True)]),
        ("audio/mpeg", [DocumentAttributeAudio(duration=3)]),
    ])
    async def test_not_for_a_video_a_sticker_or_a_sound(self, mime_type, attributes):
        msg = _telegram_document(42, "clip", mime_type, size=2000, attributes=attributes)
        c = _connector({"document": True}, [msg], {42: DOCUMENTS / "report.pdf"})

        assert await _fetched(c) == []
        assert c.fake_client.downloads == []

    @pytest.mark.parametrize("file_name, mime_type", [
        ("chart.png", "image/png"),          # a picture sent as a file, uncompressed
        ("chart.jpg", "image/jpeg"),
        ("chart.webp", "image/webp"),        # not a sticker: no sticker attribute
        ("clip.mov", "video/quicktime"),     # no video attribute either
        ("track.mp3", "audio/mpeg"),         # nor an audio one
    ])
    async def test_not_for_a_picture_a_clip_or_a_sound_sent_as_a_file(self, file_name, mime_type):
        # Media the other filters are for: recorded as unsupported documents,
        # they would bury the documents that are.
        msg = _telegram_document(42, file_name, mime_type, size=2000)
        c = _connector({"document": True}, [msg], {42: DOCUMENTS / "report.pdf"})

        assert await _fetched(c) == []
        assert c.fake_client.downloads == []

    async def test_over_the_size_cap_it_is_a_failure_and_never_downloaded(self, monkeypatch):
        monkeypatch.setattr(settings, "DOCUMENT_MAX_BYTES", 1000)
        msg = _telegram_document(42, "huge.pdf", PDF, size=1001)
        c = _connector({"document": True}, [msg], {42: DOCUMENTS / "report.pdf"})

        (raw,) = await _fetched(c)

        assert raw.stable_id == "telegram:@chan:42:document"
        assert isinstance(raw.fetch_failure, DocumentNotExtractable)
        assert raw.fetch_failure.reason == FailureReason.TOO_BIG
        assert raw.fetch_failure.can_never_succeed()
        assert "huge.pdf" in str(raw.fetch_failure)
        assert c.fake_client.downloads == []

    async def test_an_unsupported_type_is_a_failure_and_never_downloaded(self):
        msg = _telegram_document(42, "notes.docx", "application/octet-stream", size=2000)
        c = _connector({"document": True}, [msg], {42: DOCUMENTS / "report.pdf"})

        (raw,) = await _fetched(c)

        assert raw.fetch_failure.reason == FailureReason.UNSUPPORTED_TYPE
        assert "notes.docx" in str(raw.fetch_failure)
        assert c.fake_client.downloads == []


    async def test_a_download_that_fails_is_a_failure_to_retry(self):
        msg = _telegram_document(42, "report.pdf", PDF, size=2000)
        c = _connector({"document": True}, [msg], {})     # no file: the download raises

        (raw,) = await _fetched(c)

        assert "report.pdf could not be downloaded" in str(raw.fetch_failure)
        assert not raw.fetch_failure.can_never_succeed()
        assert "document_path" not in raw.metadata
        (download,) = c.fake_client.downloads
        assert not Path(download).exists()

    async def test_a_download_cancelled_halfway_leaves_no_file(self):
        import asyncio

        msg = _telegram_document(42, "report.pdf", PDF, size=2000)
        c = _connector({"document": True}, [msg], {})
        started: list[str] = []

        async def _cancelled(media, path):
            started.append(path)
            Path(path).write_bytes(b"%PDF-1.4 half of it")
            raise asyncio.CancelledError     # the poller shutting down mid-download

        c.fake_client.download_media = _cancelled

        with pytest.raises(asyncio.CancelledError):
            await _fetched(c)

        (download,) = started
        assert not Path(download).exists()


class TestTheConnectorFetchesADocumentAgain:
    async def test_hands_back_the_document_asked_for(self):
        msg = _telegram_document(42, "deck.pptx", PPTX, size=2000, caption="see deck")
        c = _connector({"text": True, "document": True}, [msg], {42: DOCUMENTS / "deck.pptx"})

        raw = await c.fetch_one("telegram:@chan:42:document")

        assert raw.content_type == "document"
        path = Path(raw.metadata["document_path"])
        assert path.exists()
        path.unlink()

    async def test_the_document_downloaded_for_a_part_not_asked_for_is_deleted(self):
        msg = _telegram_document(42, "deck.pptx", PPTX, size=2000, caption="see deck")
        c = _connector({"text": True, "document": True}, [msg], {42: DOCUMENTS / "deck.pptx"})

        raw = await c.fetch_one("telegram:@chan:42")

        assert raw.content_type == "text"
        (download,) = c.fake_client.downloads
        assert not Path(download).exists()
