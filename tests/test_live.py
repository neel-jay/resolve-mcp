"""Live integration tests against a running DaVinci Resolve.

Skipped automatically when Resolve is unreachable. Each test asserts on state
read back from Resolve rather than on a return value, because this API returns
None from both unmatched overloads and some successful writes.

Every test named after an EVALUATION.md item is a regression guard for a bug
that shipped.

    uv run pytest tests/test_live.py -v
"""

import os

import pytest

from resolve_mcp.resolve import DaVinciResolve, ResolveError

PROJECT = "ZZ-resolve-mcp-tests"
MEDIA = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "krakow-media")
STILL = os.path.join(MEDIA, "wawel.jpg")
STILL2 = os.path.join(MEDIA, "sukiennice.jpg")
AUDIO = os.path.join(MEDIA, "voiceover.wav")
VIDEO = os.path.join(MEDIA, "wawel_clip.mp4")

FPS = 24.0


@pytest.fixture(scope="module")
def api():
    try:
        client = DaVinciResolve()
    except ResolveError as e:
        pytest.skip(f"Resolve unavailable: {e}")
    if not os.path.isdir(MEDIA):
        pytest.skip(f"Test media not found at {MEDIA}")

    try:
        client.load_project(PROJECT)
    except ResolveError:
        client.create_project(PROJECT, fps=FPS, resolution="1920x1080")
    client.set_setting("timelineFrameRate", str(FPS))
    client.import_media([STILL, STILL2, AUDIO, VIDEO])
    yield client
    client.save_project()


@pytest.fixture
def timeline(api, request):
    """A fresh timeline per test, named after the test."""
    name = f"T_{request.node.name[:40]}"
    if name in api.get_timeline_list():
        api.delete_timeline(name)
    api.create_timeline(name, video_tracks=3, audio_tracks=2)
    yield name
    try:
        api.delete_timeline(name)
    except ResolveError:
        pass


# ── Connection ───────────────────────────────────────────────────

def test_connects(api):
    assert "Resolve" in api.get_product_name()
    assert api.get_version_string()


# ── clipInfo: track placement (EVALUATION #7) ────────────────────

def test_video_and_audio_land_on_separate_tracks(api, timeline):
    """Regression: append_to_timeline put video and audio both on track 1."""
    video = api.require_media_pool_item("wawel_clip.mp4")
    audio = api.require_media_pool_item("voiceover.wav")

    v = api.append_media(video, track_index=1, media_type=1, record_frame=api.to_absolute(0))
    a = api.append_media(audio, track_index=1, media_type=2, record_frame=api.to_absolute(0))

    assert v[0].GetTrackTypeAndIndex() == ["video", 1]
    assert a[0].GetTrackTypeAndIndex() == ["audio", 1]


def test_track_index_is_honoured(api, timeline):
    """Regression: trackIndex was believed to be ignored in Resolve 19."""
    video = api.require_media_pool_item("wawel_clip.mp4")
    placed = api.append_media(video, track_index=2, media_type=1)
    assert placed[0].GetTrackTypeAndIndex() == ["video", 2]


# ── clipInfo: in/out points ──────────────────────────────────────

def test_in_out_points_trim_video(api, timeline):
    video = api.require_media_pool_item("wawel_clip.mp4")
    placed = api.append_media(video, track_index=1, media_type=1, start_frame=10, end_frame=57)
    assert placed[0].GetDuration() == 48


def test_still_ignores_in_out_points(api, timeline):
    """A still is a one-frame source, so in/out cannot extend it.

    This documents the real constraint that makes the ffmpeg conversion in
    import_still_as_video necessary rather than a workaround for a bug.
    """
    still = api.require_media_pool_item("wawel.jpg")
    assert api.get_media_info("wawel.jpg")["Frames"] == "1"
    placed = api.append_media(still, track_index=1, media_type=1, start_frame=0, end_frame=71)
    assert placed[0].GetDuration() != 72


# ── Still duration (EVALUATION #4) ───────────────────────────────

def test_still_gets_exact_duration_via_conversion(api, timeline, tmp_path):
    """Regression: images defaulted to 5s and could not be set."""
    name = api.import_still_as_video(STILL, 3.0, str(tmp_path))
    item = api.require_media_pool_item(name)
    placed = api.append_media(item, track_index=1, media_type=1, start_frame=0, end_frame=71)
    assert placed[0].GetDuration() == 72  # 3s at 24fps


