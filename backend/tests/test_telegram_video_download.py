"""
Tests for #164 — a Telegram video is downloaded to a temp file the pipeline
deletes after processing; a download that fails or is cancelled halfway leaves
no file behind, and a cancellation goes on to the caller.
"""
import asyncio
from pathlib import Path

import pytest
from telethon.errors import AuthKeyUnregisteredError
from telethon.tl.types import DocumentAttributeVideo

from app.core.content_unavailable import ContentUnavailable
from app.services import ingestion_pipeline
from tests.conftest import FakeSession, rpc_error
from tests.test_telegram_documents import (
    DOCUMENTS, _connector, _FakeTelegramClient, _fetched, _telegram_document,
)

MP4 = "video/mp4"


def _telegram_video(msg_id: int):
    return _telegram_document(
        msg_id, "clip.mp4", MP4, size=2000,
        attributes=[DocumentAttributeVideo(duration=3, w=10, h=10)],
    )


class TestTheConnectorHandsOverAVideo:
    async def test_a_completed_download_is_kept_for_the_pipeline(self):
        c = _connector({"video": True}, [_telegram_video(42)], {42: DOCUMENTS / "report.pdf"})

        (raw,) = await _fetched(c)

        assert raw.stable_id == "telegram:@chan:42:video"
        assert raw.content_type == "video"
        path = Path(raw.metadata["video_path"])
        try:
            assert path.read_bytes() == (DOCUMENTS / "report.pdf").read_bytes()
        finally:
            path.unlink()

    async def test_a_download_that_fails_is_a_failure_to_retry_and_leaves_no_file(self):
        # Dropped, it was lost for good once the fetch position moved past it (ADR 0005).
        c = _connector({"video": True}, [_telegram_video(42)], {})   # no file: the download raises

        (raw,) = await _fetched(c)

        assert raw.stable_id == "telegram:@chan:42:video"
        assert raw.content_type == "video"
        assert isinstance(raw.fetch_failure, ContentUnavailable)
        assert not raw.fetch_failure.can_never_succeed()
        assert "could not be downloaded" in str(raw.fetch_failure)
        assert "video_path" not in raw.metadata
        (download,) = c.fake_client.downloads
        assert not Path(download).exists()

    async def test_the_pipeline_raises_its_failure_for_the_caller_to_record(self):
        c = _connector({"video": True}, [_telegram_video(42)], {})
        (raw,) = await _fetched(c)

        with pytest.raises(ContentUnavailable, match="could not be downloaded"):
            await ingestion_pipeline.process_message(FakeSession(), raw, "stocks")

    async def test_fetched_again_it_is_handed_back_with_its_failure(self):
        c = _connector({"video": True}, [_telegram_video(42)], {})

        raw = await c.fetch_one("telegram:@chan:42:video")

        assert isinstance(raw.fetch_failure, ContentUnavailable)

    async def test_over_the_size_cap_it_is_never_downloaded(self, monkeypatch):
        monkeypatch.setattr("app.connectors.telegram._MAX_VIDEO_BYTES", 1000)
        c = _connector({"video": True}, [_telegram_video(42)], {42: DOCUMENTS / "report.pdf"})

        assert await _fetched(c) == []
        assert c.fake_client.downloads == []

    async def test_a_download_cancelled_halfway_leaves_no_file(self):
        c = _connector({"video": True}, [_telegram_video(42)], {})
        started: list[str] = []

        async def _cancelled(media, path):
            started.append(path)
            Path(path).write_bytes(b"half a video")
            raise asyncio.CancelledError     # the poller shutting down mid-download

        c.fake_client.download_media = _cancelled

        with pytest.raises(asyncio.CancelledError):
            await _fetched(c)

        (download,) = started
        assert not Path(download).exists()

    async def test_a_rejected_session_goes_on_to_the_caller(self):
        # The run stops on it (ADR 0005); swallowed, every later message would fail the same way.
        c = _connector({"video": True}, [_telegram_video(42)], {})
        started: list[str] = []

        async def _rejected(media, path):
            started.append(path)
            raise rpc_error(AuthKeyUnregisteredError)

        c.fake_client.download_media = _rejected

        with pytest.raises(AuthKeyUnregisteredError):
            await _fetched(c)

        (download,) = started
        assert not Path(download).exists()

    async def test_a_cancellation_goes_on_even_when_its_file_cannot_be_deleted(self):
        # The cleanup failing must not put its own error in the cancellation's place.
        c = _connector({"video": True}, [_telegram_video(42)], {})

        async def _cancelled_and_gone(media, path):
            Path(path).unlink()              # nothing left for the cleanup to delete
            raise asyncio.CancelledError

        c.fake_client.download_media = _cancelled_and_gone

        with pytest.raises(asyncio.CancelledError):
            await _fetched(c)


class _CancelledOnDisconnect(_FakeTelegramClient):
    """The poller shutting down while the client disconnects, after the download completed."""

    async def __aexit__(self, *exc):
        raise asyncio.CancelledError


class TestTheConnectorFetchesAVideoAgain:
    async def test_a_video_fetched_again_but_never_handed_back_is_deleted(self):
        c = _connector({"video": True}, [_telegram_video(42)], {42: DOCUMENTS / "report.pdf"})
        client = _CancelledOnDisconnect({42: _telegram_video(42)}, {42: DOCUMENTS / "report.pdf"})
        c._client = lambda: client

        with pytest.raises(asyncio.CancelledError):
            await c.fetch_one("telegram:@chan:42:video")

        (download,) = client.downloads
        assert not Path(download).exists()
