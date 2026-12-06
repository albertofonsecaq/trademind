"""
Ingestion pipeline orchestrator.

Flow by content_type:
  text / video_transcript → relevance filter (Haiku) → distillation (Sonnet) → embed
  image                   → vision (Sonnet, combined extraction+relevance) → distillation → embed
  video                   → keyframe extraction → vision per frame → combine → distillation → embed
  url                     → fetch content → treat as text from here; a PDF/PPTX link as a document
  document                → extract sections → each section as text, its own evidence

All LLM/embedding/transcription calls log usage_events.
"""
from __future__ import annotations
import asyncio
import dataclasses
import logging
import math
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import now_utc
from app.connectors.base import FetchPosition, RawMessage
from app.core.llm_errors import is_fatal_for_run
from app.core.platform_refusal import PlatformRefused
from app.services.connection_health import credentials_rejected, mark_rejected
from app.models.evidence_item import EvidenceItem
from app.models.evidence_image import EvidenceImage
from app.models.trade_idea import TradeIdea
from app.models.embedding_row import EmbeddingRow
from app.models.source_config import SourceConfig
from app.models.workspace import Workspace
from app.services import (
    relevance_service,
    distillation_service,
    embedding_service,
    vision_service,
    url_service,
    keyframe_service,
    youtube_transcript,
    failed_message_service,
    document_service,
)
from app.services.usage_service import log_usage_event
from app.core.config import settings

log = logging.getLogger(__name__)

_TOKEN_COST = {
    settings.RELEVANCE_MODEL:    {"input": 0.00000025, "output": 0.00000125},
    settings.DISTILLATION_MODEL: {"input": 0.000003,   "output": 0.000015},
    settings.SYNTHESIS_MODEL:    {"input": 0.000003,   "output": 0.000015},
}


def _compute_cost(model: str, input_t: int, output_t: int) -> Decimal:
    rates = _TOKEN_COST.get(model, {"input": 0.0, "output": 0.0})
    return Decimal(str(rates["input"] * input_t + rates["output"] * output_t))


async def _is_duplicate(db: AsyncSession, workspace_id: uuid.UUID, stable_id: str) -> bool:
    result = await db.execute(
        select(EvidenceItem.id).where(
            EvidenceItem.workspace_id == workspace_id,
            EvidenceItem.stable_id == stable_id,
        )
    )
    return result.scalar_one_or_none() is not None


async def _held_chunks(db: AsyncSession, workspace_id: uuid.UUID, video_id: str) -> list[dict | None]:
    """The metadata of every chunk of this video's transcript already evidence here."""
    result = await db.execute(
        select(EvidenceItem.source_metadata).where(
            EvidenceItem.workspace_id == workspace_id,
            EvidenceItem.stable_id.startswith(
                youtube_transcript.stable_id_prefix(video_id), autoescape=True
            ),
        )
    )
    return list(result.scalars())


def _held_whole(held: list[dict | None]) -> bool:
    """
    Whether the chunks held are the whole transcript. Every chunk records how
    many chunks its transcript had (#165); one stored before chunks recorded
    that is taken for the whole video, as every chunk was before.
    """
    counts = [m.get("chunk_count") if isinstance(m, dict) else None for m in held]
    if any(not isinstance(c, int) for c in counts):
        return True
    return len(held) >= max(counts)


async def _fills_its_own_gap(db: AsyncSession, msg: RawMessage, held: list[dict | None]) -> bool:
    """
    Whether this link is to ask again for a video held in part, to store the
    chunks missing from it (#165, #166).

    Only the link that stored those chunks does, and only while its failure is
    being retried: the retry of the failed message the gap was recorded in, so
    each time Whisper is paid for the gap is one of that message's attempts
    (ADR 0005). For every other link a video held in part is held, as it was
    before #165: or each of them would ask for it again, and pay again, with
    nothing counting.
    """
    if _held_whole(held):
        return False
    if not any(isinstance(m, dict) and m.get("linked_from") == msg.stable_id for m in held):
        return False
    return await failed_message_service.is_being_retried(db, msg.source_config_id, msg.stable_id)


def _cut_differently(held: list[dict], chunks: list[RawMessage]) -> str | None:
    """
    How a transcript asked for again is cut otherwise than the chunks held of
    it, or None if it is cut the same: as many chunks, and each held one
    starting and ending where the new one of its number does (#166).
    """
    count = held[0]["chunk_count"]
    if len(chunks) != count:
        return f"{len(chunks)} chunks, where the ones held were cut from {count}"
    again = {c.metadata["chunk_index"]: c.metadata for c in chunks}
    for was in sorted(held, key=lambda m: m["chunk_index"]):
        i = was["chunk_index"]
        now = again.get(i)
        if now is None:
            return f"chunk_{i} is no longer there"
        if not all(
            math.isclose(float(was[k]), float(now[k]), abs_tol=1e-3)
            for k in ("chunk_start_seconds", "chunk_end_seconds")
        ):
            return f"chunk_{i} was {_span(was)}, is now {_span(now)}"
    return None


def _span(chunk: dict) -> str:
    return f"{float(chunk['chunk_start_seconds']):g}-{float(chunk['chunk_end_seconds']):g}s"


async def _run_in_executor(fn, *args):
    import asyncio
    return await asyncio.get_event_loop().run_in_executor(None, fn, *args)


