"""Interactive web control room for the Polyglot Relay cluster."""

from __future__ import annotations

import argparse
import contextlib
import hmac
import json
import logging
import os
import pathlib
import queue
import re
import socket
import tempfile
import threading
import time
import urllib.parse
from collections import Counter, OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import history as caption_history
import linguistics
import metrics
import tts
from common import service_health
from common import config
from common import netutil
from common.discovery import discover_worker
from common.protocol import ProtocolError, cluster_secret, decode_stream, encode, recv_one
from stt_service import DEMO_SENTENCES, TranscriptProducer, _load_whisper, gemini_first, transcribe_file
from translator_worker import _LIBRETRANSLATE_NEVER_SUPPORTS as PIVOT_SOURCES
from translator_worker import Translator

LOG = logging.getLogger("polyglot.ui")
STATIC_DIR = pathlib.Path(__file__).resolve().parent / "ui"
# Whisper model used to transcribe browser uploads/recordings - same default
# as stt_service.py's --model flag, overridable the same way (env var, since
# the dashboard has no CLI flags of its own for this).
WHISPER_MODEL = os.getenv("POLYGLOT_WHISPER_MODEL", "base")
MAX_AUDIO_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_LIVE_SLICE_BYTES = 2 * 1024 * 1024
# A browser's push connection (/api/events) is closed after this long and the browser reconnects by itself,
# carrying on from the last event it saw; a keep-alive comment goes out when nothing has happened for a while.
EVENTS_MAX_SECONDS = 300.0
EVENTS_KEEPALIVE_SECONDS = 15.0
# Connections that would otherwise hold a server thread for ever: a request whose headers or body stop arriving
# is dropped after this many seconds of silence, and there are ceilings on open connections and push streams.
HTTP_TIMEOUT_SECONDS = float(os.getenv("POLYGLOT_HTTP_TIMEOUT") or "30")
# Slices waiting for the transcriber. Deliberately small: in a live session a
# caption that arrives half a minute late is worse than a skipped slice.
LIVE_QUEUE_SLICES = 3
# How long a chunk may wait for its shared English rendering before workers
# are told to translate directly instead.
PIVOT_TIMEOUT_SECONDS = float(os.getenv("POLYGLOT_PIVOT_TIMEOUT") or "25")
# Slices transcribed at once. Gemini transcription is network-bound, so a few
# in parallel keeps up with a speaker where one at a time falls behind.
LIVE_WORKERS = max(1, min(6, int(os.getenv("POLYGLOT_LIVE_WORKERS") or "3")))
# Captions are released in speech order, so one stuck slice would stall all
# later ones; after this long it is skipped (a gap) and the rest flow on.
LIVE_MAX_HOLD_SECONDS = float(os.getenv("POLYGLOT_LIVE_MAX_HOLD_SECONDS") or "20")


def live_slicing_settings() -> dict[str, int]:
    """Limits the browser's pause-aware slicer works to (ui/live_slicer.js).
    An empty variable (how Compose passes an unset one) means the default."""
    def number(name: str, default: float, low: float, high: float) -> float:
        return max(low, min(high, float(os.getenv(name) or default)))

    min_seconds = number("POLYGLOT_LIVE_MIN_SLICE_SECONDS", 2, 1, 5)
    max_seconds = max(number("POLYGLOT_LIVE_MAX_SLICE_SECONDS", 8, 4, 15), min_seconds + 1)
    return {"min_ms": int(min_seconds * 1000), "max_ms": int(max_seconds * 1000),
            "pause_ms": int(number("POLYGLOT_LIVE_PAUSE_MS", 350, 150, 1000))}


def interim_enabled() -> bool:
    """Words while the speaker is still talking (POLYGLOT_INTERIM=1): the page sends the phrase so far every
    couple of seconds and the transcript is pushed to the room as an "interim" event. Off by default because
    each interim costs a transcription (a Gemini call for Burmese, Khmer, Lao and anything Gemini-first)."""
    return (os.getenv("POLYGLOT_INTERIM") or "0") == "1"


def access_token() -> str:
    """Shared secret that every POST must carry (header X-Access-Token). Empty
    leaves the dashboard open, as it always was; read per request so it can be set
    without a code change."""
    return os.getenv("POLYGLOT_ACCESS_TOKEN") or ""


def view_token() -> str:
    """Optional secret needed to *see* anything (POLYGLOT_VIEW_TOKEN). Open a link ending in ?token=...
    once and a cookie remembers it; the access token is accepted too, so whoever runs the room can also
    watch it. Empty leaves viewing open. /health is always open for the container health check."""
    return os.getenv("POLYGLOT_VIEW_TOKEN") or ""


def rate_limit_per_minute() -> int:
    """POSTs allowed per client address per minute; 0 disables the limit."""
    return max(0, int(os.getenv("POLYGLOT_RATE_LIMIT_PER_MINUTE") or "240"))


class RequestRateLimiter:
    """Sliding one-minute window per client address. Anyone who can reach an
    open dashboard can otherwise spend the owner's Gemini quota."""

    def __init__(self, window_seconds: float = 60.0) -> None:
        self.window_seconds = window_seconds
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def allow(self, client: str, limit: int) -> float:
        """0.0 when the request may proceed, else the seconds until it could."""
        if limit <= 0:
            return 0.0
        now = time.monotonic()
        with self._lock:
            hits = self._hits.setdefault(client, deque())
            while hits and now - hits[0] >= self.window_seconds:
                hits.popleft()
            if len(hits) >= limit:
                return max(0.1, self.window_seconds - (now - hits[0]))
            hits.append(now)
            if len(self._hits) > 4096:  # forget clients with nothing recent
                for key in [k for k, v in self._hits.items() if not v or now - v[-1] >= self.window_seconds]:
                    del self._hits[key]
            return 0.0


class LiveBacklogError(Exception):
    """The live transcriber is saturated; the caller should skip, not retry."""


# ---- rooms ----------------------------------------------------------------------------------------
# Each room is its own audience: its own captions, history, chunk table and live counters, sharing the one
# relay network. The room travels in the chunk id ("<room>~ui-..."), so captions coming back from the workers
# find their room without the brokers or workers knowing rooms exist. The default room keeps the plain
# "ui-..." ids so older clients, history and tests are unchanged.
DEFAULT_ROOM = "main"
ROOM_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
ROOM_SEPARATOR = "~"


def syntax_hold_seconds() -> float:
    """How long after a live slice was received it may wait for the one that continues it
    (POLYGLOT_SYNTAX_HOLD_SECONDS). The next slice is received at most one maximum slice length later (8 s by
    default), so the default is that plus two seconds; the clock starts when the audio arrived, not when its
    transcript came back, which depends on how busy the transcriber is."""
    default = live_slicing_settings()["max_ms"] / 1000 + 2
    return max(0.0, float(os.getenv("POLYGLOT_SYNTAX_HOLD_SECONDS") or default))


def syntax_max_merges() -> int:
    """How many slices may be joined into one caption (POLYGLOT_SYNTAX_MAX_MERGES); past it the text goes out as is."""
    return max(0, int(os.getenv("POLYGLOT_SYNTAX_MAX_MERGES") or "2"))


def max_connections() -> int:
    """Simultaneous connections the dashboard serves; past it a new one is closed at once."""
    return max(10, int(os.getenv("POLYGLOT_MAX_CONNECTIONS") or "400"))


def max_event_streams() -> int:
    """Simultaneous push streams (/api/events); past it a browser is told to retry a little later."""
    return max(1, int(os.getenv("POLYGLOT_MAX_EVENT_STREAMS") or "200"))


def allowed_origins() -> set[str]:
    """Extra browser origins allowed to make changes (POLYGLOT_ALLOWED_ORIGINS, comma-separated), for a reverse
    proxy that rewrites the Host header. The dashboard's own origin is always allowed."""
    return {o.strip().rstrip("/").lower() for o in (os.getenv("POLYGLOT_ALLOWED_ORIGINS") or "").split(",") if o.strip()}


def max_rooms() -> int:
    return max(1, int(os.getenv("POLYGLOT_MAX_ROOMS") or "20"))


def room_name(raw: str | None) -> str:
    """A valid room name, or ValueError. Empty means the default room."""
    name = (raw or DEFAULT_ROOM).strip().lower()
    if not ROOM_PATTERN.match(name):
        raise ValueError("A room name is 1-32 lowercase letters, digits or dashes, starting with a letter or digit")
    return name


def room_of_chunk(chunk_id: str | None) -> str:
    if chunk_id and ROOM_SEPARATOR in chunk_id:
        candidate = chunk_id.split(ROOM_SEPARATOR, 1)[0]
        if ROOM_PATTERN.match(candidate):
            return candidate
    return DEFAULT_ROOM


_STORE_FROM_ENV = object()


def _room_arg(room: str) -> dict[str, str]:
    """{"room": name} except for the default room, so calls for it keep their old shape."""
    return {} if room == DEFAULT_ROOM else {"room": room}


def _with_context(context: list[str] | None) -> dict[str, Any]:
    return {"context": context} if context else {}


