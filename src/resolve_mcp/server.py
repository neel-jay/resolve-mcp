import json
import logging
import os
import time
from typing import Any

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool, TextContent

from . import otio as _otio
from .builder import build_timeline as _build_timeline
from .resolve import TRANSFORM_PROPERTIES, DaVinciResolve, ResolveError

logger = logging.getLogger(__name__)

app = Server("resolve-mcp")
resolve: DaVinciResolve | None = None


def _get() -> DaVinciResolve:
    global resolve
    if resolve is None:
        resolve = DaVinciResolve()
    return resolve


def _t(text: str) -> list[TextContent]:
    return [TextContent(type="text", text=text)]


def _err(msg: str) -> list[TextContent]:
    return _t(f"Error: {msg}")


def _req(args: dict, key: str) -> Any:
    if key not in args:
        raise ValueError(f"Missing required argument: {key}")
    return args[key]


def _opt(args: dict, key: str, default: Any = None) -> Any:
    value = args.get(key, default)
    return default if value is None else value


TOOLS: list[Tool] = []

STR = {"type": "string"}
INT = {"type": "integer"}
NUM = {"type": "number"}
BOOL = {"type": "boolean"}
TRACK_TYPE = {"type": "string", "enum": ["video", "audio"], "default": "video"}


def tool(name: str, description: str, properties: dict | None = None, required: list[str] | None = None):
    def decorator(fn):
        TOOLS.append(Tool(
            name=name,
            description=description,
            inputSchema={
                "type": "object",
                "properties": properties or {},
                "required": required or [],
            },
        ))
        return fn
    return decorator


# ── Connection and info ──────────────────────────────────────────

@tool("get_version", "Get DaVinci Resolve product name and version string")
async def t_get_version(args):
    api = _get()
    return _t(f"{api.get_product_name()} v{api.get_version_string()}")


@tool("get_current_page", "Get the currently active page name")
async def t_get_current_page(args):
    return _t(f"Page: {_get().get_current_page()}")


@tool("open_page", "Switch to a page in the Resolve UI",
      {"page": {"type": "string", "enum": ["media", "cut", "edit", "fusion", "color", "fairlight", "deliver"]}},
      ["page"])
async def t_open_page(args):
    page = _req(args, "page")
    return _t(f"Switched to {page}.") if _get().open_page(page) else _err(f"Could not switch to {page}.")


@tool("probe_api",
      "Check whether specific Resolve API methods actually work on this build. "
      "Use this instead of assuming a method is missing: Resolve's bridge makes hasattr() "
      "return True for every name, and returns None for unmatched call signatures, so a "
      "None result usually means a wrong signature rather than a removed method.",
      {"object_type": {"type": "string", "enum": ["resolve", "project", "mediapool", "timeline", "timelineitem"]},
       "methods": {"type": "array", "items": STR, "description": "Method names to check"}},
      ["object_type"])
async def t_probe_api(args):
    api = _get()
    obj_type = _req(args, "object_type")
    targets = {
        "resolve": api._resolve,
        "project": api._require_project(),
        "mediapool": api._media_pool(),
        "timeline": api._require_timeline(),
    }
    if obj_type == "timelineitem":
        items = api.get_all_timeline_items()
        found = next((c for tracks in items.values() for cs in tracks.values() for c in cs), None)
        if found is None:
            return _err("No timeline items to probe. Add a clip first.")
        obj = api.find_timeline_item(unique_id=found.unique_id)
    else:
        obj = targets[obj_type]

    methods = _opt(args, "methods", []) or [m for m in dir(obj) if not m.startswith("_")]
    lines = [f"Probing {obj_type} ({len(methods)} method(s)):"]
    for m in sorted(methods):
        attr = getattr(obj, m, None)
        if attr is None:
            lines.append(f"  {m}: ABSENT (attribute is None -- not part of this API)")
        elif callable(attr):
            lines.append(f"  {m}: present and callable")
        else:
            lines.append(f"  {m}: present ({type(attr).__name__})")
    lines.append("\nNote: 'present and callable' does not prove the signature you intend is supported. "
                 "Verify writes by reading the value back.")
    return _t("\n".join(lines))


# ── Project ──────────────────────────────────────────────────────

@tool("get_projects", "List all projects in the current folder")
async def t_get_projects(args):
    projects = _get().get_project_list()
    return _t("Projects:\n" + "\n".join(f"  - {p}" for p in projects) if projects else "No projects found.")


@tool("get_current_project", "Get info about the open project")
async def t_get_current_project(args):
    info = _get().get_current_project()
    if info is None:
        return _t("No project open.")
    return _t(f"Project: {info.name}\nTimelines: {info.timeline_count}\n"
              f"Current timeline: {info.current_timeline or 'none'}\n"
              f"Frame rate: {info.fps}\nRendering: {info.is_rendering}")


