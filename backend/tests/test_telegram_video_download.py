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

from tests.conftest import rpc_error
from tests.test_telegram_documents import DOCUMENTS, _connector, _fetched, _telegram_document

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

    async def test_a_download_that_fails_yields_nothing_and_leaves_no_file(self):
        c = _connector({"video": True}, [_telegram_video(42)], {})   # no file: the download raises

        assert await _fetched(c) == []

        (download,) = c.fake_client.downloads
        assert not Path(download).exists()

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