class DashboardState:
    FEED_EVENTS = 500

    def __init__(self, room: str = DEFAULT_ROOM, store: Any = _STORE_FROM_ENV) -> None:
        self.room = room
        self.started_at = time.time()
        self.captions = {lang: deque(maxlen=50) for lang in config.TARGET_LANGUAGES}
        self.workers = {lang: {"connected": False, "worker_id": None} for lang in config.TARGET_LANGUAGES}
        self.activity: deque[dict[str, Any]] = deque(maxlen=40)
        self.pending = 0
        self.media = {"status": "idle", "chunks": 0}
        self.live = {"slices": 0, "chunks": 0, "dropped": 0, "unrecognized": 0, "late": 0,
                     "queued": 0, "last_slice_at": None}
        self.chunks: dict[str, dict] = {}
        self.sequence = 0
        # The original (pre-translation) text for a chunk, keyed by
        # chunk_id, recorded once at submission time so every language's
        # translated caption can also show what was actually said - a
        # bounded deque of the keys themselves drives eviction, since a
        # plain dict has no cheap way to expire its oldest entries.
        self.originals: dict[str, dict[str, str]] = {}
        self._originals_order: deque[str] = deque(maxlen=200)
        # Everything said and translated, kept far longer than the live feed (50 per language) so it
        # can be scrolled, filtered by time and exported. Bounded by count, and optionally by age.
        self.history: OrderedDict[str, dict] = OrderedDict()
        self._history_max = max(10, int(os.getenv("POLYGLOT_HISTORY_CHUNKS") or "2000"))
        self._history_max_age = max(0.0, float(os.getenv("POLYGLOT_HISTORY_MINUTES") or "0")) * 60
        self._lock = threading.RLock()
        # Pushed to browsers over /api/events: every change gets the next number, so a reconnecting browser
        # can ask for what it missed (Last-Event-ID) instead of reloading everything.
        self.feed: deque[tuple[int, str, Any]] = deque(maxlen=self.FEED_EVENTS)
        self.feed_seq = 0
        self.streams = 0                       # browsers on this room's push stream right now
        # Names (people, places, organisations) and key terms the speakers used, counted: glossary candidates.
        self.names: Counter[tuple[str, str]] = Counter()
        self.terms: Counter[str] = Counter()
        self._feed_changed = threading.Condition(self._lock)
        # Optional: keep the history on disk so a restart does not lose it (POLYGLOT_HISTORY_FILE, SQLite).
        if store is _STORE_FROM_ENV:
            history_file = os.getenv("POLYGLOT_HISTORY_FILE") or ""
            store = caption_history.open_history(history_file, LOG) if history_file else None
        self._store = store
        if self._store:
            self.history = self._store.load(self.room, self._history_max)
            self._trim_history(time.time())
            self.sequence = max((row.get("number") or 0 for row in self.history.values()), default=0)
            if self.history:
                LOG.info("Restored %d captions for room %s", len(self.history), self.room)

    def _persist(self, chunk_id: str) -> None:
        row = self.history.get(chunk_id)
        if self._store and row is not None:
            self._store.save(self.room, row)

    def publish(self, kind: str, data: Any) -> None:
        with self._feed_changed:
            self.feed_seq += 1
            self.feed.append((self.feed_seq, kind, data))
            self._feed_changed.notify_all()

    def events_after(self, after: int, timeout: float = 0.0) -> list[tuple[int, str, Any]]:
        """Events newer than `after`, waiting up to `timeout` seconds for one. If `after` is older than the
        feed remembers, a single "reload" event says to fetch everything again."""
        with self._feed_changed:
            if self.feed_seq <= after and timeout > 0:
                self._feed_changed.wait_for(lambda: self.feed_seq > after, timeout)
            if after < self.feed_seq and self.feed and self.feed[0][0] > after + 1:
                return [(self.feed_seq, "reload", {})]
            return [entry for entry in self.feed if entry[0] > after]

    def event(self, message: str, kind: str = "info") -> None:
        with self._lock:
            item = {"message": message, "kind": kind, "timestamp": time.time()}
            self.activity.appendleft(item)
            self.publish("activity", item)

    def record_original(self, chunk_id: str, text: str, source_lang: str | None) -> None:
        with self._lock:
            if chunk_id not in self.originals and len(self._originals_order) == self._originals_order.maxlen:
                expired = self._originals_order.popleft()
                self.originals.pop(expired, None)
                self.chunks.pop(expired, None)
            self.originals[chunk_id] = {"text": text, "source_lang": source_lang or "auto"}
            self._originals_order.append(chunk_id)
            self.sequence += 1
            now = time.time()
            row = self._history_row(chunk_id, now)
            row.update(number=self.sequence, text=text, source_lang=source_lang or "auto", created_at=now)
            self._trim_history(now)
            self._persist(chunk_id)
            self.chunks[chunk_id] = {"chunk_id": chunk_id, "number": self.sequence,
                "text": text, "source_lang": source_lang, "created_at": now,
                "targets": {lang: {"status": "source" if lang == source_lang else "awaiting_broker"}
                            for lang in config.TARGET_LANGUAGES}}
            self.publish("chunk", json.loads(json.dumps(row)))
            metrics.REGISTRY.inc("polyglot_chunks_total", room=self.room)

    def _history_row(self, chunk_id: str, created_at: float) -> dict:
        row = self.history.get(chunk_id)
        if row is None:
            row = {"chunk_id": chunk_id, "number": None, "created_at": created_at, "text": None,
                   "source_lang": None, "translations": {}}
            self.history[chunk_id] = row
        return row

    def _trim_history(self, now: float) -> None:
        while len(self.history) > self._history_max:
            self.history.popitem(last=False)
        if self._history_max_age:
            while self.history:
                oldest = next(iter(self.history.values()))
                if now - oldest["created_at"] <= self._history_max_age:
                    break
                self.history.popitem(last=False)

    def query_history(self, since: float | None = None, until: float | None = None,
                      langs: list[str] | None = None, query: str | None = None, limit: int = 200,
                      last_minutes: float | None = None) -> dict[str, Any]:
        """Chunks in a time window, oldest first, with only the requested languages' translations.
        When more than `limit` match, the newest `limit` are returned and truncated is true."""
        now = time.time()
        if last_minutes is not None:
            since = now - last_minutes * 60
        wanted = [code for code in (langs or config.TARGET_LANGUAGES) if code in config.LANGUAGES]
        needle = (query or "").strip().casefold()
        # With a database the whole stored history is searched, not only what memory still holds.
        stored = self._store.query(self.room, since, until) if self._store else None
        with self._lock:
            matching = []
            for row in (stored if stored is not None else self.history.values()):
                if (since is not None and row["created_at"] < since) or (until is not None and row["created_at"] > until):
                    continue
                shown = {code: dict(row["translations"][code]) for code in wanted if code in row["translations"]}
                if needle:
                    haystack = " ".join([row["text"] or "", *[t["text"] for t in shown.values()]]).casefold()
                    if needle not in haystack:
                        continue
                matching.append({**row, "translations": shown})
            matching.sort(key=lambda r: (r["created_at"], r["number"] or 0))
            total = len(matching)
            kept = matching[-limit:] if limit and total > limit else matching
            retained = self._store.count(self.room) if self._store else len(self.history)
            max_retained = self._store.max_rows if self._store else self._history_max
            return {"chunks": kept, "total": total, "returned": len(kept), "truncated": total > len(kept),
                    "retained": retained, "max_retained": max_retained, "server_time": now, "room": self.room}

    def add_caption(self, message: dict[str, Any]) -> None:
        lang = str(message["lang"])
        chunk_id = message.get("chunk_id")
        with self._lock:
            original = self.originals.get(chunk_id) if chunk_id else None
            if any(item["chunk_id"] == chunk_id for item in self.captions[lang]):
                return
            chunk = self.chunks.get(chunk_id)
            if chunk:
                chunk["targets"][lang] = {"status": "source" if lang == chunk["source_lang"] else "completed",
                                          "worker_id": message.get("worker_id")}
            if chunk_id:
                row = self._history_row(chunk_id, float(message.get("timestamp", time.time())))
                row["translations"][lang] = {"text": str(message.get("text", "")),
                                             "backend": message.get("translation_backend", "relay"),
                                             "worker_id": message.get("worker_id"),
                                             "timestamp": float(message.get("timestamp", time.time()))}
                self._trim_history(time.time())
                self._persist(chunk_id)
                self.publish("caption", {"lang": lang, "row": json.loads(json.dumps(row))})
                backend = str(message.get("translation_backend", "relay"))
                metrics.REGISTRY.inc("polyglot_captions_total", room=self.room, lang=lang, backend=backend)
                if row.get("number") and backend != "passthrough" and message.get("worker_id") != "source":
                    metrics.REGISTRY.observe("polyglot_caption_delay_seconds", max(0.0, time.time() - row["created_at"]), lang=lang)
            self.captions[lang].appendleft({
                "chunk_id": chunk_id,
                "text": str(message.get("text", "")),
                "timestamp": float(message.get("timestamp", time.time())),
                "worker_id": message.get("worker_id"),
                "translation_backend": message.get("translation_backend", "relay"),
                "original_text": original["text"] if original else None,
                "original_source_lang": original["source_lang"] if original else None,
                "number": chunk["number"] if chunk else None,
            })
        self.event(f"{lang.upper()} caption received", "caption")

    def worker_status(self, lang: str, connected: bool, worker_id: str | None = None) -> None:
        with self._lock:
            before = self.workers[lang]["connected"]
            self.workers[lang] = {"connected": connected, "worker_id": worker_id if connected else None}
            if before != connected:
                self.publish("workers", {lang: dict(self.workers[lang])})
        if before != connected:
            self.event(f"{lang.upper()} listener {'connected' if connected else 'reconnecting'}",
                       "success" if connected else "warning")

    def note_language(self, names: list[tuple[str, str]], terms: list[str]) -> None:
        with self._lock:
            self.names.update(names)
            self.terms.update(terms)
            for counter in (self.names, self.terms):
                if len(counter) > 400:                 # keep the commonest
                    for key, _ in counter.most_common()[300:]:
                        del counter[key]

    def entities_report(self, limit: int = 50) -> dict[str, Any]:
        with self._lock:
            return {"room": self.room,
                    "names": [{"text": text, "label": label, "count": count}
                              for (text, label), count in self.names.most_common(limit)],
                    "terms": [{"term": term, "count": count} for term, count in self.terms.most_common(limit)]}

    def reclaimable(self) -> bool:
        """Nothing would be lost by forgetting this room: no history, no captions on screen, no work in flight
        and nobody watching it. Read without the lock (the room lock is never taken under the rooms lock)."""
        return (not self.history and not any(self.captions.values()) and self.pending <= 0 and self.streams <= 0
                and self.media.get("status") != "transcribing" and self.room != DEFAULT_ROOM)

    def clear(self) -> None:
        with self._lock:
            for captions in self.captions.values():
                captions.clear()
            self.history.clear()
            self.names.clear()
            self.terms.clear()
            if self._store:
                self._store.wipe(self.room)
            self.publish("clear", {})
        self.event("Caption history cleared")

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "captions": {lang: list(items) for lang, items in self.captions.items()},
                "workers": {lang: dict(value) for lang, value in self.workers.items()},
                "activity": list(self.activity),
                "pending": self.pending,
                "media": dict(self.media),
                "live": dict(self.live),
                "chunks": json.loads(json.dumps(list(self.chunks.values()))),
                "uptime": int(time.time() - self.started_at),
            }