@tool("create_project", "Create a new project",
      {"name": STR, "fps": NUM, "resolution": {"type": "string", "description": "e.g. 1920x1080"}}, ["name"])
async def t_create_project(args):
    info = _get().create_project(_req(args, "name"), _opt(args, "fps"), _opt(args, "resolution"))
    return _t(f"Created project '{info.name}' at {info.fps}fps.")


@tool("load_project", "Load an existing project", {"name": STR}, ["name"])
async def t_load_project(args):
    info = _get().load_project(_req(args, "name"))
    return _t(f"Loaded '{info.name}' ({info.timeline_count} timelines).")


@tool("save_project", "Save the current project")
async def t_save_project(args):
    return _t("Saved.") if _get().save_project() else _err("Save failed.")


@tool("close_project", "Close a project", {"name": STR}, ["name"])
async def t_close_project(args):
    return _t("Closed.") if _get().close_project(_req(args, "name")) else _err("Close failed.")


@tool("get_project_setting", "Read a project setting, or all settings if no name is given", {"name": STR})
async def t_get_project_setting(args):
    name = _opt(args, "name")
    value = _get().get_setting(name)
    if name:
        return _t(f"{name} = {value!r}")
    return _t("Project settings:\n" + "\n".join(f"  {k} = {v}" for k, v in sorted((value or {}).items())))


@tool("set_project_setting", "Set a project setting", {"name": STR, "value": STR}, ["name", "value"])
async def t_set_project_setting(args):
    name, value = _req(args, "name"), _req(args, "value")
    return _t(f"Set {name} = {value}") if _get().set_setting(name, value) else _err(f"Resolve rejected {name}={value}.")


# ── Timeline ─────────────────────────────────────────────────────

@tool("get_timelines", "List all timelines in the current project")
async def t_get_timelines(args):
    api = _get()
    names = api.get_timeline_list()
    if not names:
        return _t("No timelines.")
    current = api.get_current_timeline()
    cur = current.name if current else None
    return _t("Timelines:\n" + "\n".join(f"  - {n}{'  <- current' if n == cur else ''}" for n in names))


@tool("get_current_timeline", "Get details about the current timeline")
async def t_get_current_timeline(args):
    info = _get().get_current_timeline()
    if info is None:
        return _t("No active timeline.")
    return _t(f"Name: {info.name}\n"
              f"Duration: {info.duration_frames} frames "
              f"({info.duration_frames / info.fps:.2f}s @ {info.fps}fps)\n"
              f"Video tracks: {info.video_track_count}\nAudio tracks: {info.audio_track_count}\n"
              f"Markers: {info.marker_count}")


@tool("set_current_timeline", "Switch to a different timeline", {"name": STR}, ["name"])
async def t_set_current_timeline(args):
    info = _get().set_current_timeline(_req(args, "name"))
    return _t(f"Switched to '{info.name}' ({info.duration_frames} frames).")


@tool("create_timeline", "Create an empty timeline",
      {"name": STR, "video_tracks": {**INT, "default": 1}, "audio_tracks": {**INT, "default": 1}}, ["name"])
async def t_create_timeline(args):
    info = _get().create_timeline(_req(args, "name"), _opt(args, "video_tracks", 1), _opt(args, "audio_tracks", 1))
    return _t(f"Created '{info.name}' with {info.video_track_count} video / {info.audio_track_count} audio tracks.")


@tool("delete_timeline", "Delete a timeline", {"name": STR}, ["name"])
async def t_delete_timeline(args):
    name = _req(args, "name")
    return _t(f"Deleted '{name}'.") if _get().delete_timeline(name) else _err(f"'{name}' still present after delete.")


@tool("duplicate_timeline", "Duplicate the current timeline", {"name": STR})
async def t_duplicate_timeline(args):
    return _t(f"Created duplicate '{_get().duplicate_timeline(_opt(args, 'name'))}'.")


@tool("detect_scene_cuts", "Run automatic scene cut detection on the current timeline")
async def t_detect_scene_cuts(args):
    return _t("Scene cut detection complete.") if _get().detect_scene_cuts() else _err("Scene cut detection failed.")


@tool("export_timeline",
      "Export the current timeline to an interchange file (FCPXML, OTIO, AAF, EDL, DRT). "
      "Combine with import_timeline to apply edits the scripting API cannot make directly, "
      "such as transitions.",
      {"file_path": STR,
       "export_type": {"type": "string",
                       "enum": ["FCPXML_1_10", "FCPXML_1_9", "FCPXML_1_8", "FCP_7_XML", "OTIO", "DRT", "AAF", "EDL", "TEXT_CSV"],
                       "default": "FCPXML_1_10"}},
      ["file_path"])
async def t_export_timeline(args):
    path = _get().export_timeline(_req(args, "file_path"), _opt(args, "export_type", "FCPXML_1_10"))
    return _t(f"Exported to {path} ({os.path.getsize(path)} bytes).")