def _detect_lang(text: str) -> str | None:
    try:
        from langdetect import detect
        return detect(text)
    except Exception:
        return None


# ── shared helpers ────────────────────────────────────────────────────────────

async def _distill_and_embed(
    db: AsyncSession,
    item: EvidenceItem,
    msg: RawMessage,
    text_for_embedding: str,
    lang: str | None,
) -> None:
    """Run distillation + embedding on an already-created, on-topic EvidenceItem."""
    fields, dist_usage = await distillation_service.distill(
        item.content, msg.author, msg.channel
    )

    idea = TradeIdea(
        evidence_item_id=item.id,
        workspace_id=msg.workspace_id,
        source_language=lang,
        symbol=fields.get("symbol"),
        setup_type=fields.get("setup_type"),
        action=fields.get("action"),
        entry=Decimal(str(fields["entry"])) if fields.get("entry") is not None else None,
        target=Decimal(str(fields["target"])) if fields.get("target") is not None else None,
        stop=Decimal(str(fields["stop"])) if fields.get("stop") is not None else None,
        summary_en=fields.get("summary_en"),
        summary_es=fields.get("summary_es"),
        original_text=item.content,
        author=msg.author,
        channel=msg.channel,
        message_timestamp=msg.timestamp,
    )
    db.add(idea)

    await log_usage_event(
        workspace_id=msg.workspace_id,
        task_type="distillation",
        provider_model=settings.DISTILLATION_MODEL,
        input_units=dist_usage["input_tokens"],
        output_units=dist_usage["output_tokens"],
        cost_usd=_compute_cost(settings.DISTILLATION_MODEL, dist_usage["input_tokens"], dist_usage["output_tokens"]),
    )

    embed_text = fields.get("summary_en") or text_for_embedding
    vector = await _run_in_executor(embedding_service.embed_passage, embed_text)

    emb = EmbeddingRow(
        workspace_id=msg.workspace_id,
        source_type=msg.source_type,
        source_id=msg.stable_id,
        text=embed_text,
        embedding=vector,
        source_language=lang,
        embedding_metadata={
            "author": msg.author,
            "channel": msg.channel,
            "symbol": fields.get("symbol"),
            "action": fields.get("action"),
            "timestamp": msg.timestamp.isoformat() if msg.timestamp else None,
            "stable_id": msg.stable_id,
            **(msg.metadata or {}),
        },
    )
    db.add(emb)

    await log_usage_event(
        workspace_id=msg.workspace_id,
        task_type="embedding",
        provider_model=settings.EMBEDDING_MODEL,
        input_units=len(embed_text.split()),
        output_units=0,
        cost_usd=Decimal("0"),
    )


# ── per-content-type processors ───────────────────────────────────────────────

async def _process_text(db: AsyncSession, msg: RawMessage, topic_scope: str) -> EvidenceItem | None:
    """Text and video_transcript content: standard relevance → distill → embed."""
    lang = _detect_lang(msg.text)

    item = EvidenceItem(
        workspace_id=msg.workspace_id,
        source_config_id=msg.source_config_id,
        stable_id=msg.stable_id,
        source_type=msg.source_type,
        type=msg.content_type,
        content=msg.text,
        confidence=1.0,
        original_language=lang,
        is_on_topic=None,
        source_metadata={"author": msg.author, "channel": msg.channel, **(msg.metadata or {})},
        message_timestamp=msg.timestamp,
    )
    db.add(item)
    await db.flush()

    if msg.content_type == "document":
        on_topic, reason = await _section_on_topic(msg, topic_scope)
    else:
        on_topic, reason = await _relevance(msg, msg.text, topic_scope)
    item.is_on_topic = on_topic
    item.relevance_reason = reason

    if not on_topic:
        return item

    await _distill_and_embed(db, item, msg, msg.text, lang)
    return item


async def _relevance(msg: RawMessage, text: str, topic_scope: str) -> tuple[bool, str]:
    """One relevance check, its cost logged as it returns."""
    on_topic, reason, rel_usage = await relevance_service.is_on_topic(text, topic_scope)
    await log_usage_event(
        workspace_id=msg.workspace_id,
        task_type="relevance_filter",
        provider_model=settings.RELEVANCE_MODEL,
        input_units=rel_usage["input_tokens"],
        output_units=rel_usage["output_tokens"],
        cost_usd=_compute_cost(settings.RELEVANCE_MODEL, rel_usage["input_tokens"], rel_usage["output_tokens"]),
    )
    return on_topic, reason


async def _section_on_topic(msg: RawMessage, topic_scope: str) -> tuple[bool, str]:
    """
    A document section's verdict, on all of it. The check reads only its first
    relevance_service.MAX_CHARS characters, and a section can hold twenty times
    that: it is shown the section a window of that size at a time, and the
    section is on topic if any window is — the first one that is ends it.
    Off topic, it gives the last window's reason.
    """
    size = relevance_service.MAX_CHARS
    text = msg.text
    on_topic, reason = False, ""
    for start in range(0, len(text), size):
        on_topic, reason = await _relevance(msg, text[start:start + size], topic_scope)
        if on_topic:
            break
    return on_topic, reason


