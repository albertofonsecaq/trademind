"""
Tests for #151 — transcript requests to YouTube are spaced out.

A backfill over months of a channel's videos asked YouTube for one transcript
after another as fast as it could answer, which is the burst a platform refuses.
Every request for a transcript — captions, or the audio Whisper needs — now
waits a minimum gap, plus a little jitter, after the one before it, whichever
poll, backfill or retry made it: the pace belongs to the process.

The clock the pace reads is the fake one `conftest.youtube_pace` installs, so
nothing here really sleeps.
"""
import asyncio
import threading
from pathlib import Path

import pytest
from youtube_transcript_api import IpBlocked, TranscriptsDisabled

from app.core.config import settings
from app.services import transcription_service, youtube_transcript
from app.services import youtube_pace as youtube_pace_module
from app.services.youtube_transcript import YouTubeRefused, fetch_captions
from tests.conftest import fake_refusal_store

GAP = 5.0
TRANSCRIBING = 600.0


@pytest.fixture
def youtube(monkeypatch, youtube_pace):
    """YouTube answering every request with no captions, noting when it was asked."""
    asked: list[float] = []

    class _Api:
        def __init__(self, proxy_config=None):
            pass

        def list(self, video_id):
            asked.append(youtube_pace.now)
            raise TranscriptsDisabled(video_id)

    monkeypatch.setattr(youtube_transcript, "YouTubeTranscriptApi", _Api)
    monkeypatch.setattr(settings, "YOUTUBE_REQUEST_GAP_SECONDS", GAP)
    monkeypatch.setattr(settings, "YOUTUBE_REQUEST_JITTER_SECONDS", 0.0)
    fake_refusal_store(monkeypatch)
    return asked


class TestRequestsAreSpacedOut:
    async def test_two_made_one_after_the_other_are_the_gap_apart(self, youtube):
        await fetch_captions("a")
        await fetch_captions("b")

        assert youtube[1] - youtube[0] >= GAP

    async def test_two_made_by_fetches_running_at_once_are_the_gap_apart(self, youtube):
        await asyncio.gather(fetch_captions("a"), fetch_captions("b"))

        assert len(youtube) == 2
        assert youtube[1] - youtube[0] >= GAP

    async def test_the_first_is_not_held_up(self, youtube, youtube_pace):
        await fetch_captions("a")

        assert youtube_pace.waited == []

    async def test_one_made_long_after_the_last_does_not_wait(self, youtube, youtube_pace):
        await fetch_captions("a")
        youtube_pace.now += GAP

        await fetch_captions("b")

        assert youtube_pace.waited == []

    async def test_the_jitter_is_added_to_the_gap(self, youtube, youtube_pace, monkeypatch):
        # Drawn up to the setting: here the most it can be, so it shows.
        monkeypatch.setattr(settings, "YOUTUBE_REQUEST_JITTER_SECONDS", 2.0)
        monkeypatch.setattr(youtube_pace_module, "_pace", youtube_pace_module.Pace(
            clock=youtube_pace.monotonic, sleep=youtube_pace.sleep, jitter=lambda low, high: high,
        ))

        await fetch_captions("a")
        await fetch_captions("b")

        assert youtube[1] - youtube[0] == GAP + 2.0


class TestACoolDownIsNotPacedOut:
    """While a refusal is waited out nothing is asked, so there is no turn to wait for."""

    @pytest.fixture
    def refusing(self, youtube, monkeypatch):
        """YouTube refusing every request from now on."""
        class _Refusing:
            def __init__(self, proxy_config=None):
                pass

            def list(self, video_id):
                youtube.append(video_id)
                raise IpBlocked(video_id)

        monkeypatch.setattr(youtube_transcript, "YouTubeTranscriptApi", _Refusing)
        return youtube

    async def test_a_request_a_cool_down_holds_does_not_wait_the_gap_first(self, refusing, youtube_pace):
        with pytest.raises(YouTubeRefused):
            await fetch_captions("a")

        with pytest.raises(YouTubeRefused):
            await fetch_captions("b")

        assert youtube_pace.waited == []
        assert len(refusing) == 1

    async def test_one_waiting_its_turn_behind_a_refused_request_is_not_made(
        self, refusing, youtube_pace
    ):
        results = await asyncio.gather(
            fetch_captions("a"), fetch_captions("b"), return_exceptions=True
        )

        assert all(isinstance(r, YouTubeRefused) for r in results)
        assert len(refusing) == 1
        # Nor does it wait the gap first, only to find it will not be made.
        assert youtube_pace.waited == []

    async def test_a_download_waiting_its_turn_behind_a_refused_request_is_not_made(
        self, refusing, youtube_pace, monkeypatch
    ):
        downloaded = []
        monkeypatch.setattr(settings, "OPENAI_API_KEY", "sk-test")
        monkeypatch.setattr(
            transcription_service, "_download_audio",
            lambda video_url, options: downloaded.append(video_url),
        )

        results = await asyncio.gather(
            fetch_captions("a"),
            transcription_service.transcribe_youtube_video("https://www.youtube.com/watch?v=b"),
            return_exceptions=True,
        )

        assert all(isinstance(r, YouTubeRefused) for r in results)
        assert downloaded == []
        assert youtube_pace.waited == []


