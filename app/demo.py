"""--demo mode: fake Spotify playback + canned LRCLIB answers (port of sim/demo.cpp).

The demo tracks are fictional, with original lyrics written for testing.
The two "online" tracks are real songs: only their metadata is here, and their
lyrics are fetched live from LRCLIB at runtime (skipped with --offline).
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Optional

from . import lrc
from .lyrics import INSTRUMENTAL, NOT_FOUND, PLAIN, SYNCED, LrclibClient, Result, TrackQuery
from .spotify import Playback, Track


@dataclass(frozen=True)
class DemoTrack:
    id: str
    title: str
    artist: str
    album: str
    duration_ms: int
    synced: Optional[str] = None
    plain: Optional[str] = None
    instrumental: bool = False
    online: bool = False


TRACKS = [
    DemoTrack("demo1", "Paper Lanterns", "The Night Shift Club", "Late Trains", 72000, synced=(
        "[00:04.00]Paper lanterns drifting over the bay\n"
        "[00:09.50]Every one a wish we never say\n"
        "[00:15.00]Hold the string a little longer now\n"
        "[00:20.50]Let the night decide where they come down\n"
        "[00:26.00]\n"
        "[00:30.00]Oh, light it up, light it up\n"
        "[00:35.00]We were brighter than we thought\n"
        "[00:40.50]Oh, let it go, let it go\n"
        "[00:46.00]Watch the harbour turning gold\n"
        "[00:52.00]Paper lanterns, we were paper lanterns\n"
        "[00:58.00]Burning soft and never burning out\n"
        "[01:05.00]\n")),
    DemoTrack("demo2", "月光小路", "海风乐队", "夜航", 66000, synced=(
        "[00:03.00]月光铺满回家的小路\n"
        "[00:08.50]晚风轻轻吹过老树\n"
        "[00:14.00]你说慢一点 不要急\n"
        "[00:19.50]星星会等我们走到底\n"
        "[00:25.00]\n"
        "[00:28.00]走吧 走吧 沿着光\n"
        "[00:33.50]把今天的烦恼都放下\n"
        "[00:39.00]走吧 走吧 别回头\n"
        "[00:44.50]明天还有新的温柔\n"
        "[00:50.00]月光小路 一步一步\n"
        "[00:56.00]陪你走到天亮的路口\n")),
    DemoTrack("demo3", "Sketchbook", "Paper Moths", "Margins", 50000, plain=(
        "Pencil lines on a rainy afternoon\n"
        "Drawing doors to a bigger room\n"
        "Every page a place to start again\n"
        "Every smudge a story, every story a friend\n")),
    DemoTrack("demo4", "Interlude No. 3", "Quiet Rooms", "Rooms", 30000, instrumental=True),
    DemoTrack("demo5", "Unreleased Demo", "Nobody Yet", "Tapes", 35000),
    DemoTrack("real1", "Never Gonna Give You Up", "Rick Astley", "Whenever You Need Somebody",
              213573, online=True),
    DemoTrack("real2", "晴天", "周杰倫", "葉惠美", 269000, online=True),
]


class DemoPlayer:
    """Fake playback clock. Advances to the next track at the end."""

    def __init__(self, offline: bool = False, start_track: int = 0, start_seek_ms: int = 0):
        self.offline = offline
        self._lock = threading.Lock()
        self.tracks = [t for t in TRACKS if not (offline and t.online)]
        self._idx = start_track if 0 <= start_track < len(self.tracks) else 0
        self._started = self._now() - max(0, start_seek_ms)
        self._paused = False
        self._paused_pos = 0
        self._stopped = False

    @staticmethod
    def _now() -> int:
        return int(time.monotonic() * 1000)

    def _position(self) -> int:
        if self._paused:
            return self._paused_pos
        pos = self._now() - self._started
        while pos >= self.tracks[self._idx].duration_ms:
            self._started += self.tracks[self._idx].duration_ms
            self._idx = (self._idx + 1) % len(self.tracks)
            pos = self._now() - self._started
        return pos

    def _start(self, i: int) -> None:
        self._idx = i % len(self.tracks)
        self._started = self._now()
        self._paused_pos = 0

    # ---- controls ----
    def control(self, action: str, value: int = 0) -> None:
        with self._lock:
            if action in ("next", "prev"):
                self._start(self._idx + (1 if action == "next" else -1))
            elif action == "pause":
                if self._paused:
                    self._started = self._now() - self._paused_pos
                    self._paused = False
                else:
                    self._paused_pos = self._position()
                    self._paused = True
            elif action == "stop":
                self._stopped = not self._stopped
            elif action == "seek":
                p = max(0, min(self._position() + int(value), self.tracks[self._idx].duration_ms - 500))
                if self._paused:
                    self._paused_pos = p
                else:
                    self._started = self._now() - p
            elif action == "track":
                self._start(int(value))

    def playback(self) -> Playback:
        with self._lock:
            if self._stopped:
                return Playback("idle")
            pos = self._position()
            t = self.tracks[self._idx]
            return Playback("playing", track=Track(key="demo:" + t.id, id=t.id, title=t.title,
                                                   artists=[t.artist], album=t.album,
                                                   duration_ms=t.duration_ms),
                            progress_ms=pos, is_playing=not self._paused)


def _shift(synced: str, ms: int) -> str:
    """The same fictional lyrics, re-timed (an alternative 'version' for the demo)."""
    return "\n".join(f"[{(l.ms + ms) // 60000:02d}:{(l.ms + ms) % 60000 / 1000:05.2f}]{l.text}"
                     for l in lrc.parse(synced)) + "\n"


# Fictional LRCLIB-style records for the version switcher. Negative ids never clash with LRCLIB.
_D1 = TRACKS[0]
_D5 = TRACKS[4]
DEMO_RECORDS = {
    "demo1": [
        {"id": -101, "trackName": _D1.title, "artistName": _D1.artist, "albumName": _D1.album,
         "duration": 72.0, "syncedLyrics": _D1.synced},
        {"id": -102, "trackName": _D1.title + " (Radio Edit)", "artistName": _D1.artist,
         "albumName": "Late Trains (Radio Edit)", "duration": 73.5, "syncedLyrics": _shift(_D1.synced, 1500)},
        {"id": -103, "trackName": _D1.title, "artistName": _D1.artist, "albumName": "Harbour Sessions",
         "duration": 71.0, "plainLyrics": "\n".join(l.text for l in lrc.parse(_D1.synced) if l.text)},
        {"id": -104, "trackName": _D1.title, "artistName": _D1.artist, "albumName": "Late Trains (Deluxe)",
         "duration": 72.0, "syncedLyrics": _D1.synced},           # same lyrics as -101: shown once
    ],
    "demo5": [
        {"id": -501, "trackName": _D5.title + " (Extended)", "artistName": _D5.artist, "albumName": "Tapes",
         "duration": 95.0, "syncedLyrics": "[00:02.00]Nothing here yet but the hum of the tape\n"
                                           "[00:08.00]Leave a light on, the words are on their way\n"},
    ],
}
_BY_ID = {rec["id"]: rec for recs in DEMO_RECORDS.values() for rec in recs}


def canned_lyrics(q: TrackQuery) -> Optional[Result]:
    """Answer for a fictional demo track, or None for a real (online) one."""
    for t in TRACKS:
        if not t.online and q.title == t.title:
            recs = DEMO_RECORDS.get(t.id, [])
            if t.instrumental:
                r = Result(INSTRUMENTAL)
            elif t.synced:
                r = Result(SYNCED, lrc.parse(t.synced), source_id=recs[0]["id"] if recs else None)
            elif t.plain:
                r = Result(PLAIN, lrc.parse_plain(t.plain))
            else:
                r = Result(NOT_FOUND)
            auto_rec = recs[0] if recs and r.source_id == recs[0]["id"] else None
            r.versions = LrclibClient.build_versions(recs, t.duration_ms, r, auto_rec)
            return r
    return None


def demo_fetcher(real_fetch, offline: bool):
    def fetch(q: TrackQuery) -> Result:
        r = canned_lyrics(q)
        if r is not None:
            return r
        if offline:
            return Result(NOT_FOUND, versions=[])
        return real_fetch(q)
    return fetch


def demo_by_id(real_by_id, offline: bool):
    def by_id(rid: int) -> Result:
        rec = _BY_ID.get(rid)
        if rec is not None:
            return LrclibClient.from_record(rec) or Result(NOT_FOUND)
        if offline or rid < 0:
            return Result(NOT_FOUND)
        return real_by_id(rid)
    return by_id