async def _process_image(db: AsyncSession, msg: RawMessage, topic_scope: str) -> EvidenceItem | None:
    """Image: single vision call for extraction + relevance (no separate Haiku call)."""
    meta = msg.metadata or {}
    b64 = meta.get("image_base64")
    mime = meta.get("image_mime", "image/jpeg")

    if not b64:
        return None

    import base64
    image_bytes = base64.b64decode(b64)
    vision_result, vision_usage = await vision_service.extract_image(image_bytes, mime)

    is_on_topic = vision_result.get("is_on_topic", False)  # None = verdict unreadable
    needs_reprocessing = bool(vision_result.get("needs_reprocessing", False))
    description = vision_result.get("description") or ""
    ocr_text = vision_result.get("ocr_text") or ""
    reason = vision_result.get("reason", "")
    confidence = float(vision_result.get("confidence", 1.0))

    # Combine description + OCR text as the evidence content
    content = "\n\n".join(filter(None, [description, ocr_text])) or "No trading content detected."

    item = EvidenceItem(
        workspace_id=msg.workspace_id,
        source_config_id=msg.source_config_id,
        stable_id=msg.stable_id,
        source_type=msg.source_type,
        type="image",
        content=content,
        confidence=confidence,
        original_language=_detect_lang(content) if content else None,
        is_on_topic=is_on_topic,
        needs_reprocessing=needs_reprocessing,
        relevance_reason=reason,
        source_metadata={"author": msg.author, "channel": msg.channel, **{k: v for k, v in meta.items() if k != "image_base64"}},
        message_timestamp=msg.timestamp,
    )
    # Before the flush: a duplicate stable_id raises there, and the vision call
    # that produced this content has already been paid for (#27).
    await log_usage_event(
        workspace_id=msg.workspace_id,
        task_type="vision",
        provider_model=settings.DISTILLATION_MODEL,
        input_units=vision_usage["input_tokens"],
        output_units=vision_usage["output_tokens"],
        cost_usd=vision_service.vision_cost(vision_usage["input_tokens"], vision_usage["output_tokens"]),
    )

    db.add(item)
    await db.flush()

    await keep_picture(db, item, image_bytes, mime)

    if not is_on_topic:
        return item

    await _distill_and_embed(db, item, msg, content, item.original_language)
    return item


# What a picture is kept for (ADR 0006): evidence not clearly judged off topic.
# The same rule as a query, for finding evidence that should have one (#111).
KEEPS_A_PICTURE = EvidenceItem.is_on_topic.is_distinct_from(False)


async def keep_picture(db: AsyncSession, item: EvidenceItem, image_bytes: bytes, mime: str) -> bool:
    """
    Keep or let go of the picture image evidence was read from, by its verdict (#108).

    The picture is what a member looks at. A clear off-topic rejection is never
    shown, so its picture is not kept; an unreadable verdict may yet be replayed
    on-topic, so its picture is. Ingestion and the replay both come through
    here, so a verdict that changes on replay changes what is kept. Says
    whether the evidence has its picture now.
    """
    kept = (await db.execute(
        select(EvidenceImage).where(EvidenceImage.evidence_item_id == item.id)
    )).scalar_one_or_none()
    if item.is_on_topic is False:
        if kept is not None:
            await db.delete(kept)
        return False
    if kept is None:
        db.add(EvidenceImage(
            evidence_item_id=item.id, workspace_id=item.workspace_id,
            mime_type=mime, data=image_bytes,
        ))
    return True


async def _process_url(
    db: AsyncSession, msg: RawMessage, topic_scope: str, *, read_documents: bool = False
) -> EvidenceItem | None:
    """
    URL: fetch content, then run through text pipeline. A link to a document is
    read as one only for a source that reads documents (#162); for any other it
    is skipped, as it was before.
    """
    meta = msg.metadata or {}
    url = meta.get("url")
    if not url:
        return None
    if url_service.is_youtube(url):
        video_id = url_service.youtube_video_id(url)
        # A channel, playlist or home page: nothing to transcribe, nothing to scrape.
        if not video_id:
            return None
        return await _process_youtube_link(db, msg, video_id, topic_scope)

    fetched = await url_service.extract(url, documents=read_documents)
    if isinstance(fetched, url_service.LinkedDocument):
        return await _process_linked_document(db, msg, fetched, topic_scope)
    if not fetched:
        return None

    text = fetched["text"]
    lang = _detect_lang(text)

    item = EvidenceItem(
        workspace_id=msg.workspace_id,
        source_config_id=msg.source_config_id,
        stable_id=msg.stable_id,
        source_type=msg.source_type,
        type="url",
        content=text,
        confidence=0.9,
        original_language=lang,
        is_on_topic=None,
        source_metadata={"author": msg.author, "channel": msg.channel, "url": url, "title": fetched.get("title"), **(msg.metadata or {})},
        message_timestamp=msg.timestamp,
    )
    db.add(item)
    await db.flush()

    await judge_link(db, item, msg, topic_scope)
    return item


async def _process_linked_document(
    db: AsyncSession, msg: RawMessage, document: url_service.LinkedDocument, topic_scope: str
) -> EvidenceItem | None:
    """
    A link to a PDF or PowerPoint file (#162): read like a posted document, its
    sections under the link's own id, "...:url:{i}:document:section_{n}".
    The file was downloaded for this alone, so it goes once it has been read.
    """
    try:
        return await process_document(
            db, dataclasses.replace(msg, stable_id=f"{msg.stable_id}:document"),
            document.path, topic_scope,
            mime_type=document.mime_type, file_name=document.file_name,
        )
    finally:
        try:
            os.unlink(document.path)
        except OSError:
            pass