class TestATurnNoRequestIsMadeIn:
    """
    A turn whose request turns out not to be made — the cool-down is found in
    force once the gap has been waited — is not a request: the next one is
    spaced from the last request that was made.
    """

    class _Held(Exception):
        pass

    async def test_the_next_turn_is_spaced_from_the_last_request_made(
        self, youtube_pace, monkeypatch
    ):
        monkeypatch.setattr(settings, "YOUTUBE_REQUEST_GAP_SECONDS", GAP)
        monkeypatch.setattr(settings, "YOUTUBE_REQUEST_JITTER_SECONDS", 0.0)
        pace = youtube_pace_module.Pace(clock=youtube_pace.monotonic, sleep=youtube_pace.sleep)
        checks = iter([None, None, self._Held(), None, None])

        async def _ready():
            found = next(checks)
            if found is not None:
                raise found

        async with pace.turn(_ready):
            pass                                    # a request made
        with pytest.raises(self._Held):
            async with pace.turn(_ready):          # waits the gap, then is held
                pytest.fail("a request held up by a cool-down was made")
        async with pace.turn(_ready):
            pass

        assert youtube_pace.waited == [GAP]


class TestTheAudioForWhisperTakesItsTurnToo:
    """A video without captions asks YouTube twice in one fetch: captions, then audio."""

    @pytest.fixture
    def whisper(self, youtube, youtube_pace, monkeypatch):
        """
        Whisper configured: its download noting when YouTube was asked, and
        OpenAI's transcription after it taking ten minutes on the pace's clock.
        """
        def _download(video_url, options):
            youtube.append(youtube_pace.now)
            Path(options["outtmpl"] % {"ext": "mp3"}).write_bytes(b"audio")

        class _Heard:
            segments = []
            duration = 60.0

        def _ask_whisper(audio_path):
            youtube_pace.now += TRANSCRIBING
            return _Heard()

        monkeypatch.setattr(settings, "OPENAI_API_KEY", "sk-test")
        monkeypatch.setattr(transcription_service, "_download_audio", _download)
        monkeypatch.setattr(transcription_service, "_ask_whisper", _ask_whisper)
        return youtube

    async def test_the_audio_is_asked_for_the_gap_after_the_captions(self, whisper):
        await fetch_captions("a")
        await transcription_service.transcribe_youtube_video("https://www.youtube.com/watch?v=a")

        assert whisper[1] - whisper[0] >= GAP

    async def test_the_next_request_is_spaced_from_the_download_not_the_transcription(
        self, whisper, youtube_pace
    ):
        # Only the download asks YouTube. Holding the turn through OpenAI's
        # transcription as well would keep every caption request waiting
        # behind it, and space the next one from its end.
        await transcription_service.transcribe_youtube_video("https://www.youtube.com/watch?v=a")
        await fetch_captions("b")

        assert youtube_pace.waited == []
        assert whisper[1] - whisper[0] == TRANSCRIBING

    async def test_a_caption_request_is_not_held_up_while_whisper_transcribes(
        self, whisper, monkeypatch
    ):
        # The transcription is under way, and a caption request made meanwhile
        # is answered before it ends.
        transcribing = threading.Event()
        captions_asked = threading.Event()

        def _ask_whisper(audio_path):
            transcribing.set()
            assert captions_asked.wait(timeout=5), "the caption request waited behind the transcription"
            return type("_Heard", (), {"segments": [], "duration": 60.0})()

        monkeypatch.setattr(transcription_service, "_ask_whisper", _ask_whisper)

        async def _captions_meanwhile():
            await asyncio.get_running_loop().run_in_executor(None, transcribing.wait, 5)
            await fetch_captions("b")
            captions_asked.set()

        await asyncio.gather(
            transcription_service.transcribe_youtube_video("https://www.youtube.com/watch?v=a"),
            _captions_meanwhile(),
        )

        assert len(whisper) == 2

    async def test_nothing_waits_when_whisper_will_not_ask_youtube(self, youtube, youtube_pace, monkeypatch):
        monkeypatch.setattr(settings, "OPENAI_API_KEY", "")
        await fetch_captions("a")

        with pytest.raises(transcription_service.WhisperGaveNothing):
            await transcription_service.transcribe_youtube_video("https://www.youtube.com/watch?v=a")

        assert youtube_pace.waited == []