# ── Playhead ─────────────────────────────────────────────────────

def test_playhead_roundtrips(api, timeline):
    """Regression: get_playhead always returned 0 because int() was called on
    a timecode string, raised, and was swallowed."""
    api.append_media(api.require_media_pool_item("wawel_clip.mp4"), track_index=1, media_type=1)
    assert api.set_playhead_position(48)
    assert api.get_playhead_position() == 48


def test_playhead_at_zero(api, timeline):
    api.append_media(api.require_media_pool_item("wawel_clip.mp4"), track_index=1, media_type=1)
    api.set_playhead_position(0)
    assert api.get_playhead_position() == 0


# ── Markers ──────────────────────────────────────────────────────

def test_marker_frame_is_not_offset_by_an_hour(api, timeline):
    """Regression: markers were written and read with a 86400-frame offset."""
    api.append_media(api.require_media_pool_item("wawel_clip.mp4"), track_index=1, media_type=1)
    assert api.add_marker(100, "Test Marker", "Blue", "note")
    markers = api.get_markers()
    assert [m.frame for m in markers] == [100]
    assert markers[0].name == "Test Marker"


def test_delete_marker(api, timeline):
    api.append_media(api.require_media_pool_item("wawel_clip.mp4"), track_index=1, media_type=1)
    api.add_marker(50, "M")
    assert api.delete_marker(50)
    assert api.get_markers() == []


# ── Transforms (EVALUATION #12) ──────────────────────────────────

def test_set_clip_transform_verified(api, timeline):
    video = api.require_media_pool_item("wawel_clip.mp4")
    item = api.append_media(video, track_index=1, media_type=1)[0]
    results = api.set_clip_transform(item, {"ZoomX": 1.5, "ZoomY": 1.5, "Pan": 100.0})
    assert all(results.values()), results
    assert abs(float(item.GetProperty("ZoomX")) - 1.5) < 1e-6


def test_independent_zoom_ungangs_automatically(api, timeline):
    """ZoomGang is on by default, so setting ZoomX alone also moves ZoomY."""
    video = api.require_media_pool_item("wawel_clip.mp4")
    item = api.append_media(video, track_index=1, media_type=1)[0]
    results = api.set_clip_transform(item, {"ZoomX": 2.0, "ZoomY": 1.0})
    assert all(results.values()), results
    assert abs(float(item.GetProperty("ZoomX")) - 2.0) < 1e-6
    assert abs(float(item.GetProperty("ZoomY")) - 1.0) < 1e-6


def test_unknown_transform_property_rejected(api, timeline):
    video = api.require_media_pool_item("wawel_clip.mp4")
    item = api.append_media(video, track_index=1, media_type=1)[0]
    with pytest.raises(ResolveError, match="Unknown transform"):
        api.set_clip_transform(item, {"Zoom": 2.0})


# ── Titles and Fusion text ───────────────────────────────────────

def test_insert_title_and_set_text(api, timeline):
    """Regression: titles were recorded as unavailable and their text
    unreachable. Both work; a None return means a wrong title name."""
    api.append_media(api.require_media_pool_item("wawel_clip.mp4"), track_index=1, media_type=1)
    api.set_playhead_position(10)
    item = api.insert_title("Text+", fusion=True)
    assert item.GetFusionCompCount() >= 1
    assert api.set_title_text(item, "KRAKOW")


def test_basic_title_inserts(api, timeline):
    api.append_media(api.require_media_pool_item("wawel_clip.mp4"), track_index=1, media_type=1)
    api.set_playhead_position(10)
    assert api.insert_title("Text", fusion=False) is not None


def test_bad_title_name_gives_actionable_error(api, timeline):
    api.append_media(api.require_media_pool_item("wawel_clip.mp4"), track_index=1, media_type=1)
    with pytest.raises(ResolveError, match="Effects library"):
        api.insert_title("NoSuchTitle_xyz")


# ── Timelines ────────────────────────────────────────────────────

def test_delete_timeline(api):
    """Regression: delete_timeline called Project.DeleteTimeline, which is None."""
    name = "ZZ_delete_me"
    if name in api.get_timeline_list():
        api.delete_timeline(name)
    api.create_timeline(name)
    assert name in api.get_timeline_list()
    assert api.delete_timeline(name)
    assert name not in api.get_timeline_list()