async def judge_link(
    db: AsyncSession, item: EvidenceItem, msg: RawMessage, topic_scope: str, *, distill: bool = True
) -> None:
    """Relevance-check a link's stored page text, and distill it if on topic."""
    text = item.content
    on_topic, reason, rel_usage = await relevance_service.is_on_topic(text[:2000], topic_scope)
    item.is_on_topic = on_topic
    item.relevance_reason = reason

    await log_usage_event(
        workspace_id=msg.workspace_id,
        task_type="relevance_filter",
        provider_model=settings.RELEVANCE_MODEL,
        input_units=rel_usage["input_tokens"],
        output_units=rel_usage["output_tokens"],
        cost_usd=_compute_cost(settings.RELEVANCE_MODEL, rel_usage["input_tokens"], rel_usage["output_tokens"]),
    )

    if not on_topic or not distill:
        return

    await _distill_and_embed(db, item, msg, text, item.original_language)


async def _process_youtube_link(
    db: AsyncSession, msg: RawMessage, video_id: str, topic_scope: str
) -> EvidenceItem | None:
    """
    A link to a YouTube video: its transcript, stored as a YouTube source would
    store it but credited to the source the link was found in (#70).

    A video the workspace already holds — through a YouTube source or an
    earlier link — is skipped here, before captions or Whisper are asked for:
    Whisper is paid upstream of process_message's own duplicate check, which
    would only notice once the money was spent.

    A chunk that fails does not undo the others; once the rest are processed
    the link fails with ChunksFailed, to be recorded and retried (#165). The
    video is then held in part, and each chunk says which link stored it, so
    the retry of that link — and no other link — asks for the transcript again
    and stores only the chunks missing (#166). That is free from captions; a
    video Whisper transcribed is transcribed, and paid for, again: its
    transcript is kept nowhere but in the chunks it became, and the missing
    chunk is in none of them. Each such payment is one of the failed message's
    attempts, so ADR 0005's three bound it. A transcript that comes back cut
    otherwise than the chunks held is not pieced into them: nothing is stored
    and the link is given up (TranscriptCutDifferently).
    """
    held = await _held_chunks(db, msg.workspace_id, video_id)
    if held and not await _fills_its_own_gap(db, msg, held):
        log.debug("Skipping %s: video %s already held", msg.stable_id, video_id)
        return None

    chunks = await youtube_transcript.video_transcript_messages(
        video_id,
        source_config_id=msg.source_config_id,
        workspace_id=msg.workspace_id,
        author=msg.author,
        channel=msg.channel,
        timestamp=msg.timestamp,
        source_type=msg.source_type,
        # Which link stored a chunk: the one whose retry may fill the gaps (#166).
        metadata={**(msg.metadata or {}), "linked_from": msg.stable_id},
    )
    if held:
        mismatch = _cut_differently(held, chunks)
        if mismatch:
            # Whisper was paid for it all the same, and no chunk will log it.
            for chunk in chunks:
                await _log_pre_pipeline_cost(chunk)
            raise youtube_transcript.TranscriptCutDifferently(video_id, mismatch)

    first = None
    failures: list[tuple[str, Exception]] = []
    for chunk in chunks:
        # Each chunk is an ordinary video_transcript message from here: its
        # Whisper cost is logged, and its relevance checked, like any other.
        # And its own savepoint, as for a YouTube source: one failed chunk must
        # not undo the others. The rest go on; then, if any failed, the link
        # fails as a whole, keeping what was stored, as a document does (#165).
        try:
            async with db.begin_nested():
                item = await process_message(db, chunk, topic_scope)
        except IntegrityError as e:
            if await _is_duplicate(db, msg.workspace_id, chunk.stable_id):
                # Stored by something else between the duplicate check and the insert.
                continue
            # Any other violated constraint is this chunk's failure (#166).
            log.error("Pipeline error for %s: %s", chunk.stable_id, e, exc_info=True)
            failures.append((chunk.stable_id, e))
            continue
        except Exception as e:
            if is_fatal_for_run(e):
                raise
            log.error("Pipeline error for %s: %s", chunk.stable_id, e, exc_info=True)
            failures.append((chunk.stable_id, e))
            continue
        first = first or item
    if failures:
        raise ChunksFailed(f"video {video_id}", len(chunks), failures)
    return first


async def _process_video(db: AsyncSession, msg: RawMessage, topic_scope: str) -> EvidenceItem | None:
    """
    Telegram video: extract key frames → Claude Vision per frame → combine on-topic frames.
    The downloaded file is deleted by process_message, whatever happens here.
    """
    video_path = (msg.metadata or {}).get("video_path")
    if not video_path or not os.path.exists(video_path):
        return None

    fields = await analyse_video(msg, video_path)
    item = _video_evidence(msg, **fields)
    db.add(item)
    await db.flush()

    if item.is_on_topic:
        await _distill_and_embed(db, item, msg, item.content, item.original_language)

    return item