class DashboardRuntime:
    def __init__(self) -> None:
        history_file = os.getenv("POLYGLOT_HISTORY_FILE") or ""
        self.store = caption_history.open_history(history_file, LOG) if history_file else None
        self.rooms: dict[str, DashboardState] = {}
        self._rooms_lock = threading.Lock()
        self.state = self.room(DEFAULT_ROOM)
        for name in (self.store.rooms() if self.store else []):      # rooms with saved history come back too
            if ROOM_PATTERN.match(name) and len(self.rooms) < max_rooms():
                self.room(name)
        self.stop_event = threading.Event()
        self.outbox: queue.Queue[tuple[str, str | None]] = queue.Queue(maxsize=100)
        self.live_queue: queue.Queue[tuple[int, bytes, str]] = queue.Queue(maxsize=LIVE_QUEUE_SLICES)
        self._whisper_lock = threading.Lock()  # Whisper inference is CPU-bound: one at a time
        self._pivot_translator: Translator | None = None
        self._pivot_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="pivot")
        self._pivot_cluster_checked: tuple[float, bool] = (0.0, False)
        # Live ordering: slices get a sequence number on arrival and are
        # released to the pipeline strictly in that order, however the
        # parallel workers happen to finish. Always take _live_lock before
        # state._lock, never the reverse.
        self._live_lock = threading.Lock()
        self._live_seq = 0
        self._live_next = 0
        self._live_done: dict[int, list[tuple[str, str | None]]] = {}
        self._live_started: dict[int, float] = {}
        self._live_late: set[int] = set()
        self._live_rooms: dict[int, str] = {}      # which room each live slice belongs to
        self._live_received: dict[int, float] = {}  # when each slice was received (monotonic), for the syntax hold
        # A live slice that stopped mid-clause, waiting for the next one: room -> (text, language, give-up time,
        # slices already joined). Touched only under _live_lock.
        self._held: dict[str, tuple[str, str | None, float, int]] = {}
        self._interim_lock = threading.Lock()       # one interim transcription at a time; extras are skipped
        self.producer = TranscriptProducer()
        self._media_lock = threading.Lock()
        self._last_leader = None

    def room(self, name: str | None = None, create: bool = True) -> DashboardState:
        """The state of a room, created on first use (up to POLYGLOT_MAX_ROOMS). ValueError for a bad name."""
        name = room_name(name)
        with self._rooms_lock:
            state = self.rooms.get(name)
            if state is None:
                if not create:
                    raise ValueError(f"There is no room called {name!r}")
                if len(self.rooms) >= max_rooms():
                    # Only rooms with something in them count against the limit: merely looking at a room name
                    # creates it, so empty rooms nobody is watching give their place to a new one, oldest first.
                    spare = next((n for n, s in sorted(self.rooms.items(), key=lambda item: item[1].started_at)
                                  if s.reclaimable()), None)
                    if spare is None:
                        raise ValueError(f"The relay already has {max_rooms()} rooms; reuse one or raise POLYGLOT_MAX_ROOMS")
                    del self.rooms[spare]
                state = DashboardState(name, self.store)
                for lang, worker in (self.rooms[DEFAULT_ROOM].workers.items() if DEFAULT_ROOM in self.rooms else ()):
                    state.workers[lang] = dict(worker)
                self.rooms[name] = state
            return state

    def _room_or_main(self, name: str | None) -> DashboardState:
        try:
            return self.room(name)
        except ValueError:          # too many rooms: still show it rather than lose it
            return self.state

    def room_for_chunk(self, chunk_id: str | None) -> DashboardState:
        return self._room_or_main(room_of_chunk(chunk_id))

    def room_list(self) -> list[dict[str, Any]]:
        with self._rooms_lock:
            states = list(self.rooms.values())
        return [{"room": state.room, "captions": len(state.history), "created_at": state.started_at} for state in states]

    def start(self) -> None:
        for lang in config.TARGET_LANGUAGES:
            threading.Thread(target=self._watch_language, args=(lang,), name=f"watch-{lang}", daemon=True).start()
        threading.Thread(target=self._send_loop, name="caption-sender", daemon=True).start()
        self.start_live_workers()
        if os.getenv("POLYGLOT_PRELOAD_WHISPER", "1") != "0":
            threading.Thread(target=self._preload_whisper, name="whisper-preload", daemon=True).start()
        if linguistics.enabled():
            threading.Thread(target=linguistics.preload, name="syntax-preload", daemon=True).start()
        self.state.event("Dashboard connected to the relay network", "success")

    def _preload_whisper(self) -> None:
        """Load the Whisper model now, not during the first speaker's first slice
        (about 20s). Best effort: a missing install just means loading on demand."""
        try:
            _load_whisper(WHISPER_MODEL)
            LOG.info("Whisper model %s is ready", WHISPER_MODEL)
        except (Exception, SystemExit) as exc:
            LOG.info("Whisper not preloaded (%s)", exc)

    def submit(self, text: str, source_lang: str | None = None, room: str = DEFAULT_ROOM) -> None:
        state = self.room(room)
        cleaned = " ".join(text.strip().split())
        if not cleaned:
            raise ValueError("Caption text cannot be empty")
        if len(cleaned) > 2000:
            raise ValueError("Caption text must be 2,000 characters or fewer")
        if source_lang and source_lang != "auto" and source_lang not in config.LANGUAGES:
            raise ValueError(f"Unknown source language {source_lang!r}")
        with state._lock:
            active = sum(any(t["status"] not in ("source", "completed", "failed", "unavailable", "interrupted")
                             for t in c["targets"].values()) for c in state.chunks.values())
            if active + state.pending >= 100:
                raise ValueError("100 chunks are still processing. Wait for translations before submitting more.")
            state.pending += 1
        self.outbox.put((cleaned, source_lang) if state.room == DEFAULT_ROOM else (cleaned, source_lang, state.room))
        state.event("Caption queued for translation")

    def _transcribe_blob(self, data: bytes, source_lang: str | None, on_unrecognized=None):
        """Yield (text, effective source language) for each speech window of an
        audio-or-video blob, transcribed in this process. Callers validate
        arguments first. Whisper runs one job at a time (it is CPU-bound);
        Gemini-only languages (my/km/lo) are network-bound and run freely in
        parallel."""
        # A concrete source_lang (the dashboard's "Speaking in" dropdown,
        # anything but "auto") is passed to Whisper too, not just attached
        # as caption metadata - telling it the language up front skips its
        # own detection pass entirely, which is both faster and more
        # accurate than guessing, especially for languages Whisper is
        # weaker at recognizing unprompted.
        language_hint = source_lang if source_lang and source_lang != "auto" else None
        guard = contextlib.nullcontext() if gemini_first(language_hint) else self._whisper_lock
        with tempfile.NamedTemporaryFile(suffix=".media", delete=False) as tmp:
            tmp.write(data)
            tmp_path = pathlib.Path(tmp.name)
        try:
            with guard:
                for text, _pcm, detected_lang in transcribe_file(
                        tmp_path, WHISPER_MODEL, language=language_hint, on_unrecognized=on_unrecognized):
                    # Whisper's own per-file detection (only meaningful when
                    # the dropdown was left on "auto") beats staying tagged
                    # "auto" for the rest of the pipeline - it unlocks the
                    # matching worker's passthrough and every other worker's
                    # known-source Gemini prompt, instead of every worker
                    # guessing independently. An explicit dropdown pick always
                    # wins regardless, same as the language hint above.
                    effective = source_lang
                    if (not effective or effective == "auto") and detected_lang in config.LANGUAGES:
                        effective = detected_lang
                    yield text, effective
        finally:
            tmp_path.unlink(missing_ok=True)

    def submit_audio(self, data: bytes, source_lang: str | None = None, room: str = DEFAULT_ROOM) -> tuple[int, str | None]:
        """Transcribe an uploaded/recorded audio-or-video blob with Whisper,
        in-process, and queue each resulting chunk exactly like submit().
        Returns (chunk count, the language Whisper actually detected - only
        meaningful when source_lang was "auto"/unset, None otherwise) so the
        caller can show the user what was detected, not just how many
        captions came out of it.

        Transcription happens here rather than over the broker/worker wire
        protocol: audio_pcm_b64 (used by translator_worker.py's Gemini Live
        path) is raw 16kHz PCM, not an arbitrary compressed container, and
        broadcasting a multi-MB blob to every language worker just to get
        text out of it would be pure overhead. Only the transcribed text
        ever leaves this method.
        """
        if not data:
            raise ValueError("Uploaded audio/video is empty")
        if source_lang and source_lang != "auto" and source_lang not in config.LANGUAGES:
            raise ValueError("Select one of the nine supported source languages")
        state = self.room(room)
        gaps = 0

        def note_gap() -> None:
            nonlocal gaps
            gaps += 1

        try:
            count = 0
            detected_summary: str | None = None
            for text, effective_source_lang in self._transcribe_blob(data, source_lang, note_gap):
                if (detected_summary is None and (not source_lang or source_lang == "auto")
                        and effective_source_lang != source_lang):
                    detected_summary = effective_source_lang
                self.submit(text, effective_source_lang, **_room_arg(state.room))
                count += 1
                with state._lock:
                    state.media.update(chunks=count)
                state.event(f"Audio chunk {count} transcribed and queued", "success")
            if gaps:
                state.event(f"{gaps} audio window(s) could not be transcribed because Gemini was "
                                 "unavailable; those parts are missing", "warning")
            if not count:
                if gaps:
                    detail = service_health.observations().get(source_lang, {}).get("detail", "Gemini transcription unavailable; check service readiness and server logs.")
                    raise ValueError(detail)
                raise ValueError("No speech detected in the uploaded audio")
            return count, detected_summary
        except SystemExit as exc:
            raise ValueError(str(exc)) from exc
        except Exception as exc:
            raise ValueError(f"Could not transcribe upload: {exc}") from exc

    def start_audio(self, data: bytes, source_lang: str | None, room: str = DEFAULT_ROOM) -> None:
        if not data or source_lang not in config.LANGUAGES:
            raise ValueError("Select a source language and provide an audio/video file")
        state = self.room(room)
        if not self._media_lock.acquire(blocking=False):
            raise ValueError("An upload is already being transcribed; wait for it to finish")
        with state._lock:
            state.media = {"status": "transcribing", "chunks": 0, "source_lang": source_lang}
        def process():
            try:
                count, _ = self.submit_audio(data, source_lang, **_room_arg(state.room))
                with state._lock:
                    state.media.update(status="transcribed", chunks=count)
                state.event("Transcription finished; language pools continue processing", "success")
            except Exception as exc:
                with state._lock:
                    state.media.update(status="failed", error=str(exc))
                state.event(str(exc), "error")
            finally:
                self._media_lock.release()
        threading.Thread(target=process, name="upload-transcriber", daemon=True).start()

    def enqueue_live_slice(self, data: bytes, source_lang: str | None, room: str = DEFAULT_ROOM) -> int:
        """Accept one self-contained audio slice from a live browser session.

        Returns immediately (the browser must not wait on transcription). If
        every worker is busy and the queue is full the slice is rejected
        rather than queued without bound - see LIVE_QUEUE_SLICES.
        """
        if not data:
            raise ValueError("Live audio slice is empty")
        if source_lang not in config.LANGUAGES:
            raise ValueError("Select the spoken language before going live")
        state = self.room(room)
        with self._live_lock:
            try:
                self.live_queue.put_nowait((self._live_seq, data, source_lang))
            except queue.Full:
                with state._lock:
                    state.live["dropped"] += 1
                state.event("Live transcription is behind; a slice was skipped", "warning")
                raise LiveBacklogError("Transcriber is behind; slice skipped") from None
            self._live_rooms[self._live_seq] = state.room
            self._live_received[self._live_seq] = time.monotonic()
            self._live_seq += 1  # only consumed by slices that were actually queued
        with state._lock:
            state.live["queued"] = self.live_queue.qsize()
        return self.live_queue.qsize()

    def interim(self, data: bytes, source_lang: str | None, room: str = DEFAULT_ROOM) -> None:
        """Transcribe the phrase heard so far and push it to the room; never queued, never translated, never
        kept. Finished slices come first: while they wait, or another interim is running, this one is skipped."""
        if not interim_enabled():
            raise ValueError("Interim captions are switched off (POLYGLOT_INTERIM=1 turns them on)")
        if not data:
            raise ValueError("Interim audio is empty")
        if source_lang not in config.LANGUAGES:
            raise ValueError("Select the spoken language before going live")
        state = self.room(room)
        if not self.live_queue.empty() or not self._interim_lock.acquire(blocking=False):
            raise LiveBacklogError("Busy with finished speech; interim skipped")

        def run() -> None:
            try:
                pieces = [text for text, _lang in self._transcribe_blob(data, source_lang)]
                text = " ".join(pieces).strip()
                if text:
                    state.publish("interim", {"text": text, "lang": source_lang, "at": time.time()})
            except (Exception, SystemExit) as exc:
                LOG.info("Interim transcription failed: %s", exc)
            finally:
                self._interim_lock.release()
        threading.Thread(target=run, name="interim", daemon=True).start()

    def start_live_workers(self, count: int | None = None) -> None:
        for index in range(count or LIVE_WORKERS):
            threading.Thread(target=self._live_loop, name=f"live-transcriber-{index}", daemon=True).start()

    def _live_gap(self, source_lang=None) -> None:
        with self.state._lock:
            self.state.live["unrecognized"] += 1
        detail = service_health.observations().get(source_lang, {}).get("detail", "Gemini unavailable")
        self.state.event(f"A live slice could not be transcribed ({detail}); expect a gap", "warning")

    def _live_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                seq, data, source_lang = self.live_queue.get(timeout=0.5)
            except queue.Empty:
                with self._live_lock:  # lets a stuck slice time out even when nothing else is arriving
                    self._live_release()
                continue
            with self._live_lock:
                self._live_started[seq] = time.monotonic()
            with self.state._lock:
                self.state.live["queued"] = self.live_queue.qsize()
            results: list[tuple[str, str | None]] = []
            try:
                results = list(self._transcribe_blob(data, source_lang, lambda: self._live_gap(source_lang)))
            except (Exception, SystemExit) as exc:
                LOG.warning("Live slice failed: %s", exc)
                self.state.event(f"Live slice failed: {exc}", "error")
            finally:
                with self._live_lock:
                    self._live_finish(seq, results)
                self.live_queue.task_done()

    def _live_finish(self, seq: int, results: list[tuple[str, str | None]]) -> None:
        """Record a finished slice, then release whatever is now in order.
        Caller holds _live_lock."""
        self._live_started.pop(seq, None)
        if seq in self._live_late:
            self._live_late.discard(seq)  # already skipped as too slow; drop the stale result
        else:
            self._live_done[seq] = results
        self._live_release()

    def _after_hold(self, state: DashboardState, results: list[tuple[str, str | None]],
                    received: float | None = None) -> list[tuple[str, str | None]]:
        """What of a released slice goes on to translation now. A slice whose last words stop mid-clause ("we will
        meet at the") is held back and joined to the front of the room's next slice, because translating half a
        clause gives a wrong caption in every language. Nothing is held for long: see _flush_stale_holds.
        Caller holds _live_lock."""
        if not linguistics.enabled():
            return results
        held = self._held.pop(state.room, None)
        merges = 0
        out: list[tuple[str, str | None]] = []
        if held:
            text, lang, deadline, merges = held
            if not results:                                  # a silent slice: still waiting
                self._held[state.room] = held
                return results
            if results[0][1] == lang:
                results = [(f"{text} {results[0][0]}", lang)] + results[1:]
                merges += 1
                metrics.REGISTRY.inc("polyglot_syntax_holds_total", room=state.room, outcome="merged")
            else:                                            # the speaker changed language: send the old part alone
                out.append((text, lang))
                merges = 0
                metrics.REGISTRY.inc("polyglot_syntax_holds_total", room=state.room, outcome="flushed")
        if results and merges < syntax_max_merges():
            last_text, last_lang = results[-1]
            finished, why = linguistics.completeness(last_text, last_lang)
            if not finished:
                anchor = received if received is not None else time.monotonic()
                self._held[state.room] = (last_text, last_lang, anchor + syntax_hold_seconds(), merges)
                metrics.REGISTRY.inc("polyglot_syntax_holds_total", room=state.room, outcome="held")
                state.event(f"Waiting for the rest of the sentence ({why})")
                results = results[:-1]
        return out + results

    def forget_held(self, room: str) -> None:
        """Drop a fragment waiting for its continuation (when the room is cleared, it must not come back)."""
        with self._live_lock:
            self._held.pop(room, None)

    def _flush_stale_holds(self) -> None:
        """Send a held fragment as it is once its wait is over (the speaker really did stop there). Never while a
        later slice of the same room is still being transcribed: that may be the continuation. (A slice stuck for
        too long is skipped by _live_release, which ends that wait too.) Caller holds _live_lock."""
        now = time.monotonic()
        pending_rooms = set(self._live_rooms.values())
        for room, (text, lang, deadline, _) in list(self._held.items()):
            if now < deadline or room in pending_rooms:
                continue
            del self._held[room]
            state = self._room_or_main(room)
            metrics.REGISTRY.inc("polyglot_syntax_holds_total", room=state.room, outcome="flushed")
            try:
                self.submit(text, lang, **_room_arg(state.room))
            except ValueError as exc:
                state.event(f"Live caption not sent: {exc}", "warning")

    def _live_release(self) -> None:
        """Hand finished slices to the pipeline strictly in arrival order.
        Caller holds _live_lock."""
        self._flush_stale_holds()
        while True:
            head = self._live_next
            if head in self._live_done:
                self._live_next += 1
                state = self._room_or_main(self._live_rooms.pop(head, DEFAULT_ROOM))
                submitted = 0
                received = self._live_received.pop(head, None)
                for text, lang in self._after_hold(state, self._live_done.pop(head), received):
                    try:
                        self.submit(text, lang, **_room_arg(state.room))
                        submitted += 1
                    except ValueError as exc:
                        state.event(f"Live caption not sent: {exc}", "warning")
                with state._lock:
                    state.live["slices"] += 1
                    state.live["chunks"] += submitted
                    state.live["last_slice_at"] = time.time()
            elif (head in self._live_started and any(seq > head for seq in self._live_done)
                  and time.monotonic() - self._live_started[head] > LIVE_MAX_HOLD_SECONDS):
                # Later slices are waiting on this one and it has taken too
                # long: skip it (a gap) so live captions keep flowing.
                self._live_started.pop(head)
                self._live_received.pop(head, None)
                self._live_late.add(head)
                self._live_next += 1
                state = self._room_or_main(self._live_rooms.pop(head, DEFAULT_ROOM))
                with state._lock:
                    state.live["late"] += 1
                state.event("A live slice took too long and was skipped", "warning")
            else:
                return

    def retry_failed(self, chunk_id: str, room: str = DEFAULT_ROOM) -> list[str]:
        state = self.room(room)
        with state._lock:
            chunk = state.chunks.get(chunk_id)
            if not chunk:
                raise ValueError("Caption is no longer available in this room")
            targets = [lang for lang, value in chunk["targets"].items()
                       if value["status"] == "failed"]
            if not targets:
                raise ValueError("No failed translations to retry")
            try:
                self.outbox.put_nowait((chunk["text"], chunk["source_lang"], state.room,
                                       chunk_id, targets))
            except queue.Full:
                raise ValueError("Caption queue is full; retry later") from None
            now = time.time()
            for lang in targets:
                chunk["targets"][lang] = {"status": "retrying", "retry_requested_at": now}
            state.pending += 1
            return targets

    def run_demo(self, room: str = DEFAULT_ROOM) -> None:
        state = self.room(room)
        for sentence in DEMO_SENTENCES:
            self.submit(sentence, source_lang="en", **_room_arg(state.room))
        state.event("Four-caption demo queued", "success")

    def _send_loop(self) -> None:
        sequence = 0
        while not self.stop_event.is_set():
            try:
                text, source_lang, *rest = self.outbox.get(timeout=0.5)
            except queue.Empty:
                continue
            sequence += 1
            state = self._room_or_main(rest[0]) if rest else self.state
            try:
                if len(rest) > 1:
                    chunk_id, targets = rest[1:3]
                    self.producer.send(text, chunk_id, source_lang=source_lang, targets=targets)
                    continue
                chunk_id = f"ui-{int(time.time() * 1000)}-{sequence}"
                if state.room != DEFAULT_ROOM:
                    chunk_id = f"{state.room}{ROOM_SEPARATOR}{chunk_id}"
                state.record_original(chunk_id, text, source_lang)
                self._note_language(state, text, source_lang)
                if source_lang in config.LANGUAGES:
                    state.add_caption({"lang": source_lang, "chunk_id": chunk_id,
                        "text": text, "translation_backend": "passthrough", "worker_id": "source"})
                context = self._context_for(state, chunk_id)
                if self._pivot_applies(source_lang):
                    self._send_in_two_stages(text, chunk_id, source_lang, **_with_context(context))
                else:
                    self.producer.send(text, chunk_id, source_lang=source_lang, **_with_context(context))
                state.event("Caption sent to the leader broker", "success")
            except Exception as exc:
                LOG.exception("Caption submission failed")
                state.event(f"Caption failed: {exc}", "error")
                if len(rest) > 1:
                    with state._lock:
                        for lang in rest[2]:
                            state.chunks[rest[1]]["targets"][lang] = {"status": "failed", **service_health.classify(exc)}
            finally:
                with state._lock:
                    state.pending = max(0, state.pending - 1)
                self.outbox.task_done()

    def _note_language(self, state: DashboardState, text: str, lang: str | None) -> None:
        """Count the names and key terms in what was said; a parser problem never stops a caption."""
        if not linguistics.enabled() or lang not in linguistics.SPACED:
            return
        try:
            analysis = linguistics.analyse(text, lang)
            found = {(e.text.strip(), e.label) for e in linguistics.names(analysis) if e.text.strip()}
            state.note_language(sorted(found), linguistics.keywords(analysis))
        except Exception as exc:
            LOG.warning("Syntactic analysis failed: %s", exc)

    def _context_for(self, state: DashboardState, chunk_id: str) -> list[str] | None:
        """The sentences said just before this one in the same room, oldest first, so the translator can keep
        names, pronouns and tense consistent. POLYGLOT_CONTEXT_SENTENCES (default 2, 0 = off)."""
        keep = max(0, int(os.getenv("POLYGLOT_CONTEXT_SENTENCES") or "2"))
        if not keep:
            return None
        with state._lock:
            earlier = [row["text"] for cid, row in state.history.items() if cid != chunk_id and row.get("text")]
        return earlier[-keep:] or None

    def _cluster_is_real(self) -> bool:
        """True when the English pool runs a real backend, not --mock. Cached
        briefly: it is only a TCP round trip, but it sits on the send path."""
        checked_at, value = self._pivot_cluster_checked
        if time.monotonic() - checked_at < 10:
            return value
        value = False
        for broker in self.broker_status():
            if broker["online"] and broker["leader"]:
                value = any(m.get("lang") == "en" and m.get("mode") != "mock"
                            for m in broker.get("members", []))
        self._pivot_cluster_checked = (time.monotonic(), value)
        return value

    def _pivot_applies(self, source_lang: str | None) -> bool:
        if source_lang not in PIVOT_SOURCES or os.getenv("POLYGLOT_PIVOT", "1") == "0":
            return False
        if os.getenv("TRANSLATION_BACKEND") == "gemini":
            # Every worker translates straight from the original with Gemini, so a
            # shared English rendering would only add a call and a wait.
            return False
        try:
            return self._cluster_is_real()
        except Exception:  # an unreachable broker must not break sending
            return False

    def _send_in_two_stages(self, text: str, chunk_id: str, source_lang: str, context: list[str] | None = None) -> None:
        """Send a Burmese/Khmer/Lao caption without making anyone wait for the pivot.

        LibreTranslate cannot read these languages, so every worker used to
        make its own Gemini call (8 per chunk, all on one quota). Stage 1
        goes out at once to the languages that need Gemini regardless
        (my/km/lo); meanwhile ONE call translates the text to English. Stage 2
        then sends English plus the five LibreTranslate languages with that
        rendering attached, so they cost no Gemini call at all. If the pivot
        fails or is slow, stage 2 goes out without it and workers translate
        directly, exactly as before."""
        gemini_only = sorted(PIVOT_SOURCES)
        covered = [lang for lang in config.TARGET_LANGUAGES if lang not in PIVOT_SOURCES]
        self.producer.send(text, chunk_id, source_lang=source_lang, targets=gemini_only, **_with_context(context))
        state = self.room_for_chunk(chunk_id)

        def finish() -> None:
            try:
                pivot = self._pivot_to_english(text, source_lang)
                self.producer.send(text, chunk_id, source_lang=source_lang, pivot_en=pivot, targets=covered, **_with_context(context))
            except Exception as exc:
                LOG.exception("Second stage of a chunk failed")
                state.event(f"Caption partly failed: {exc}", "error")

        threading.Thread(target=finish, name="pivot-stage-two", daemon=True).start()

    def _pivot_to_english(self, text: str, source_lang: str | None) -> str | None:
        """One shared English rendering of a caption, or None when the call
        fails or exceeds PIVOT_TIMEOUT_SECONDS (workers then translate directly)."""
        try:
            def translate() -> str | None:
                if self._pivot_translator is None:
                    self._pivot_translator = Translator("en")
                english, _backend = self._pivot_translator.translate(text, source_lang=source_lang)
                return english.strip() or None

            return self._pivot_pool.submit(translate).result(timeout=PIVOT_TIMEOUT_SECONDS)
        except Exception as exc:
            LOG.warning("English pivot unavailable (%s: %s); workers will translate directly", type(exc).__name__, exc)
            self.state.event("English pivot unavailable; translating directly", "warning")
            return None

    def _watch_language(self, lang: str) -> None:
        while not self.stop_event.is_set():
            endpoint = discover_worker(lang)
            if not endpoint:
                self._worker_status(lang, False)
                self.stop_event.wait(config.RECONNECT_DELAY)
                continue
            try:
                with netutil.connect(endpoint["host"], endpoint["port"], config.CONNECT_TIMEOUT) as sock:
                    sock.settimeout(None)
                    if cluster_secret():          # a worker with a cluster secret wants proof first
                        sock.sendall(encode({"type": "subscribe", "lang": lang, "sender_id": "dashboard"}))
                    self._worker_status(lang, True, str(endpoint["worker_id"]))
                    for message in decode_stream(sock):
                        if message["type"] == "translated_chunk":
                            self.room_for_chunk(message.get("chunk_id")).add_caption(message)
            except (OSError, ConnectionError, ProtocolError) as exc:
                LOG.debug("%s listener reconnecting: %s", lang, exc)
            self._worker_status(lang, False)
            self.stop_event.wait(config.RECONNECT_DELAY)

    def _worker_status(self, lang: str, connected: bool, worker_id: str | None = None) -> None:
        with self._rooms_lock:
            states = list(self.rooms.values())
        for state in states:
            state.worker_status(lang, connected, worker_id)

    def broker_status(self) -> list[dict[str, Any]]:
        statuses = []
        for broker in config.BROKERS:
            status = {"id": broker["id"], "online": False, "leader": False}
            try:
                with netutil.connect(broker["host"], broker["port"], config.CONNECT_TIMEOUT) as sock:
                    sock.settimeout(config.CONNECT_TIMEOUT)
                    sock.sendall(encode({"type": "heartbeat", "sender_id": "dashboard", "role": "broker"}))
                    response = recv_one(sock)
                    status.update(online=True, leader=bool(response.get("is_leader")),
                                  leader_id=response.get("leader_id"), members=response.get("members", []),
                                  jobs=response.get("jobs", []))
            except (OSError, ConnectionError, ProtocolError):
                pass
            statuses.append(status)
        return statuses

    def status(self, room: str = DEFAULT_ROOM) -> dict:
        state = self.room(room)
        brokers = self.broker_status()
        leader = next((b for b in brokers if b["online"] and b["leader"]), None)
        with self._rooms_lock:
            states = list(self.rooms.values())
        changed = bool(leader and self._last_leader is not None and leader["id"] != self._last_leader)
        if leader:
            self._last_leader = leader["id"]
        for each in states:
            with each._lock:
                if changed:
                    for chunk in each.chunks.values():
                        for target in chunk["targets"].values():
                            if target["status"] not in ("completed", "source", "failed", "unavailable"):
                                target.update(status="interrupted", detail="Leader changed; resubmit this text if no result arrives")
                    each.event(f"Leader changed to broker {leader['id']}; check interrupted chunks", "warning")
                for job in (leader or {}).get("jobs", []):
                    chunk = each.chunks.get(job["chunk_id"])
                    if chunk and job["lang"] in chunk["targets"]:
                        current = chunk["targets"][job["lang"]]
                        if current["status"] not in ("completed", "source") and job.get("updated_at", 0) >= current.get("retry_requested_at", 0):
                            chunk["targets"][job["lang"]] = dict(job)
        snapshot = state.snapshot()
        snapshot["ai_readiness"] = {"transcription": {}, "translation": {}}
        observed = service_health.observations()
        for lang in config.TARGET_LANGUAGES:
            key = os.getenv(f"GEMINI_API_KEY_{lang.upper()}") or os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
            speech = observed.get(lang, {"status": "untested", "detail": "No recent Gemini transcription request."})
            if not key:
                speech = {"status": "blocked", **service_health.classify(RuntimeError("No Gemini API key"))}
            elif time.time() - speech.get("checked_at", time.time()) > 300:
                speech = {**speech, "status": "stale"}
            snapshot["ai_readiness"]["transcription"][lang] = {**speech, "whisper_fallback": lang not in PIVOT_SOURCES}
            jobs = [j for j in (leader or {}).get("jobs", []) if j["lang"] == lang and j["status"] in ("completed", "failed")]
            latest = max(jobs, key=lambda j: j.get("updated_at", 0), default=None)
            result = {"status": "untested", "detail": "No recent translation result."}
            if latest:
                result = {"status": "available" if latest["status"] == "completed" else "blocked",
                          "detail": "Last translation succeeded." if latest["status"] == "completed" else latest.get("detail", "Translation failed."),
                          "checked_at": latest.get("updated_at", 0)}
                if time.time() - result["checked_at"] > 300:
                    result["status"] = "stale"
            snapshot["ai_readiness"]["translation"][lang] = result
        snapshot["room"] = state.room
        snapshot["brokers"] = brokers
        snapshot["settings"] = {"tier": os.getenv("GEMINI_TIER", "free"),
            "chunk_seconds": float(os.getenv("POLYGLOT_FILE_CHUNK_SECONDS", "15")),
            "live_slicing": live_slicing_settings(),
            "interim": interim_enabled(),
            "rpm": int(os.getenv("GEMINI_RATE_LIMIT_PER_MINUTE", "5"))}
        return snapshot

    def metrics_lines(self, open_streams: int = 0) -> list[str]:
        """Everything Prometheus scrapes: the dashboard's own counters and caption delays, the brokers' state
        and the leader's job counters, each worker's translations and cache hits, rooms, streams and speech."""
        lines = metrics.REGISTRY.render()
        brokers = self.broker_status()
        metrics.gauge(lines, "polyglot_broker_up", "1 when the broker answers", [({"broker": str(b["id"])}, 1 if b["online"] else 0) for b in brokers])
        metrics.gauge(lines, "polyglot_broker_is_leader", "1 for the broker that currently leads",
                      [({"broker": str(b["id"])}, 1 if b["online"] and b["leader"] else 0) for b in brokers])
        leader = next((b for b in brokers if b["online"] and b["leader"]), None)
        metrics.gauge(lines, "polyglot_leader_count", "How many brokers claim to lead (should be 1)",
                      [({}, sum(1 for b in brokers if b["online"] and b["leader"]))])
        members = (leader or {}).get("members", [])
        workers: dict[str, int] = {}
        queues: dict[str, int] = {}
        for member in members:
            workers[member["lang"]] = workers.get(member["lang"], 0) + 1
            queues[member["lang"]] = queues.get(member["lang"], 0) + int(member.get("queue", 0))
        metrics.gauge(lines, "polyglot_workers", "Connected translation workers per language",
                      [({"lang": lang}, workers.get(lang, 0)) for lang in config.TARGET_LANGUAGES])
        metrics.gauge(lines, "polyglot_queue_depth", "Jobs handed to a language's workers and not yet finished",
                      [({"lang": lang}, queues.get(lang, 0)) for lang in config.TARGET_LANGUAGES])
        waiting = (leader or {}).get("waiting", {})
        metrics.gauge(lines, "polyglot_waiting_jobs", "Jobs held because the language has no worker",
                      [({"lang": lang}, int(waiting.get(lang, 0))) for lang in config.TARGET_LANGUAGES])
        if leader:
            metrics.counter_family(lines, "polyglot_jobs_total", "Job outcomes counted by the leader broker since it started",
                                   [({"broker": str(leader["id"]), "lang": c["lang"], "outcome": c["outcome"]}, c["value"])
                                    for c in leader.get("counters", [])])
            stats = [(m, m.get("stats") or {}) for m in members]
            metrics.counter_family(lines, "polyglot_worker_translations_total", "Translations finished by each worker",
                                   [({"worker": m["worker_id"], "lang": m["lang"]}, s.get("translated", 0)) for m, s in stats])
            metrics.counter_family(lines, "polyglot_worker_failures_total", "Translations that failed on each worker",
                                   [({"worker": m["worker_id"], "lang": m["lang"]}, s.get("failed", 0)) for m, s in stats])
            metrics.counter_family(lines, "polyglot_translation_cache_hits_total", "Translations answered from a worker's cache",
                                   [({"worker": m["worker_id"], "lang": m["lang"]}, s.get("cache_hits", 0)) for m, s in stats])
        with self._rooms_lock:
            rooms = len(self.rooms)
        metrics.gauge(lines, "polyglot_rooms", "Rooms on this dashboard", [({}, rooms)])
        metrics.gauge(lines, "polyglot_event_streams", "Browsers connected to the push stream", [({}, open_streams)])
        quota = tts.SYNTHESIZER.quota_report()
        metrics.gauge(lines, "polyglot_speech_calls_today", "Gemini speech calls made today, per model",
                      [({"model": m["model"]}, m["used"]) for m in quota["models"]])
        if quota["left"] is not None:
            metrics.gauge(lines, "polyglot_speech_quota_left", "Relay-voice clips left today", [({}, quota["left"])])
        return lines

    def stop(self) -> None:
        self.stop_event.set()
        self.producer.close()