def test_timeline_start_is_read_not_assumed(api, timeline):
    tl = api._require_timeline()
    assert api._timeline_start(tl) == tl.GetStartFrame()


# ── Render (EVALUATION #5, #6) ───────────────────────────────────

def test_format_and_codec_applies(api, timeline):
    """Regression: setting Format/Codec via SetRenderSettings produced a .mov
    when .mp4 was asked for, because PresetName is not a settings key."""
    assert api.set_format_and_codec("mp4", "H264")
    assert api.get_current_format_and_codec() == {"format": "mp4", "codec": "H264"}


def test_render_job_status_by_id(api, timeline):
    """Regression: GetRenderJobStatus was called with a queue index and
    returned None, so progress always read Unknown."""
    api.append_media(api.require_media_pool_item("wawel_clip.mp4"), track_index=1, media_type=1)
    api.set_format_and_codec("mp4", "H264")
    api.set_render_settings({"TargetDir": "/tmp", "OutputFilename": "zz_status_probe"})
    job_id = api.add_render_job()
    try:
        assert isinstance(job_id, str) and job_id
        status = api.get_render_job_status(job_id)
        assert "JobStatus" in status
        assert "CompletionPercentage" in status
        jobs = api.get_render_jobs()
        assert any(j.job_id == job_id and j.status != "Unknown" for j in jobs)
    finally:
        api.delete_render_job(job_id)


def test_render_formats_discoverable(api):
    # GetRenderFormats maps display name -> token ("MP4" -> "mp4"); the token
    # is what the setter wants.
    formats = api.get_render_formats()
    assert formats.get("MP4") == "mp4"
    assert "H264" in api.get_render_codecs("mp4").values()


def test_format_accepts_display_name_or_token(api):
    assert api._format_token("mp4") == "mp4"
    assert api._format_token("MP4") == "mp4"
    assert api._format_token("QuickTime") == "mov"
    with pytest.raises(ResolveError, match="Unknown render format"):
        api._format_token("not_a_format")


def test_bad_codec_for_format_is_rejected(api):
    with pytest.raises(ResolveError, match="not available for format"):
        api.set_format_and_codec("mp4", "ProRes")


# ── Media info (EVALUATION #10) ──────────────────────────────────

def test_get_media_info(api):
    info = api.get_media_info("wawel_clip.mp4")
    assert info["Type"] == "Video"
    assert int(info["Frames"]) > 0
    assert info["Resolution"]


def test_missing_media_error_lists_available(api):
    with pytest.raises(ResolveError, match="Available:"):
        api.require_media_pool_item("does_not_exist.mp4")


# ── Title insert is a ripple edit ────────────────────────────────

def test_title_insert_ripples_track_one(api, timeline):
    """Documents the constraint that makes overlay titles impossible.

    InsertFusionTitleIntoTimeline is an insert edit at the playhead on video
    track 1. It splits the clip underneath and shifts everything right, and it
    ignores an empty higher track.
    """
    api.append_media(api.require_media_pool_item("wawel_clip.mp4"),
                     track_index=1, media_type=1, start_frame=0, end_frame=239)
    before = api.get_timeline_items_on_track("video", 1)
    assert len(before) == 1

    api.set_playhead_position(48)
    item = api.insert_title("Text+")

    assert item.GetTrackTypeAndIndex() == ["video", 1]  # not the empty V2
    after = api.get_timeline_items_on_track("video", 1)
    assert len(after) == 3  # clip split in two, title between them


def test_bogus_fusion_title_is_detected_and_removed(api, timeline):
    """InsertFusionTitleIntoTimeline accepts any name and silently inserts an
    empty placeholder, so the name is validated by inspecting the comp."""
    api.append_media(api.require_media_pool_item("wawel_clip.mp4"), track_index=1, media_type=1)
    api.set_playhead_position(0)
    before = len(api.get_timeline_items_on_track("video", 1))
    with pytest.raises(ResolveError, match="not a Fusion title"):
        api.insert_title("NoSuchTitle_xyz", fusion=True)
    assert len(api.get_timeline_items_on_track("video", 1)) == before  # placeholder removed


# ── OTIO round-trip ──────────────────────────────────────────────

def _two_clip_timeline(api):
    video = api.require_media_pool_item("wawel_clip.mp4")
    api.append_media(video, track_index=1, media_type=1, start_frame=0, end_frame=119)
    api.append_media(video, track_index=1, media_type=1, start_frame=120, end_frame=239)


