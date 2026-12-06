"""
Telethon-based Telegram connector.
Supports text, images, URLs, video messages and documents (PDF, PowerPoint).
Content types are gated by content_filters so media is only downloaded when enabled.
"""
from __future__ import annotations
import contextlib
import logging
import os
import re
import tempfile
import uuid
from datetime import datetime, timezone
from typing import AsyncIterator

from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.types import Message, MessageMediaPhoto, MessageMediaDocument

from app.connectors.base import BaseConnector, FetchPosition, RawMessage, to_aware_utc
from app.core.config import settings
from app.core.content_unavailable import ContentUnavailable
from app.services import document_service
from app.services.connection_health import credentials_rejected

_URL_RE = re.compile(r'https?://\S+')
_MAX_VIDEO_BYTES = 100 * 1024 * 1024  # 100 MB


class TelegramConnector(BaseConnector):
    def __init__(
        self,
        *,
        source_config_id: uuid.UUID,
        workspace_id: uuid.UUID,
        channel_identifier: str,
        api_id: int,
        api_hash: str,
        session_string: str,
        content_filters: dict | None = None,
    ):
        self.source_config_id = source_config_id
        self.workspace_id = workspace_id
        self.channel_identifier = channel_identifier
        self.api_id = api_id
        self.api_hash = api_hash
        self.session_string = session_string
        # Defaults: text=True, everything else=False (safe defaults)
        self.content_filters = content_filters or {"text": True}

    def _client(self) -> TelegramClient:
        return TelegramClient(StringSession(self.session_string), self.api_id, self.api_hash)

    def _resolve_identifier(self):
        """Return the entity to pass to iter_messages.

        Handles three formats:
          @username          — public channel/group, pass as-is
          {id}/{access_hash} — private channel without username (from channel picker)
          -{id}              — legacy numeric format, pass as-is and let Telethon try
        """
        ident = self.channel_identifier
        if "/" in ident and not ident.startswith("@"):
            from telethon.tl.types import InputChannel
            channel_id_str, access_hash_str = ident.split("/", 1)
            return InputChannel(int(channel_id_str), int(access_hash_str))
        return ident

    def _want(self, key: str) -> bool:
        return bool(self.content_filters.get(key, False))

    def _author(self, msg: Message) -> str | None:
        if msg.sender:
            return getattr(msg.sender, "username", None) or getattr(msg.sender, "first_name", None)
        return None

    def _base_meta(self, msg: Message) -> dict:
        return {"message_id": msg.id, "views": getattr(msg, "views", None)}

    def _ts(self, msg: Message) -> datetime:
        # Telethon already hands back aware UTC; normalized anyway so this one
        # place decides the contract rather than trusting the library (ADR 1).
        return to_aware_utc(msg.date)

    # ── text ─────────────────────────────────────────────────────────────────

    def _text_raw(self, msg: Message) -> RawMessage | None:
        if not msg.text:
            return None
        return RawMessage(
            stable_id=f"telegram:{self.channel_identifier}:{msg.id}",
            source_config_id=self.source_config_id,
            workspace_id=self.workspace_id,
            text=msg.text,
            author=self._author(msg),
            channel=self.channel_identifier,
            timestamp=self._ts(msg),
            source_type="telegram",
            content_type="text",
            metadata=self._base_meta(msg),
        )

    # ── image ─────────────────────────────────────────────────────────────────

    async def _image_raw(self, client: TelegramClient, msg: Message) -> RawMessage | None:
        try:
            photo_bytes: bytes = await client.download_media(msg.photo, bytes)
        except Exception:
            return None
        if not photo_bytes:
            return None
        import base64
        return RawMessage(
            stable_id=f"telegram:{self.channel_identifier}:{msg.id}:image",
            source_config_id=self.source_config_id,
            workspace_id=self.workspace_id,
            text=msg.text or None,   # caption, if any
            author=self._author(msg),
            channel=self.channel_identifier,
            timestamp=self._ts(msg),
            source_type="telegram",
            content_type="image",
            metadata={
                **self._base_meta(msg),
                "image_base64": base64.b64encode(photo_bytes).decode(),
                "image_mime": "image/jpeg",
            },
        )

    # ── URL ──────────────────────────────────────────────────────────────────

    def _url_raws(self, msg: Message) -> list[RawMessage]:
        urls = set()
        # From Telethon entities
        if msg.entities:
            for ent in msg.entities:
                url = getattr(ent, "url", None)
                if url:
                    urls.add(url)
        # From raw text
        if msg.text:
            for u in _URL_RE.findall(msg.text):
                urls.add(u.rstrip(".,);"))

        result = []
        for i, url in enumerate(sorted(urls)):
            result.append(RawMessage(
                stable_id=f"telegram:{self.channel_identifier}:{msg.id}:url:{i}",
                source_config_id=self.source_config_id,
                workspace_id=self.workspace_id,
                text=None,  # filled after URL fetch
                author=self._author(msg),
                channel=self.channel_identifier,
                timestamp=self._ts(msg),
                source_type="telegram",
                content_type="url",
                metadata={**self._base_meta(msg), "url": url},
            ))
        return result

    # ── video ─────────────────────────────────────────────────────────────────

    async def _video_raw(self, client: TelegramClient, msg: Message) -> RawMessage | None:
        """
        A video downloaded to a temp file the pipeline deletes after processing.
        One over the size cap is passed over without being downloaded. One whose
        download fails is handed over as a failure, so it is recorded and
        retried rather than lost once the fetch position moves past it (ADR 0005).
        """
        media = msg.video or msg.video_note or (
            msg.document if isinstance(msg.media, MessageMediaDocument)
            and msg.document and "video" in (getattr(msg.document, "mime_type", "") or "")
            else None
        )
        if not media:
            return None
        size = getattr(media, "size", None)
        if size and size > _MAX_VIDEO_BYTES:
            return None

        meta = self._base_meta(msg)
        failure: ContentUnavailable | None = None
        try:
            meta["video_path"] = await _download_to_temp(client, media, ".mp4")
        except Exception as e:
            if credentials_rejected(e):
                raise
            failure = ContentUnavailable(
                f"Video could not be downloaded: {type(e).__name__}: {e}"
            )

        return RawMessage(
            stable_id=f"telegram:{self.channel_identifier}:{msg.id}:video",
            source_config_id=self.source_config_id,
            workspace_id=self.workspace_id,
            text=msg.text or None,
            author=self._author(msg),
            channel=self.channel_identifier,
            timestamp=self._ts(msg),
            source_type="telegram",
            content_type="video",
            metadata=meta,
            fetch_failure=failure,
        )

    # ── document ──────────────────────────────────────────────────────────────

    async def _document_raw(self, client: TelegramClient, msg: Message) -> RawMessage:
        """
        A file posted to the channel (#161), downloaded to a temp file the
        pipeline reads into sections and then deletes. One it will not read —
        not a PDF or a .pptx, or over the size cap — is handed over as a
        failure without being downloaded, so it is recorded, not passed over.
        """
        document = msg.document
        file_name = (msg.file.name if msg.file else None) or f"document-{msg.id}"
        mime_type = getattr(document, "mime_type", None)
        size = getattr(document, "size", None) or 0
        meta = {**self._base_meta(msg), "file_name": file_name, "mime_type": mime_type}
        failure: ContentUnavailable | None = None

        kind = document_service.document_kind(mime_type, file_name)
        if kind is None:
            failure = document_service.unsupported_type(file_name, mime_type)
        elif size > settings.DOCUMENT_MAX_BYTES:
            failure = document_service.too_big(file_name, size)
        else:
            try:
                meta["document_path"] = await _download_to_temp(client, document, f".{kind}")
            except Exception as e:
                if credentials_rejected(e):
                    raise
                failure = ContentUnavailable(
                    f"Document {file_name} could not be downloaded: {type(e).__name__}: {e}"
                )

        return RawMessage(
            stable_id=f"telegram:{self.channel_identifier}:{msg.id}:document",
            source_config_id=self.source_config_id,
            workspace_id=self.workspace_id,
            text=msg.text or None,   # caption, if any
            author=self._author(msg),
            channel=self.channel_identifier,
            timestamp=self._ts(msg),
            source_type="telegram",
            content_type="document",
            metadata=meta,
            fetch_failure=failure,
        )

    # ── fetch helpers ─────────────────────────────────────────────────────────

    async def _yield_all_types(
        self, client: TelegramClient, msg: Message
    ) -> AsyncIterator[RawMessage]:
        if not isinstance(msg, Message):
            return

        # Text (default on)
        if self._want("text") and msg.text:
            raw = self._text_raw(msg)
            if raw:
                yield raw

        # Image
        if self._want("image") and isinstance(msg.media, MessageMediaPhoto):
            raw = await self._image_raw(client, msg)
            if raw:
                yield raw

        # URLs (only when there is no image — avoid tagging every URL in image captions)
        if self._want("url") and not isinstance(msg.media, MessageMediaPhoto):
            for raw in self._url_raws(msg):
                yield raw

        # Video
        if self._want("video"):
            has_video = (
                msg.video is not None
                or msg.video_note is not None
                or (
                    isinstance(msg.media, MessageMediaDocument)
                    and msg.document
                    and "video" in (getattr(msg.document, "mime_type", "") or "")
                )
            )
            if has_video:
                raw = await self._video_raw(client, msg)
                if raw:
                    yield raw

        # Document: a file someone posted, not a video, a sticker or a sound
        if self._want("document") and _is_posted_file(msg):
            yield await self._document_raw(client, msg)

    # ── public interface ──────────────────────────────────────────────────────

    async def fetch_new(self, position: FetchPosition) -> AsyncIterator[RawMessage]:
        # position.item_at is unused on purpose: min_id is an exclusive numeric
        # bound, so a deleted message costs this connector nothing (#19).
        since_id = position.stable_id
        min_id = 0
        if since_id:
            try:
                min_id = _message_id(since_id)
            except (ValueError, IndexError):
                min_id = 0

        entity = self._resolve_identifier()
        async with self._client() as client:
            async for msg in client.iter_messages(
                entity, min_id=min_id, reverse=True
            ):
                async for raw in self._yield_all_types(client, msg):
                    yield raw

    async def fetch_one(self, stable_id: str) -> RawMessage | None:
        # The message is fetched whole, and the one part asked for is handed back.
        msg_id = _message_id(stable_id)
        entity = self._resolve_identifier()
        # A download not handed back is deleted, the part asked for included when
        # the call does not return normally: a later part's download cancelled,
        # or the client's disconnect.
        found: RawMessage | None = None
        try:
            async with self._client() as client:
                msg = await client.get_messages(entity, ids=msg_id)
                if msg is None:
                    return None
                async for raw in self._yield_all_types(client, msg):
                    if raw.stable_id == stable_id:
                        found = raw
                    else:
                        _delete_download(raw)
        except BaseException:
            if found is not None:
                _delete_download(found)
            raise
        return found

    async def latest_stable_id(self) -> str | None:
        """Newest message id only — iter_messages is newest-first, so one item."""
        entity = self._resolve_identifier()
        async with self._client() as client:
            async for msg in client.iter_messages(entity, limit=1):
                return f"telegram:{self.channel_identifier}:{msg.id}"
        return None

    async def fetch_range(
        self, date_start: datetime, date_end: datetime | None
    ) -> AsyncIterator[RawMessage]:
        # Bounds may arrive naive or aware depending on where the caller read
        # them; normalized so the comparisons below cannot mix the two (#4).
        date_start = to_aware_utc(date_start)
        date_end = to_aware_utc(date_end)
        entity = self._resolve_identifier()
        async with self._client() as client:
            async for msg in client.iter_messages(
                entity, reverse=True, offset_date=date_start
            ):
                if not isinstance(msg, Message):
                    continue
                ts = self._ts(msg)
                if ts < date_start:
                    continue
                if date_end and ts > date_end:
                    break
                async for raw in self._yield_all_types(client, msg):
                    yield raw


