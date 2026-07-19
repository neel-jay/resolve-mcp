# resolve-mcp

MCP server exposing DaVinci Resolve's scripting API as MCP tools. Built and verified against
**DaVinci Resolve Studio 19.0.1.6**.

## Ground truth

The authoritative API reference ships with Resolve:

```
/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting/README.txt
```

Check it before concluding a method is missing. Line references below point into it.

### Two traps that make working features look broken

These caused an earlier round of this project to record a list of "methods removed in Resolve 19"
that were mostly wrong. Both are properties of the Python bridge, not of any one method.

1. **`hasattr` always returns `True`.** `PyRemoteObject` fabricates attributes on demand, so
   every name appears to exist. Existence can only be established by calling. A method that is
   genuinely absent has the attribute set to `None`, so calling it raises
   `TypeError: 'NoneType' object is not callable`.

2. **`None` does not mean failure.** An unmatched call signature returns `None` instead of
   raising, so a wrong overload is indistinguishable from a missing method. Worse, some
   *successful* setters also return `None` — Fusion's `tool.SetInput()` returns `None` while
   writing correctly. **Verify writes by reading the value back**, which is what
   `_verify_write` in `resolve.py` does.

Use the `probe_api` tool rather than guessing.

## Setup

```bash
uv sync
uv run resolve-mcp --verify      # check the connection
uv run resolve-mcp               # start the stdio server
```

Resolve must be running with **Preferences → General → External Scripting Using → Local**.

Register with an MCP host:

```json
{
  "mcpServers": {
    "resolve-mcp": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/resolve-mcp", "resolve-mcp"],
      "env": {
        "RESOLVE_SCRIPT_API": "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting/Modules"
      }
    }
  }
}
```

## Tests

```bash
uv run pytest tests/ -q                  # all
uv run pytest tests/test_live.py -q      # live; skips if Resolve is unreachable
```

`test_timecode.py`, `test_builder.py` and `test_otio.py` need no Resolve. `test_live.py` drives a
scratch project and asserts on state read back from Resolve. Every test named for an
`EVALUATION.md` item guards a bug that actually shipped.

## Available tools

<!-- TOOL-TABLE-START (checked by tests/test_docs.py; update when tools change) -->
| Category | Tools |
|----------|-------|
| **Info** | `get_version`, `get_current_page`, `open_page`, `probe_api` |
| **Project** | `get_projects`, `get_current_project`, `create_project`, `load_project`, `save_project`, `close_project`, `get_project_setting`, `set_project_setting` |
| **Timeline** | `get_timelines`, `get_current_timeline`, `set_current_timeline`, `create_timeline`, `delete_timeline`, `duplicate_timeline`, `detect_scene_cuts` |
| **Interchange** | `export_timeline`, `import_timeline` |
| **Tracks** | `get_tracks`, `add_track`, `delete_track`, `set_track_name`, `set_track_enabled`, `set_track_locked` |
| **Timeline items** | `get_timeline_items`, `get_all_timeline_items`, `append_to_timeline`, `delete_clips`, `set_clip_transform`, `get_clip_properties`, `set_clip_enabled` |
| **Titles & Fusion** | `insert_title`, `set_title_text`, `insert_generator`, `get_fusion_comp`, `set_fusion_input` |
| **Transitions** | `list_cuts`, `add_transitions` |
| **Batch** | `build_timeline` |
| **Playhead** | `get_playhead`, `set_playhead` |
| **Markers** | `get_markers`, `add_marker`, `delete_marker`, `delete_all_markers` |
| **Media pool** | `get_media_pool_items`, `get_media_pool_folders`, `create_media_pool_folder`, `import_media`, `import_still_with_duration`, `get_media_info`, `find_media_item` |
| **Render** | `get_render_presets`, `apply_render_preset`, `get_render_formats`, `get_render_codecs`, `set_render_format_and_codec`, `set_render_settings`, `add_render_job`, `delete_render_job`, `start_rendering`, `stop_rendering`, `get_render_status`, `render_quick` |
<!-- TOOL-TABLE-END -->

## Preferred workflow

**Use `build_timeline` for anything multi-clip.** It takes the whole edit as one document,
validates it and resolves all media *before* creating anything, then places everything in a
single `AppendToTimeline` call. Assembling a 20-clip video with the granular tools costs 60+
round trips and drifts out of sync; this is one.

