"""
Tests for #68 — a link posted in a Telegram channel never became evidence.

The connector hands a link over with no text of its own: the text is what the
linked page says, and only the pipeline fetches it. But the pipeline dropped
every text-bearing item that arrived without text before routing it, and `url`
was one of them — so since the first commit every link was discarded unread,
while the fetch position moved past it.

A YouTube watch page has no readable text worth keeping, so YouTube links are
not scraped as pages. #70 turns them into the video's transcript instead, the
way a YouTube source does — and skips a video the workspace already holds,
before anything is paid to transcribe it again.
"""
import uuid
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.connectors.base import RawMessage
from app.models.evidence_item import EvidenceItem
from app.models.failed_message import FailedMessage
from app.services import failed_message_service, ingestion_pipeline, transcription_service, youtube_transcript
from tests.conftest import FakeSession

_ARTICLE = "EURUSD broke above the weekly range on the ECB decision. " * 5


@pytest.fixture(autouse=True)
def usage_log(offline_pipeline):
    """Every paid or networked call this path can make, answered locally."""
    return offline_pipeline


@pytest.fixture(autouse=True)
def videos(monkeypatch):
    """YouTube, as far as these tests can see it: captions and Whisper by video."""
    state = {"captions": {}, "whisper": {}, "asked": []}

    async def _captions(video_id):
        state["asked"].append(("captions", video_id))
        return state["captions"].get(video_id)

    async def _whisper(video_url):
        state["asked"].append(("whisper", video_url))
        return state["whisper"].get(video_url)

    monkeypatch.setattr(youtube_transcript, "fetch_captions", _captions)
    monkeypatch.setattr(transcription_service, "transcribe_youtube_video", _whisper)
    return state


class FakeWorkspace(FakeSession):
    """
    A session that remembers the evidence added to it, so a later lookup in the
    same fetch finds it — which is what a flushed row in one transaction does.
    """

    def __init__(self, already_held: tuple[str, ...] = ()):
        super().__init__(rows={EvidenceItem: self._held})
        self.held = list(already_held)

    def add(self, obj):
        super().add(obj)
        if isinstance(obj, EvidenceItem):
            self.held.append(obj.stable_id)

    def _held(self, statement):
        for value in statement.compile().params.values():
            if not isinstance(value, str):
                continue
            if any(sid == value or (value.endswith(":") and sid.startswith(value)) for sid in self.held):
                return object()
        return None


@pytest.fixture
def pages(monkeypatch):
    """The web, as far as these tests can see it: url → page, and who asked."""
    known: dict[str, dict] = {}
    fetched: list[str] = []

    async def _extract(url, *, documents=False):
        fetched.append(url)
        return known.get(url)

    monkeypatch.setattr(ingestion_pipeline.url_service, "extract", _extract)
    return known, fetched


def _link(url: str, **over) -> RawMessage:
    """A link exactly as the Telegram connector hands it over: no text."""
    fields = {
        "stable_id": "telegram:@chan:42:url:0",
        "source_config_id": uuid.uuid4(),
        "workspace_id": uuid.uuid4(),
        "text": None,
        "author": "someone",
        "channel": "@chan",
        "timestamp": None,
        "source_type": "telegram",
        "content_type": "url",
        "metadata": {"message_id": 42, "url": url},
    }
    return RawMessage(**{**fields, **over})


class TestALinkBecomesEvidence:
    async def test_a_link_with_no_text_of_its_own_is_fetched_and_kept(self, pages):
        known, _ = pages
        url = "https://example.com/ecb-decision"
        known[url] = {"url": url, "title": "ECB decision", "text": _ARTICLE}

        item = await ingestion_pipeline.process_message(FakeSession(), _link(url), "forex")

        assert item is not None
        assert item.type == "url"
        assert item.content == _ARTICLE
        assert item.source_metadata["url"] == url
        assert item.source_metadata["message_id"] == 42

    async def test_a_page_with_nothing_readable_is_not_kept(self, pages):
        _, fetched = pages
        url = "https://example.com/login-wall"

        item = await ingestion_pipeline.process_message(FakeSession(), _link(url), "forex")

        assert item is None
        assert fetched == [url]