def _is_posted_file(msg: Message) -> bool:
    """
    A document someone posted as a file. Telegram sends videos, GIFs, stickers,
    voice notes and music as documents too, and a picture sent as a file; none
    of them is one, and recording each as an unsupported document would bury
    the ones that are. Known by their attributes, or else by their mime type.
    """
    if not isinstance(msg.media, MessageMediaDocument) or not msg.document:
        return False
    if msg.video or msg.video_note or msg.gif or msg.sticker or msg.voice or msg.audio:
        return False
    mime_type = (getattr(msg.document, "mime_type", "") or "").lower()
    return not mime_type.startswith(_MEDIA_MIME_PREFIXES)


# Media, not documents, whatever file they arrive as.
_MEDIA_MIME_PREFIXES = ("image/", "video/", "audio/")


def _message_id(stable_id: str) -> int:
    """The message id in "telegram:{channel}:{msg_id}[:image|:url:N|:video|:document]"."""
    return int(stable_id.split(":")[2])


async def _download_to_temp(client: TelegramClient, media, suffix: str) -> str:
    """
    A video's or document's media downloaded to a temp file of its own, whose
    path is returned; whoever is handed it deletes it. A download that does not
    complete leaves no file behind, whether it failed or was cancelled halfway
    (the poller shutting down; CancelledError is not an Exception), and what
    stopped it goes on to the caller.
    """
    tmp = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
    tmp.close()
    try:
        await client.download_media(media, tmp.name)
    except BaseException:
        # Its own failure would take the place of what stopped the download.
        with contextlib.suppress(OSError):
            os.unlink(tmp.name)
        raise
    return tmp.name