class DashboardHandler(BaseHTTPRequestHandler):
    runtime: DashboardRuntime
    # Socket timeout for every read and write: a client that stops sending its headers or body (a
    # "slowloris") loses its connection after this long instead of holding a thread for ever.
    timeout = HTTP_TIMEOUT_SECONDS
    limiter = RequestRateLimiter()
    open_streams = 0
    _streams_lock = threading.Lock()

    def _metrics(self) -> None:
        payload = ("\n".join(self.runtime.metrics_lines(DashboardHandler.open_streams)) + "\n").encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def _json(self, data: Any, status: HTTPStatus = HTTPStatus.OK) -> None:
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self._remember_viewer(getattr(self, "_cookie_to_set", None))
        self.end_headers()
        self.wfile.write(payload)

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length < 0:
            raise ValueError("Invalid Content-Length")     # rfile.read(-1) would read until the client stops
        if length > 10_000:
            self._discard_body()
            raise ValueError("Request is too large")
        body = json.loads(self.rfile.read(length) or b"{}")
        if not isinstance(body, dict):
            raise ValueError("The request body must be a JSON object")
        return body

    def _discard_body(self, limit: int = 1_000_000) -> None:
        """Read (and drop) up to `limit` bytes of the request body before refusing it.
        Replying and closing while the client is still sending can reset the connection
        before it ever sees the status line."""
        try:
            remaining = min(int(self.headers.get("Content-Length", "0")), limit)
        except ValueError:
            return
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 65536))
            if not chunk:
                return
            remaining -= len(chunk)

    def _raw_body(self, max_bytes: int) -> bytes:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            raise ValueError("Request body is empty")
        if length > max_bytes:
            raise ValueError(f"Upload too large (max {max_bytes // (1024 * 1024)}MB)")
        return self.rfile.read(length)

    @staticmethod
    def _history_arguments(query_string: str) -> dict[str, Any]:
        """Validate ?since&until&last_minutes&langs&q&limit; ValueError becomes a 400."""
        params = urllib.parse.parse_qs(query_string)

        def number(name: str) -> float | None:
            raw = (params.get(name) or [""])[0].strip()
            if not raw:
                return None
            try:
                value = float(raw)
            except ValueError:
                raise ValueError(f"{name} must be a number") from None
            if value != value or value in (float("inf"), float("-inf")):
                raise ValueError(f"{name} must be a finite number")
            return value

        langs = [code for code in ((params.get("langs") or [""])[0].split(",")) if code]
        for code in langs:
            if code not in config.LANGUAGES:
                raise ValueError(f"Unknown language {code!r}")
        last_minutes = number("last_minutes")
        if last_minutes is not None and last_minutes <= 0:
            raise ValueError("last_minutes must be greater than 0")
        query = (params.get("q") or [""])[0]
        if len(query) > 200:
            raise ValueError("Search text must be 200 characters or fewer")
        limit = number("limit")
        return {"since": number("since"), "until": number("until"), "last_minutes": last_minutes,
                "langs": langs or None, "query": query or None,
                "limit": 200 if limit is None else max(1, min(1000, int(limit)))}

    def _history(self, query_string: str, export: bool) -> None:
        try:
            arguments = self._history_arguments(query_string)
            params = urllib.parse.parse_qs(query_string)
            state = self._room_state()
            if not export:
                return self._json(state.query_history(**arguments))
            kind = (params.get("format") or ["txt"])[0]
            if kind not in caption_history.FORMATS:
                raise ValueError("format must be txt, csv, json or srt")
            arguments["limit"] = state._store.max_rows if state._store else state._history_max
            rows = state.query_history(**arguments)["chunks"]
            langs = arguments["langs"] or list(config.TARGET_LANGUAGES)
            if not rows:
                return self._json({"error": "No captions in that time range"}, HTTPStatus.NOT_FOUND)
            if kind == "srt":
                lang = (params.get("lang") or [langs[0]])[0]
                if lang not in config.LANGUAGES:
                    raise ValueError(f"Unknown language {lang!r}")
                body = caption_history.to_srt(rows, lang)
                if not body:
                    return self._json({"error": f"No {lang.upper()} captions in that time range"}, HTTPStatus.NOT_FOUND)
            elif kind == "txt":
                body = caption_history.to_txt(rows, langs)
            elif kind == "csv":
                body = "\ufeff" + caption_history.to_csv(rows, langs)   # BOM so Excel reads Burmese/Thai/Khmer
            else:
                body = caption_history.to_json(rows, langs)
        except ValueError as exc:
            return self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
        content_type, extension = caption_history.FORMATS[kind]
        payload = body.encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Content-Disposition", f'attachment; filename="polyglot-captions-{time.strftime("%Y%m%d-%H%M%S")}.{extension}"')
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    VIEW_COOKIE = "polyglot_view"

    def _supplied_view_credential(self) -> tuple[str, bool]:
        """(token the request carries, whether it arrived in the address - which earns a cookie)."""
        header = self.headers.get("X-View-Token") or self.headers.get("X-Access-Token")
        bearer = self.headers.get("Authorization") or ""
        if not header and bearer.lower().startswith("bearer "):
            header = bearer[7:].strip()            # how Prometheus sends a token
        if header:
            return header, False
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        if query.get("token"):
            return query["token"][0], True
        for part in (self.headers.get("Cookie") or "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == self.VIEW_COOKIE:
                return urllib.parse.unquote(value), False
        return "", False

    def _may_view(self) -> tuple[bool, str | None]:
        """Whether this request may read. Second value: a token to remember in a cookie, when the address carried it."""
        required = view_token()
        if not required:
            return True, None
        supplied, from_address = self._supplied_view_credential()
        accepted = [t for t in (required, access_token()) if t]
        if supplied and any(hmac.compare_digest(supplied.encode("utf-8"), t.encode("utf-8")) for t in accepted):
            return True, supplied if from_address else None
        return False, None

    def _refuse_viewer(self) -> None:
        wants_page = not urllib.parse.urlsplit(self.path).path.startswith("/api/")
        if wants_page:
            payload = ("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
                       "<title>Polyglot Relay</title><body style='font:16px system-ui;max-width:32em;margin:15vh auto;padding:0 16px'>"
                       "<h1>This room is private</h1><p>Open the link you were given - it ends in <code>?token=...</code>.</p>"
                       ).encode("utf-8")
            self.send_response(HTTPStatus.UNAUTHORIZED)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        else:
            self._json({"error": "A viewing token is required"}, HTTPStatus.UNAUTHORIZED)

    def _remember_viewer(self, token: str | None) -> None:
        if token:
            self.send_header("Set-Cookie", f"{self.VIEW_COOKIE}={urllib.parse.quote(token, safe='')}; Path=/; HttpOnly; SameSite=Lax")

    def _room_name(self) -> str:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        return room_name((query.get("room") or [""])[0])

    def _room_kwargs(self) -> dict[str, str]:
        """{"room": name} for any room but the default one, so calls for the default room stay as they were."""
        name = self._room_name()
        return {} if name == DEFAULT_ROOM else {"room": name}

    def _room_state(self) -> DashboardState:
        return self.runtime.room(self._room_name())

    def _events(self, state: DashboardState) -> None:
        """Server-Sent Events: every caption, new chunk, activity line and worker change of one room, as it
        happens. Browsers reconnect by themselves and send Last-Event-ID to carry on where they stopped."""
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        resume = self.headers.get("Last-Event-ID") or (query.get("after") or [""])[0]
        try:
            last = int(resume) if resume else state.feed_seq
        except ValueError:
            last = state.feed_seq
        self.close_connection = True
        server = self.server if isinstance(self.server, DashboardServer) else None   # the ceiling is per server
        with DashboardHandler._streams_lock:
            full = (server.event_streams if server else DashboardHandler.open_streams) >= max_event_streams()
            if not full:
                DashboardHandler.open_streams += 1
                state.streams += 1
                if server:
                    server.event_streams += 1
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")          # tell a reverse proxy not to hold events back
        self._remember_viewer(getattr(self, "_cookie_to_set", None))
        self.end_headers()
        if full:
            # Too many streams already. A 200 that ends at once (not a 503, after which EventSource gives up
            # for good) makes the browser try again after the retry delay; the page polls meanwhile.
            with contextlib.suppress(OSError):
                self.wfile.write(b"retry: 15000\nevent: busy\ndata: {}\n\n")
            return
        deadline = time.monotonic() + EVENTS_MAX_SECONDS
        try:
            self.wfile.write(f"retry: 2000\nevent: hello\ndata: {json.dumps({'room': state.room, 'seq': last})}\n\n".encode("utf-8"))
            self.wfile.flush()
            while not self.runtime.stop_event.is_set() and time.monotonic() < deadline:
                events = state.events_after(last, timeout=EVENTS_KEEPALIVE_SECONDS)
                if not events:
                    self.wfile.write(b": keep-alive\n\n")
                for seq, kind, data in events:
                    payload = json.dumps(data, ensure_ascii=False)
                    self.wfile.write(f"id: {seq}\nevent: {kind}\ndata: {payload}\n\n".encode("utf-8"))
                    last = seq
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return                                            # the browser went away
        finally:
            with DashboardHandler._streams_lock:
                DashboardHandler.open_streams -= 1
                state.streams -= 1
                if server:
                    server.event_streams -= 1

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/health":
            return self._json({"status": "ok"})
        allowed, remember = self._may_view()
        if not allowed:
            return self._refuse_viewer()
        self._cookie_to_set = remember
        if parsed.path.startswith("/api/") and parsed.path not in ("/api/languages",):
            try:
                self._room_name()
            except ValueError as exc:
                return self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
        if parsed.path == "/metrics":
            return self._metrics()
        if parsed.path == "/api/tts/info":
            return self._json({"voices": list(tts.VOICES), "quota": tts.SYNTHESIZER.quota_report(),
                               "warn_when_left": tts.WARN_WHEN_LEFT})
        if parsed.path == "/api/rooms":
            return self._json({"rooms": self.runtime.room_list(), "max_rooms": max_rooms()})
        if parsed.path == "/api/syntax":
            return self._json(linguistics.describe())
        if parsed.path == "/api/entities":
            try:
                return self._json(self._room_state().entities_report())
            except ValueError as exc:
                return self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
        if parsed.path == "/api/events":
            try:
                return self._events(self._room_state())
            except ValueError as exc:
                return self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
        if parsed.path == "/api/history":
            return self._history(parsed.query, export=False)
        if parsed.path == "/api/export":
            return self._history(parsed.query, export=True)
        if parsed.path == "/api/status":
            try:
                return self._json(self.runtime.status(**self._room_kwargs()))
            except ValueError as exc:
                return self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
        if parsed.path == "/api/captions":
            try:
                return self._json(self._room_state().snapshot()["captions"])
            except ValueError as exc:
                return self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
        if parsed.path == "/api/languages":
            languages = [{"code": code, **meta} for code, meta in config.LANGUAGES.items()]
            return self._json({"languages": languages})
        route = "/index.html" if parsed.path == "/" else parsed.path
        if route in ("/listen", "/listen/"):
            route = "/listen.html"
        elif route.startswith("/listen/"):
            if route[len("/listen/"):] not in config.TARGET_LANGUAGES:
                return self.send_error(HTTPStatus.NOT_FOUND)
            route = "/listen.html"
        files = {"/index.html": ("index.html", "text/html; charset=utf-8"),
                 "/listen.html": ("listen.html", "text/html; charset=utf-8"),
                 "/app.css": ("app.css", "text/css; charset=utf-8"),
                 "/live_slicer.js": ("live_slicer.js", "text/javascript; charset=utf-8"),
                 "/speech.js": ("speech.js", "text/javascript; charset=utf-8"),
                 "/listen.js": ("listen.js", "text/javascript; charset=utf-8"),
                 "/app.js": ("app.js", "text/javascript; charset=utf-8"),
                 "/layout.js": ("layout.js", "text/javascript; charset=utf-8")}
        if route not in files:
            return self.send_error(HTTPStatus.NOT_FOUND)
        filename, content_type = files[route]
        payload = (STATIC_DIR / filename).read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self._remember_viewer(remember)
        self.end_headers()
        self.wfile.write(payload)

    def _authorized(self) -> bool:
        token = access_token()
        if not token:
            # Only a viewing token is set: whoever may watch may also drive the room.
            return self._may_view()[0]
        supplied = self.headers.get("X-Access-Token", "")
        return hmac.compare_digest(supplied.encode("utf-8"), token.encode("utf-8"))

    def _may_speak(self) -> bool:
        """POST /api/tts spends the Gemini key, so when any token is set it needs one: the access token
        (the operator) or the viewing token (a listener). It is open only when neither is set."""
        if not access_token() and not view_token():
            return True
        if self.headers.get("X-Access-Token") and self._authorized():
            return True
        return bool(view_token()) and self._may_view()[0]

    def _same_site(self) -> bool:
        """Refuse changes another website makes from a visitor's browser (CSRF). Browsers send Origin with
        every POST, so it must be this dashboard's own address (or one in POLYGLOT_ALLOWED_ORIGINS); with no
        token set that is all that keeps a page elsewhere from posting captions or clearing a room. A request
        without Origin is not from a web page (curl, the smoke test, the tests) and is let through to the
        token check as before."""
        origin = (self.headers.get("Origin") or "").strip().rstrip("/").lower()
        if not origin:
            return self.headers.get("Sec-Fetch-Site", "").lower() not in ("cross-site", "same-site")
        host = (self.headers.get("Host") or "").strip().lower()
        if host and origin in (f"http://{host}", f"https://{host}"):
            return True
        return origin in allowed_origins()

    def do_POST(self) -> None:  # noqa: N802
        self._cookie_to_set = None
        speak = urllib.parse.urlsplit(self.path).path == "/api/tts"
        if not self._same_site():
            self._discard_body()
            return self._json({"error": "Changes must come from the dashboard's own page"}, HTTPStatus.FORBIDDEN)
        if not (self._may_speak() if speak else self._authorized()):
            self._discard_body()
            return self._json({"error": "Access token required"}, HTTPStatus.UNAUTHORIZED)
        wait = self.limiter.allow(self.client_address[0], rate_limit_per_minute())
        if wait:
            self._discard_body()
            payload = json.dumps({"error": "Too many requests; slow down"}).encode("utf-8")
            self.send_response(HTTPStatus.TOO_MANY_REQUESTS)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Retry-After", str(int(wait) + 1))
            self.end_headers()
            self.wfile.write(payload)
            return
        try:
            if speak:
                return self._speak()
            path = urllib.parse.urlsplit(self.path).path
            room = self._room_kwargs()
            if path == "/api/captions/retry":
                body = self._body()
                targets = self.runtime.retry_failed(str(body.get("chunk_id", "")), **room)
                return self._json({"accepted": True, "targets": targets}, HTTPStatus.ACCEPTED)
            if path == "/api/captions":
                body = self._body()
                self.runtime.submit(str(body.get("text", "")), body.get("source_lang") or None, **room)
                return self._json({"accepted": True}, HTTPStatus.ACCEPTED)
            if self.path.startswith("/api/captions/audio"):
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                source_lang = (query.get("source_lang", [None])[0]) or None
                data = self._raw_body(MAX_AUDIO_UPLOAD_BYTES)
                self.runtime.start_audio(data, source_lang, **room)
                return self._json({"accepted": True, "status": "transcribing"}, HTTPStatus.ACCEPTED)
            if path == "/api/live/interim":
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                source_lang = (query.get("source_lang", [None])[0]) or None
                data = self._raw_body(MAX_LIVE_SLICE_BYTES)
                self.runtime.interim(data, source_lang, **room)
                return self._json({"accepted": True}, HTTPStatus.ACCEPTED)
            if self.path.startswith("/api/live/slice"):
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                source_lang = (query.get("source_lang", [None])[0]) or None
                data = self._raw_body(MAX_LIVE_SLICE_BYTES)
                queued = self.runtime.enqueue_live_slice(data, source_lang, **room)
                return self._json({"accepted": True, "queued": queued}, HTTPStatus.ACCEPTED)
            if path == "/api/syntax":
                body = self._body()
                lang = str(body.get("lang") or "")
                text = str(body.get("text", ""))[:500]
                analysis = linguistics.analyse(text, lang)
                return self._json({**analysis.as_dict(), "keywords": linguistics.keywords(analysis)})
            if path == "/api/demo":
                self.runtime.run_demo(**room)
                return self._json({"accepted": True, "count": len(DEMO_SENTENCES)}, HTTPStatus.ACCEPTED)
            if path == "/api/clear":
                state = self._room_state()
                self.runtime.forget_held(state.room)
                state.clear()
                return self._json({"cleared": True})
            self.send_error(HTTPStatus.NOT_FOUND)
        except LiveBacklogError as exc:
            self._json({"error": str(exc), "dropped": True}, HTTPStatus.TOO_MANY_REQUESTS)
        except (ValueError, json.JSONDecodeError) as exc:
            self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

    def _speak(self) -> None:
        body = self._body()
        try:
            voice = body.get("voice") or None
            wav = tts.SYNTHESIZER.synthesize(str(body.get("text", "")), str(body.get("lang", "")),
                                             **({"voice": str(voice)} if voice else {}))
        except tts.TtsError as exc:
            return self._json({"error": str(exc)}, HTTPStatus(exc.status))
        left = tts.SYNTHESIZER.quota_report()["left"]
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Content-Length", str(len(wav)))
        if left is not None:
            self.send_header("X-Speech-Quota-Left", str(left))
        self.send_header("Cache-Control", "private, max-age=3600")
        self.end_headers()
        self.wfile.write(wav)

    def log_message(self, format: str, *args: Any) -> None:
        LOG.debug("HTTP %s", format % args)


class DashboardServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with a ceiling on simultaneous connections (POLYGLOT_MAX_CONNECTIONS): each one is a
    thread, so without it a flood of connections exhausts memory. Past the ceiling a connection gets a 503 and
    is closed at once."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.active = 0
        self.refused = 0
        self.event_streams = 0
        self._active_lock = threading.Lock()

    def process_request(self, request: Any, client_address: Any) -> None:
        with self._active_lock:
            full = self.active >= max_connections()
            if full:
                self.refused += 1
            else:
                self.active += 1
        if full:
            with contextlib.suppress(OSError):
                request.settimeout(1.0)
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nRetry-After: 5\r\nContent-Length: 0\r\n"
                                b"Connection: close\r\n\r\n")
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._release()

    def _release(self) -> None:
        with self._active_lock:
            self.active -= 1


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args()
    logging.basicConfig(level=getattr(logging, args.log_level.upper()),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    runtime = DashboardRuntime()
    DashboardHandler.runtime = runtime
    server = DashboardServer((args.host, args.port), DashboardHandler)
    if not access_token() and not view_token():
        LOG.warning("No POLYGLOT_ACCESS_TOKEN or POLYGLOT_VIEW_TOKEN is set: anyone who can reach port %s can "
                    "read, post and clear captions. Keep the port on 127.0.0.1 or set a token.", args.port)
    runtime.start()
    LOG.info("Dashboard ready at http://%s:%s", args.host, args.port)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        runtime.stop()


if __name__ == "__main__":
    main()
