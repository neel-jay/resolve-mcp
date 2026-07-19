"""OTIO document manipulation tests -- no Resolve required."""

import pytest

from resolve_mcp.otio import OtioError, find_track, inject_transition, list_cuts


def rt(value, rate=24.0):
    return {"OTIO_SCHEMA": "RationalTime.1", "rate": rate, "value": float(value)}


def clip(name, duration):
    return {
        "OTIO_SCHEMA": "Clip.2",
        "name": name,
        "source_range": {"OTIO_SCHEMA": "TimeRange.1", "duration": rt(duration), "start_time": rt(0)},
    }


def doc(*clips, kind="Video"):
    return {
        "OTIO_SCHEMA": "Timeline.1",
        "global_start_time": rt(0),
        "tracks": {"children": [
            {"OTIO_SCHEMA": "Track.1", "kind": kind, "name": f"{kind} 1", "children": list(clips)},
        ]},
    }


def transitions_in(d, track=0):
    return [c for c in d["tracks"]["children"][track]["children"]
            if c["OTIO_SCHEMA"].startswith("Transition")]


def test_list_cuts():
    d = doc(clip("a", 100), clip("b", 50), clip("c", 25))
    cuts = list_cuts(d)
    assert [c["after_clip_index"] for c in cuts] == [1, 2]
    assert [c["frame"] for c in cuts] == [100, 150]
    assert cuts[0]["from"] == "a" and cuts[0]["to"] == "b"


def test_single_clip_has_no_cuts():
    assert list_cuts(doc(clip("a", 100))) == []


def test_inject_transition():
    d = inject_transition(doc(clip("a", 100), clip("b", 100)), 1, 24)
    found = transitions_in(d)
    assert len(found) == 1
    # Straddles the cut: half before, half after.
    assert found[0]["in_offset"]["value"] == 12.0
    assert found[0]["out_offset"]["value"] == 12.0
    assert found[0]["transition_type"] == "SMPTE_Dissolve"


def test_transition_lands_between_the_right_clips():
    d = inject_transition(doc(clip("a", 10), clip("b", 10), clip("c", 10)), 2, 4)
    names = [c.get("name") for c in d["tracks"]["children"][0]["children"]]
    assert names == ["a", "b", "Cross Dissolve", "c"]


def test_odd_duration_splits_evenly():
    d = inject_transition(doc(clip("a", 100), clip("b", 100)), 1, 25)
    t = transitions_in(d)[0]
    assert t["in_offset"]["value"] + t["out_offset"]["value"] == 25.0


def test_rejects_transition_after_last_clip():
    with pytest.raises(OtioError, match="no cut"):
        inject_transition(doc(clip("a", 100), clip("b", 100)), 2, 24)


def test_rejects_out_of_range_index():
    with pytest.raises(OtioError, match="out of range"):
        inject_transition(doc(clip("a", 100)), 5, 24)


def test_rejects_duplicate_transition():
    d = inject_transition(doc(clip("a", 100), clip("b", 100)), 1, 24)
    with pytest.raises(OtioError, match="already exists"):
        inject_transition(d, 1, 24)


def test_rejects_too_short():
    with pytest.raises(OtioError, match="at least 2 frames"):
        inject_transition(doc(clip("a", 10), clip("b", 10)), 1, 1)


def test_rejects_unknown_type():
    with pytest.raises(OtioError, match="Unknown transition type"):
        inject_transition(doc(clip("a", 10), clip("b", 10)), 1, 24, transition_type="star_wipe")


def test_accepts_type_aliases():
    for alias in ("cross_dissolve", "dissolve", "SMPTE_Dissolve"):
        d = inject_transition(doc(clip("a", 10), clip("b", 10)), 1, 4, transition_type=alias)
        assert transitions_in(d)[0]["transition_type"] == "SMPTE_Dissolve"


def test_find_track_errors_are_specific():
    with pytest.raises(OtioError, match="Video track 3 not found"):
        find_track(doc(clip("a", 10)), "Video", 3)


def test_cuts_ignore_transition_duration():
    # A transition overlaps its neighbours, so it must not advance the
    # position counter or every later cut frame would be wrong.
    d = inject_transition(doc(clip("a", 100), clip("b", 100), clip("c", 100)), 1, 24)
    assert [c["frame"] for c in list_cuts(d)] == [100, 200]