def _delete_download(raw: RawMessage) -> None:
    """A video or document downloaded for a part nobody asked for is not left behind."""
    meta = raw.metadata or {}
    for key in ("video_path", "document_path"):
        path = meta.get(key)
        if path and os.path.exists(path):
            try:
                os.unlink(path)
            except OSError:
                pass


# ── dialog listing ────────────────────────────────────────────────────────────

async def list_dialogs(*, api_id: int, api_hash: str, session_string: str) -> list[dict]:
    from telethon.tl.types import Channel, Chat
    client = TelegramClient(StringSession(session_string), api_id, api_hash)
    dialogs = []
    await client.connect()
    try:
        async for dialog in client.iter_dialogs():
            entity = dialog.entity
            if not isinstance(entity, (Channel, Chat)):
                continue
            if isinstance(entity, Channel):
                dtype = "supergroup" if entity.megagroup else "channel"
                if getattr(entity, "username", None):
                    identifier = f"@{entity.username}"
                else:
                    # Store id/access_hash so the connector can build InputChannel directly
                    identifier = f"{entity.id}/{entity.access_hash}"
            else:
                dtype = "group"
                identifier = f"-{entity.id}"
            dialogs.append({"id": str(entity.id), "name": dialog.name, "type": dtype, "identifier": identifier})
    finally:
        await client.disconnect()
    return dialogs