class TestTextThatIsMissingIsStillSkipped:
    @pytest.mark.parametrize("content_type", ["text", "video_transcript"])
    async def test_before_any_paid_call(self, monkeypatch, content_type):
        async def _no_call(*a, **kw):
            raise AssertionError("a paid call was made for an item with no text")

        monkeypatch.setattr(ingestion_pipeline.relevance_service, "is_on_topic", _no_call)
        msg = _link("unused", content_type=content_type, metadata={})

        assert await ingestion_pipeline.process_message(FakeSession(), msg, "forex") is None


class TestAYouTubeLinkIsNotScrapedAsAPage:
    @pytest.mark.parametrize("url", [
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://youtu.be/dQw4w9WgXcQ",
        "https://m.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://youtube.com/shorts/dQw4w9WgXcQ",
    ])
    async def test_no_page_fetch_and_no_url_evidence(self, pages, url):
        known, fetched = pages
        known[url] = {"url": url, "title": "YouTube", "text": _ARTICLE}
        db = FakeWorkspace()

        # Without a transcript the link is a failed message (#126); either
        # way, the watch page is never scraped as an article.
        with pytest.raises(youtube_transcript.NoTranscript):
            await ingestion_pipeline.process_message(db, _link(url), "forex")

        assert fetched == []
        assert [e.type for e in db.added if isinstance(e, EvidenceItem)] == []

    @pytest.mark.parametrize("url", [
        "https://www.youtube.com/@MarketWizards",
        "https://www.youtube.com/channel/UCxxxxxxxxxxxxxxxxxxxxxx",
        "https://www.youtube.com/playlist?list=PL123",
        "https://youtube.com/",
        "https://www.youtube.com/watch?v=not-an-id",
    ])
    async def test_a_youtube_page_that_is_not_one_video_is_left_alone(self, pages, videos, url):
        known, fetched = pages
        known[url] = {"url": url, "title": "YouTube", "text": _ARTICLE}
        db = FakeWorkspace()

        item = await ingestion_pipeline.process_message(db, _link(url), "forex")

        assert item is None
        assert fetched == []
        assert videos["asked"] == []

    async def test_a_page_that_only_mentions_youtube_is_still_fetched(self, pages):
        known, fetched = pages
        url = "https://example.com/why-youtube.com-traders-are-wrong"
        known[url] = {"url": url, "title": "Opinion", "text": _ARTICLE}

        item = await ingestion_pipeline.process_message(FakeSession(), _link(url), "forex")

        assert item is not None
        assert fetched == [url]


# ── #70: a YouTube link becomes the video's transcript ───────────────────────

_VIDEO = "dQw4w9WgXcQ"
_WATCH = f"https://www.youtube.com/watch?v={_VIDEO}"


_UNTIL = datetime(2026, 10, 31, 10, 0, tzinfo=timezone.utc)


def _the_video(fetch_failure) -> RawMessage:
    """A video a YouTube source could not get the transcript of, as its connector hands it on (#125, #126)."""
    return RawMessage(
        stable_id=f"youtube:{_VIDEO}",
        source_config_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        text=None,
        author="A trader",
        channel="UCchan",
        timestamp=datetime(2026, 10, 29, 9, 0, tzinfo=timezone.utc),
        source_type="youtube",
        content_type="youtube_video",
        metadata={"title": "a lesson", "video_id": _VIDEO},
        fetch_failure=fetch_failure,
    )


def _captions(minutes: int) -> list[dict]:
    return [
        {"text": f"minute {i}: EURUSD holds the range", "start": i * 60.0, "duration": 60.0}
        for i in range(minutes)
    ]