@tool("import_timeline",
      "Import a timeline from a file. This creates a NEW timeline; it does not modify the current one.",
      {"file_path": STR, "timeline_name": STR, "import_source_clips": {**BOOL, "default": True}},
      ["file_path"])
async def t_import_timeline(args):
    name = _get().import_timeline(_req(args, "file_path"), _opt(args, "timeline_name"),
                                  _opt(args, "import_source_clips", True))
    return _t(f"Imported as new timeline '{name}'.")


# ── Tracks ───────────────────────────────────────────────────────

@tool("get_tracks", "List tracks on the current timeline", {"track_type": TRACK_TYPE})
async def t_get_tracks(args):
    tt = _opt(args, "track_type", "video")
    tracks = _get().get_track_info(tt)
    if not tracks:
        return _t(f"No {tt} tracks.")
    lines = [f"{tt.title()} tracks:"]
    for tr in tracks:
        flags = "".join([" [locked]" if tr.is_locked else "", " [disabled]" if not tr.is_enabled else ""])
        lines.append(f"  {tr.index}. {tr.name}{flags} - {tr.clip_count} clip(s)")
    return _t("\n".join(lines))


@tool("add_track", "Add a track to the current timeline",
      {"track_type": TRACK_TYPE,
       "sub_track_type": {"type": "string",
                          "description": "Audio only: mono, stereo, 5.1, 7.1, adaptive1-24. Defaults to mono."}})
async def t_add_track(args):
    count = _get().add_track(_opt(args, "track_type", "video"), _opt(args, "sub_track_type"))
    return _t(f"Added track. Total: {count}")


@tool("delete_track", "Delete a track", {"track_type": TRACK_TYPE, "track_index": INT}, ["track_type", "track_index"])
async def t_delete_track(args):
    ok = _get().delete_track(_req(args, "track_type"), _req(args, "track_index"))
    return _t("Track deleted.") if ok else _err("Delete failed.")


@tool("set_track_name", "Rename a track",
      {"track_type": TRACK_TYPE, "track_index": INT, "name": STR}, ["track_type", "track_index", "name"])
async def t_set_track_name(args):
    ok = _get().set_track_name(_req(args, "track_type"), _req(args, "track_index"), _req(args, "name"))
    return _t("Renamed.") if ok else _err("Rename failed.")


@tool("set_track_enabled", "Enable or disable a track",
      {"track_type": TRACK_TYPE, "track_index": INT, "enabled": BOOL}, ["track_type", "track_index", "enabled"])
async def t_set_track_enabled(args):
    ok = _get().set_track_enabled(_req(args, "track_type"), _req(args, "track_index"), _req(args, "enabled"))
    return _t("Updated.") if ok else _err("Failed.")


@tool("set_track_locked", "Lock or unlock a track",
      {"track_type": TRACK_TYPE, "track_index": INT, "locked": BOOL}, ["track_type", "track_index", "locked"])
async def t_set_track_locked(args):
    ok = _get().set_track_locked(_req(args, "track_type"), _req(args, "track_index"), _req(args, "locked"))
    return _t("Updated.") if ok else _err("Failed.")


# ── Timeline items ───────────────────────────────────────────────

@tool("get_timeline_items", "List clips on a track",
      {"track_type": TRACK_TYPE, "track_index": {**INT, "default": 1}})
async def t_get_timeline_items(args):
    api = _get()
    tt, ti = _opt(args, "track_type", "video"), _opt(args, "track_index", 1)
    clips = api.get_timeline_items_on_track(tt, ti)
    if not clips:
        return _t(f"No clips on {tt} track {ti}.")
    fps = api._fps()
    lines = [f"{tt.title()} track {ti}:"]
    for c in clips:
        lines.append(f"  {c.index}. {c.name} [{c.start_frame}-{c.end_frame}] "
                     f"{c.duration_frames}f ({c.duration_frames / fps:.2f}s) id={c.unique_id}")
    return _t("\n".join(lines))


@tool("get_all_timeline_items", "List all clips on every track")
async def t_get_all_timeline_items(args):
    all_items = _get().get_all_timeline_items()
    lines = []
    for tt in ("video", "audio"):
        for ti in sorted(all_items.get(tt, {})):
            clips = all_items[tt][ti]
            if clips:
                lines.append(f"{tt.title()} track {ti}:")
                lines.extend(f"  {c.index}. {c.name} [{c.start_frame}-{c.end_frame}] "
                             f"{c.duration_frames}f id={c.unique_id}" for c in clips)
    return _t("\n".join(lines) if lines else "No clips on the timeline.")


@tool("append_to_timeline",
      "Append a media pool item to the timeline. Supports exact track placement, in/out points "
      "and a record position. Stills are one-frame sources, so use import_still_with_duration "
      "(or build_timeline) when a still needs a specific duration.",
      {"media_pool_item_name": STR,
       "track_index": {**INT, "description": "1-based target track"},
       "media_type": {"type": "string", "enum": ["video", "audio"],
                      "description": "Take only the video or only the audio of the source"},
       "in_frame": {**INT, "description": "Source in point"},
       "out_frame": {**INT, "description": "Source out point (inclusive)"},
       "at_frame": {**INT, "description": "Timeline position, relative to timeline start"}},
      ["media_pool_item_name"])