```json
{"timeline_name": "Story", "fps": 24, "resolution": "1920x1080",
 "tracks": {"video": 2, "audio": 1},
 "clips": [
   {"media": "wawel.jpg", "track": 1, "at_seconds": 0, "duration_seconds": 6,
    "transform": {"ZoomX": 1.15, "ZoomY": 1.15}},
   {"media": "voiceover.wav", "kind": "audio", "track": 1, "at_seconds": 0}],
 "markers": [{"at_seconds": 0, "name": "Open"}]}
```

Times take either `_frames` or `_seconds` (`at_`, `duration_`, `in_`, `out_`), never both.

## Capability map

### Works, and how

| Capability | Call | Notes |
|---|---|---|
| Place a clip on an exact track | `AppendToTimeline([{clipInfo}])` L211 | The clipInfo overload is the *only* one that accepts `trackIndex`. `AppendToTimeline(item, trackIndex)` is not a real overload and returns `None`. |
| Separate video from audio | `mediaType` in clipInfo | `1` = video only, `2` = audio only. |
| Trim source in/out | `startFrame` / `endFrame` in clipInfo | Video and audio only — see stills below. |
| Position on the timeline | `recordFrame` in clipInfo | Absolute frames, so add `Timeline.GetStartFrame()`. |
| Transform / crop / composite | `TimelineItem.SetProperty` | Ken Burns, PiP, split-screen, blend modes. Note `ZoomGang` is on by default, so setting `ZoomX` also moves `ZoomY`; `set_clip_transform` ungangs automatically when they differ. |
| Title text | `GetFusionCompByIndex(1)` → `FindTool` → `SetInput("StyledText", …)` | `SetInput` returns `None` on success; read back to confirm. |
| Transitions | OTIO round-trip | No transition API exists. See below. |
| Render format | `SetCurrentRenderFormatAndCodec(format, codec)` L179 | `SetRenderSettings({"PresetName": …})` does nothing — `PresetName` is not a settings key. Use `LoadRenderPreset(name)` L169 for presets. |
| Render progress | `GetRenderJobStatus(jobId)` L173 | Takes the **job id string**. Passing a queue index returns `None` — L918 says so explicitly. |
| Delete a timeline | `MediaPool.DeleteTimelines([tl])` L221 | |
| Save the project | `ProjectManager.SaveProject()` L118 | It is on ProjectManager. `Project.SaveProject` is `None`. |

### Genuinely absent (verified by call, not by `hasattr`)

`Project.CreateTimeline`, `Project.DeleteTimeline`, `MediaPool.InsertToTimeline`,
`Timeline.SplitAtPlayhead`, `TimelineItem.GetIndex`. None appear in the API reference either;
they were never part of the documented API rather than removed in v19.

### Real constraints

- **Stills cannot be given a duration.** A still imports as a one-frame source (`Frames: "1"`),
  so in/out points have nothing to cut and Resolve substitutes its own default duration.
  `SetClipProperty("Frames"/"Duration")` returns `False`, and no project setting controls it.
  The fix is to render the still to a real clip first — `import_still_with_duration` does this
  with ffmpeg and caches the result; `build_timeline` does it automatically.
- **Titles cannot be overlaid.** `InsertFusionTitleIntoTimeline` is an *insert* edit at the
  playhead on **video track 1**. It splits the clip underneath, shifts every later clip right,
  and ignores an empty higher track — there is no API to change the target track. `build_timeline`
  checks for this and refuses rather than corrupting the edit. For an overlay title, use the OTIO
  round-trip.
- **`InsertFusionTitleIntoTimeline` accepts any name**, silently inserting an empty placeholder
  for one it does not recognise. `insert_title` detects this (the comp has no TextPlus tool),
  removes the dud and reports the real problem. The non-Fusion `InsertTitleIntoTimeline` does
  return `None` for a bad name.
- **No API for**: razor/split, moving clips between tracks, setting the active track,
  or enumerating installed titles and generators.

### The OTIO round-trip

Transitions and precise structural edits go through export → patch → import
(`src/resolve_mcp/otio.py`):

```
timeline.Export(path, resolve.EXPORT_OTIO)  →  patch JSON  →  MediaPool.ImportTimelineFromFile
```

OTIO rather than FCPXML because it is JSON (patchable without an XML toolchain), it round-trips
clip positions and durations exactly, and **`EXPORT_FCPXML_1_10` fails on this build** while
`FCPXML_1_9` works. Import always creates a *new* timeline; `add_transitions` deletes the
original and renames the new one to match, so it reads as in-place.

A transition straddles its cut, so both clips need at least half its duration as spare media
beyond the cut point.

## User preferences

- Use **VLC**, not QuickTime Player, to open or preview video files.