async def analyse_video(msg: RawMessage, video_path: str) -> dict:
    """
    Key frames → Claude Vision per frame → what the video's evidence says.
    Shared by ingestion and by the replay of a video flagged for reprocessing (#97).
    """
    frames = await keyframe_service.extract_keyframes(video_path)
    if not frames:
        # Nothing was looked at, so nothing was judged: kept and flagged for a
        # replay, not dropped while the fetch position moves past it (#95).
        reason = (
            "No key frames extracted: ffmpeg is not installed"
            if not keyframe_service.ffmpeg_available()
            else "No key frames could be extracted from the video"
        )
        return dict(
            content="Video not analysed: no key frames could be extracted.",
            confidence=0.0,
            original_language=None,
            is_on_topic=None,
            needs_reprocessing=True,
            relevance_reason=reason,
        )

    descriptions: list[str] = []
    unreadable_frames = 0

    for frame_bytes in frames:
        result, usage = await vision_service.extract_image(frame_bytes)
        # Each frame is its own call, so each is logged as it returns: one
        # event for the whole video lost every earlier frame's cost when a
        # later one failed (#27).
        await log_usage_event(
            workspace_id=msg.workspace_id,
            task_type="vision",
            provider_model=settings.DISTILLATION_MODEL,
            input_units=usage["input_tokens"],
            output_units=usage["output_tokens"],
            cost_usd=vision_service.vision_cost(
                usage["input_tokens"], usage["output_tokens"]
            ),
        )
        if result.get("needs_reprocessing"):
            unreadable_frames += 1
        if result.get("is_on_topic") and result.get("description"):
            descriptions.append(result["description"])

    content = "\n\n".join(descriptions) if descriptions else "No trading content detected in video frames."
    return dict(
        content=content,
        confidence=0.8,
        original_language=_detect_lang(content),
        is_on_topic=len(descriptions) > 0,
        # Any unreadable frame means the video was judged on partial evidence.
        needs_reprocessing=unreadable_frames > 0,
        relevance_reason=(
            f"{len(descriptions)}/{len(frames)} frames had trading content"
            + (f"; {unreadable_frames} frame(s) unreadable" if unreadable_frames else "")
        ),
    )


async def _process_telegram_document(
    db: AsyncSession, msg: RawMessage, topic_scope: str
) -> EvidenceItem | None:
    """
    A file posted to a Telegram channel (#161). The downloaded file is deleted
    by process_message, whatever happens here.
    """
    meta = msg.metadata or {}
    path = meta.get("document_path")
    if not path or not os.path.exists(path):
        return None
    return await process_document(
        db, msg, path, topic_scope,
        mime_type=meta.get("mime_type"), file_name=meta.get("file_name"),
    )


async def process_document(
    db: AsyncSession,
    msg: RawMessage,
    path: str,
    topic_scope: str,
    *,
    mime_type: str | None = None,
    file_name: str | None = None,
) -> EvidenceItem | None:
    """
    The document at `path`, read into sections, each processed as its own
    message: relevance, distillation if on topic, its own evidence item of type
    "document" (#158). Every path a document arrives by comes through here — a
    file posted to a channel, a link to one — with `msg` the message it arrived
    in. A section's stable id is `msg.stable_id` + ":section_{n}", so `msg`'s
    stable id is the document's own, e.g. "telegram:{channel}:{msg_id}:document".

    A document that cannot be read raises DocumentNotExtractable, which the
    caller records as a failed message with its reason (ADR 0005, 0012).

    Each section has its own savepoint, as each chunk of a linked video does:
    one failed section must not undo the others, or the next attempt pays for
    them again. A section that fails is logged and the rest go on; then, if any
    failed, SectionsFailed is raised, so the document is recorded and retried
    as a whole (ADR 0005) — its stored sections are skipped then as duplicates,
    which process_in_savepoint keeps for it. A failure that ends the run is
    raised at once. Does not delete the file: whoever downloaded it does.
    """
    name = file_name or os.path.basename(path)
    document = await asyncio.to_thread(
        document_service.extract_document, path, mime_type=mime_type, file_name=name
    )
    first: EvidenceItem | None = None
    failures: list[tuple[str, Exception]] = []
    for section in document.sections:
        part = _section_message(msg, document, section, name)
        try:
            async with db.begin_nested():
                item = await _process_section(db, part, topic_scope)
        except IntegrityError:
            # Stored by something else between the duplicate check and the insert.
            continue
        except Exception as e:
            if is_fatal_for_run(e):
                raise
            log.error("Pipeline error for %s: %s", part.stable_id, e, exc_info=True)
            failures.append((part.stable_id, e))
            continue
        first = first or item
    if failures:
        raise SectionsFailed(name, len(document.sections), failures)
    return first


class PartsFailed(Exception):
    """
    Some parts of one message failed, after every other was processed: sections
    of a document, chunks of a linked video's transcript. The parts stored are
    kept (see process_in_savepoint) and the message is recorded as a failed
    message: retried as a whole, it stores only the parts that failed. Its
    message names them, and the first one's error.
    """

    parts = "parts"

    def __init__(self, whole: str, total: int, failures: list[tuple[str, Exception]]):
        first_id, first = failures[0]
        ids = ", ".join(stable_id.rsplit(":", 1)[-1] for stable_id, _ in failures)
        super().__init__(
            f"{len(failures)} of {total} {self.parts} of {whole} failed ({ids}); "
            f"{first_id.rsplit(':', 1)[-1]}: {type(first).__name__}: {first}"
        )
        self.failures = failures


class SectionsFailed(PartsFailed):
    """Some sections of a document failed (#161)."""

    parts = "sections"


class ChunksFailed(PartsFailed):
    """Some chunks of a linked video's transcript failed (#165)."""

    parts = "chunks"