# ── auth helpers ──────────────────────────────────────────────────────────────

_log = logging.getLogger(__name__)


async def start_telegram_auth(
    *, api_id: int, api_hash: str, phone: str
) -> tuple[str, str]:
    client = TelegramClient(StringSession(), api_id, api_hash)
    await client.connect()
    sent = await client.send_code_request(phone)
    _log.warning("OTP requested for %s — delivery type: %s, hash: %s", phone, type(sent.type).__name__, sent.phone_code_hash)
    session_string = client.session.save()
    await client.disconnect()
    return session_string, sent.phone_code_hash


async def resend_telegram_code(
    *, api_id: int, api_hash: str, session_string: str, phone: str, phone_code_hash: str
) -> tuple[str, str, str]:
    """Uses auth.ResendCode to cycle delivery method (App → SMS → Call)."""
    from telethon.tl.functions.auth import ResendCodeRequest
    client = TelegramClient(StringSession(session_string), api_id, api_hash)
    await client.connect()
    try:
        sent = await client(ResendCodeRequest(phone_number=phone, phone_code_hash=phone_code_hash))
        code_type = type(sent.type).__name__
        _log.warning("OTP resent for %s — delivery type: %s, hash: %s", phone, code_type, sent.phone_code_hash)
        new_session = client.session.save()
        return new_session, sent.phone_code_hash, code_type
    finally:
        await client.disconnect()


async def complete_telegram_auth(
    *, api_id: int, api_hash: str, session_string: str, phone: str, code: str, phone_code_hash: str
) -> str:
    client = TelegramClient(StringSession(session_string), api_id, api_hash)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            await client.sign_in(phone=phone, code=code, phone_code_hash=phone_code_hash)
        final_session = client.session.save()
        return final_session
    finally:
        await client.disconnect()


async def check_session_authorized(*, api_id: int, api_hash: str, session_string: str) -> tuple[bool, str]:
    """Returns (is_authorized, final_session_string)."""
    client = TelegramClient(StringSession(session_string), api_id, api_hash)
    await client.connect()
    try:
        authorized = await client.is_user_authorized()
        return authorized, client.session.save()
    finally:
        await client.disconnect()