class _OtherProcesses:
    """
    The baton every process holding the same database shares (#168), faked: who
    holds it, how long each holder keeps it after its request, and whether the
    next `take` finds another process had it first.
    """

    def __init__(self):
        self.held = False
        self.taken = 0
        self.given_back: list[float] = []
        self.another_had_it = False
        self.meanwhile = None   # what another process did while this one waited

    async def take(self) -> bool:
        self.taken += 1
        self.held = True
        waited, self.another_had_it = self.another_had_it, False
        if waited and self.meanwhile:
            self.meanwhile()
        return waited

    def give_back(self, after: float) -> None:
        self.held = False
        self.given_back.append(after)


class TestTheTurnIsSharedWithOtherProcesses:
    """
    A script run beside the server, or a second worker, had a pace of its own,
    and the two asked YouTube side by side (#168). The turn is also held among
    every process on the database: from the request until the gap after it.
    """

    @pytest.fixture
    def baton(self, youtube_pace, monkeypatch):
        baton = _OtherProcesses()
        monkeypatch.setattr(youtube_pace_module, "_pace", youtube_pace_module.Pace(
            clock=youtube_pace.monotonic, sleep=youtube_pace.sleep, baton=baton,
        ))
        return baton

    @pytest.fixture
    def asked(self, monkeypatch, baton):
        """YouTube answering with no captions, noting whether the turn was held when asked."""
        asked: list[bool] = []

        class _Api:
            def __init__(self, proxy_config=None):
                pass

            def list(self, video_id):
                asked.append(baton.held)
                raise TranscriptsDisabled(video_id)

        monkeypatch.setattr(youtube_transcript, "YouTubeTranscriptApi", _Api)
        monkeypatch.setattr(settings, "YOUTUBE_REQUEST_GAP_SECONDS", GAP)
        monkeypatch.setattr(settings, "YOUTUBE_REQUEST_JITTER_SECONDS", 0.0)
        return asked

    async def test_every_request_is_made_holding_it(self, asked):
        await asyncio.gather(fetch_captions("a"), fetch_captions("b"))

        assert asked == [True, True]

    async def test_it_is_held_for_the_gap_after_each_request(self, asked, baton):
        await fetch_captions("a")
        await fetch_captions("b")

        assert baton.given_back == [GAP, GAP]

    async def test_the_jitter_is_held_too(self, asked, baton, youtube_pace, monkeypatch):
        monkeypatch.setattr(settings, "YOUTUBE_REQUEST_JITTER_SECONDS", 2.0)
        monkeypatch.setattr(youtube_pace_module, "_pace", youtube_pace_module.Pace(
            clock=youtube_pace.monotonic, sleep=youtube_pace.sleep,
            jitter=lambda low, high: high, baton=baton,
        ))

        await fetch_captions("a")

        assert baton.given_back == [GAP + 2.0]

    async def test_a_request_a_cool_down_holds_does_not_take_it(self, asked, baton, monkeypatch):
        # Nothing will be asked, so no other process is kept waiting for it.
        recorded = fake_refusal_store(monkeypatch)
        recorded["youtube"] = _in_force()

        with pytest.raises(YouTubeRefused):
            await fetch_captions("a")

        assert baton.taken == 0
        assert asked == []

    async def test_one_refused_while_waiting_for_another_process_is_not_made(
        self, asked, baton, monkeypatch
    ):
        # The other process's request, the one this waited behind, was refused.
        recorded = fake_refusal_store(monkeypatch)
        baton.another_had_it = True
        baton.meanwhile = lambda: recorded.__setitem__("youtube", _in_force())

        with pytest.raises(YouTubeRefused):
            await fetch_captions("a")

        assert asked == []
        # Given back at once: no request was made to space the next one from.
        assert baton.given_back == [0.0]

    async def test_one_let_through_after_waiting_for_another_process_is_made(self, asked, baton):
        baton.another_had_it = True

        await fetch_captions("a")

        assert asked == [True]

    async def test_the_process_wide_pace_is_shared_through_the_database(self):
        assert isinstance(youtube_pace_module._shared()._baton, youtube_pace_module.AdvisoryLock)