def _section_message(
    msg: RawMessage,
    document: document_service.ExtractedDocument,
    section: document_service.DocumentSection,
    file_name: str,
) -> RawMessage:
    """One section of a document as a message of its own, credited to the message the document came in."""
    # The temp file is deleted once the document is processed: its path means nothing later.
    meta = {k: v for k, v in (msg.metadata or {}).items() if k not in _DOWNLOAD_KEYS}
    return dataclasses.replace(
        msg,
        stable_id=f"{msg.stable_id}:section_{section.index}",
        text=section.text,
        content_type="document",
        metadata={
            **meta,
            "caption": msg.text,
            "file_name": file_name,
            "unit": document.unit,
            "first": section.first,
            "last": section.last,
            "page_count": document.page_count,
        },
        fetch_failure=None,
    )


async def _process_section(db: AsyncSession, part: RawMessage, topic_scope: str) -> EvidenceItem | None:
    if await _is_duplicate(db, part.workspace_id, part.stable_id):
        log.debug("Skipping duplicate: %s", part.stable_id)
        return None
    return await _process_text(db, part, topic_scope)


def _video_evidence(msg: RawMessage, **fields) -> EvidenceItem:
    """A Telegram video's evidence: what is the same whether or not it was analysed."""
    # The temp file is deleted once the video is processed: its path means nothing later.
    meta = {k: v for k, v in (msg.metadata or {}).items() if k != "video_path"}
    return EvidenceItem(
        workspace_id=msg.workspace_id,
        source_config_id=msg.source_config_id,
        stable_id=msg.stable_id,
        source_type=msg.source_type,
        type="video_transcript",
        source_metadata={"author": msg.author, "channel": msg.channel, **meta},
        message_timestamp=msg.timestamp,
        **fields,
    )


# ── main entry point ──────────────────────────────────────────────────────────

async def process_message(
    db: AsyncSession,
    msg: RawMessage,
    topic_scope: str,
    *,
    read_documents: bool = False,
) -> EvidenceItem | None:
    """
    Route a raw message through the correct pipeline branch based on content_type.
    Returns the created EvidenceItem, or None if skipped.
    Does NOT commit — caller is responsible.

    `read_documents` is the source's `document` filter (reads_documents): a
    link to a document is read only with it.
    """
    try:
        if msg.fetch_failure is not None:
            # Its connector could not fetch its content: recorded by the caller
            # as a failed message, which a refusal makes wait (#125, #126).
            raise msg.fetch_failure
        return await _route(db, msg, topic_scope, read_documents)
    finally:
        # The connector downloaded it before the pipeline saw it: a duplicate
        # skipped here used to leave its file behind, once per backfilled video (#97).
        discard_download(msg)


async def process_in_savepoint(
    db: AsyncSession, msg: RawMessage, topic_scope: str, *, read_documents: bool = False
) -> EvidenceItem | None:
    """
    process_message in a savepoint of its own, so a failed message undoes only
    itself and leaves the shared session usable (#2). Every loop over fetched
    messages comes through here.

    A message some of whose parts failed — sections of a document, chunks of a
    linked video — is the one exception: the savepoint is kept, so the parts
    it stored stay stored, and then its PartsFailed is raised for the caller
    to record the message as failed.
    """
    partly: PartsFailed | None = None
    async with db.begin_nested():
        try:
            item = await process_message(db, msg, topic_scope, read_documents=read_documents)
        except PartsFailed as e:
            partly = e
    if partly is not None:
        raise partly
    return item


# Where a connector puts the temp file it downloaded a message's media to.
_DOWNLOAD_KEYS = ("video_path", "document_path")


def discard_download(msg: RawMessage) -> None:
    """Delete the temp file a connector downloaded a video or a document to, if there is one."""
    meta = msg.metadata or {}
    for key in _DOWNLOAD_KEYS:
        path = meta.get(key)
        if path and os.path.exists(path):
            try:
                os.unlink(path)
            except OSError:
                pass


async def _log_pre_pipeline_cost(msg: RawMessage) -> None:
    """What was paid upstream to produce this message (Whisper, so far), if anything."""
    pre_cost = Decimal(msg.pre_pipeline_cost_usd)
    if pre_cost > 0 and msg.pre_pipeline_task_type and msg.pre_pipeline_model:
        await log_usage_event(
            workspace_id=msg.workspace_id,
            task_type=msg.pre_pipeline_task_type,
            provider_model=msg.pre_pipeline_model,
            input_units=0,
            output_units=0,
            cost_usd=pre_cost,
        )


async def _route(
    db: AsyncSession, msg: RawMessage, topic_scope: str, read_documents: bool = False
) -> EvidenceItem | None:
    # Pre-pipeline cost (Whisper, in the YouTube connector) is logged before
    # anything can return: the call already happened upstream to produce this
    # message, so it is owed even if the message turns out to be a duplicate we
    # then skip (#27).
    await _log_pre_pipeline_cost(msg)

    if await _is_duplicate(db, msg.workspace_id, msg.stable_id):
        log.debug("Skipping duplicate: %s", msg.stable_id)
        return None

    # Not `url`: a link arrives with no text of its own — its text is the page,
    # which only _process_url fetches — so it was dropped here unread (#68).
    if not msg.text and msg.content_type in ("text", "video_transcript"):
        return None

    ct = msg.content_type
    if ct in ("text", "video_transcript"):
        return await _process_text(db, msg, topic_scope)
    if ct == "image":
        return await _process_image(db, msg, topic_scope)
    if ct == "url":
        return await _process_url(db, msg, topic_scope, read_documents=read_documents)
    if ct == "video":
        return await _process_video(db, msg, topic_scope)
    if ct == "document":
        return await _process_telegram_document(db, msg, topic_scope)

    log.warning("Unknown content_type '%s' for %s — skipping", ct, msg.stable_id)
    return None


