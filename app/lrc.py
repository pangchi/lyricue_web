"""LRC parsing, title cleaning and active-line search.

Port of Lyricue/lrc_parse.h. Pure Python, no Flask dependency, so it is easy
to unit-test. Times are integer milliseconds.
"""
from __future__ import annotations

import bisect
import re
from typing import List, NamedTuple, Optional

BREAK_MARKER = "• • •"   # "• • •"


class Line(NamedTuple):
    ms: int
    text: str


# One leading "[mm:ss]", "[mm:ss.x]", "[mm:ss.xx]", "[mm:ss.xxx]" (":" also
# accepted as the fraction separator, as some LRC files use it).
_STAMP = re.compile(r"\[(\d+):(\d+)(?:[.:](\d*))?\]")


def parse_timestamp(s: str, pos: int = 0) -> Optional[tuple]:
    """Parse one timestamp at s[pos]. Returns (ms, end_pos) or None."""
    m = _STAMP.match(s, pos)
    if not m:
        return None
    mm, ss, frac = int(m.group(1)), int(m.group(2)), (m.group(3) or "")
    frac = (frac[:3] + "000")[:3]          # keep 3 digits, right-pad
    return mm * 60000 + ss * 1000 + int(frac), m.end()


def parse(src: Optional[str], empty_marker: str = BREAK_MARKER) -> List[Line]:
    """Parse a synced-lyrics LRC block.

    * several timestamps per line ("[00:12.00][01:30.00]text") give one line each
    * metadata tags ([ar:...], [ti:...], [offset:...]) and untimed lines are skipped
    * empty text becomes ``empty_marker`` (an instrumental break); consecutive
      breaks are collapsed
    * the result is sorted by time (stable)
    """
    out: List[Line] = []
    if not src:
        return out
    for raw in src.split("\n"):
        stamps = []
        pos = 0
        while True:
            r = parse_timestamp(raw, pos)
            if r is None:
                break
            stamps.append(r[0])
            pos = r[1]
        if not stamps:
            continue
        text = raw[pos:].strip(" \t\r")
        if not text:
            text = empty_marker
        for ms in stamps:
            out.append(Line(ms, text))
    out.sort(key=lambda l: l.ms)               # list.sort is stable
    dedup: List[Line] = []
    for l in out:
        if dedup and l.text == empty_marker and dedup[-1].text == empty_marker:
            continue
        dedup.append(l)
    return dedup


def parse_plain(src: Optional[str]) -> List[Line]:
    """Plain (unsynced) lyrics -> lines with ms = 0. Blank lines are dropped."""
    if not src:
        return []
    return [Line(0, t) for t in (r.strip(" \t\r") for r in src.split("\n")) if t]


def active_index(lines: List[Line], ms: int) -> int:
    """Index of the line active at ``ms`` (last line with start <= ms), or -1."""
    return bisect.bisect_right([l.ms for l in lines], ms) - 1


_TAGS = (" (feat.", " (Feat.", " (ft.", " (with ", " [feat.", " (From ")


def clean_title(title: str) -> str:
    """Strip Spotify-style suffixes that break lyric lookups.

    "Song - Remastered 2011" -> "Song", "Song (feat. X)" -> "Song",
    "Song (with X)" -> "Song", "Song [feat. X]" -> "Song", "Song (From "Film")" -> "Song".
    """
    t = title or ""
    dash = t.find(" - ")
    if dash > 0:
        t = t[:dash]
    for tag in _TAGS:
        k = t.find(tag)
        if k > 0:
            t = t[:k]
    return t.strip(" \t\r")