class TestAYouTubeLinkBecomesTranscriptEvidence:
    async def test_credited_to_the_telegram_source_with_the_link_and_message(self, videos):
        videos["captions"][_VIDEO] = _captions(2)
        link = _link("https://youtu.be/dQw4w9WgXcQ")
        db = FakeWorkspace()

        item = await ingestion_pipeline.process_message(db, link, "forex")

        assert item is not None
        assert item.type == "video_transcript"
        assert item.stable_id == f"youtube:{_VIDEO}:full"
        assert item.source_config_id == link.source_config_id
        assert item.source_type == "telegram"
        assert item.source_metadata["url"] == "https://youtu.be/dQw4w9WgXcQ"
        assert item.source_metadata["message_id"] == 42
        assert item.source_metadata["video_id"] == _VIDEO

    async def test_a_long_video_keeps_every_chunk(self, videos, monkeypatch):
        monkeypatch.setattr(youtube_transcript.settings, "YOUTUBE_CHUNK_SECONDS", 300)
        videos["captions"][_VIDEO] = _captions(12)
        db = FakeWorkspace()

        await ingestion_pipeline.process_message(db, _link(_WATCH), "forex")

        assert db.held == [f"youtube:{_VIDEO}:chunk_{i}" for i in range(3)]

    async def test_whisper_is_paid_for_and_logged_once(self, videos, usage_log, monkeypatch):
        from decimal import Decimal

        monkeypatch.setattr(youtube_transcript.settings, "YOUTUBE_CHUNK_SECONDS", 300)
        videos["whisper"][_WATCH] = (_captions(12), Decimal("0.072"))

        await ingestion_pipeline.process_message(FakeWorkspace(), _link(_WATCH), "forex")

        transcription = [e for e in usage_log.added if e.task_type == "transcription"]
        assert len(transcription) == 1
        assert transcription[0].cost_usd == Decimal("0.072")

    async def test_no_captions_and_no_whisper_is_raised_to_be_recorded_for_the_link(self, videos):
        # #126: raised, so the link is recorded as a failed message.
        db = FakeWorkspace()

        with pytest.raises(youtube_transcript.NoTranscript):
            await ingestion_pipeline.process_message(db, _link(_WATCH), "forex")
        assert db.held == []


class TestYouTubeRefusingCaptions:
    """#125: a refusal is raised out of the message, to be recorded and waited out."""

    @pytest.fixture
    def refusing(self, videos, monkeypatch):
        async def _refused(video_id):
            videos["asked"].append(("captions", video_id))
            raise youtube_transcript.YouTubeRefused("refused", until=_UNTIL)

        monkeypatch.setattr(youtube_transcript, "fetch_captions", _refused)
        return videos

    async def test_a_link_to_a_video_raises_it_for_the_link_alone(self, refusing):
        with pytest.raises(youtube_transcript.YouTubeRefused):
            await ingestion_pipeline.process_message(FakeWorkspace(), _link(_WATCH), "forex")
        assert ("whisper", _WATCH) not in refusing["asked"]

    async def test_a_message_its_connector_was_refused_for_raises_it_unasked(self, refusing):
        refused = youtube_transcript.YouTubeRefused("refused", until=_UNTIL)

        with pytest.raises(youtube_transcript.YouTubeRefused) as raised:
            await ingestion_pipeline.process_message(FakeWorkspace(), _the_video(refused), "forex")
        assert raised.value is refused
        assert refusing["asked"] == []


class TestAVideoTheWorkspaceAlreadyHoldsIsSkipped:
    async def test_before_captions_or_whisper_are_asked_for(self, videos):
        """Whisper is paid before the duplicate check could catch it, so this is the check."""
        videos["captions"][_VIDEO] = _captions(2)
        db = FakeWorkspace(already_held=(f"youtube:{_VIDEO}:chunk_3",))  # from a YouTube source

        item = await ingestion_pipeline.process_message(db, _link(_WATCH), "forex")

        assert item is None
        assert videos["asked"] == []
        assert db.held == [f"youtube:{_VIDEO}:chunk_3"]

    async def test_the_same_video_linked_twice_in_one_fetch_is_transcribed_once(self, videos):
        videos["captions"][_VIDEO] = _captions(2)
        db = FakeWorkspace()
        first = _link(_WATCH, stable_id="telegram:@chan:42:url:0")
        second = _link("https://youtu.be/dQw4w9WgXcQ", stable_id="telegram:@chan:57:url:0")

        await ingestion_pipeline.process_message(db, first, "forex")
        again = await ingestion_pipeline.process_message(db, second, "forex")

        assert again is None
        assert videos["asked"] == [("captions", _VIDEO)]

    async def test_another_video_is_not_mistaken_for_it(self, videos):
        videos["captions"][_VIDEO] = _captions(2)
        db = FakeWorkspace(already_held=("youtube:aaaaaaaaaaa:full",))

        item = await ingestion_pipeline.process_message(db, _link(_WATCH), "forex")

        assert item is not None