def _in_force():
    from datetime import timedelta

    from app.core.clock import now_utc
    from app.core.platform_refusal import Cooldown

    return Cooldown(until=now_utc() + timedelta(hours=1), consecutive=1)


class _Connection:
    """
    A database connection the advisory lock is held on, faked: what it was
    asked, whether the lock was free, and how it ended — closed back into the
    pool, or thrown away.
    """

    def __init__(self, *, free=True, fail_on=None):
        self.free = free
        self.fail_on = fail_on
        self.said: list[str] = []
        self.committed = False
        self.closed = False
        self.invalidated = False
        self.blocked = asyncio.Event()

    async def execute(self, statement, params=None):
        sql = str(statement)
        self.said.append(sql)
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError("the database went away")
        if "pg_advisory_lock(" in sql:
            await self.blocked.wait()
        return type("_Result", (), {"scalar": lambda _: self.free})()

    async def commit(self):
        self.committed = True

    async def invalidate(self):
        self.invalidated = True

    async def close(self):
        self.closed = True


class TestTheAdvisoryLock:
    """How the turn is held on a connection of its own, without a database (#168)."""

    @pytest.fixture
    def slept(self):
        return []

    def _lock(self, conn, slept):
        async def _connect():
            return conn

        async def _sleep(seconds):
            slept.append(seconds)

        return youtube_pace_module.AdvisoryLock(key=7, connect=_connect, sleep=_sleep)

    async def _given_back(self, lock):
        await asyncio.gather(*lock._giving_back)

    async def test_a_free_turn_is_taken_without_waiting(self, slept):
        conn = _Connection()
        lock = self._lock(conn, slept)

        assert await lock.take() is False
        assert conn.said == ["SELECT pg_try_advisory_lock(:key)"]

    async def test_it_is_committed_once_taken(self, slept):
        # Not left idle in a transaction while a download runs.
        conn = _Connection()
        await self._lock(conn, slept).take()

        assert conn.committed

    async def test_a_turn_another_process_holds_is_waited_for_in_line(self, slept):
        conn = _Connection(free=False)
        lock = self._lock(conn, slept)
        taking = asyncio.create_task(lock.take())
        await asyncio.sleep(0)

        assert not taking.done()
        conn.blocked.set()
        assert await taking is True
        assert conn.said[-1] == "SELECT pg_advisory_lock(:key)"

    async def test_it_is_let_go_the_gap_after_and_the_connection_goes_back(self, slept):
        conn = _Connection()
        lock = self._lock(conn, slept)
        await lock.take()

        lock.give_back(after=GAP)
        await self._given_back(lock)

        assert slept == [GAP]
        assert conn.said[-1] == "SELECT pg_advisory_unlock(:key)"
        assert conn.closed and not conn.invalidated

    async def test_given_back_at_once_it_does_not_wait(self, slept):
        conn = _Connection()
        lock = self._lock(conn, slept)
        await lock.take()

        lock.give_back(after=0.0)
        await self._given_back(lock)

        assert slept == []
        assert conn.said[-1] == "SELECT pg_advisory_unlock(:key)"

    async def test_an_unlock_that_fails_throws_the_connection_away(self, slept):
        # Back in the pool still holding the lock, it would keep every process out.
        conn = _Connection(fail_on="pg_advisory_unlock")
        lock = self._lock(conn, slept)
        await lock.take()

        lock.give_back(after=0.0)
        await self._given_back(lock)

        assert conn.invalidated

    async def test_a_wait_cancelled_midway_throws_the_connection_away(self, slept):
        conn = _Connection(free=False)
        lock = self._lock(conn, slept)
        taking = asyncio.create_task(lock.take())
        await asyncio.sleep(0)

        taking.cancel()
        with pytest.raises(asyncio.CancelledError):
            await taking

        assert conn.invalidated

    async def test_a_give_back_cancelled_as_the_process_stops_throws_the_connection_away(self):
        conn = _Connection()
        never = asyncio.Event()

        async def _connect():
            return conn

        async def _sleep(seconds):
            await never.wait()

        lock = youtube_pace_module.AdvisoryLock(key=7, connect=_connect, sleep=_sleep)
        await lock.take()
        lock.give_back(after=GAP)
        (task,) = lock._giving_back
        await asyncio.sleep(0)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert conn.invalidated

    async def test_nothing_held_is_nothing_to_give_back(self, slept):
        lock = self._lock(_Connection(), slept)

        lock.give_back(after=GAP)

        assert lock._giving_back == set()