async def t_append_to_timeline(args):
    api = _get()
    name = _req(args, "media_pool_item_name")
    item = api.require_media_pool_item(name)
    mt = {"video": 1, "audio": 2}.get(_opt(args, "media_type"))
    at = _opt(args, "at_frame")
    items = api.append_media(
        item,
        track_index=_opt(args, "track_index"),
        media_type=mt,
        start_frame=_opt(args, "in_frame"),
        end_frame=_opt(args, "out_frame"),
        record_frame=api.to_absolute(at) if at is not None else None,
    )
    placed = items[0]
    tt, ti = placed.GetTrackTypeAndIndex()
    return _t(f"Appended '{name}' to {tt} track {ti} - {placed.GetDuration()} frames, id={placed.GetUniqueId()}")


@tool("delete_clips", "Delete clips from a track by their 1-based index",
      {"track_type": TRACK_TYPE, "track_index": INT, "item_indices": {"type": "array", "items": INT},
       "ripple": {**BOOL, "default": False, "description": "Close the gap left behind"}},
      ["track_type", "track_index", "item_indices"])
async def t_delete_clips(args):
    ok = _get().delete_clips(_req(args, "track_type"), _req(args, "track_index"),
                             _req(args, "item_indices"), _opt(args, "ripple", False))
    return _t("Deleted.") if ok else _err("Delete failed.")


@tool("set_clip_transform",
      "Set transform, crop and composite properties on a timeline item. This is how to build "
      "picture-in-picture, split-screen, Ken Burns moves and blend modes. "
      f"Supported properties: {', '.join(sorted(TRANSFORM_PROPERTIES))}",
      {"track_type": TRACK_TYPE, "track_index": {**INT, "default": 1},
       "item_index": {**INT, "description": "1-based clip index on the track"},
       "unique_id": {**STR, "description": "Clip id from get_timeline_items (preferred over item_index)"},
       "properties": {"type": "object", "description": "e.g. {\"ZoomX\": 1.2, \"Pan\": 100}"}},
      ["properties"])
async def t_set_clip_transform(args):
    api = _get()
    item = api.find_timeline_item(
        unique_id=_opt(args, "unique_id"),
        track_type=_opt(args, "track_type", "video"),
        track_index=_opt(args, "track_index", 1),
        item_index=_opt(args, "item_index"),
    )
    results = api.set_clip_transform(item, _req(args, "properties"))
    confirmed = [k for k, ok in results.items() if ok]
    failed = [k for k, ok in results.items() if not ok]
    msg = f"Set and verified: {', '.join(confirmed)}." if confirmed else ""
    if failed:
        msg += f"\nNot confirmed (read-back did not match): {', '.join(failed)}."
    return _t(msg)


@tool("get_clip_properties", "Read all transform and composite properties of a timeline item",
      {"track_type": TRACK_TYPE, "track_index": {**INT, "default": 1}, "item_index": INT, "unique_id": STR})
async def t_get_clip_properties(args):
    api = _get()
    item = api.find_timeline_item(
        unique_id=_opt(args, "unique_id"),
        track_type=_opt(args, "track_type", "video"),
        track_index=_opt(args, "track_index", 1),
        item_index=_opt(args, "item_index"),
    )
    props = api.get_clip_properties(item)
    return _t("\n".join(f"  {k} = {v}" for k, v in sorted(props.items())) or "No properties.")


@tool("set_clip_enabled", "Enable or disable a timeline item",
      {"track_type": TRACK_TYPE, "track_index": {**INT, "default": 1}, "item_index": INT,
       "unique_id": STR, "enabled": BOOL}, ["enabled"])
async def t_set_clip_enabled(args):
    api = _get()
    item = api.find_timeline_item(_opt(args, "unique_id"), _opt(args, "track_type", "video"),
                                  _opt(args, "track_index", 1), _opt(args, "item_index"))
    ok = api.set_clip_enabled(item, _req(args, "enabled"))
    return _t("Updated.") if ok else _err("Change was not confirmed on read-back.")


# ── Titles, generators, Fusion ───────────────────────────────────

@tool("insert_title",
      "Insert a title at the playhead on the current video track. The name must match Resolve's "
      "Effects library exactly (e.g. 'Text', 'Text+', 'Lower Third'); there is no API to list them.",
      {"title_name": {**STR, "default": "Text+"},
       "fusion": {**BOOL, "default": True, "description": "Fusion title (Text+) vs basic title (Text)"},
       "text": {**STR, "description": "Text to set on the title after inserting"},
       "at_frame": {**INT, "description": "Move the playhead here first"}})