# ── connector factory + run loop ──────────────────────────────────────────────

def _build_connector(source: SourceConfig):
    if source.source_type == "telegram":
        from app.connectors.telegram import TelegramConnector
        from app.core.encryption import decrypt_credential

        conn = source.connection
        if not conn or conn.status != "active":
            raise ValueError(f"Source {source.id} has no active Telegram connection")

        creds = conn.auth_metadata or {}
        session_str = decrypt_credential(conn.session_credential)
        return TelegramConnector(
            source_config_id=source.id,
            workspace_id=source.workspace_id,
            channel_identifier=source.identifier,
            api_id=int(creds.get("api_id", 0)),
            api_hash=creds.get("api_hash", ""),
            session_string=session_str,
            content_filters=source.content_filters,
        )

    if source.source_type == "youtube":
        from app.connectors.youtube import YouTubeConnector
        return YouTubeConnector(
            source_config_id=source.id,
            workspace_id=source.workspace_id,
            channel_identifier=source.identifier,
        )

    raise ValueError(f"Unknown source_type: {source.source_type}")


def _content_type_allowed(msg: RawMessage, filters: dict) -> bool:
    """Check whether the message content_type is enabled in the source's filters."""
    mapping = {
        "text": "text", "video_transcript": "video", "youtube_video": "video",
        "image": "image", "url": "url", "video": "video", "document": "document",
    }
    key = mapping.get(msg.content_type, "text")
    if key == "document":
        return reads_documents(filters)
    # The other keys keep their old default: a YouTube source's filters may not name `video`.
    return bool(filters.get(key, True))


def reads_documents(filters: dict) -> bool:
    """
    Whether a source reads documents, posted or linked to (#161, #162). A source
    saved before documents existed has no `document` key, and for it they are
    off, as the connector reads it.
    """
    return bool(filters.get("document", False))


@dataclass(frozen=True)
class FetchOutcome:
    """
    What one fetch did — both halves.

    Returning only the success count let a tick that failed every message read
    as a quiet one, which is the poller's version of #9's "completed" backfill.
    """
    ingested: int = 0
    failed: int = 0


async def run_fetch_pipeline(
    db: AsyncSession,
    *,
    source: SourceConfig,
    workspace: Workspace,
) -> FetchOutcome:
    try:
        connector = _build_connector(source)
    except Exception as e:
        log.warning("Cannot build connector for source %s: %s", source.id, e, exc_info=True)
        return FetchOutcome()

    # Read all ORM attributes before the loop — db.commit() expires loaded objects,
    # so accessing them inside the loop would trigger a sync lazy-load and crash.
    filters = source.content_filters or {}
    topic_scope = workspace.topic_scope
    source_id = source.id
    # The foreign key, not the relationship: read with the rest by the rule
    # above, and enough on its own to mark the connection if Telegram rejects
    # the session mid-loop — so this does not care whether `connection` was
    # eagerly loaded (#54).
    connection_id = source.platform_connection_id
    initial_position = FetchPosition(
        stable_id=source.last_fetched_id, item_at=source.last_fetched_item_at
    )

    count = 0
    failed = 0
    position = initial_position

    try:
        # What failed before comes first, so a fixed bug's casualties are picked
        # back up before anything new is fetched (#96, ADR 0005).
        retried, retry_failed = await _retry_failed_messages(
            db, connector, source_id, topic_scope, read_documents=reads_documents(filters)
        )
        count += retried
        failed += retry_failed

        async for msg in connector.fetch_new(position):
            # The position advances for everything we have seen, not only what we
            # store: content that fails a filter or the relevance check is still
            # content we have got past, and a position that lags behind would make a
            # recovering connector re-fetch — and re-pay for — all of it (#19).
            if not _content_type_allowed(msg, filters):
                position = FetchPosition(stable_id=msg.stable_id, item_at=msg.timestamp)
                continue
            try:
                # A savepoint, not a session rollback: session.rollback() expires every
                # loaded object, including the SourceConfig rows our caller is still
                # iterating, which then blow up on attribute access (#2). A savepoint
                # undoes only this message.
                item = await process_in_savepoint(
                    db, msg, topic_scope, read_documents=reads_documents(filters)
                )
                if item:
                    count += 1
            except IntegrityError:
                log.info("Skipping already-ingested %s", msg.stable_id)
            except Exception as e:
                failed += 1
                _log_failure("Pipeline error for %s", msg.stable_id, e)
                if is_fatal_for_run(e):
                    # Nothing after this can succeed either, so stop rather than
                    # spend the rest of the tick proving it. Raising is how the
                    # poller reports a source's trouble (#9).
                    #
                    # The position is kept so the work already done is not repeated,
                    # but last_fetched_at is deliberately left alone: it drives the
                    # cadence, and stamping it here would send a daily source quiet
                    # for 24 hours over a failure it should retry.
                    await _store_position(
                        db, source_id, position, initial_position, touch_fetched_at=False
                    )
                    raise
                # The position still moves past it, even as the last message of
                # the fetch; this is what remembers it (#126).
                await failed_message_service.record_failure(db, msg, e)
            else:
                await db.commit()
            position = FetchPosition(stable_id=msg.stable_id, item_at=msg.timestamp)

    except Exception as e:
        # Only what came out of the connector reaches here: a rejected session
        # raised by a message's own processing would be swallowed by the inner
        # handler above, which cannot happen today because nothing in there
        # talks to Telegram. The position is kept and last_fetched_at left
        # alone, for the reasons the fatal path above gives (#54).
        if not credentials_rejected(e):
            raise
        await _store_position(
            db, source_id, position, initial_position, touch_fetched_at=False
        )
        await mark_rejected(db, connection_id)
        raise

    # A connector whose own position was unusable reports where it actually got
    # to, so the next tick is not handed the same dead handle — and does not
    # re-run and re-log the recovery every minute (#19).
    if position == initial_position:
        repaired = connector.repaired_position()
        if repaired and repaired != initial_position:
            log.info("Repairing fetch position for source %s: %s", source_id, repaired.stable_id)
            position = repaired

    await _store_position(db, source_id, position, initial_position)

    if failed:
        log.warning(
            "Fetch for source %s: %d ingested, %d failed", source_id, count, failed
        )
    return FetchOutcome(ingested=count, failed=failed)