def test_otio_roundtrip_preserves_layout(api, timeline, tmp_path):
    from resolve_mcp import otio as otio_mod

    _two_clip_timeline(api)
    before = [(c.name, c.start_frame, c.duration_frames)
              for c in api.get_timeline_items_on_track("video", 1)]

    path = api.export_timeline(str(tmp_path / "rt.otio"), "OTIO")
    name = api.import_timeline(path, "ZZ_rt_check", import_source_clips=False)
    try:
        api.set_current_timeline(name)
        after = [(c.name, c.start_frame, c.duration_frames)
                 for c in api.get_timeline_items_on_track("video", 1)]
        assert after == before
    finally:
        api.set_current_timeline(timeline)
        api.delete_timeline(name)


def test_add_transition_via_otio(api, timeline, tmp_path):
    """Regression for the largest genuine gap: Resolve exposes no transition
    API at all, so this must go through the OTIO round-trip."""
    from resolve_mcp import otio as otio_mod

    _two_clip_timeline(api)
    result = otio_mod.apply_transitions(
        api, [{"after_clip_index": 1, "duration_frames": 24}],
        replace=True, work_dir=str(tmp_path),
    )
    assert result["timeline"] == timeline

    api.set_current_timeline(timeline)
    names = [c.name for c in api.get_timeline_items_on_track("video", 1)]
    assert "Cross Dissolve" in names

    dissolve = next(c for c in api.get_timeline_items_on_track("video", 1)
                    if c.name == "Cross Dissolve")
    assert dissolve.duration_frames == 24
    assert dissolve.start_frame == 120 - 12  # straddles the cut at 120


def test_list_cuts_matches_timeline(api, timeline, tmp_path):
    from resolve_mcp import otio as otio_mod

    _two_clip_timeline(api)
    path = api.export_timeline(str(tmp_path / "cuts.otio"), "OTIO")
    cuts = otio_mod.list_cuts(otio_mod.load(path))
    assert len(cuts) == 1
    assert cuts[0]["after_clip_index"] == 1
    assert cuts[0]["frame"] == 120


# ── Batched build ────────────────────────────────────────────────

def test_build_timeline_places_everything_correctly(api, tmp_path):
    from resolve_mcp.builder import build_timeline

    name = "ZZ_build_check"
    if name in api.get_timeline_list():
        api.delete_timeline(name)

    result = build_timeline(api, {
        "timeline_name": name, "fps": 24, "tracks": {"video": 1, "audio": 1},
        "clips": [
            {"media": STILL, "track": 1, "at_seconds": 0, "duration_seconds": 3,
             "transform": {"ZoomX": 1.2, "ZoomY": 1.2}},
            {"media": VIDEO, "track": 1, "at_seconds": 3, "duration_seconds": 2},
            {"media": AUDIO, "kind": "audio", "track": 1, "at_seconds": 0},
        ],
        "markers": [{"at_seconds": 0, "name": "Open"}],
    }, still_cache_dir=str(tmp_path))

    try:
        video = api.get_timeline_items_on_track("video", 1)
        assert [c.duration_frames for c in video] == [72, 48]
        assert [c.start_frame for c in video] == [0, 72]
        assert len(api.get_timeline_items_on_track("audio", 1)) == 1
        assert [m.frame for m in api.get_markers()] == [0]
        assert any("is a still" in w for w in result["warnings"])
    finally:
        api.delete_timeline(name)


def test_build_timeline_refuses_to_overwrite(api):
    from resolve_mcp.builder import PlanError, build_timeline

    name = "ZZ_exists_check"
    if name not in api.get_timeline_list():
        api.create_timeline(name)
    try:
        with pytest.raises(PlanError, match="already exists"):
            build_timeline(api, {"timeline_name": name, "clips": [{"media": VIDEO}]})
    finally:
        api.delete_timeline(name)


def test_build_timeline_fails_before_mutating_on_bad_media(api):
    from resolve_mcp.builder import PlanError, build_timeline

    name = "ZZ_nomutate_check"
    if name in api.get_timeline_list():
        api.delete_timeline(name)
    with pytest.raises(PlanError, match="neither a media pool item nor an existing file"):
        build_timeline(api, {"timeline_name": name, "clips": [{"media": "ghost.mp4"}]})
    # The timeline must not have been created before the failure.
    assert name not in api.get_timeline_list()