async def t_insert_title(args):
    api = _get()
    at = _opt(args, "at_frame")
    if at is not None:
        api.set_playhead_position(at)
    name = _opt(args, "title_name", "Text+")
    item = api.insert_title(name, _opt(args, "fusion", True))
    msg = f"Inserted title '{name}' (id={item.GetUniqueId()})."
    text = _opt(args, "text")
    if text:
        msg += (f"\nText set to '{text}' and verified." if api.set_title_text(item, text)
                else f"\nWarning: text write to '{text}' was not confirmed.")
    return _t(msg)


@tool("set_title_text", "Set the text of an existing Fusion title on the timeline",
      {"track_type": TRACK_TYPE, "track_index": {**INT, "default": 1}, "item_index": INT,
       "unique_id": STR, "text": STR,
       "tool_name": {**STR, "description": "Fusion tool to target; auto-detected if omitted"}},
      ["text"])
async def t_set_title_text(args):
    api = _get()
    item = api.find_timeline_item(_opt(args, "unique_id"), _opt(args, "track_type", "video"),
                                  _opt(args, "track_index", 1), _opt(args, "item_index"))
    text = _req(args, "text")
    ok = api.set_title_text(item, text, _opt(args, "tool_name"))
    return _t(f"Text set to '{text}' and verified.") if ok else _err("Text write was not confirmed on read-back.")


@tool("insert_generator", "Insert a generator (e.g. 'Solid Color') at the playhead",
      {"generator_name": STR, "kind": {"type": "string", "enum": ["standard", "fusion", "ofx"], "default": "standard"}},
      ["generator_name"])
async def t_insert_generator(args):
    item = _get().insert_generator(_req(args, "generator_name"), _opt(args, "kind", "standard"))
    return _t(f"Inserted generator '{args['generator_name']}' (id={item.GetUniqueId()}).")


@tool("get_fusion_comp", "Inspect the Fusion composition attached to a timeline item",
      {"track_type": TRACK_TYPE, "track_index": {**INT, "default": 1}, "item_index": INT, "unique_id": STR})
async def t_get_fusion_comp(args):
    api = _get()
    item = api.find_timeline_item(_opt(args, "unique_id"), _opt(args, "track_type", "video"),
                                  _opt(args, "track_index", 1), _opt(args, "item_index"))
    comp = api.get_fusion_comp(item)
    if not comp["exists"]:
        return _t("This item has no Fusion composition.")
    lines = [f"Compositions: {', '.join(comp['comp_names'])}", f"Tools ({comp['tool_count']}):"]
    lines.extend(f"  {t['name']} ({t['type']})" for t in comp["tools"])
    return _t("\n".join(lines))


@tool("set_fusion_input", "Set an input on a Fusion tool inside a timeline item's composition",
      {"track_type": TRACK_TYPE, "track_index": {**INT, "default": 1}, "item_index": INT, "unique_id": STR,
       "tool_name": STR, "input_name": STR, "value": {"description": "String or number"}},
      ["tool_name", "input_name", "value"])
async def t_set_fusion_input(args):
    api = _get()
    item = api.find_timeline_item(_opt(args, "unique_id"), _opt(args, "track_type", "video"),
                                  _opt(args, "track_index", 1), _opt(args, "item_index"))
    ok = api.set_fusion_input(item, _req(args, "tool_name"), _req(args, "input_name"), _req(args, "value"))
    return _t("Set and verified.") if ok else _err("Write was not confirmed on read-back.")


# ── Playhead ─────────────────────────────────────────────────────

@tool("get_playhead", "Get the playhead position in frames, relative to timeline start")
async def t_get_playhead(args):
    api = _get()
    frame = api.get_playhead_position()
    return _t(f"Playhead at frame {frame} ({frame / api._fps():.2f}s)")


@tool("set_playhead", "Move the playhead to a frame relative to timeline start", {"frame": INT}, ["frame"])
async def t_set_playhead(args):
    frame = _req(args, "frame")
    return _t(f"Playhead at frame {frame}.") if _get().set_playhead_position(frame) else _err("Move not confirmed.")


# ── Markers ──────────────────────────────────────────────────────

@tool("get_markers", "List all markers on the current timeline")
async def t_get_markers(args):
    markers = _get().get_markers()
    if not markers:
        return _t("No markers.")
    return _t("Markers:\n" + "\n".join(
        f"  frame {m.frame}: \"{m.name}\" ({m.color}){' - ' + m.note if m.note else ''}" for m in markers))


@tool("add_marker", "Add a marker at a frame relative to timeline start",
      {"frame": INT, "name": STR, "color": {**STR, "default": "Blue"},
       "note": {**STR, "default": ""}, "duration": {**INT, "default": 1}}, ["frame", "name"])