class TestOneChunkFailingDoesNotUndoTheOthers:
    """
    A link's chunks all ran inside the link's one savepoint, so a chunk that
    failed rolled back the ones already stored, while the Whisper cost survived
    on its own session — and the next attempt paid for the video again. Each
    chunk is its own savepoint now, as it is for a YouTube source.
    """

    @pytest.fixture
    def three_chunks(self, videos, monkeypatch):
        monkeypatch.setattr(youtube_transcript.settings, "YOUTUBE_CHUNK_SECONDS", 300)
        videos["captions"][_VIDEO] = _captions(12)

    def _failing_on(self, monkeypatch, stable_id, error):
        async def _distill(db, item, msg, text, lang):
            if item.stable_id == stable_id:
                raise error

        monkeypatch.setattr(ingestion_pipeline, "_distill_and_embed", _distill)

    async def test_the_chunks_either_side_are_kept(self, three_chunks, monkeypatch):
        self._failing_on(monkeypatch, f"youtube:{_VIDEO}:chunk_1", RuntimeError("distillation failed"))
        db = FakeWorkspace()

        with pytest.raises(ingestion_pipeline.ChunksFailed):
            await ingestion_pipeline.process_message(db, _link(_WATCH), "forex")

        assert db.savepoints == ["enter", "release", "enter", "rollback", "enter", "release"]

    async def test_the_rest_are_read_and_then_the_link_fails_naming_the_video_and_chunk(
        self, three_chunks, monkeypatch
    ):
        # One failed chunk, and the rest stored, used to be only a line in the
        # log: the link was never retried and the chunk was lost (#165, ADR 0005).
        self._failing_on(monkeypatch, f"youtube:{_VIDEO}:chunk_1", RuntimeError("distillation failed"))

        with pytest.raises(ingestion_pipeline.ChunksFailed) as failure:
            await ingestion_pipeline.process_message(FakeWorkspace(), _link(_WATCH), "forex")

        assert str(failure.value) == (
            f"1 of 3 chunks of video {_VIDEO} failed (chunk_1); "
            "chunk_1: RuntimeError: distillation failed"
        )

    async def test_a_failure_that_dooms_the_run_still_stops_it(self, three_chunks, monkeypatch):
        import anthropic
        import httpx

        request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
        response = httpx.Response(401, request=request, json={"error": {"message": "bad key"}})
        doomed = anthropic.AuthenticationError("bad key", response=response, body=None)
        self._failing_on(monkeypatch, f"youtube:{_VIDEO}:chunk_1", doomed)

        with pytest.raises(anthropic.AuthenticationError):
            await ingestion_pipeline.process_message(FakeWorkspace(), _link(_WATCH), "forex")


class _Workspace(FakeWorkspace):
    """
    A FakeWorkspace whose savepoints undo what they added when rolled back, and
    whose evidence keeps its metadata: what a retry finds after a run in which
    some chunks were stored and one was not. It remembers failed messages too,
    as they are recorded, counted and resolved.

    It is about one video: the held check is answered with the chunks under
    youtube_transcript.stable_id_prefix(video), not by reading the LIKE pattern
    the query binds, which is escaped and is Postgres's to match (see
    TestTheHeldCheckAgainstARealDatabase).
    """

    def __init__(self, video: str = _VIDEO):
        super().__init__()
        self.items: list[EvidenceItem] = []
        self._prefix = youtube_transcript.stable_id_prefix(video)
        self._register = self._rows[EvidenceItem]
        self._rows[EvidenceItem] = self._answer
        self._rows[FailedMessage] = self._failed

    def add(self, obj):
        super().add(obj)
        if isinstance(obj, EvidenceItem):
            self.items.append(obj)

    def _answer(self, statement):
        if statement.column_descriptions[0]["name"] == "source_metadata":
            return [e.source_metadata for e in self.items if e.stable_id.startswith(self._prefix)]
        return self._register(statement)

    @property
    def failed(self) -> list[FailedMessage]:
        return [r for r in self.added if isinstance(r, FailedMessage) and r not in self.deleted]

    def _failed(self, statement):
        ids = [v for v in statement.compile().params.values() if isinstance(v, str)]
        if ids:
            return [r for r in self.failed if r.stable_id in ids]
        return [r for r in self.failed if r.given_up_at is None]

    def begin_nested(self):
        workspace = self

        class _Savepoint:
            async def __aenter__(self):
                workspace.savepoints.append("enter")
                self.mark = len(workspace.items)

            async def __aexit__(self, exc_type, exc, tb):
                workspace.savepoints.append("rollback" if exc_type else "release")
                if exc_type:
                    undone = workspace.items[self.mark:]
                    del workspace.items[self.mark:]
                    for item in undone:
                        workspace.held.remove(item.stable_id)
                return False

        return _Savepoint()


