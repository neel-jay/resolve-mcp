"""Edit-plan validation tests -- no Resolve required.

The point of validating up front is that a bad plan must fail before any
project mutation, so these check that malformed plans raise rather than
partially apply.
"""

import pytest

from resolve_mcp.builder import PlanError, parse_plan


def minimal(**overrides):
    plan = {"timeline_name": "T", "fps": 24, "clips": [{"media": "a.mp4"}]}
    plan.update(overrides)
    return plan


def test_minimal_plan():
    p = parse_plan(minimal())
    assert p.timeline_name == "T"
    assert p.fps == 24.0
    assert len(p.clips) == 1
    assert p.clips[0].track == 1
    assert p.clips[0].kind == "video"


def test_seconds_convert_to_frames():
    p = parse_plan(minimal(fps=24, clips=[
        {"media": "a.mp4", "at_seconds": 2, "duration_seconds": 3}
    ]))
    assert p.clips[0].record_frame == 48
    assert p.clips[0].duration_frames == 72


def test_frames_pass_through():
    p = parse_plan(minimal(clips=[{"media": "a.mp4", "at_frames": 48, "duration_frames": 72}]))
    assert p.clips[0].record_frame == 48
    assert p.clips[0].duration_frames == 72


def test_seconds_respect_fps():
    p = parse_plan(minimal(fps=30, clips=[{"media": "a.mp4", "duration_seconds": 2}]))
    assert p.clips[0].duration_frames == 60


def test_rejects_mixed_units():
    with pytest.raises(PlanError, match="not both"):
        parse_plan(minimal(clips=[{"media": "a.mp4", "at_frames": 1, "at_seconds": 1}]))


def test_rejects_duration_and_out():
    with pytest.raises(PlanError, match="not both"):
        parse_plan(minimal(clips=[{"media": "a.mp4", "duration_frames": 10, "out_frames": 20}]))


def test_rejects_out_before_in():
    with pytest.raises(PlanError, match="before in"):
        parse_plan(minimal(clips=[{"media": "a.mp4", "in_frames": 50, "out_frames": 10}]))


def test_rejects_track_above_declared_count():
    # Catches the case that silently produced a failed append: asking for a
    # track the timeline will not have.
    with pytest.raises(PlanError, match="only declares 1 video track"):
        parse_plan(minimal(tracks={"video": 1}, clips=[{"media": "a.mp4", "track": 3}]))


def test_audio_tracks_counted_separately():
    p = parse_plan(minimal(
        tracks={"video": 1, "audio": 2},
        clips=[{"media": "vo.wav", "kind": "audio", "track": 2}],
    ))
    assert p.clips[0].kind == "audio"
    assert p.clips[0].track == 2


def test_rejects_unknown_transform_property():
    with pytest.raises(PlanError, match="Zoom"):
        parse_plan(minimal(clips=[{"media": "a.mp4", "transform": {"Zoom": 2}}]))


def test_accepts_valid_transform():
    p = parse_plan(minimal(clips=[{"media": "a.mp4", "transform": {"ZoomX": 1.2, "Pan": 100}}]))
    assert p.clips[0].transform == {"ZoomX": 1.2, "Pan": 100}


def test_rejects_missing_media():
    with pytest.raises(PlanError, match="needs a 'media' name"):
        parse_plan(minimal(clips=[{"track": 1}]))


def test_rejects_missing_timeline_name():
    with pytest.raises(PlanError, match="timeline_name"):
        parse_plan({"clips": [{"media": "a.mp4"}]})


def test_rejects_empty_plan():
    with pytest.raises(PlanError, match="nothing to place"):
        parse_plan({"timeline_name": "T", "clips": []})


def test_rejects_bad_fps():
    for bad in (0, -1, "24"):
        with pytest.raises(PlanError, match="fps"):
            parse_plan(minimal(fps=bad))


def test_rejects_bad_resolution():
    with pytest.raises(PlanError, match="1920x1080"):
        parse_plan(minimal(resolution="1080p"))


def test_rejects_negative_time():
    with pytest.raises(PlanError, match="non-negative"):
        parse_plan(minimal(clips=[{"media": "a.mp4", "at_frames": -5}]))


def test_rejects_bad_kind():
    with pytest.raises(PlanError, match="video.*audio"):
        parse_plan(minimal(clips=[{"media": "a.mp4", "kind": "subtitle"}]))


def test_rejects_zero_duration():
    with pytest.raises(PlanError, match="at least 1"):
        parse_plan(minimal(clips=[{"media": "a.mp4", "duration_frames": 0}]))


def test_titles_and_markers():
    p = parse_plan(minimal(
        titles=[{"text": "Hello", "at_seconds": 1}],
        markers=[{"at_seconds": 2, "name": "Beat"}],
    ))
    assert p.titles[0].text == "Hello"
    assert p.titles[0].record_frame == 24
    assert p.markers[0] == {"frame": 48, "name": "Beat", "color": "Blue", "note": ""}


def test_title_requires_text():
    with pytest.raises(PlanError, match="needs non-empty 'text'"):
        parse_plan(minimal(titles=[{"at_seconds": 1}]))


def test_marker_requires_position():
    with pytest.raises(PlanError, match="at_frames.*at_seconds"):
        parse_plan(minimal(markers=[{"name": "x"}]))


def test_error_names_the_offending_clip():
    with pytest.raises(PlanError, match=r"clips\[2\]"):
        parse_plan(minimal(clips=[
            {"media": "a.mp4"}, {"media": "b.mp4"}, {"media": "c.mp4", "kind": "bogus"},
        ]))


def test_bools_are_not_valid_numbers():
    # True is an int in Python; it must not slip through as a track index.
    with pytest.raises(PlanError):
        parse_plan(minimal(clips=[{"media": "a.mp4", "track": True}]))
