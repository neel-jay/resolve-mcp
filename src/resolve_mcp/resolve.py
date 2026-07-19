"""DaVinci Resolve scripting API wrapper.

Ground truth for this module is the reference that ships with Resolve:
  /Library/Application Support/Blackmagic Design/DaVinci Resolve/
      Developer/Scripting/README.txt

Two properties of Resolve's Python bridge shape everything here, and both
previously caused working features to be misdiagnosed as missing:

1. `hasattr` is useless. PyRemoteObject fabricates attributes on demand, so
   every name returns True. Existence can only be established by calling.

2. A None return does not mean failure. Unmatched overloads return None rather
   than raising, and some successful setters (notably Fusion tool SetInput)
   also return None. Writes are therefore verified by reading back, via
   `_verify_write`, not by trusting the return value.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from .timecode import build_clip_info, frames_to_tc, tc_to_frames

logger = logging.getLogger(__name__)


class ResolveError(Exception):
    pass


# Properties accepted by TimelineItem.SetProperty (README "Looking up Timeline
# item properties"). Numeric unless listed in _BOOL_PROPERTIES.
TRANSFORM_PROPERTIES = {
    "Pan", "Tilt", "ZoomX", "ZoomY", "ZoomGang", "RotationAngle",
    "AnchorPointX", "AnchorPointY", "Pitch", "Yaw", "FlipX", "FlipY",
    "CropLeft", "CropRight", "CropTop", "CropBottom", "CropSoftness",
    "CropRetain", "DynamicZoomEase", "CompositeMode", "Opacity",
}
_BOOL_PROPERTIES = {"ZoomGang", "FlipX", "FlipY", "CropRetain"}


@dataclass
class ProjectInfo:
    name: str
    timeline_count: int
    current_timeline: Optional[str]
    is_rendering: bool
    fps: float


@dataclass
class TimelineInfo:
    name: str
    start_frame: int
    end_frame: int
    duration_frames: int
    fps: float
    video_track_count: int
    audio_track_count: int
    marker_count: int


@dataclass
class TrackInfo:
    index: int
    name: str
    type: str
    is_enabled: bool
    is_locked: bool
    clip_count: int


@dataclass
class ClipInfo:
    index: int
    unique_id: Optional[str]
    name: str
    track_type: str
    track_index: int
    start_frame: int
    end_frame: int
    duration_frames: int
    media_type: Optional[str]
    media_pool_item_name: Optional[str]


@dataclass
class MarkerInfo:
    name: str
    frame: int
    color: str
    duration: int
    note: str


@dataclass
class MediaPoolItemInfo:
    name: str
    type: str
    duration_frames: Optional[int]
    folder_path: str
    file_path: Optional[str]
    fps: Optional[str] = None
    resolution: Optional[str] = None


@dataclass
class RenderJobInfo:
    job_id: str
    index: int
    status: str
    completion: int
    target_dir: str
    output_filename: str
    format: Optional[str]
    codec: Optional[str]


@dataclass
class BuildResult:
    """Outcome of a batched timeline build."""
    timeline_name: str
    placed: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


_MODULE_PATHS = {
    "darwin": "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting/Modules",
    "win32": os.path.expandvars(r"%PROGRAMDATA%\Blackmagic Design\DaVinci Resolve\Support\Developer\Scripting\Modules"),
    "linux": "/opt/resolve/Developer/Scripting/Modules",
}


def _find_module() -> Optional[str]:
    env = os.environ.get("RESOLVE_SCRIPT_API")
    if env:
        sub = os.path.join(env, "Modules")
        if os.path.isdir(sub):
            return sub
        if os.path.isdir(env):
            return env
    for p in _MODULE_PATHS.values():
        if os.path.isdir(p):
            return p
    return None


def _import_resolve():
    p = _find_module()
    if p and p not in sys.path:
        sys.path.insert(0, p)
    import DaVinciResolveScript as dvr
    return dvr


def _verify_write(readback, expected, label: str, tolerance: float = 1e-6) -> bool:
    """Confirm a write landed by comparing a read-back value to what was sent.

    Needed because setters in this API may return None on success. Numeric
    comparison is approximate: Resolve stores floats and will return 1.5 for an
    int 1 or a string "1.5".
    """
    if isinstance(expected, bool) or isinstance(readback, bool):
        ok = bool(readback) == bool(expected)
    elif isinstance(expected, (int, float)):
        try:
            ok = abs(float(readback) - float(expected)) <= tolerance
        except (TypeError, ValueError):
            ok = False
    else:
        ok = str(readback) == str(expected)
    if not ok:
        logger.warning("Write not confirmed for %s: sent %r, read back %r", label, expected, readback)
    return ok


def convert_still_to_video(image_path: str, output_path: str, duration_secs: float,
                           fps: int = 24, width: int = 1920, height: int = 1080) -> str:
    """Render a still image to a video file of exact duration via ffmpeg.

    This is not a workaround for a bug -- it is required. A still imports as a
    one-frame source ("Frames": "1"), so AppendToTimeline's startFrame/endFrame
    have no range to cut from and Resolve applies its own default still
    duration instead. SetClipProperty("Frames"/"Duration") returns False.
    Converting to a real video clip gives the still a frame range that
    clipInfo in/out points can then trim precisely.
    """
    if not os.path.isfile(image_path):
        raise ResolveError(f"Image not found: {image_path}")
    scale = (f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
             f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2")
    cmd = [
        "ffmpeg", "-y", "-loop", "1", "-i", image_path,
        "-c:v", "libx264", "-t", f"{duration_secs:.4f}",
        "-pix_fmt", "yuv420p", "-vf", scale, "-r", str(fps), output_path,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise ResolveError(f"ffmpeg failed converting {Path(image_path).name}: {result.stderr[-500:]}")
    if not os.path.isfile(output_path):
        raise ResolveError(f"ffmpeg produced no output at {output_path}")
    logger.info("Converted still %s -> %s (%.2fs)", Path(image_path).name, output_path, duration_secs)
    return output_path


class DaVinciResolve:
    def __init__(self):
        self._resolve: Optional[Any] = None
        self._pm: Optional[Any] = None
        self._project: Optional[Any] = None
        self._connect()

    # ── Connection ────────────────────────────────────────────────

    def _connect(self):
        try:
            dvr = _import_resolve()
            self._resolve = dvr.scriptapp("Resolve")
            if self._resolve is None:
                raise ResolveError(
                    "Cannot connect. Ensure Resolve is running and scripting is enabled "
                    "(Preferences -> General -> External Scripting Using -> Local)."
                )
            self._pm = self._resolve.GetProjectManager()
            self._project = self._pm.GetCurrentProject()
            logger.info("Connected: %s v%s", self._resolve.GetProductName(), self._resolve.GetVersionString())
        except ImportError as e:
            raise ResolveError(f"Cannot import DaVinciResolveScript module: {e}")
        except ResolveError:
            raise
        except Exception as e:
            raise ResolveError(f"Connection failed: {e}")

    def _require_project(self):
        # Re-read rather than trusting the cached handle: the user may have
        # switched projects in the UI since we last looked.
        current = self._pm.GetCurrentProject()
        if current is not None:
            self._project = current
        if self._project is None:
            raise ResolveError("No project open.")
        return self._project

    def _media_pool(self):
        return self._require_project().GetMediaPool()

    def _require_timeline(self):
        tl = self._require_project().GetCurrentTimeline()
        if tl is None:
            raise ResolveError("No active timeline. Create one with create_timeline.")
        return tl

    # ── Frames and timecode ───────────────────────────────────────

    def _fps(self) -> float:
        raw = self._require_project().GetSetting("timelineFrameRate")
        try:
            return float(raw)
        except (TypeError, ValueError):
            logger.warning("timelineFrameRate unreadable (%r), assuming 24", raw)
            return 24.0

    def _timeline_start(self, tl=None) -> int:
        """Absolute frame of the timeline's first frame.

        Resolve timelines conventionally start at 01:00:00:00, but this is
        configurable, so it is read rather than assumed. The previous code
        hardcoded 86400, which is only correct for a 24fps timeline starting at
        one hour.
        """
        tl = tl or self._require_timeline()
        start = tl.GetStartFrame()
        return int(start) if start is not None else 0

    def to_absolute(self, frame: int, tl=None) -> int:
        return frame + self._timeline_start(tl)

    def to_relative(self, frame: int, tl=None) -> int:
        return frame - self._timeline_start(tl)

    # ── Info ──────────────────────────────────────────────────────

    def get_product_name(self) -> str:
        return self._resolve.GetProductName()

    def get_version_string(self) -> str:
        return self._resolve.GetVersionString()

    def get_current_page(self) -> str:
        return self._resolve.GetCurrentPage()

    def open_page(self, page: str) -> bool:
        return bool(self._resolve.OpenPage(page))

    # ── Project ───────────────────────────────────────────────────

    def get_project_list(self) -> list[str]:
        return list(self._pm.GetProjectListInCurrentFolder() or [])

    def get_current_project(self) -> Optional[ProjectInfo]:
        p = self._pm.GetCurrentProject()
        if p is None:
            return None
        self._project = p
        tl = p.GetCurrentTimeline()
        return ProjectInfo(
            name=p.GetName(),
            timeline_count=p.GetTimelineCount(),
            current_timeline=tl.GetName() if tl else None,
            is_rendering=bool(p.IsRenderingInProgress()),
            fps=self._fps(),
        )

    def create_project(self, name: str, fps: Optional[float] = None,
                       resolution: Optional[str] = None) -> ProjectInfo:
        p = self._pm.CreateProject(name)
        if p is None:
            raise ResolveError(
                f"Failed to create project '{name}'. A project with that name may already exist."
            )
        self._project = p
        if fps is not None:
            p.SetSetting("timelineFrameRate", str(fps))
        if resolution:
            try:
                w, h = resolution.lower().split("x")
                p.SetSetting("timelineResolutionWidth", w.strip())
                p.SetSetting("timelineResolutionHeight", h.strip())
            except ValueError:
                raise ResolveError(f"Resolution must look like '1920x1080', got '{resolution}'.")
        info = self.get_current_project()
        assert info is not None
        return info

    def load_project(self, name: str) -> ProjectInfo:
        p = self._pm.LoadProject(name)
        if p is None:
            raise ResolveError(f"Failed to load project '{name}'. Check the name with get_projects.")
        self._project = p
        info = self.get_current_project()
        assert info is not None
        return info

    def save_project(self) -> bool:
        # SaveProject lives on ProjectManager, not Project. Project.SaveProject
        # is None on the bridge, so the previous call raised TypeError.
        return bool(self._pm.SaveProject())

    def close_project(self, name: str) -> bool:
        return bool(self._pm.CloseProject(name))

    def delete_project(self, name: str) -> bool:
        return bool(self._pm.DeleteProject(name))

    def get_setting(self, name: Optional[str] = None):
        return self._require_project().GetSetting(name) if name else self._require_project().GetSetting()

    def set_setting(self, name: str, value: str) -> bool:
        return bool(self._require_project().SetSetting(name, str(value)))

    # ── Timeline ──────────────────────────────────────────────────

    def _find_timeline(self, name: str):
        proj = self._require_project()
        for i in range(proj.GetTimelineCount()):
            tl = proj.GetTimelineByIndex(i + 1)
            if tl and tl.GetName() == name:
                return tl
        return None

    def get_timeline_list(self) -> list[str]:
        proj = self._require_project()
        names = []
        for i in range(proj.GetTimelineCount()):
            tl = proj.GetTimelineByIndex(i + 1)
            if tl:
                names.append(tl.GetName())
        return names

    def get_current_timeline(self) -> Optional[TimelineInfo]:
        tl = self._require_project().GetCurrentTimeline()
        if tl is None:
            return None
        start_abs = self._timeline_start(tl)
        end_abs = tl.GetEndFrame() or start_abs
        return TimelineInfo(
            name=tl.GetName(),
            start_frame=0,
            end_frame=max(0, end_abs - start_abs),
            duration_frames=max(0, end_abs - start_abs),
            fps=self._fps(),
            video_track_count=tl.GetTrackCount("video") or 0,
            audio_track_count=tl.GetTrackCount("audio") or 0,
            marker_count=len(tl.GetMarkers() or {}),
        )

    def set_current_timeline(self, name: str) -> TimelineInfo:
        tl = self._find_timeline(name)
        if tl is None:
            raise ResolveError(f"Timeline '{name}' not found. Available: {', '.join(self.get_timeline_list()) or 'none'}")
        self._require_project().SetCurrentTimeline(tl)
        info = self.get_current_timeline()
        assert info is not None
        return info

    def create_timeline(self, name: str, video_tracks: int = 1, audio_tracks: int = 1) -> TimelineInfo:
        """Create an empty timeline.

        Project.CreateTimeline does not exist (it is None on the bridge and
        absent from the API reference); MediaPool.CreateEmptyTimeline is the
        documented entry point.
        """
        tl = self._media_pool().CreateEmptyTimeline(name)
        if tl is None:
            raise ResolveError(f"Failed to create timeline '{name}'. The name may already be in use.")
        self._require_project().SetCurrentTimeline(tl)
        while tl.GetTrackCount("video") < video_tracks:
            tl.AddTrack("video")
        while tl.GetTrackCount("audio") < audio_tracks:
            tl.AddTrack("audio")
        info = self.get_current_timeline()
        assert info is not None
        return info

    def delete_timeline(self, name: str) -> bool:
        """Delete a timeline via MediaPool.DeleteTimelines.

        Project.DeleteTimeline is None on the bridge and is not part of the
        documented API.
        """
        tl = self._find_timeline(name)
        if tl is None:
            raise ResolveError(f"Timeline '{name}' not found.")
        self._media_pool().DeleteTimelines([tl])
        return self._find_timeline(name) is None

    def duplicate_timeline(self, name: Optional[str] = None) -> str:
        tl = self._require_timeline()
        new = tl.DuplicateTimeline(name) if name else tl.DuplicateTimeline()
        if new is None:
            raise ResolveError("Failed to duplicate timeline.")
        return new.GetName()

    def detect_scene_cuts(self) -> bool:
        return bool(self._require_timeline().DetectSceneCuts())

    def export_timeline(self, file_path: str, export_type: str = "FCPXML_1_10") -> str:
        """Export the current timeline to an interchange file."""
        const = getattr(self._resolve, f"EXPORT_{export_type}", None)
        if const is None:
            raise ResolveError(
                f"Unknown export type '{export_type}'. Try one of: "
                "FCPXML_1_10, FCPXML_1_9, FCPXML_1_8, FCP_7_XML, OTIO, DRT, AAF, EDL, TEXT_CSV."
            )
        ok = self._require_timeline().Export(file_path, const)
        if not ok or not os.path.isfile(file_path):
            raise ResolveError(f"Export failed for type '{export_type}' to {file_path}.")
        return file_path

    def import_timeline(self, file_path: str, timeline_name: Optional[str] = None,
                        import_source_clips: bool = True) -> str:
        """Import a timeline from file. This creates a NEW timeline; it does not
        modify the current one in place."""
        if not os.path.isfile(file_path):
            raise ResolveError(f"File not found: {file_path}")
        opts: dict[str, Any] = {"importSourceClips": import_source_clips}
        if timeline_name:
            opts["timelineName"] = timeline_name
        tl = self._media_pool().ImportTimelineFromFile(file_path, opts)
        if tl is None:
            raise ResolveError(f"Failed to import timeline from {file_path}.")
        return tl.GetName()

    # ── Tracks ────────────────────────────────────────────────────

    def get_track_info(self, track_type: str = "video") -> list[TrackInfo]:
        tl = self._require_timeline()
        tracks = []
        for i in range(1, (tl.GetTrackCount(track_type) or 0) + 1):
            enabled = tl.GetIsTrackEnabled(track_type, i)
            locked = tl.GetIsTrackLocked(track_type, i)
            name = tl.GetTrackName(track_type, i)
            tracks.append(TrackInfo(
                index=i,
                name=name or f"{track_type} {i}",
                type=track_type,
                is_enabled=True if enabled is None else bool(enabled),
                is_locked=False if locked is None else bool(locked),
                clip_count=len(tl.GetItemListInTrack(track_type, i) or []),
            ))
        return tracks

    def add_track(self, track_type: str = "video", sub_track_type: Optional[str] = None) -> int:
        """Add a track. sub_track_type ("stereo", "5.1", "adaptive1", ...) applies
        to audio only and defaults to mono when omitted."""
        tl = self._require_timeline()
        if track_type == "audio" and sub_track_type:
            tl.AddTrack(track_type, sub_track_type)
        else:
            tl.AddTrack(track_type)
        return tl.GetTrackCount(track_type)

    def ensure_tracks(self, track_type: str, count: int, sub_track_type: Optional[str] = None) -> int:
        tl = self._require_timeline()
        while (tl.GetTrackCount(track_type) or 0) < count:
            self.add_track(track_type, sub_track_type)
        return tl.GetTrackCount(track_type)

    def delete_track(self, track_type: str, track_index: int) -> bool:
        return bool(self._require_timeline().DeleteTrack(track_type, track_index))

    def set_track_enabled(self, track_type: str, track_index: int, enabled: bool) -> bool:
        return bool(self._require_timeline().SetTrackEnable(track_type, track_index, enabled))

    def set_track_locked(self, track_type: str, track_index: int, locked: bool) -> bool:
        return bool(self._require_timeline().SetTrackLock(track_type, track_index, locked))

    def set_track_name(self, track_type: str, track_index: int, name: str) -> bool:
        return bool(self._require_timeline().SetTrackName(track_type, track_index, name))

    # ── Timeline items ────────────────────────────────────────────

    def _clip_info(self, item, idx: int, track_type: str, track_index: int, start_abs: int) -> ClipInfo:
        mpi = item.GetMediaPoolItem()
        return ClipInfo(
            index=idx,
            unique_id=item.GetUniqueId(),
            name=item.GetName(),
            track_type=track_type,
            track_index=track_index,
            start_frame=max(0, (item.GetStart() or 0) - start_abs),
            end_frame=max(0, (item.GetEnd() or 0) - start_abs),
            duration_frames=item.GetDuration() or 0,
            media_type=mpi.GetClipProperty("Type") if mpi else None,
            media_pool_item_name=mpi.GetName() if mpi else None,
        )

    def get_timeline_items_on_track(self, track_type: str = "video", track_index: int = 1) -> list[ClipInfo]:
        tl = self._require_timeline()
        start_abs = self._timeline_start(tl)
        items = tl.GetItemListInTrack(track_type, track_index) or []
        return [self._clip_info(it, i + 1, track_type, track_index, start_abs)
                for i, it in enumerate(items)]

    def get_all_timeline_items(self) -> dict[str, dict[int, list[ClipInfo]]]:
        tl = self._require_timeline()
        result: dict[str, dict[int, list[ClipInfo]]] = {}
        for tt in ("video", "audio"):
            result[tt] = {
                i: self.get_timeline_items_on_track(tt, i)
                for i in range(1, (tl.GetTrackCount(tt) or 0) + 1)
            }
        return result

    def find_timeline_item(self, unique_id: Optional[str] = None, track_type: str = "video",
                           track_index: int = 1, item_index: Optional[int] = None):
        """Locate a timeline item by unique id (preferred) or 1-based position."""
        tl = self._require_timeline()
        if unique_id:
            for tt in ("video", "audio"):
                for ti in range(1, (tl.GetTrackCount(tt) or 0) + 1):
                    for it in tl.GetItemListInTrack(tt, ti) or []:
                        if it.GetUniqueId() == unique_id:
                            return it
            raise ResolveError(f"No timeline item with id '{unique_id}'.")
        if item_index is None:
            raise ResolveError("Provide either unique_id or item_index.")
        items = tl.GetItemListInTrack(track_type, track_index) or []
        if not 1 <= item_index <= len(items):
            raise ResolveError(
                f"item_index {item_index} out of range on {track_type} track {track_index} "
                f"({len(items)} clips)."
            )
        return items[item_index - 1]

    def append_clips(self, clip_infos: list[dict]) -> list[Any]:
        """Append clips using the clipInfo overload of AppendToTimeline.

        This overload -- AppendToTimeline([{clipInfo}, ...]) -- is what supports
        trackIndex, mediaType, recordFrame and in/out points. The two-argument
        form AppendToTimeline(item, trackIndex) is not a real overload; calling
        it returns None, which is what made track placement look unsupported.
        """
        if not clip_infos:
            return []
        result = self._media_pool().AppendToTimeline(clip_infos)
        if not result:
            raise ResolveError(
                "AppendToTimeline returned nothing. Common causes: no current timeline, "
                "a trackIndex above the timeline's track count, or a locked track."
            )
        return list(result)

    def append_media(self, media_pool_item, track_index: Optional[int] = None,
                     media_type: Optional[int] = None, start_frame: Optional[int] = None,
                     end_frame: Optional[int] = None, record_frame: Optional[int] = None) -> list[Any]:
        info = build_clip_info(media_pool_item, start_frame, end_frame,
                               record_frame, media_type, track_index)
        return self.append_clips([info])

    def delete_clips(self, track_type: str, track_index: int, item_indices: list[int],
                     ripple: bool = False) -> bool:
        tl = self._require_timeline()
        items = tl.GetItemListInTrack(track_type, track_index) or []
        to_delete = [it for i, it in enumerate(items) if (i + 1) in item_indices]
        if not to_delete:
            raise ResolveError(
                f"No clips matched indices {item_indices} on {track_type} track {track_index} "
                f"({len(items)} clips present)."
            )
        return bool(tl.DeleteClips(to_delete, ripple))

    # ── Clip properties and transforms ────────────────────────────

    def set_clip_transform(self, item, properties: dict) -> dict:
        """Set transform properties on a timeline item, verifying each write.

        Note ZoomGang: while it is on (the default), setting ZoomX also sets
        ZoomY. Setting them to different values requires disabling ZoomGang
        first, which this method does automatically.
        """
        unknown = set(properties) - TRANSFORM_PROPERTIES
        if unknown:
            raise ResolveError(
                f"Unknown transform propert{'y' if len(unknown) == 1 else 'ies'}: "
                f"{', '.join(sorted(unknown))}. Supported: {', '.join(sorted(TRANSFORM_PROPERTIES))}"
            )

        wants_independent_zoom = (
            "ZoomX" in properties and "ZoomY" in properties
            and properties["ZoomX"] != properties["ZoomY"]
            and "ZoomGang" not in properties
        )
        if wants_independent_zoom:
            item.SetProperty("ZoomGang", False)

        results = {}
        for key, value in properties.items():
            value = bool(value) if key in _BOOL_PROPERTIES else value
            item.SetProperty(key, value)
            results[key] = _verify_write(item.GetProperty(key), value, f"TimelineItem.{key}")
        return results

    def get_clip_properties(self, item) -> dict:
        return item.GetProperty() or {}

    def set_clip_enabled(self, item, enabled: bool) -> bool:
        item.SetClipEnabled(enabled)
        return _verify_write(item.GetClipEnabled(), enabled, "SetClipEnabled")

    def set_clip_color(self, item, color: str) -> bool:
        item.SetClipColor(color)
        return _verify_write(item.GetClipColor(), color, "SetClipColor")

    # ── Titles, generators, Fusion ────────────────────────────────

    def insert_title(self, title_name: str, fusion: bool = True):
        """Insert a title at the playhead on the current video track.

        There is no API to enumerate installed titles, so the name must match
        Resolve's Effects library exactly ("Text", "Text+", "Lower Third", ...).

        The two variants fail differently. InsertTitleIntoTimeline returns None
        for an unknown name. InsertFusionTitleIntoTimeline accepts any name and
        silently inserts an empty placeholder carrying that name -- which then
        fails confusingly later when its text cannot be set. That case is
        detected here by checking the composition for a text tool, and the dud
        clip is removed rather than left on the timeline.
        """
        tl = self._require_timeline()
        if not title_name:
            raise ResolveError("title_name must not be empty.")

        if not fusion:
            item = tl.InsertTitleIntoTimeline(title_name)
            if item is None:
                raise ResolveError(
                    f"Resolve did not insert title '{title_name}'. The name must match the "
                    f"Effects library exactly (e.g. 'Text')."
                )
            return item

        item = tl.InsertFusionTitleIntoTimeline(title_name)
        if item is None:
            raise ResolveError(
                f"Resolve did not insert Fusion title '{title_name}'. The name must match "
                f"the Effects library exactly (e.g. 'Text+', 'Lower Third')."
            )

        comp = item.GetFusionCompByIndex(1) if (item.GetFusionCompCount() or 0) else None
        if comp is None or not (comp.GetToolList(False, "TextPlus") or {}):
            tl.DeleteClips([item], False)
            raise ResolveError(
                f"'{title_name}' is not a Fusion title in this installation. Resolve inserted "
                f"an empty placeholder rather than reporting an error, so it has been removed. "
                f"Check the exact name in the Effects library (e.g. 'Text+', 'Lower Third')."
            )
        return item

    def insert_generator(self, generator_name: str, kind: str = "standard"):
        tl = self._require_timeline()
        fn = {
            "standard": tl.InsertGeneratorIntoTimeline,
            "fusion": tl.InsertFusionGeneratorIntoTimeline,
            "ofx": tl.InsertOFXGeneratorIntoTimeline,
        }.get(kind)
        if fn is None:
            raise ResolveError(f"kind must be one of: standard, fusion, ofx (got '{kind}').")
        item = fn(generator_name)
        if item is None:
            raise ResolveError(
                f"Resolve did not insert {kind} generator '{generator_name}'. "
                f"The name must match the Effects library exactly."
            )
        return item

    def set_title_text(self, item, text: str, tool_name: Optional[str] = None) -> bool:
        """Set the text of a Fusion title.

        Reachable through the item's Fusion composition. SetInput returns None
        even on success, so the write is confirmed by reading the input back.
        """
        if (item.GetFusionCompCount() or 0) < 1:
            raise ResolveError("This timeline item has no Fusion composition.")
        comp = item.GetFusionCompByIndex(1)
        if comp is None:
            raise ResolveError("Could not open the item's Fusion composition.")

        tool = None
        if tool_name:
            tool = comp.FindTool(tool_name)
            if tool is None:
                raise ResolveError(f"No Fusion tool named '{tool_name}' in this composition.")
        else:
            for candidate in ("Template", "Text1", "Text+"):
                tool = comp.FindTool(candidate)
                if tool is not None:
                    break
            if tool is None:
                text_tools = comp.GetToolList(False, "TextPlus") or {}
                if not text_tools:
                    available = [t.GetAttrs().get("TOOLS_Name") for t in (comp.GetToolList() or {}).values()]
                    raise ResolveError(
                        f"No text tool found in this composition. Tools present: {available}. "
                        f"Pass tool_name explicitly."
                    )
                tool = list(text_tools.values())[0]

        tool.SetInput("StyledText", text)
        return _verify_write(tool.GetInput("StyledText"), text, "StyledText")

    def set_fusion_input(self, item, tool_name: str, input_name: str, value) -> bool:
        if (item.GetFusionCompCount() or 0) < 1:
            raise ResolveError("This timeline item has no Fusion composition.")
        comp = item.GetFusionCompByIndex(1)
        tool = comp.FindTool(tool_name) if comp else None
        if tool is None:
            raise ResolveError(f"No Fusion tool named '{tool_name}'.")
        tool.SetInput(input_name, value)
        return _verify_write(tool.GetInput(input_name), value, f"{tool_name}.{input_name}")

    def get_fusion_comp(self, item) -> dict:
        count = item.GetFusionCompCount() or 0
        if count < 1:
            return {"exists": False, "tool_count": 0, "tools": []}
        comp = item.GetFusionCompByIndex(1)
        if comp is None:
            return {"exists": False, "tool_count": 0, "tools": []}
        tools = []
        for tid, tool in (comp.GetToolList() or {}).items():
            attrs = tool.GetAttrs() or {}
            tools.append({
                "id": str(tid),
                "name": attrs.get("TOOLS_Name", "Unknown"),
                "type": attrs.get("TOOLS_RegID", "Unknown"),
            })
        return {
            "exists": True,
            "comp_names": item.GetFusionCompNameList() or [],
            "tool_count": len(tools),
            "tools": tools,
        }

    # ── Playhead ──────────────────────────────────────────────────

    def snapshot_layout(self) -> list[tuple]:
        """A comparable summary of every clip position on the timeline.

        Used to detect whether an operation rippled the timeline. Resolve's
        Insert*IntoTimeline calls perform an insert edit at the playhead on the
        first video track, splitting whatever sits under it and pushing all
        later clips right, with no way to target a different track.
        """
        tl = self._require_timeline()
        layout = []
        for tt in ("video", "audio"):
            for ti in range(1, (tl.GetTrackCount(tt) or 0) + 1):
                for it in tl.GetItemListInTrack(tt, ti) or []:
                    layout.append((tt, ti, it.GetUniqueId(), it.GetStart(), it.GetEnd()))
        return sorted(layout)

    def get_playhead_position(self) -> int:
        """Playhead position in frames relative to timeline start.

        GetCurrentTimecode returns a string like "01:00:00:00"; the previous
        implementation called int() on it, which raised, was swallowed by a
        bare except, and returned 0 every time.
        """
        tl = self._require_timeline()
        tc = tl.GetCurrentTimecode()
        if not tc:
            raise ResolveError("Resolve did not report a playhead position.")
        return tc_to_frames(tc, self._fps()) - self._timeline_start(tl)

    def set_playhead_position(self, frame: int) -> bool:
        tl = self._require_timeline()
        fps = self._fps()
        tc = frames_to_tc(frame + self._timeline_start(tl), fps)
        tl.SetCurrentTimecode(tc)
        return _verify_write(tl.GetCurrentTimecode(), tc, "playhead")

    # ── Markers ───────────────────────────────────────────────────

    def get_markers(self) -> list[MarkerInfo]:
        """Timeline markers.

        Marker frame ids are already relative to the timeline start (the API
        reference shows "a single green marker at timeline offset 96"). The
        previous code subtracted a one-hour offset from them, putting every
        reported marker an hour out.
        """
        markers = self._require_timeline().GetMarkers() or {}
        result = [
            MarkerInfo(
                name=data.get("name", ""),
                frame=int(frame),
                color=data.get("color", "Blue"),
                duration=int(data.get("duration", 1)),
                note=data.get("note", ""),
            )
            for frame, data in markers.items()
        ]
        return sorted(result, key=lambda m: m.frame)

    def add_marker(self, frame: int, name: str, color: str = "Blue",
                   note: str = "", duration: int = 1) -> bool:
        return bool(self._require_timeline().AddMarker(frame, color, name, note, duration))

    def delete_marker(self, frame: int) -> bool:
        return bool(self._require_timeline().DeleteMarkerAtFrame(frame))

    def delete_all_markers(self) -> bool:
        return bool(self._require_timeline().DeleteMarkersByColor("All"))

    # ── Media pool ────────────────────────────────────────────────

    def _walk_mp(self, folder, path: str = "") -> list[MediaPoolItemInfo]:
        items = []
        cp = f"{path}/{folder.GetName()}" if path else folder.GetName()
        for clip in folder.GetClipList() or []:
            props = clip.GetClipProperty() or {}
            frames = props.get("Frames")
            try:
                dur = int(frames)
            except (TypeError, ValueError):
                dur = None
            items.append(MediaPoolItemInfo(
                name=clip.GetName(),
                type=props.get("Type", "Unknown"),
                duration_frames=dur,
                folder_path=cp,
                file_path=props.get("File Path"),
                fps=props.get("FPS"),
                resolution=props.get("Resolution"),
            ))
        for sub in folder.GetSubFolderList() or []:
            items.extend(self._walk_mp(sub, cp))
        return items

    def get_media_pool_items(self) -> list[MediaPoolItemInfo]:
        return self._walk_mp(self._media_pool().GetRootFolder())

    def get_media_pool_folders(self) -> list[str]:
        def _walk(f, p=""):
            cp = f"{p}/{f.GetName()}" if p else f.GetName()
            out = [cp]
            for sub in f.GetSubFolderList() or []:
                out.extend(_walk(sub, cp))
            return out
        return _walk(self._media_pool().GetRootFolder())

    def create_media_pool_folder(self, name: str, parent_path: str = "") -> bool:
        mp = self._media_pool()
        folder = mp.GetRootFolder()
        if parent_path:
            for part in parent_path.strip("/").split("/"):
                if part == folder.GetName():
                    continue
                match = next((s for s in folder.GetSubFolderList() or [] if s.GetName() == part), None)
                if match is None:
                    raise ResolveError(f"Parent folder '{parent_path}' not found (missing '{part}').")
                folder = match
        return mp.AddSubFolder(folder, name) is not None

    def import_media(self, file_paths: list[str]) -> list[str]:
        missing = [p for p in file_paths if not os.path.exists(p)]
        if missing:
            raise ResolveError(f"File(s) not found: {', '.join(missing)}")
        imported = self._media_pool().ImportMedia(file_paths)
        if not imported:
            raise ResolveError(
                f"Resolve imported none of the {len(file_paths)} file(s). "
                f"The format may be unsupported or the files already present."
            )
        return [c.GetName() for c in imported]

    def find_media_pool_item(self, name: str):
        def _search(f):
            for clip in f.GetClipList() or []:
                if clip.GetName() == name:
                    return clip
            for sub in f.GetSubFolderList() or []:
                found = _search(sub)
                if found:
                    return found
            return None
        return _search(self._media_pool().GetRootFolder())

    def require_media_pool_item(self, name: str):
        item = self.find_media_pool_item(name)
        if item is None:
            available = [i.name for i in self.get_media_pool_items()]
            raise ResolveError(
                f"'{name}' is not in the media pool. Available: {', '.join(available) or 'nothing imported'}"
            )
        return item

    def get_media_info(self, name: str) -> dict:
        return self.require_media_pool_item(name).GetClipProperty() or {}

    def import_still_as_video(self, image_path: str, duration_secs: float,
                              output_dir: Optional[str] = None) -> str:
        """Convert a still to a video of the given duration and import it.

        Cached on disk by (stem, duration, fps) so repeated builds do not
        re-encode. Returns the media pool item name.
        """
        fps = int(round(self._fps()))
        out_dir = output_dir or str(Path(image_path).parent)
        os.makedirs(out_dir, exist_ok=True)
        stem = Path(image_path).stem
        out = os.path.join(out_dir, f"{stem}__{duration_secs:g}s_{fps}fps.mp4")
        if not os.path.isfile(out):
            convert_still_to_video(image_path, out, duration_secs, fps=fps)
        name = Path(out).name
        if self.find_media_pool_item(name) is None:
            self.import_media([out])
        return name

    # ── Render ────────────────────────────────────────────────────

    def get_render_presets(self) -> list[str]:
        return list(self._require_project().GetRenderPresetList() or [])

    def apply_render_preset(self, preset_name: str) -> bool:
        """Apply a render preset via LoadRenderPreset.

        SetRenderSettings({"PresetName": ...}) does not select a preset --
        PresetName is not a supported render setting key -- which is why
        format and codec appeared not to apply.
        """
        if not self._require_project().LoadRenderPreset(preset_name):
            available = self.get_render_presets()
            raise ResolveError(
                f"Render preset '{preset_name}' not found. Available: {', '.join(available)}"
            )
        return True

    def get_render_formats(self) -> dict:
        """Available formats as {display name: format token}.

        The display name ("MP4", "QuickTime") is what the UI shows; the token
        ("mp4", "mov") is what SetCurrentRenderFormatAndCodec and
        GetRenderCodecs expect.
        """
        return self._require_project().GetRenderFormats() or {}

    def _format_token(self, render_format: str) -> str:
        """Accept either the display name or the token, return the token."""
        formats = self.get_render_formats()
        if render_format in formats.values():
            return render_format
        if render_format in formats:
            return formats[render_format]
        for display, token in formats.items():
            if display.lower() == render_format.lower() or token.lower() == render_format.lower():
                return token
        raise ResolveError(
            f"Unknown render format '{render_format}'. Valid formats (name -> token): "
            + ", ".join(f"{d} -> {t}" for d, t in sorted(formats.items()))
        )

    def get_render_codecs(self, render_format: str) -> dict:
        """Codecs for a format, as {display name: codec token}."""
        token = self._format_token(render_format)
        codecs = self._require_project().GetRenderCodecs(token) or {}
        if not codecs:
            raise ResolveError(f"Resolve reports no codecs for format '{render_format}'.")
        return codecs

    def set_format_and_codec(self, render_format: str, codec: str) -> bool:
        proj = self._require_project()
        token = self._format_token(render_format)
        codecs = self.get_render_codecs(token)
        codec_token = codec if codec in codecs.values() else codecs.get(codec)
        if codec_token is None:
            raise ResolveError(
                f"Codec '{codec}' is not available for format '{render_format}'. Valid codecs "
                f"(name -> token): " + ", ".join(f"{d} -> {t}" for d, t in sorted(codecs.items()))
            )
        proj.SetCurrentRenderFormatAndCodec(token, codec_token)
        current = proj.GetCurrentRenderFormatAndCodec() or {}
        return current.get("format") == token and current.get("codec") == codec_token

    def get_current_format_and_codec(self) -> dict:
        return self._require_project().GetCurrentRenderFormatAndCodec() or {}

    def set_render_settings(self, settings: dict) -> bool:
        return bool(self._require_project().SetRenderSettings(settings))

    def add_render_job(self) -> str:
        job_id = self._require_project().AddRenderJob()
        if not job_id:
            raise ResolveError(
                "Failed to add render job. Set a target directory with set_render_settings first."
            )
        return job_id

    def delete_render_job(self, job_id: str) -> bool:
        return bool(self._require_project().DeleteRenderJob(job_id))

    def start_rendering(self) -> bool:
        return bool(self._require_project().StartRendering())

    def stop_rendering(self) -> bool:
        self._require_project().StopRendering()
        return True

    def is_rendering(self) -> bool:
        return bool(self._require_project().IsRenderingInProgress())

    def get_render_jobs(self) -> list[RenderJobInfo]:
        """Render queue with real per-job status.

        GetRenderJobStatus takes the job's id string. Passing the queue index
        returns None, which is why progress previously read as "Unknown".
        """
        proj = self._require_project()
        jobs = []
        for i, job in enumerate(proj.GetRenderJobList() or []):
            job_id = job.get("JobId", "")
            status = proj.GetRenderJobStatus(job_id) or {}
            jobs.append(RenderJobInfo(
                job_id=job_id,
                index=i,
                status=status.get("JobStatus", "Unknown"),
                completion=status.get("CompletionPercentage", 0),
                target_dir=job.get("TargetDir", ""),
                output_filename=job.get("OutputFilename", ""),
                format=job.get("VideoFormat"),
                codec=job.get("VideoCodec"),
            ))
        return jobs

    def get_render_job_status(self, job_id: str) -> dict:
        status = self._require_project().GetRenderJobStatus(job_id)
        if status is None:
            raise ResolveError(
                f"No status for job id '{job_id}'. GetRenderJobStatus needs the job id "
                f"string from get_render_status, not a queue index."
            )
        return status