@pytest.fixture
def failing(monkeypatch):
    """Distillation raises for any chunk whose stable id is listed; chunks of five minutes."""
    ids: list[str] = []

    async def _distill(db, item, msg, text, lang):
        if item.stable_id in ids:
            raise RuntimeError("distillation failed")

    monkeypatch.setattr(ingestion_pipeline, "_distill_and_embed", _distill)
    monkeypatch.setattr(youtube_transcript.settings, "YOUTUBE_CHUNK_SECONDS", 300)
    return ids


_CHUNKS = [f"youtube:{_VIDEO}:chunk_{i}" for i in range(3)]


async def _first_attempt(db, failing, link):
    """The link's first attempt, chunk_1 failing, recorded as a fetch records it."""
    failing.append(f"youtube:{_VIDEO}:chunk_1")
    with pytest.raises(ingestion_pipeline.ChunksFailed) as failure:
        await ingestion_pipeline.process_in_savepoint(db, link, "forex")
    failing.clear()
    await failed_message_service.record_failure(db, link, failure.value)


class TestALinkedVideoSomeOfWhoseChunksFailed:
    """
    #165: the link is a failed message, the chunks stored stay stored, and its
    retry stores the chunks that are missing, skipping the others as duplicates.
    """

    async def test_the_chunks_stored_stay_stored(self, videos, failing):
        videos["captions"][_VIDEO] = _captions(12)
        db = _Workspace()

        failing.append(_CHUNKS[1])

        with pytest.raises(ingestion_pipeline.ChunksFailed):
            await ingestion_pipeline.process_in_savepoint(db, _link(_WATCH), "forex")

        assert db.held == [_CHUNKS[0], _CHUNKS[2]]
        # The link's own savepoint is released, not rolled back, around them.
        assert db.savepoints[-1] == "release"

    async def test_its_retry_stores_the_missing_chunk_and_skips_the_others(self, videos, failing):
        videos["captions"][_VIDEO] = _captions(12)
        db = _Workspace()
        link = _link(_WATCH)
        await _first_attempt(db, failing, link)

        item = await ingestion_pipeline.process_in_savepoint(db, link, "forex")

        assert item.stable_id == _CHUNKS[1]
        assert sorted(db.held) == _CHUNKS

    async def test_a_retry_with_captions_pays_nothing(self, videos, failing, usage_log):
        videos["captions"][_VIDEO] = _captions(12)
        db = _Workspace()
        link = _link(_WATCH)
        await _first_attempt(db, failing, link)

        await ingestion_pipeline.process_in_savepoint(db, link, "forex")

        assert videos["asked"] == [("captions", _VIDEO), ("captions", _VIDEO)]
        assert [e for e in usage_log.added if e.task_type == "transcription"] == []

    async def test_a_retry_without_captions_pays_whisper_again_for_the_whole_video(
        self, videos, failing, usage_log
    ):
        """
        Whisper's transcript is not kept anywhere but in the chunks it became,
        and the missing chunk's text is in none of them: the only way to it is
        to transcribe the video again. Only the failed link's own retry does.
        """
        videos["whisper"][_WATCH] = (_captions(12), Decimal("0.072"))
        db = _Workspace()
        link = _link(_WATCH)
        await _first_attempt(db, failing, link)

        await ingestion_pipeline.process_in_savepoint(db, link, "forex")

        assert [a for a in videos["asked"] if a[0] == "whisper"] == [("whisper", _WATCH)] * 2
        transcription = [e.cost_usd for e in usage_log.added if e.task_type == "transcription"]
        assert transcription == [Decimal("0.072"), Decimal("0.072")]
        assert sorted(db.held) == _CHUNKS

    async def test_a_new_link_to_a_video_held_in_part_takes_it_for_held(self, videos, failing):
        """
        Only the failed link's retry fills the gap. Any other link to the video,
        asking for it again, would pay Whisper again every time it was linked.
        """
        videos["whisper"][_WATCH] = (_captions(12), Decimal("0.072"))
        db = _Workspace()
        await _first_attempt(db, failing, _link(_WATCH))
        videos["asked"].clear()

        again = await ingestion_pipeline.process_in_savepoint(
            db, _link(_WATCH, stable_id="telegram:@chan:57:url:0"), "forex"
        )

        assert again is None
        assert videos["asked"] == []
        assert db.held == [_CHUNKS[0], _CHUNKS[2]]

    async def test_the_failed_link_given_up_takes_it_for_held(self, videos, failing):
        videos["whisper"][_WATCH] = (_captions(12), Decimal("0.072"))
        db = _Workspace()
        link = _link(_WATCH)
        await _first_attempt(db, failing, link)
        await failed_message_service.give_up(db, db.failed[0], "given up")
        videos["asked"].clear()

        again = await ingestion_pipeline.process_in_savepoint(db, link, "forex")

        assert again is None
        assert videos["asked"] == []

    async def test_whisper_is_paid_for_a_video_no_more_times_than_its_attempts_whoever_links_it(
        self, videos, failing, monkeypatch
    ):
        """
        A chunk that never stores: every fetch retries the failed link and
        meets a new link to the same video. Whisper is paid on the first
        attempt and on each retry, until the third failure gives the link up
        (ADR 0005); the new links pay nothing. The id has a `_` in it.
        """
        from types import SimpleNamespace
        from app.models.failed_message import MAX_ATTEMPTS

        video = "ab_cdefghij"
        watch = f"https://www.youtube.com/watch?v={video}"
        videos["whisper"][watch] = (_captions(12), Decimal("0.072"))
        failing.append(f"youtube:{video}:chunk_1")
        source_id, workspace_id = uuid.uuid4(), uuid.uuid4()
        first = _link(watch, source_config_id=source_id, workspace_id=workspace_id)

        class _Connector:
            def __init__(self):
                self.fetches = 0

            async def fetch_new(self, position):
                self.fetches += 1
                yield first if self.fetches == 1 else _link(
                    watch, stable_id=f"telegram:@chan:{100 + self.fetches}:url:0",
                    source_config_id=source_id, workspace_id=workspace_id,
                )

            async def fetch_again(self, stable_id):
                return [first] if stable_id == first.stable_id else None

            def repaired_position(self):
                return None

        connector = _Connector()
        monkeypatch.setattr(ingestion_pipeline, "_build_connector", lambda source: connector)
        source = SimpleNamespace(
            id=source_id, content_filters={}, last_fetched_id=None,
            last_fetched_item_at=None, platform_connection_id=uuid.uuid4(),
        )
        db = _Workspace(video)

        for _ in range(MAX_ATTEMPTS + 3):
            await ingestion_pipeline.run_fetch_pipeline(
                db, source=source, workspace=SimpleNamespace(topic_scope="forex")
            )

        assert connector.fetches == MAX_ATTEMPTS + 3
        assert [a for a in videos["asked"] if a[0] == "whisper"] == [("whisper", watch)] * MAX_ATTEMPTS
        (row,) = db.failed
        assert (row.stable_id, row.attempts) == (first.stable_id, MAX_ATTEMPTS)
        assert row.given_up_at is not None

    async def test_a_fetch_records_the_link_as_failed_naming_the_video_and_chunk(
        self, videos, failing, monkeypatch
    ):
        from types import SimpleNamespace

        videos["captions"][_VIDEO] = _captions(12)
        failing.append(f"youtube:{_VIDEO}:chunk_1")
        link = _link(_WATCH)

        class _Connector:
            async def fetch_new(self, position):
                yield link

            def repaired_position(self):
                return None

        monkeypatch.setattr(ingestion_pipeline, "_build_connector", lambda source: _Connector())
        source = SimpleNamespace(
            id=link.source_config_id, content_filters={}, last_fetched_id=None,
            last_fetched_item_at=None, platform_connection_id=uuid.uuid4(),
        )
        db = _Workspace()

        outcome = await ingestion_pipeline.run_fetch_pipeline(
            db, source=source, workspace=SimpleNamespace(topic_scope="forex")
        )

        assert (outcome.ingested, outcome.failed) == (0, 1)
        (recorded,) = db.failed
        assert recorded.stable_id == link.stable_id
        assert f"chunks of video {_VIDEO} failed (chunk_1)" in recorded.error
        assert db.held == [_CHUNKS[0], _CHUNKS[2]]

    async def test_once_every_chunk_is_stored_the_video_is_held_and_not_asked_for(
        self, videos, failing
    ):
        videos["captions"][_VIDEO] = _captions(12)
        db = _Workspace()
        link = _link(_WATCH)
        await _first_attempt(db, failing, link)
        await ingestion_pipeline.process_in_savepoint(db, link, "forex")
        videos["asked"].clear()

        again = await ingestion_pipeline.process_in_savepoint(
            db, _link(_WATCH, stable_id="telegram:@chan:57:url:0"), "forex"
        )

        assert again is None
        assert videos["asked"] == []