async def _retry_failed_messages(
    db: AsyncSession, connector, source_id: uuid.UUID, topic_scope: str,
    *, read_documents: bool = False,
) -> tuple[int, int]:
    """
    Fetch each of a source's recorded failures again and process it.

    A success forgets the failure, a failure counts another attempt, and a
    message the platform no longer has is given up. A failure that would repeat
    for everything left raises, without counting against the message.
    """
    ingested = failed = 0
    refused: PlatformRefused | None = None
    for row in await failed_message_service.to_retry(db, source_id):
        if refused is not None and row.retry_after is not None:
            # The platform refused again: the others that were waiting for it
            # wait for the same end, without being asked (ADR 0007). A failure
            # of any other kind is retried as usual.
            failed += 1
            await failed_message_service.wait_out(db, row, refused)
            continue
        try:
            msgs = await connector.fetch_again(row.stable_id)
        except Exception as e:
            # A rejected session or an exhausted account is the run's problem,
            # not this message's. Anything else is one failed attempt at it:
            # it must not keep the source from fetching what is new.
            if credentials_rejected(e) or is_fatal_for_run(e):
                raise
            _log_failure("Could not fetch %s again", row.stable_id, e)
            failed += 1
            refused = _refusal_in(e) or refused
            await failed_message_service.count_attempt(db, row, e)
            continue
        if msgs is None:
            await failed_message_service.give_up(db, row, failed_message_service.GONE_FROM_SOURCE)
            continue
        row_failed = False
        for msg in msgs:
            try:
                item = await process_in_savepoint(db, msg, topic_scope, read_documents=read_documents)
            except IntegrityError:
                # Stored by something else between the duplicate check and the insert.
                continue
            except Exception as e:
                _log_failure("Retry failed for %s", msg.stable_id, e)
                if is_fatal_for_run(e):
                    raise
                failed += 1
                refused = _refusal_in(e) or refused
                if msg.stable_id == row.stable_id:
                    row_failed = True
                    await failed_message_service.count_attempt(db, row, e)
                else:
                    # One part of what it came back as: remembered on its own,
                    # as it would have been fetched as part of a fetch (#125).
                    await failed_message_service.record_failure(db, msg, e)
            else:
                await db.commit()
                # None is a duplicate or an item judged not worth keeping: done either way.
                if item:
                    ingested += 1
        if not row_failed:
            await failed_message_service.resolve(db, row)
    return ingested, failed


def _refusal_in(exc: BaseException) -> PlatformRefused | None:
    """
    The platform's refusal this failure is or carries: a part of a message —
    a chunk, a section — refused is carried inside its PartsFailed (#166).
    """
    if isinstance(exc, PlatformRefused):
        return exc
    if isinstance(exc, PartsFailed):
        for _, part in exc.failures:
            refused = _refusal_in(part)
            if refused is not None:
                return refused
    return None


def _log_failure(what: str, stable_id: str, exc: BaseException) -> None:
    """
    A message's failure in the log. A platform's refusal was already said once,
    where it began, so it is not repeated with a traceback for every message
    it holds up (#125).
    """
    if isinstance(exc, PlatformRefused):
        log.debug(what + ": %s", stable_id, exc)
    else:
        log.error(what + ": %s", stable_id, exc, exc_info=True)


async def _store_position(
    db: AsyncSession,
    source_id: uuid.UUID,
    position: FetchPosition,
    initial_position: FetchPosition,
    *,
    touch_fetched_at: bool = True,
) -> None:
    """Persist a position that moved — including on the way out of a fatal error,
    so the work already done is not repeated on the next tick."""
    if position == initial_position:
        return
    result = await db.execute(select(SourceConfig).where(SourceConfig.id == source_id))
    src = result.scalar_one_or_none()
    if src:
        src.last_fetched_id = position.stable_id
        src.last_fetched_item_at = position.item_at
        if touch_fetched_at:
            src.last_fetched_at = now_utc()
    await db.commit()
