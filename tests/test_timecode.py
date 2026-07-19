"""Unit tests -- no Resolve required.

These cover the exact class of bug that shipped: timecode was parsed with
int(), and clipInfo dicts were built with None values.
"""

import pytest

from resolve_mcp.timecode import (
    build_clip_info,
    frames_to_tc,
    is_drop_frame_rate,
    nominal_fps,
    tc_to_frames,
)

RATES = [23.976, 24.0, 25.0, 29.97, 30.0, 50.0, 59.94, 60.0]


@pytest.mark.parametrize("fps", RATES)
@pytest.mark.parametrize("frames", [0, 1, 47, 100, 86400, 123456])
def test_roundtrip(fps, frames):
    assert tc_to_frames(frames_to_tc(frames, fps), fps) == frames


def test_one_hour_offset_is_rate_dependent():
    # The old code hardcoded 86400, which is only correct at 24fps.
    assert tc_to_frames("01:00:00:00", 24.0) == 86400
    assert tc_to_frames("01:00:00:00", 25.0) == 90000
    assert tc_to_frames("01:00:00:00", 30.0) == 108000


def test_timecode_is_not_an_integer():
    # int("01:00:00:00") raises -- the bug that made get_playhead always 0.
    with pytest.raises(ValueError):
        int("01:00:00:00")
    assert tc_to_frames("01:00:00:00", 24.0) == 86400


def test_drop_frame_detection():
    assert is_drop_frame_rate(29.97)
    assert is_drop_frame_rate(59.94)
    assert not is_drop_frame_rate(30.0)
    assert not is_drop_frame_rate(24.0)


def test_drop_frame_uses_semicolon():
    assert ";" in frames_to_tc(100, 29.97)
    assert ";" not in frames_to_tc(100, 30.0)


def test_drop_frame_skips_frame_numbers():
    # At 29.97 the count jumps 00:00:59;29 -> 00:01:00;02.
    assert frames_to_tc(1798, 29.97) == "00:00:59;28"
    assert frames_to_tc(1800, 29.97) == "00:01:00;02"
    # ...but not on the tenth minute.
    assert tc_to_frames("00:10:00;00", 29.97) == 17982


def test_nominal_fps():
    assert nominal_fps(23.976) == 24
    assert nominal_fps(29.97) == 30
    assert nominal_fps(59.94) == 60


def test_rejects_bad_input():
    with pytest.raises(ValueError):
        tc_to_frames("01:00:00", 24.0)
    with pytest.raises(ValueError):
        tc_to_frames("", 24.0)
    with pytest.raises(ValueError):
        tc_to_frames("aa:bb:cc:dd", 24.0)
    with pytest.raises(ValueError):
        tc_to_frames("00:00:00:30", 24.0)  # frame field out of range
    with pytest.raises(ValueError):
        frames_to_tc(-1, 24.0)


def test_clip_info_omits_unset_keys():
    # Resolve rejects the call if a key is present with a None value.
    info = build_clip_info("ITEM", track_index=2, media_type=1)
    assert info == {"mediaPoolItem": "ITEM", "trackIndex": 2, "mediaType": 1}
    assert "startFrame" not in info
    assert None not in info.values()


def test_clip_info_keeps_zero():
    # startFrame=0 is meaningful and must survive the None filter.
    info = build_clip_info("ITEM", start_frame=0, end_frame=71)
    assert info["startFrame"] == 0
    assert info["endFrame"] == 71