class TestARetriedTranscriptCutDifferently:
    """
    A missing chunk is filled by its number, which is right only if the
    transcript asked for again is cut where the stored chunks were. Cut
    otherwise — captions where Whisper was, a changed YOUTUBE_CHUNK_SECONDS,
    Whisper's own timings — nothing is stored and the link is given up rather
    than paid for again (ADR 0012).
    """

    async def _held_in_part(self, videos, failing) -> tuple[_Workspace, RawMessage]:
        videos["captions"][_VIDEO] = _captions(12)
        db = _Workspace()
        link = _link(_WATCH)
        await _first_attempt(db, failing, link)
        return db, link

    async def test_cut_at_other_times_nothing_is_stored_and_it_can_never_succeed(
        self, videos, failing, monkeypatch
    ):
        db, link = await self._held_in_part(videos, failing)
        # Three chunks again, but of four minutes each.
        monkeypatch.setattr(youtube_transcript.settings, "YOUTUBE_CHUNK_SECONDS", 240)

        with pytest.raises(youtube_transcript.TranscriptCutDifferently) as failure:
            await ingestion_pipeline.process_in_savepoint(db, link, "forex")

        assert failure.value.can_never_succeed()
        assert str(failure.value) == (
            f"Video {_VIDEO} was cut into chunks differently when asked for again "
            "(chunk_0 was 0-300s, is now 0-240s), so its missing chunks cannot be "
            "filled in beside the ones held"
        )
        assert db.held == [_CHUNKS[0], _CHUNKS[2]]

    async def test_cut_into_another_number_of_chunks_nothing_is_stored(
        self, videos, failing, monkeypatch
    ):
        db, link = await self._held_in_part(videos, failing)
        monkeypatch.setattr(youtube_transcript.settings, "YOUTUBE_CHUNK_SECONDS", 120)

        with pytest.raises(youtube_transcript.TranscriptCutDifferently) as failure:
            await ingestion_pipeline.process_in_savepoint(db, link, "forex")

        assert "(6 chunks, where the ones held were cut from 3)" in str(failure.value)
        assert db.held == [_CHUNKS[0], _CHUNKS[2]]

    async def test_its_retry_gives_the_link_up(self, videos, failing, monkeypatch):
        db, link = await self._held_in_part(videos, failing)
        monkeypatch.setattr(youtube_transcript.settings, "YOUTUBE_CHUNK_SECONDS", 240)

        class _Connector:
            async def fetch_again(self, stable_id):
                return [link]

        await ingestion_pipeline._retry_failed_messages(db, _Connector(), link.source_config_id, "forex")

        (row,) = db.failed
        assert row.given_up_at is not None
        assert "cut into chunks differently" in row.error

    async def test_the_whisper_it_was_paid_is_still_logged(self, videos, failing, usage_log):
        db, link = await self._held_in_part(videos, failing)
        del videos["captions"][_VIDEO]
        videos["whisper"][_WATCH] = (_captions(11), Decimal("0.066"))

        with pytest.raises(youtube_transcript.TranscriptCutDifferently):
            await ingestion_pipeline.process_in_savepoint(db, link, "forex")

        transcription = [e.cost_usd for e in usage_log.added if e.task_type == "transcription"]
        assert transcription == [Decimal("0.066")]


