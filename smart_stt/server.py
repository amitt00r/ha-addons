"""Smart STT: a Wyoming speech-to-text server in front of two others.

Primary (Microsoft) first; the same recording goes to the fallback (local Whisper) when the primary fails, is slow
or is busy. See DOCS.md for the rules.

How it fits together: an Attempt is one recording on its way to one server. Breaker decides whether the primary is
used, and only grade() updates it, separately from answering, so a late but good primary answer still counts.
Attempts are never cancelled: the Microsoft server handles one recording at a time and must always see its end.
"""
import argparse
import asyncio
import audioop
import json
import logging
import os
import socket
import time
import urllib.request
from functools import partial

from wyoming.asr import Transcribe, Transcript
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.client import AsyncClient
from wyoming.error import Error
from wyoming.event import Event
from wyoming.info import AsrModel, AsrProgram, Attribution, Describe, Info
from wyoming.server import AsyncEventHandler, AsyncServer

_LOG = logging.getLogger("smart_stt")
VERSION = "1.0.0"
CONNECT_S = 2.0       # a server that does not accept a connection by then is down
ANSWER_S = 12.0       # longest wait for any answer after the end of speech
SLOW_S = 4.0          # a primary answer later than this counts as a failure
TRIAL_HEDGE_S = 0.3   # when re-trying a primary that was failing, barely wait for it
# What Whisper writes for silence. Dropped only when the recording has no speech-like level changes either.
PHANTOMS = {"", "you", "thank you", "thanks", "thank you very much", "thanks for watching", "thank you for watching",
            "bye", "bye bye", "okay", "ok"}


class Attempt:
    """One recording sent to one server. `task` ends with the text or an exception."""

    def __init__(self, name: str, uri: str, events=()):
        self.name, self.uri = name, uri
        self.q: asyncio.Queue = asyncio.Queue()
        self.stopped = asyncio.Event()
        for e in events:
            self.feed(e)
        self.task = asyncio.create_task(self._run())
        self.task.add_done_callback(lambda t: t.cancelled() or t.exception())  # never "exception not retrieved"

    def feed(self, event: Event) -> None:
        self.q.put_nowait(event)
        if AudioStop.is_type(event.type):
            self.stopped.set()

    async def _run(self) -> str:
        talk = asyncio.create_task(self._talk())
        try:
            stop = asyncio.create_task(self.stopped.wait())
            await asyncio.wait({talk, stop}, return_when=asyncio.FIRST_COMPLETED)
            stop.cancel()
            return await asyncio.wait_for(talk, ANSWER_S)
        except TimeoutError as err:
            raise RuntimeError("no answer in time") from err
        finally:
            talk.cancel()

    async def _talk(self) -> str:
        client = AsyncClient.from_uri(self.uri)
        await asyncio.wait_for(client.connect(), CONNECT_S)
        try:
            while True:
                event = await self.q.get()
                await client.write_event(event)
                if AudioStop.is_type(event.type):
                    break
            while (event := await client.read_event()) is not None:
                if Transcript.is_type(event.type):
                    return Transcript.from_event(event).text.strip()
                if Error.is_type(event.type):
                    raise RuntimeError(Error.from_event(event).text)
            raise RuntimeError("connection closed without an answer")
        finally:
            await client.disconnect()


class Breaker:
    """Whether to use the primary: rests after a failure, longer after each one in a row."""

    def __init__(self, first: float, longest: float, clock=time.monotonic):
        self.first, self.longest, self.clock = first, longest, clock
        self.failures, self.until = 0, 0.0

    def resting(self) -> bool:
        return self.clock() < self.until

    def ok(self) -> None:
        if self.failures:
            _LOG.info("primary works again, back to normal")
        self.failures, self.until = 0, 0.0

    def fail(self, why) -> None:
        rest = min(self.longest, self.first * 2 ** min(self.failures, 20))
        self.failures += 1
        self.until = self.clock() + rest
        _LOG.warning("primary failed (%s), resting it for %d s", why, rest)


class Router:
    def __init__(self, opts: dict):
        self.primary_uri, self.fallback_uri = opts["primary_uri"], opts["fallback_uri"]
        self.hedge = float(opts.get("hedge_seconds", 1.5))
        self.languages = opts.get("languages") or ["en-IN"]
        self.breaker = Breaker(opts.get("retry_seconds", 30), opts.get("retry_max_seconds", 300))
        self.current: Attempt | None = None   # the primary's recording in progress
        self.jobs: set = set()

    def busy(self) -> bool:
        return self.current is not None and not self.current.task.done()

    def ask_primary(self, events=()) -> Attempt:
        self.current = a = Attempt("primary", self.primary_uri, events)
        job = asyncio.create_task(self.grade(a))
        self.jobs.add(job)
        job.add_done_callback(self.jobs.discard)
        return a

    async def grade(self, a: Attempt) -> None:
        stop = asyncio.create_task(a.stopped.wait())
        await asyncio.wait({a.task, stop}, return_when=asyncio.FIRST_COMPLETED)
        stop.cancel()
        await asyncio.wait({a.task}, timeout=SLOW_S)
        if not a.task.done():
            self.breaker.fail(f"no answer {SLOW_S:g} s after the end of speech")
        elif err := a.task.exception():
            self.breaker.fail(str(err) or type(err).__name__)
        else:
            self.breaker.ok()

    async def answer(self, primary: Attempt | None, events: list[Event]) -> tuple[str, str]:
        """Text and the name of the server it came from; `events` is the whole recording."""
        started = time.monotonic()
        pending = set()
        if primary:
            await asyncio.wait({primary.task}, timeout=TRIAL_HEDGE_S if self.breaker.failures else self.hedge)
            if primary.task.done() and not primary.task.exception():
                return primary.task.result(), "primary"
            if not primary.task.done():
                pending.add(primary.task)
        fallback = Attempt("fallback", self.fallback_uri, events)
        pending.add(fallback.task)
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for a in (primary, fallback):   # the primary wins a tie
                if a and a.task in done and not a.task.exception():
                    text = a.task.result()
                    return ("" if a is fallback and phantom(text, events) else text), a.name
            if fallback.task in done:
                _LOG.warning("fallback failed: %r", fallback.task.exception())
                if primary is None and not self.busy() and time.monotonic() - started < ANSWER_S:
                    primary = self.ask_primary(events)   # resting, but better than nothing
                    pending.add(primary.task)
        raise RuntimeError("both speech-to-text servers failed")


