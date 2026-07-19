"""Batched timeline assembly from a declarative edit plan.

Assembling a 20-clip video through one-operation-per-call tools takes 60+
round trips, each one a chance for the model's idea of timeline state to drift
from Resolve's. This module takes the whole edit as a single document, checks
it completely before touching the project, and applies it in one pass.

Plan validation is pure so it can be unit tested without Resolve running.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Optional

from .resolve import ResolveError, TRANSFORM_PROPERTIES


class PlanError(ResolveError):
    """The edit plan is malformed. Raised before any project mutation."""


@dataclass
class PlannedClip:
    media: str
    track: int = 1
    kind: str = "video"          # "video" or "audio"
    record_frame: Optional[int] = None
    in_frame: Optional[int] = None
    out_frame: Optional[int] = None
    duration_frames: Optional[int] = None
    transform: dict = field(default_factory=dict)
    label: str = ""


@dataclass
class PlannedTitle:
    text: str
    name: str = "Text+"
    fusion: bool = True
    record_frame: Optional[int] = None
    transform: dict = field(default_factory=dict)


@dataclass
class EditPlan:
    timeline_name: str
    fps: float = 24.0
    resolution: Optional[str] = None
    video_tracks: int = 1
    audio_tracks: int = 1
    clips: list[PlannedClip] = field(default_factory=list)
    titles: list[PlannedTitle] = field(default_factory=list)
    markers: list[dict] = field(default_factory=list)


def _to_frames(value: Any, fps: float, label: str) -> int:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise PlanError(f"{label} must be a number, got {value!r}")
    if value < 0:
        raise PlanError(f"{label} must be non-negative, got {value}")
    return int(round(value * fps))


def _resolve_time(spec: dict, base: str, fps: float, label: str) -> Optional[int]:
    """Read a time expressed as either `<base>_frames` or `<base>_seconds`."""
    frames_key, secs_key = f"{base}_frames", f"{base}_seconds"
    has_frames, has_secs = frames_key in spec, secs_key in spec
    if has_frames and has_secs:
        raise PlanError(f"{label}: give either {frames_key} or {secs_key}, not both")
    if has_frames:
        v = spec[frames_key]
        if not isinstance(v, int) or isinstance(v, bool):
            raise PlanError(f"{label}.{frames_key} must be an integer, got {v!r}")
        if v < 0:
            raise PlanError(f"{label}.{frames_key} must be non-negative, got {v}")
        return v
    if has_secs:
        return _to_frames(spec[secs_key], fps, f"{label}.{secs_key}")
    return None


def _validate_transform(transform: Any, label: str) -> dict:
    if not isinstance(transform, dict):
        raise PlanError(f"{label}.transform must be an object, got {type(transform).__name__}")
    unknown = set(transform) - TRANSFORM_PROPERTIES
    if unknown:
        raise PlanError(
            f"{label}.transform has unknown propert{'y' if len(unknown) == 1 else 'ies'}: "
            f"{', '.join(sorted(unknown))}. Supported: {', '.join(sorted(TRANSFORM_PROPERTIES))}"
        )
    return dict(transform)


def parse_plan(plan: dict) -> EditPlan:
    """Validate an edit plan and normalise all times to frames.

    Raises PlanError on the first problem, naming the offending element, so a
    malformed plan fails before any part of it is applied.
    """
    if not isinstance(plan, dict):
        raise PlanError(f"Plan must be an object, got {type(plan).__name__}")

    name = plan.get("timeline_name")
    if not name or not isinstance(name, str):
        raise PlanError("Plan needs a non-empty string 'timeline_name'.")

    fps = plan.get("fps", 24.0)
    if not isinstance(fps, (int, float)) or isinstance(fps, bool) or fps <= 0:
        raise PlanError(f"'fps' must be a positive number, got {fps!r}")
    fps = float(fps)

    resolution = plan.get("resolution")
    if resolution is not None:
        if not isinstance(resolution, str) or "x" not in resolution.lower():
            raise PlanError(f"'resolution' must look like '1920x1080', got {resolution!r}")

    tracks = plan.get("tracks", {})
    if not isinstance(tracks, dict):
        raise PlanError("'tracks' must be an object like {\"video\": 2, \"audio\": 1}")
    video_tracks = tracks.get("video", 1)
    audio_tracks = tracks.get("audio", 1)
    for key, val in (("video", video_tracks), ("audio", audio_tracks)):
        if not isinstance(val, int) or isinstance(val, bool) or val < 1:
            raise PlanError(f"tracks.{key} must be an integer >= 1, got {val!r}")

    raw_clips = plan.get("clips", [])
    if not isinstance(raw_clips, list):
        raise PlanError("'clips' must be a list.")

    clips: list[PlannedClip] = []
    for i, spec in enumerate(raw_clips):
        label = f"clips[{i}]"
        if not isinstance(spec, dict):
            raise PlanError(f"{label} must be an object, got {type(spec).__name__}")
        media = spec.get("media")
        if not media or not isinstance(media, str):
            raise PlanError(f"{label} needs a 'media' name (a media pool item name or file path).")

        kind = spec.get("kind", "video")
        if kind not in ("video", "audio"):
            raise PlanError(f"{label}.kind must be 'video' or 'audio', got {kind!r}")

        track = spec.get("track", 1)
        if not isinstance(track, int) or isinstance(track, bool) or track < 1:
            raise PlanError(f"{label}.track must be an integer >= 1, got {track!r}")
        limit = video_tracks if kind == "video" else audio_tracks
        if track > limit:
            raise PlanError(
                f"{label}.track is {track} but the plan only declares {limit} {kind} track(s). "
                f"Raise tracks.{kind} to at least {track}."
            )

        in_frame = _resolve_time(spec, "in", fps, label)
        out_frame = _resolve_time(spec, "out", fps, label)
        record_frame = _resolve_time(spec, "at", fps, label)
        duration = _resolve_time(spec, "duration", fps, label)

        if in_frame is not None and out_frame is not None and out_frame < in_frame:
            raise PlanError(f"{label}: out ({out_frame}) is before in ({in_frame}).")
        if duration is not None and duration < 1:
            raise PlanError(f"{label}: duration resolves to {duration} frames; must be at least 1.")
        if duration is not None and out_frame is not None:
            raise PlanError(f"{label}: give either a duration or an out point, not both.")

        clips.append(PlannedClip(
            media=media,
            track=track,
            kind=kind,
            record_frame=record_frame,
            in_frame=in_frame,
            out_frame=out_frame,
            duration_frames=duration,
            transform=_validate_transform(spec.get("transform", {}), label),
            label=label,
        ))

    raw_titles = plan.get("titles", [])
    if not isinstance(raw_titles, list):
        raise PlanError("'titles' must be a list.")
    titles: list[PlannedTitle] = []
    for i, spec in enumerate(raw_titles):
        label = f"titles[{i}]"
        if not isinstance(spec, dict):
            raise PlanError(f"{label} must be an object.")
        text = spec.get("text")
        if not isinstance(text, str) or not text:
            raise PlanError(f"{label} needs non-empty 'text'.")
        titles.append(PlannedTitle(
            text=text,
            name=spec.get("name", "Text+"),
            fusion=bool(spec.get("fusion", True)),
            record_frame=_resolve_time(spec, "at", fps, label),
            transform=_validate_transform(spec.get("transform", {}), label),
        ))

    raw_markers = plan.get("markers", [])
    if not isinstance(raw_markers, list):
        raise PlanError("'markers' must be a list.")
    markers = []
    for i, spec in enumerate(raw_markers):
        label = f"markers[{i}]"
        if not isinstance(spec, dict):
            raise PlanError(f"{label} must be an object.")
        frame = _resolve_time(spec, "at", fps, label)
        if frame is None:
            raise PlanError(f"{label} needs 'at_frames' or 'at_seconds'.")
        markers.append({
            "frame": frame,
            "name": spec.get("name", f"Marker {i + 1}"),
            "color": spec.get("color", "Blue"),
            "note": spec.get("note", ""),
        })

    if not clips and not titles:
        raise PlanError("Plan has nothing to place: both 'clips' and 'titles' are empty.")

    return EditPlan(
        timeline_name=name,
        fps=fps,
        resolution=resolution,
        video_tracks=video_tracks,
        audio_tracks=audio_tracks,
        clips=clips,
        titles=titles,
        markers=markers,
    )


def _content_end(api) -> int:
    """Frame after the last clip on any track, relative to timeline start."""
    layout = api.snapshot_layout()
    if not layout:
        return 0
    start_abs = api._timeline_start()
    return max(end for _, _, _, _, end in layout) - start_abs


def build_timeline(api, plan: dict, still_cache_dir: Optional[str] = None) -> dict:
    """Assemble a timeline from an edit plan.

    Order of operations matters: the plan is fully validated, then all media is
    resolved (importing files and converting stills as needed), and only then
    is the timeline created and populated. A plan that names missing media
    fails before a half-built timeline exists.
    """
    parsed = parse_plan(plan)
    warnings: list[str] = []

    # ---- Resolve every media reference before mutating the project ----
    resolved: dict[int, Any] = {}
    for idx, clip in enumerate(parsed.clips):
        item = api.find_media_pool_item(clip.media)

        if item is None and os.path.isfile(clip.media):
            api.import_media([clip.media])
            item = api.find_media_pool_item(os.path.basename(clip.media))

        if item is None:
            available = [i.name for i in api.get_media_pool_items()]
            raise PlanError(
                f"{clip.label}: '{clip.media}' is neither a media pool item nor an existing file. "
                f"In the media pool: {', '.join(available) or 'nothing'}"
            )

        props = item.GetClipProperty() or {}
        is_still = props.get("Type") == "Still"

        # A still is a one-frame source, so in/out points have no range to cut
        # and Resolve substitutes its own default duration. Render it to a real
        # clip first so the requested duration is actually honoured.
        if is_still and clip.duration_frames:
            path = props.get("File Path")
            if not path:
                raise PlanError(f"{clip.label}: still '{clip.media}' has no file path on disk.")
            secs = clip.duration_frames / parsed.fps
            cache_dir = still_cache_dir or os.path.join(os.path.dirname(path), "_stills")
            converted = api.import_still_as_video(path, secs, cache_dir)
            item = api.require_media_pool_item(converted)
            clip.in_frame = 0
            clip.out_frame = clip.duration_frames - 1
            clip.duration_frames = None
            warnings.append(
                f"{clip.label}: '{clip.media}' is a still, so it was rendered to a "
                f"{secs:g}s clip to honour the requested duration."
            )
        elif is_still:
            warnings.append(
                f"{clip.label}: '{clip.media}' is a still with no duration given; "
                f"Resolve's default still duration applies."
            )

        if clip.duration_frames is not None:
            start = clip.in_frame or 0
            clip.in_frame = start
            clip.out_frame = start + clip.duration_frames - 1
            clip.duration_frames = None

        resolved[idx] = item

    # ---- Create the timeline ----
    if parsed.timeline_name in api.get_timeline_list():
        raise PlanError(
            f"Timeline '{parsed.timeline_name}' already exists. Delete it first or choose "
            f"another name -- refusing to modify an existing timeline implicitly."
        )
    api.set_setting("timelineFrameRate", str(parsed.fps))
    if parsed.resolution:
        w, h = parsed.resolution.lower().split("x")
        api.set_setting("timelineResolutionWidth", w.strip())
        api.set_setting("timelineResolutionHeight", h.strip())
    api.create_timeline(parsed.timeline_name, parsed.video_tracks, parsed.audio_tracks)

    start_abs = api._timeline_start()

    # ---- Place clips in a single AppendToTimeline call ----
    clip_infos = []
    for idx, clip in enumerate(parsed.clips):
        info: dict[str, Any] = {
            "mediaPoolItem": resolved[idx],
            "trackIndex": clip.track,
            "mediaType": 1 if clip.kind == "video" else 2,
        }
        if clip.in_frame is not None:
            info["startFrame"] = clip.in_frame
        if clip.out_frame is not None:
            info["endFrame"] = clip.out_frame
        if clip.record_frame is not None:
            info["recordFrame"] = clip.record_frame + start_abs
        clip_infos.append(info)

    placed_items = api.append_clips(clip_infos) if clip_infos else []
    if len(placed_items) != len(clip_infos):
        warnings.append(
            f"Requested {len(clip_infos)} clips but Resolve placed {len(placed_items)}. "
            f"Overlapping record positions on the same track are the usual cause."
        )

    # ---- Transforms ----
    placed_labels = []
    for item, clip in zip(placed_items, parsed.clips):
        if clip.transform:
            results = api.set_clip_transform(item, clip.transform)
            failed = [k for k, ok in results.items() if not ok]
            if failed:
                warnings.append(f"{clip.label}: could not confirm {', '.join(failed)}.")
        placed_labels.append(f"{clip.media} -> {clip.kind} track {clip.track}")

    # ---- Titles ----
    #
    # Resolve's title insert is an *insert* edit at the playhead on the first
    # video track. It splits whatever sits underneath and shifts every later
    # clip right, and there is no API to target a different track. So a title
    # can only be placed safely where it will not ripple existing content.
    # Each insert is checked against a layout snapshot and rolled back if it
    # disturbed anything, rather than silently corrupting the edit.
    for i, title in enumerate(parsed.titles):
        # Checked up front rather than attempted and undone: a ripple insert
        # splits the clip under the playhead, and deleting the title afterwards
        # closes the gap but leaves the split behind. There is no undo for that
        # through the API, so the unsafe insert must never happen.
        content_end = _content_end(api)
        position = title.record_frame if title.record_frame is not None else content_end
        if position < content_end:
            warnings.append(
                f"titles[{i}] ('{title.text}'): skipped. Placing it at frame {position} would "
                f"split the clip underneath and shift every later clip right. Resolve's title "
                f"insert is always an insert edit on video track 1 and cannot target another "
                f"track, so an overlay title is not possible through this API. Use "
                f"export_timeline / import_timeline to add it as FCPXML, or place the title at "
                f"frame {content_end} or later to have it follow the content as a title card."
            )
            continue

        api.set_playhead_position(position)
        try:
            item = api.insert_title(title.name, fusion=title.fusion)
        except ResolveError as e:
            warnings.append(f"titles[{i}]: {e}")
            continue

        try:
            if not api.set_title_text(item, title.text):
                warnings.append(f"titles[{i}]: text write to '{title.text}' was not confirmed.")
        except ResolveError as e:
            warnings.append(f"titles[{i}]: inserted, but setting text failed: {e}")
        if title.transform:
            api.set_clip_transform(item, title.transform)
        placed_labels.append(f"title '{title.text}'")

    # ---- Markers ----
    for m in parsed.markers:
        if not api.add_marker(m["frame"], m["name"], m["color"], m["note"]):
            warnings.append(f"Marker '{m['name']}' at frame {m['frame']} was rejected.")

    info = api.get_current_timeline()
    return {
        "timeline": parsed.timeline_name,
        "duration_frames": info.duration_frames if info else 0,
        "duration_seconds": round(info.duration_frames / parsed.fps, 2) if info else 0,
        "placed": placed_labels,
        "warnings": warnings,
    }