class TestAChunkThatCollidesOnInsert:
    """
    An IntegrityError on a chunk was always skipped as "stored by something
    else": true only if it now is. Otherwise it is a failed chunk like any other.
    """

    def _colliding(self, monkeypatch, db, *, stored_by_another: bool):
        from sqlalchemy.exc import IntegrityError

        async def _distill(db_, item, msg, text, lang):
            if item.stable_id == _CHUNKS[1]:
                if stored_by_another:
                    db.held.append(item.stable_id)
                raise IntegrityError("INSERT", {}, Exception("violates check constraint"))

        monkeypatch.setattr(ingestion_pipeline, "_distill_and_embed", _distill)
        monkeypatch.setattr(youtube_transcript.settings, "YOUTUBE_CHUNK_SECONDS", 300)

    async def test_one_not_stored_after_all_is_a_failed_chunk(self, videos, monkeypatch):
        videos["captions"][_VIDEO] = _captions(12)
        db = _Workspace()
        self._colliding(monkeypatch, db, stored_by_another=False)

        with pytest.raises(ingestion_pipeline.ChunksFailed) as failure:
            await ingestion_pipeline.process_message(db, _link(_WATCH), "forex")

        assert "(chunk_1)" in str(failure.value)

    async def test_one_stored_by_something_else_is_skipped(self, videos, monkeypatch):
        videos["captions"][_VIDEO] = _captions(12)
        db = _Workspace()
        self._colliding(monkeypatch, db, stored_by_another=True)

        item = await ingestion_pipeline.process_message(db, _link(_WATCH), "forex")

        assert item.stable_id == _CHUNKS[0]


