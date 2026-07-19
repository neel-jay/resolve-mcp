"""Timeline editing through an OTIO round-trip.

Transitions, razor cuts and cross-track moves have no scripting API at all.
The only route is to export the timeline, edit the interchange document, and
import it back.

OTIO is used rather than FCPXML because it is JSON (so it can be patched
without an XML toolchain), it round-trips clip positions and durations exactly
on Resolve 19, and FCPXML 1.10 export is rejected by this build.

Document manipulation here is pure so it can be unit tested without Resolve.
"""

from __future__ import annotations

import json
from typing import Any

from .resolve import ResolveError

# Resolve maps OTIO's standard dissolve onto its Cross Dissolve.
TRANSITION_TYPES = {
    "cross_dissolve": "SMPTE_Dissolve",
    "dissolve": "SMPTE_Dissolve",
    "smpte_dissolve": "SMPTE_Dissolve",
}


class OtioError(ResolveError):
    pass


def _rational(value: float, rate: float) -> dict:
    return {"OTIO_SCHEMA": "RationalTime.1", "rate": float(rate), "value": float(value)}


def _is_clip(node: dict) -> bool:
    return str(node.get("OTIO_SCHEMA", "")).startswith("Clip")


def _is_transition(node: dict) -> bool:
    return str(node.get("OTIO_SCHEMA", "")).startswith("Transition")


def find_track(doc: dict, kind: str = "Video", index: int = 1) -> dict:
    """Return the index-th track of the given kind ("Video" or "Audio")."""
    tracks = doc.get("tracks", {}).get("children", [])
    matching = [t for t in tracks if t.get("kind") == kind]
    if not 1 <= index <= len(matching):
        raise OtioError(
            f"{kind} track {index} not found; the timeline has {len(matching)} {kind.lower()} track(s)."
        )
    return matching[index - 1]


def list_cuts(doc: dict, kind: str = "Video", index: int = 1) -> list[dict]:
    """Describe every cut point (adjacent clip pair) on a track."""
    children = find_track(doc, kind, index)["children"]
    cuts = []
    position = 0
    clip_number = 0
    for i, node in enumerate(children):
        # A transition overlaps its neighbours rather than occupying time of
        # its own, so it must not advance the position counter.
        if _is_transition(node):
            continue
        duration = node.get("source_range", {}).get("duration", {}).get("value", 0)
        if _is_clip(node):
            clip_number += 1
            following = _next_clip(children, i)
            if following is not None:
                cuts.append({
                    "after_clip_index": clip_number,
                    "frame": int(position + duration),
                    "from": node.get("name"),
                    "to": following.get("name"),
                    "has_transition": _is_transition(children[i + 1]) if i + 1 < len(children) else False,
                })
        position += duration
    return cuts


def _next_clip(children: list, i: int) -> dict | None:
    """The next clip after index i, looking past an intervening transition."""
    for node in children[i + 1:]:
        if _is_transition(node):
            continue
        return node if _is_clip(node) else None
    return None


def inject_transition(doc: dict, after_clip_index: int, duration_frames: int,
                      kind: str = "Video", track_index: int = 1,
                      transition_type: str = "cross_dissolve",
                      name: str = "Cross Dissolve") -> dict:
    """Insert a transition at the cut following the given 1-based clip index.

    The transition straddles the cut, so it needs media on both sides: the
    outgoing clip must have at least duration/2 frames of handle after its out
    point, and the incoming clip the same before its in point. Resolve trims
    into the existing clips rather than extending them.
    """
    if duration_frames < 2:
        raise OtioError(f"Transition duration must be at least 2 frames, got {duration_frames}.")

    otio_type = TRANSITION_TYPES.get(transition_type.lower())
    if otio_type is None:
        raise OtioError(
            f"Unknown transition type '{transition_type}'. Supported: {', '.join(sorted(TRANSITION_TYPES))}"
        )

    track = find_track(doc, kind, track_index)
    children = track["children"]
    rate = doc.get("global_start_time", {}).get("rate", 24.0)

    clip_positions = [i for i, n in enumerate(children) if _is_clip(n)]
    if not 1 <= after_clip_index <= len(clip_positions):
        raise OtioError(
            f"after_clip_index {after_clip_index} is out of range; "
            f"{kind.lower()} track {track_index} has {len(clip_positions)} clip(s)."
        )
    pos = clip_positions[after_clip_index - 1]

    # Checked before the "no following clip" case, otherwise an existing
    # transition sitting on the cut masks itself as a missing clip.
    if pos + 1 < len(children) and _is_transition(children[pos + 1]):
        raise OtioError(f"A transition already exists after clip {after_clip_index}.")
    if _next_clip(children, pos) is None:
        raise OtioError(
            f"Clip {after_clip_index} is not followed by another clip, so there is no cut "
            f"to place a transition on."
        )

    half = duration_frames / 2.0
    children.insert(pos + 1, {
        "OTIO_SCHEMA": "Transition.1",
        "name": name,
        "metadata": {},
        "transition_type": otio_type,
        "in_offset": _rational(half, rate),
        "out_offset": _rational(half, rate),
    })
    return doc


def load(path: str) -> dict:
    with open(path) as f:
        return json.load(f)


def save(doc: dict, path: str) -> str:
    with open(path, "w") as f:
        json.dump(doc, f, indent=1)
    return path


def apply_transitions(api, transitions: list[dict], replace: bool = True,
                      work_dir: str = "/tmp") -> dict:
    """Add transitions to the current timeline via an OTIO round-trip.

    Each entry: {"after_clip_index": int, "duration_frames": int,
                 "track_type": "video"|"audio", "track_index": int,
                 "transition_type": str}

    Import always creates a new timeline. With replace=True the original is
    deleted and the new one takes its name, which approximates an in-place
    edit; the original is left untouched if anything fails.
    """
    import os

    if not transitions:
        raise OtioError("No transitions given.")

    info = api.get_current_timeline()
    if info is None:
        raise OtioError("No active timeline.")
    original = info.name

    export_path = os.path.join(work_dir, f"_rt_{original}.otio")
    api.export_timeline(export_path, "OTIO")
    doc = load(export_path)

    applied = []
    for i, spec in enumerate(transitions):
        kind = "Audio" if spec.get("track_type", "video").lower() == "audio" else "Video"
        inject_transition(
            doc,
            after_clip_index=spec["after_clip_index"],
            duration_frames=spec.get("duration_frames", 24),
            kind=kind,
            track_index=spec.get("track_index", 1),
            transition_type=spec.get("transition_type", "cross_dissolve"),
        )
        applied.append(
            f"{spec.get('transition_type', 'cross_dissolve')} "
            f"({spec.get('duration_frames', 24)}f) after clip {spec['after_clip_index']} "
            f"on {kind.lower()} track {spec.get('track_index', 1)}"
        )

    patched_path = os.path.join(work_dir, f"_rt_{original}_patched.otio")
    save(doc, patched_path)

    temp_name = f"{original}__rt"
    if temp_name in api.get_timeline_list():
        api.delete_timeline(temp_name)
    api.import_timeline(patched_path, temp_name, import_source_clips=False)

    final_name = temp_name
    if replace:
        api.set_current_timeline(original)
        api.delete_timeline(original)
        api.set_current_timeline(temp_name)
        api._require_timeline().SetName(original)
        final_name = original

    api.set_current_timeline(final_name)
    return {"timeline": final_name, "applied": applied, "replaced_original": replace}