async def t_add_marker(args):
    ok = _get().add_marker(_req(args, "frame"), _req(args, "name"), _opt(args, "color", "Blue"),
                           _opt(args, "note", ""), _opt(args, "duration", 1))
    return _t(f"Marker added at frame {args['frame']}.") if ok else _err(
        "Resolve rejected the marker. A marker may already exist at that frame.")


@tool("delete_marker", "Delete the marker at a frame", {"frame": INT}, ["frame"])
async def t_delete_marker(args):
    return _t("Deleted.") if _get().delete_marker(_req(args, "frame")) else _err("No marker at that frame.")


@tool("delete_all_markers", "Delete all markers from the current timeline")
async def t_delete_all_markers(args):
    return _t("All markers deleted.") if _get().delete_all_markers() else _err("Failed.")


# ── Media pool ───────────────────────────────────────────────────

@tool("get_media_pool_items", "List all media pool items")
async def t_get_media_pool_items(args):
    items = _get().get_media_pool_items()
    if not items:
        return _t("Media pool is empty.")
    lines = ["Media pool:"]
    for it in items:
        extra = f", {it.duration_frames}f" if it.duration_frames else ""
        res = f", {it.resolution}" if it.resolution else ""
        lines.append(f"  - {it.name} ({it.type}{extra}{res}) in {it.folder_path}")
    return _t("\n".join(lines))


@tool("get_media_pool_folders", "List all media pool folders")
async def t_get_media_pool_folders(args):
    return _t("Folders:\n" + "\n".join(f"  - {f}" for f in _get().get_media_pool_folders()))


@tool("create_media_pool_folder", "Create a media pool folder",
      {"name": STR, "parent_path": {**STR, "default": ""}}, ["name"])
async def t_create_media_pool_folder(args):
    ok = _get().create_media_pool_folder(_req(args, "name"), _opt(args, "parent_path", ""))
    return _t(f"Created folder '{args['name']}'.") if ok else _err("Could not create folder.")


@tool("import_media", "Import media files into the media pool",
      {"file_paths": {"type": "array", "items": STR}}, ["file_paths"])
async def t_import_media(args):
    names = _get().import_media(_req(args, "file_paths"))
    return _t(f"Imported {len(names)} file(s): {', '.join(names)}")


@tool("import_still_with_duration",
      "Import a still image as a video clip of an exact duration. Required because a still "
      "imports as a one-frame source, so in/out points cannot extend it and Resolve applies its "
      "own default duration instead. Uses ffmpeg and caches the result.",
      {"image_path": STR, "duration_secs": NUM, "output_dir": {**STR, "default": ""}},
      ["image_path", "duration_secs"])
async def t_import_still_with_duration(args):
    name = _get().import_still_as_video(_req(args, "image_path"), _req(args, "duration_secs"),
                                        _opt(args, "output_dir") or None)
    return _t(f"Imported as '{name}' ({args['duration_secs']}s). Append it with append_to_timeline.")


@tool("get_media_info", "Get full properties (duration, resolution, codec, fps) of a media pool item",
      {"name": STR}, ["name"])
async def t_get_media_info(args):
    info = _get().get_media_info(_req(args, "name"))
    interesting = ["Type", "Frames", "Duration", "FPS", "Resolution", "Video Codec",
                   "Audio Codec", "Audio Ch", "File Path", "Format"]
    lines = [f"  {k} = {info[k]}" for k in interesting if info.get(k)]
    return _t(f"{args['name']}:\n" + "\n".join(lines))


@tool("find_media_item", "Find a media pool item by name", {"name": STR}, ["name"])
async def t_find_media_item(args):
    return await t_get_media_info(args)


# ── Batched build ────────────────────────────────────────────────

@tool("build_timeline",
      "Assemble a complete timeline from one declarative edit plan, instead of dozens of "
      "individual calls. The plan is fully validated and all media resolved before anything is "
      "created, so a bad plan fails without leaving a half-built timeline. Stills with a "
      "requested duration are converted automatically. Times may be given in frames "
      "(at_frames, duration_frames, in_frames, out_frames) or seconds (at_seconds, ...).\n\n"
      "Example:\n"
      "{\"timeline_name\": \"Story\", \"fps\": 24, \"resolution\": \"1920x1080\",\n"
      " \"tracks\": {\"video\": 2, \"audio\": 1},\n"
      " \"clips\": [\n"
      "   {\"media\": \"wawel.jpg\", \"track\": 1, \"at_seconds\": 0, \"duration_seconds\": 3,\n"
      "    \"transform\": {\"ZoomX\": 1.2, \"ZoomY\": 1.2}},\n"
      "   {\"media\": \"voiceover.wav\", \"kind\": \"audio\", \"track\": 1, \"at_seconds\": 0}],\n"
      " \"titles\": [{\"text\": \"Krakow\", \"at_seconds\": 1}],\n"
      " \"markers\": [{\"at_seconds\": 0, \"name\": \"Open\"}]}",
      {"plan": {"type": "object", "description": "The edit plan"},
       "still_cache_dir": {**STR, "description": "Where converted stills are written"}},
      ["plan"])