@pytest.mark.db
class TestTheHeldCheckAgainstARealDatabase:
    """
    The check is a prefix LIKE, and video ids may contain `_` — a LIKE wildcard.
    Unescaped, a different video one character apart would count as held and
    the link would be skipped for good. Only Postgres can say what the query
    really matches, so these run against one (see conftest.py).
    """

    _ID = "ab_cdefghij"

    async def _hold(self, db_session, source, stable_id, chunk_count=None, linked_from=None):
        from datetime import datetime, timezone

        metadata = None
        if chunk_count is not None:
            metadata = {"chunk_count": chunk_count, "linked_from": linked_from}

        db_session.add(EvidenceItem(
            id=uuid.uuid4(), workspace_id=source.workspace_id,
            source_config_id=source.id, stable_id=stable_id,
            source_type="youtube", type="video_transcript", content="EURUSD",
            confidence=1.0, message_timestamp=datetime(2026, 10, 1, tzinfo=timezone.utc),
            source_metadata=metadata,
        ))
        await db_session.flush()

    def _link_for(self, source, **over):
        return _link(
            f"https://youtu.be/{self._ID}",
            source_config_id=source.id, workspace_id=source.workspace_id, **over,
        )

    async def test_any_chunk_of_the_video_counts_as_held(self, db_session, videos):
        from tests.conftest import make_source

        source = await make_source(db_session)
        await self._hold(db_session, source, f"youtube:{self._ID}:chunk_3")

        item = await ingestion_pipeline.process_message(db_session, self._link_for(source), "forex")

        assert item is None
        assert videos["asked"] == []

    async def _held_in_part_by(self, db_session, source, link):
        """Chunks 0 and 2 of 3, stored by `link`, whose failure is being retried."""
        for i in (0, 2):
            await self._hold(
                db_session, source, f"youtube:{self._ID}:chunk_{i}", chunk_count=3,
                linked_from=link.stable_id,
            )
        await failed_message_service.record_failure(db_session, link, RuntimeError("chunk_1 failed"))

    async def test_a_video_held_in_part_is_asked_for_again_by_the_failed_links_retry(
        self, db_session, videos
    ):
        """#165: chunks that say the transcript had more of them than are held."""
        from tests.conftest import make_source

        source = await make_source(db_session)
        link = self._link_for(source)
        await self._held_in_part_by(db_session, source, link)

        with pytest.raises(youtube_transcript.NoTranscript):
            await ingestion_pipeline.process_message(db_session, link, "forex")

        assert videos["asked"][0] == ("captions", self._ID)

    async def test_a_video_held_in_part_is_held_for_any_other_link(self, db_session, videos):
        from tests.conftest import make_source

        source = await make_source(db_session)
        await self._held_in_part_by(db_session, source, self._link_for(source))

        item = await ingestion_pipeline.process_message(
            db_session, self._link_for(source, stable_id="telegram:@chan:57:url:0"), "forex"
        )

        assert item is None
        assert videos["asked"] == []

    async def test_a_video_held_whole_is_not_asked_for(self, db_session, videos):
        from tests.conftest import make_source

        source = await make_source(db_session)
        for i in range(2):
            await self._hold(db_session, source, f"youtube:{self._ID}:chunk_{i}", chunk_count=2)

        item = await ingestion_pipeline.process_message(db_session, self._link_for(source), "forex")

        assert item is None
        assert videos["asked"] == []

    async def test_an_underscore_is_not_a_wildcard(self, db_session, videos):
        from tests.conftest import make_source

        source = await make_source(db_session)
        await self._hold(db_session, source, "youtube:abXcdefghij:full")

        # Not skipped: the video was looked for (no captions, so Whisper too,
        # and then a failure to record, #126).
        with pytest.raises(youtube_transcript.NoTranscript):
            await ingestion_pipeline.process_message(db_session, self._link_for(source), "forex")

        assert videos["asked"][0] == ("captions", self._ID)