def phantom(text: str, events: list[Event]) -> bool:
    """True if `text` is what Whisper invents for silence and the recording does sound like silence."""
    if text.lower().strip(" .!?,") not in PHANTOMS:
        return False
    chunks = [AudioChunk.from_event(e) for e in events if AudioChunk.is_type(e.type)]
    if not chunks:
        return True
    c = chunks[0]
    pcm, n = b"".join(x.audio for x in chunks), int(c.rate * .03) * c.width * c.channels
    levels = sorted(audioop.rms(pcm[i:i + n], c.width) for i in range(0, len(pcm) - n + 1, n))
    if not levels:
        return True
    quiet, loud = levels[len(levels) // 5], levels[int(len(levels) * .95)]
    return loud < max(120, 3 * quiet)


class Handler(AsyncEventHandler):
    def __init__(self, info: Info, router: Router, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.info, self.router = info, router
        self.language = router.languages[0]
        self.events: list[Event] = []
        self.primary: Attempt | None = None

    def add(self, event: Event) -> None:
        self.events.append(event)
        if self.primary:
            self.primary.feed(event)

    async def handle_event(self, event: Event) -> bool:
        if Describe.is_type(event.type):
            await self.write_event(self.info.event())
        elif Transcribe.is_type(event.type):
            self.language = Transcribe.from_event(event).language or self.language
        elif AudioStart.is_type(event.type):
            r = self.router
            self.events = [Transcribe(language=self.language).event(), event]
            self.primary = None
            if r.breaker.resting():
                _LOG.debug("primary is resting")
            elif r.busy():
                _LOG.info("primary is busy with another command")
            else:
                self.primary = r.ask_primary(self.events)
        elif AudioChunk.is_type(event.type) and self.events:
            self.add(event)
        elif AudioStop.is_type(event.type) and self.events:
            self.add(event)
            t, primary, self.primary = time.monotonic(), self.primary, None
            try:
                text, who = await self.router.answer(primary, self.events)
                _LOG.info("%s answered in %.2f s", who, time.monotonic() - t)
                _LOG.debug("text: %r", text)
                await self.write_event(Transcript(text=text, language=self.language).event())
            except RuntimeError as err:
                _LOG.error("%s", err)
                await self.write_event(Error(text=str(err), code="stt-failed").event())
            return False
        return True

    async def disconnect(self) -> None:
        if self.primary:   # the client left mid-sentence: still end the recording at the primary
            self.primary.feed(AudioStop().event())
            self.primary = None


def announce(port: int) -> None:
    """Tell the Supervisor we exist, so HA offers the Wyoming integration automatically."""
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return
    body = {"service": "wyoming", "config": {"uri": f"tcp://{socket.gethostname()}:{port}"}}
    req = urllib.request.Request("http://supervisor/discovery", data=json.dumps(body).encode(), method="POST",
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=10).read()
        _LOG.info("announced to Supervisor discovery")
    except Exception as err:  # noqa: BLE001
        _LOG.warning("discovery announce failed: %s", err)


def make_info(languages: list[str]) -> Info:
    by = Attribution(name="amitt00r", url="https://github.com/amitt00r/ha-addons")
    return Info(asr=[AsrProgram(
        name="smart-stt", description="Primary speech to text with automatic fallback", attribution=by, installed=True,
        version=VERSION, models=[AsrModel(name="smart", description="Primary with fallback", attribution=by,
                                          installed=True, version=VERSION, languages=languages)])])


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--options", default="/data/options.json")
    ap.add_argument("--port", type=int, default=10240)
    a = ap.parse_args()
    with open(a.options) as f:
        opts = json.load(f)
    logging.basicConfig(level=logging.DEBUG if opts.get("debug") else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    router = Router(opts)
    _LOG.info("primary %s, fallback %s, languages %s", router.primary_uri, router.fallback_uri, router.languages)
    server = AsyncServer.from_uri(f"tcp://0.0.0.0:{a.port}")
    asyncio.get_running_loop().run_in_executor(None, announce, a.port)
    await server.run(partial(Handler, make_info(router.languages), router))


if __name__ == "__main__":
    asyncio.run(main())