async def t_build_timeline(args):
    plan = _req(args, "plan")
    if isinstance(plan, str):
        try:
            plan = json.loads(plan)
        except json.JSONDecodeError as e:
            return _err(f"'plan' is a string but not valid JSON: {e}")
    result = _build_timeline(_get(), plan, _opt(args, "still_cache_dir"))
    lines = [f"Built timeline '{result['timeline']}' - "
             f"{result['duration_frames']} frames ({result['duration_seconds']}s)",
             f"Placed {len(result['placed'])} element(s):"]
    lines.extend(f"  - {p}" for p in result["placed"])
    if result["warnings"]:
        lines.append(f"\nWarnings ({len(result['warnings'])}):")
        lines.extend(f"  ! {w}" for w in result["warnings"])
    return _t("\n".join(lines))


# ── Transitions (OTIO round-trip) ────────────────────────────────

@tool("list_cuts",
      "List the cut points on a track, with the clip index and frame of each. "
      "Use this to choose where add_transitions should place a transition.",
      {"track_type": TRACK_TYPE, "track_index": {**INT, "default": 1}})
async def t_list_cuts(args):
    api = _get()
    kind = "Audio" if _opt(args, "track_type", "video") == "audio" else "Video"
    ti = _opt(args, "track_index", 1)
    path = os.path.join("/tmp", "_cuts_probe.otio")
    api.export_timeline(path, "OTIO")
    cuts = _otio.list_cuts(_otio.load(path), kind, ti)
    if not cuts:
        return _t(f"No cuts on {kind.lower()} track {ti} (a cut needs two adjacent clips).")
    lines = [f"Cuts on {kind.lower()} track {ti}:"]
    lines.extend(f"  after clip {c['after_clip_index']} at frame {c['frame']}: "
                 f"{c['from']} -> {c['to']}" for c in cuts)
    return _t("\n".join(lines))


@tool("add_transitions",
      "Add transitions (e.g. cross dissolves) to the current timeline. Resolve has no "
      "transition scripting API, so this works by exporting the timeline to OTIO, inserting "
      "the transitions, and importing it back. A transition straddles the cut, so both clips "
      "need at least half its duration as spare media beyond the cut. "
      "By default the rebuilt timeline replaces the original and keeps its name.",
      {"transitions": {"type": "array", "description":
                       "e.g. [{\"after_clip_index\": 1, \"duration_frames\": 24}]",
                       "items": {"type": "object"}},
       "replace": {**BOOL, "default": True,
                   "description": "Replace the original timeline; if false, a new one is created"}},
      ["transitions"])
async def t_add_transitions(args):
    result = _otio.apply_transitions(_get(), _req(args, "transitions"), _opt(args, "replace", True))
    lines = [f"Timeline '{result['timeline']}' rebuilt with {len(result['applied'])} transition(s):"]
    lines.extend(f"  - {a}" for a in result["applied"])
    if not result["replaced_original"]:
        lines.append("The original timeline was left in place.")
    return _t("\n".join(lines))


# ── Render ───────────────────────────────────────────────────────

@tool("get_render_presets", "List available render presets")
async def t_get_render_presets(args):
    presets = _get().get_render_presets()
    return _t("Render presets:\n" + "\n".join(f"  - {p}" for p in presets) if presets else "No presets.")


@tool("apply_render_preset", "Apply a render preset by name", {"preset_name": STR}, ["preset_name"])
async def t_apply_render_preset(args):
    _get().apply_render_preset(_req(args, "preset_name"))
    return _t(f"Applied preset '{args['preset_name']}'.")


@tool("get_render_formats", "List available render formats and their file extensions")
async def t_get_render_formats(args):
    formats = _get().get_render_formats()
    return _t("Formats (name -> extension):\n" + "\n".join(f"  {k} -> {v}" for k, v in sorted(formats.items())))


@tool("get_render_codecs", "List codecs available for a render format", {"render_format": STR}, ["render_format"])
async def t_get_render_codecs(args):
    codecs = _get().get_render_codecs(_req(args, "render_format"))
    return _t(f"Codecs for {args['render_format']}:\n" +
              "\n".join(f"  {desc} -> {name}" for desc, name in sorted(codecs.items())))


@tool("set_render_format_and_codec",
      "Set the render format and codec. This is the reliable way to control the output "
      "container: PresetName is not a valid render setting key, so passing it to "
      "set_render_settings silently leaves the format unchanged.",
      {"render_format": {**STR, "description": "e.g. mp4, mov, mxf"},
       "codec": {**STR, "description": "e.g. H264, H265, ProRes"}},
      ["render_format", "codec"])
async def t_set_render_format_and_codec(args):
    fmt, codec = _req(args, "render_format"), _req(args, "codec")
    ok = _get().set_format_and_codec(fmt, codec)
    return _t(f"Render format set to {fmt}/{codec} and verified.") if ok else _err(
        f"Resolve accepted but did not report {fmt}/{codec}.")


