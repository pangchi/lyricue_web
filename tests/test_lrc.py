from app import lrc
from app.lrc import BREAK_MARKER, Line


def test_timestamp_formats():
    assert lrc.parse_timestamp("[01:02]") == (62000, 7)
    assert lrc.parse_timestamp("[01:02.5]")[0] == 62500
    assert lrc.parse_timestamp("[01:02.50]")[0] == 62500
    assert lrc.parse_timestamp("[01:02.505]")[0] == 62505
    assert lrc.parse_timestamp("[01:02.5059]")[0] == 62505      # extra digits ignored
    assert lrc.parse_timestamp("[01:02:50]")[0] == 62500        # ':' fraction separator
    assert lrc.parse_timestamp("[10:00.00]")[0] == 600000
    assert lrc.parse_timestamp("[ar:Someone]") is None
    assert lrc.parse_timestamp("[01:xx]") is None
    assert lrc.parse_timestamp("01:02") is None


def test_parse_multi_stamps_metadata_and_sort():
    src = ("[ar:Test Artist]\n[ti:Test]\n[offset:+100]\n"
           "[00:20.00]second\n"
           "[00:10.00][00:30.00]repeated chorus\n"
           "no timestamp here\n"
           "[00:05.00]  first  \r\n")
    out = lrc.parse(src)
    assert out == [Line(5000, "first"), Line(10000, "repeated chorus"),
                   Line(20000, "second"), Line(30000, "repeated chorus")]


def test_breaks_become_marker_and_collapse():
    src = "[00:01.00]a\n[00:02.00]\n[00:03.00]   \n[00:04.00]b\n[00:05.00]\n"
    out = lrc.parse(src)
    assert [l.text for l in out] == ["a", BREAK_MARKER, "b", BREAK_MARKER]
    assert out[1].ms == 2000


def test_stable_sort_keeps_order_for_equal_times():
    out = lrc.parse("[00:01.00]x\n[00:01.00]y\n")
    assert [l.text for l in out] == ["x", "y"]


def test_parse_empty_and_none():
    assert lrc.parse(None) == []
    assert lrc.parse("") == []
    assert lrc.parse("[ar:x]\njust text") == []


def test_parse_plain():
    assert lrc.parse_plain("one\n\n  two \r\n\n") == [Line(0, "one"), Line(0, "two")]
    assert lrc.parse_plain(None) == []


def test_active_index():
    lines = [Line(1000, "a"), Line(2000, "b"), Line(3000, "c")]
    assert lrc.active_index(lines, 0) == -1
    assert lrc.active_index(lines, 999) == -1
    assert lrc.active_index(lines, 1000) == 0
    assert lrc.active_index(lines, 2500) == 1
    assert lrc.active_index(lines, 3000) == 2
    assert lrc.active_index(lines, 10 ** 9) == 2
    assert lrc.active_index([], 5) == -1


def test_clean_title():
    c = lrc.clean_title
    assert c("Song - Remastered 2011") == "Song"
    assert c("Song - 2009 Remaster") == "Song"
    assert c("Song (feat. Someone)") == "Song"
    assert c("Song (Feat. Someone)") == "Song"
    assert c("Song (ft. Someone)") == "Song"
    assert c("Song (with Someone)") == "Song"
    assert c("Song [feat. Someone]") == "Song"
    assert c('Song (From "Some Film")') == "Song"
    assert c("Song (feat. X) - Live") == "Song"
    assert c("Plain Title") == "Plain Title"
    assert c("- Leading dash") == "- Leading dash"        # dash at 0 is not a suffix
    assert c("(with) Odd") == "(with) Odd"
    assert c("") == ""
