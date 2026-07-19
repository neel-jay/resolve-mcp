"""Timecode conversion.

Kept free of any Resolve dependency so it can be unit tested without the
application running. Resolve reports and accepts playhead positions as timecode
strings (e.g. "01:00:00:00"), never as integers -- the previous implementation
called int() on a timecode string, which raised, was swallowed, and made every
playhead read return 0.
"""

from __future__ import annotations


def is_drop_frame_rate(fps: float) -> bool:
    """Drop-frame applies to the NTSC rates (29.97, 59.94)."""
    return abs(fps - 29.97) < 0.01 or abs(fps - 59.94) < 0.01


def nominal_fps(fps: float) -> int:
    """Timecode counts in whole frames: 23.976 -> 24, 29.97 -> 30."""
    return int(round(fps))


def frames_to_tc(frames: int, fps: float, drop_frame: bool | None = None) -> str:
    """Convert a frame count to a timecode string.

    Drop-frame timecode uses ';' before the frame field, matching Resolve.
    """
    if frames < 0:
        raise ValueError(f"frame count must be non-negative, got {frames}")
    nfps = nominal_fps(fps)
    if nfps <= 0:
        raise ValueError(f"invalid fps: {fps}")
    df = is_drop_frame_rate(fps) if drop_frame is None else drop_frame

    if df:
        # Standard SMPTE drop-frame: skip 2 frame *labels* per minute (4 at
        # 59.94), except on every tenth minute. Renumbering only -- no frames
        # are actually dropped, so this shifts labels, not content.
        drop_per_min = 2 * (nfps // 30)
        frames_per_min = nfps * 60 - drop_per_min
        frames_per_10min = nfps * 600 - drop_per_min * 9

        blocks, rem = divmod(frames, frames_per_10min)
        frames += drop_per_min * 9 * blocks
        if rem > drop_per_min:
            frames += drop_per_min * ((rem - drop_per_min) // frames_per_min)

    f = frames % nfps
    total_seconds = frames // nfps
    s = total_seconds % 60
    m = (total_seconds // 60) % 60
    h = total_seconds // 3600
    sep = ";" if df else ":"
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{f:02d}"


def tc_to_frames(tc: str, fps: float) -> int:
    """Convert a timecode string to a frame count.

    Accepts both ':' and ';' as the frame separator; ';' forces drop-frame.
    """
    if not tc or not isinstance(tc, str):
        raise ValueError(f"invalid timecode: {tc!r}")
    df = ";" in tc
    parts = tc.replace(";", ":").split(":")
    if len(parts) != 4:
        raise ValueError(f"expected HH:MM:SS:FF, got {tc!r}")
    try:
        h, m, s, f = (int(x) for x in parts)
    except ValueError:
        raise ValueError(f"non-numeric timecode field in {tc!r}")

    nfps = nominal_fps(fps)
    if not df:
        df = is_drop_frame_rate(fps)
    if f >= nfps:
        raise ValueError(f"frame field {f} out of range for {nfps}fps in {tc!r}")

    frames = ((h * 60 + m) * 60 + s) * nfps + f
    if df:
        drop_per_min = 2 * (nfps // 30)
        total_minutes = h * 60 + m
        frames -= drop_per_min * (total_minutes - total_minutes // 10)
    return frames


def build_clip_info(
    media_pool_item,
    start_frame: int | None = None,
    end_frame: int | None = None,
    record_frame: int | None = None,
    media_type: int | None = None,
    track_index: int | None = None,
) -> dict:
    """Build a clipInfo dict for MediaPool.AppendToTimeline.

    Resolve rejects the whole call if a key is present with a None value, so
    unset keys must be omitted entirely rather than passed as None.

    mediaType: 1 = video only, 2 = audio only. Omit for both.
    """
    info = {
        "mediaPoolItem": media_pool_item,
        "startFrame": start_frame,
        "endFrame": end_frame,
        "recordFrame": record_frame,
        "mediaType": media_type,
        "trackIndex": track_index,
    }
    return {k: v for k, v in info.items() if v is not None}