@tool("set_render_settings", "Set render settings such as the target directory and filename",
      {"TargetDir": STR, "OutputFilename": STR, "MarkIn": INT, "MarkOut": INT,
       "FormatWidth": INT, "FormatHeight": INT, "FrameRate": NUM,
       "ExportVideo": BOOL, "ExportAudio": BOOL})
async def t_set_render_settings(args):
    settings = {k: v for k, v in args.items() if v is not None}
    if not settings:
        return _err("No settings given.")
    return _t(f"Applied: {', '.join(settings)}") if _get().set_render_settings(settings) else _err(
        "Resolve rejected the settings.")


@tool("add_render_job", "Add the current timeline to the render queue")
async def t_add_render_job(args):
    return _t(f"Render job added. Job id: {_get().add_render_job()}")


@tool("delete_render_job", "Remove a render job from the queue by its job id", {"job_id": STR}, ["job_id"])
async def t_delete_render_job(args):
    return _t("Job deleted.") if _get().delete_render_job(_req(args, "job_id")) else _err("Delete failed.")


@tool("start_rendering", "Start all queued render jobs")
async def t_start_rendering(args):
    return _t("Rendering started.") if _get().start_rendering() else _err(
        "Could not start rendering. Check that the queue is not empty.")


@tool("stop_rendering", "Stop the current render")
async def t_stop_rendering(args):
    _get().stop_rendering()
    return _t("Stop requested.")


@tool("get_render_status", "Check render progress and list queued jobs with real completion percentages")
async def t_get_render_status(args):
    api = _get()
    jobs = api.get_render_jobs()
    lines = [f"Rendering in progress: {api.is_rendering()}"]
    if not jobs:
        lines.append("No render jobs queued.")
    for j in jobs:
        lines.append(f"  [{j.index}] {j.output_filename or '(unnamed)'} -> {j.target_dir}\n"
                     f"      {j.format}/{j.codec} | {j.status} {j.completion}% | id={j.job_id}")
    return _t("\n".join(lines))


@tool("render_quick",
      "Set output, queue the current timeline, render, and wait for completion. "
      "Give either a preset name or an explicit format and codec.",
      {"target_dir": STR, "output_filename": STR,
       "preset_name": STR, "render_format": STR, "codec": STR,
       "wait_secs": {**INT, "default": 300}},
      ["target_dir", "output_filename"])
async def t_render_quick(args):
    api = _get()
    tdir, fname = _req(args, "target_dir"), _req(args, "output_filename")
    preset, fmt, codec = _opt(args, "preset_name"), _opt(args, "render_format"), _opt(args, "codec")

    if not preset and not (fmt and codec):
        return _err("Give either preset_name, or both render_format and codec.")
    if preset:
        api.apply_render_preset(preset)
    if fmt and codec:
        api.set_format_and_codec(fmt, codec)

    if not os.path.isdir(tdir):
        return _err(f"Target directory does not exist: {tdir}")
    api.set_render_settings({"TargetDir": tdir, "OutputFilename": fname})

    job_id = api.add_render_job()
    if not api.start_rendering():
        return _err("Resolve did not start rendering.")

    # Poll the job's own status rather than IsRenderingInProgress, which can
    # still read False in the moment right after StartRendering returns.
    wait = _opt(args, "wait_secs", 300)
    deadline = time.time() + wait
    status = {}
    while time.time() < deadline:
        time.sleep(2)
        status = api.get_render_job_status(job_id)
        if status.get("JobStatus") in ("Complete", "Failed", "Cancelled"):
            break

    job_status = status.get("JobStatus", "Unknown")
    pct = status.get("CompletionPercentage", 0)
    job = next((j for j in api.get_render_jobs() if j.job_id == job_id), None)
    out_path = os.path.join(job.target_dir, job.output_filename) if job else os.path.join(tdir, fname)
    exists = os.path.isfile(out_path)
    size = os.path.getsize(out_path) / 1024 / 1024 if exists else 0

    if job_status != "Complete":
        return _err(f"Render {job_status.lower()} at {pct}%. Expected output: {out_path}")
    return _t(f"Render complete.\nFile: {out_path}\nSize: {size:.1f} MB\nExists: {exists}")


# ── Registration ─────────────────────────────────────────────────

@app.list_tools()
async def list_tools() -> list[Tool]:
    return TOOLS


@app.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    handler = _handlers.get(name)
    if handler is None:
        return _err(f"Unknown tool: {name}")
    try:
        return await handler(arguments or {})
    except (ResolveError, ValueError) as e:
        return _err(str(e))
    except Exception as e:
        logger.exception("Error in tool '%s'", name)
        return _err(f"Internal error in {name}: {e}")


_handlers = {t.name: globals()[f"t_{t.name}"] for t in TOOLS}
