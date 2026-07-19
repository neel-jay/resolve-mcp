# resolve-mcp — verified status

Every claim here was checked against a running **DaVinci Resolve Studio 19.0.1.6** and is
covered by a test in `tests/`. Where an earlier conclusion turned out to be wrong, the
correction and its evidence are recorded rather than the claim being quietly deleted.

Run `uv run pytest tests/ -q` to re-verify.

## Root cause of the earlier misdiagnosis

The v1 evaluation recorded a list of methods "removed in Resolve 19". Most were not removed —
they were called with signatures that do not exist. Resolve's Python bridge returns `None` for
an unmatched overload instead of raising, so a wrong call is indistinguishable from a missing
method. Two compounding factors:

- `hasattr()` returns `True` for every name on a `PyRemoteObject`, so it cannot be used to check
  existence.
- Some *successful* setters also return `None` — `tool.SetInput()` writes correctly and returns
  `None` — so "returned None" was doubly unreliable as a failure signal.

The fix, applied throughout: **verify writes by reading them back** (`_verify_write` in
`resolve.py`), and use the `probe_api` tool instead of inferring.

## Previously reported issues

| # | Issue as reported | Verdict | Resolution |
|---|---|---|---|
| 1 | `GetFrameRate()` returns None on empty timelines | Correct | Read `project.GetSetting("timelineFrameRate")`. |
| 2 | `timelineItem.GetIndex()` does not exist | Correct | Use `GetUniqueId()` and `GetTrackTypeAndIndex()`. |
| 3 | `GetStart()`/`GetEnd()` are timecode-absolute | Correct | Offset by `Timeline.GetStartFrame()` — **not** a hardcoded 86400, which is only right at 24fps starting at 01:00:00:00. |
| 4 | Cannot set still duration | **Confirmed, and unfixable via the API** | A still is a one-frame source (`Frames: "1"`), so in/out points have no range to cut. `SetClipProperty` returns `False`; no project setting controls it. The ffmpeg conversion was the correct answer and is now automatic in `build_timeline`. `test_still_gets_exact_duration_via_conversion` |
| 5 | Render format/codec not applied | **Wrong diagnosis** | `SetRenderSettings({"PresetName": …})` does nothing — `PresetName` is not a settings key. Use `SetCurrentRenderFormatAndCodec` (L179) or `LoadRenderPreset` (L169). `test_format_and_codec_applies` |
| 6 | `GetRenderJobStatus` returns None | **Wrong diagnosis** | It takes the **job id string**, not a queue index. L918 states this explicitly. Real percentages now available. `test_render_job_status_by_id` |
| 7 | Video and audio collide on track 1 | **Wrong diagnosis** | `AppendToTimeline`'s clipInfo overload accepts `trackIndex` and `mediaType`. The code used `AppendToTimeline(item, trackIndex)`, which is not a real overload. `test_video_and_audio_land_on_separate_tracks` |
| 8 | Need `set_clip_duration` | Resolved differently | In/out points via clipInfo for video and audio; ffmpeg conversion for stills. |
| 9 | Need render preset support | Done | `apply_render_preset` uses `LoadRenderPreset`. |
| 10 | Need `get_media_info` | Done | `get_media_info` returns full clip properties. `test_get_media_info` |
| 11 | Need better media pool operations | Done | Folder creation and listing registered as tools (previously implemented but never exposed). |
| 12 | Need better Fusion support | **Was reported blocked; it works** | `GetFusionCompByIndex(1)` → `FindTool` → `SetInput("StyledText", …)`. `GetToolList()` returned empty earlier because it was called without arguments. `test_insert_title_and_set_text` |

## Corrections to the v1 "removed in Resolve 19" list

| Claimed removed | Reality |
|---|---|
| `MediaPool.InsertToTimeline` | Absent, but never in the documented API. Use `recordFrame` in clipInfo. |
| `Project.CreateTimeline` / `DeleteTimeline` | Absent, and never documented on Project. Use `MediaPool.CreateEmptyTimeline` / `DeleteTimelines`. |
| `Timeline.SplitAtPlayhead` | Absent, and never documented. No razor API exists. |
| `InsertTitleIntoTimeline` | **Present and working.** `None` meant the title name was not found. `test_basic_title_inserts` |
| `InsertOFXGeneratorIntoTimeline` | **Present.** Same cause. |
| `TimelineItem.GetFusionCompByIndex` | **Present and working**, 1-based. |
| Fusion `GetToolList()` empty | **Works.** Needs the two-argument form for filtering: `GetToolList(False, "TextPlus")`. |
| Titles cannot be placed on a specific track | **Correct**, and now understood: the insert is a ripple edit on video track 1 with no way to retarget. |
| No transition API | **Correct** — closed via the OTIO round-trip. |

## Bugs found during this pass, not previously reported

| Bug | Impact |
|---|---|
| `int("01:00:00:00")` in `get_playhead_position` | Raised, was swallowed by a bare `except`, so **the playhead always read 0**. |
| `set_playhead_position` passed a frame number to `SetCurrentTimecode` | Never worked. |
| Marker frames offset by 86400 both ways | **Every marker was an hour out.** Marker ids are already timeline-relative. |
| `Project.SaveProject()` | Is `None`; `SaveProject` lives on **ProjectManager**. Every save raised `TypeError`. |
| `delete_timeline` used `Project.DeleteTimeline` | Always failed. |
| `add_track` dropped `subTrackType` | Audio tracks were always mono, mangling stereo. |
| `render_quick` polled `IsRenderingInProgress()` immediately | Could report "complete" before the render started; also derived the output path from the wrong job. |
| CLAUDE.md listed 6 tools `server.py` never registered | Sent every session after tools that did not exist. Now guarded by `tests/test_docs.py`. |
| `InsertFusionTitleIntoTimeline` accepts any name | Silently inserts an empty placeholder for an unknown title. Now detected and removed. |

## Current state

**Working:** connect; project and timeline CRUD; frame-accurate multi-track assembly with in/out
points; still durations; transforms, crops and composite modes; title insertion and Fusion text
editing; markers; playhead; scene cut detection; media pool organisation; render with reliable
format, codec and progress; transitions via OTIO; batched `build_timeline`.

**Not possible through this API:** overlaying a title on an existing clip, razor/split, moving a
clip between tracks, setting the active track, enumerating installed titles and generators.
The first three are reachable through the OTIO round-trip; `add_transitions` shows the pattern.

## Conclusion

The server was never as limited as the v1 evaluation concluded — it was calling the API wrongly
and reading `None` as proof of absence. Correcting the call signatures recovered track placement,
in/out points, title text, render control and render progress. The one hard limit that was
correctly identified, still duration, is genuinely unfixable in-API and the ffmpeg workaround was
right all along.

The remaining discipline worth keeping: **never conclude a method is missing from a `None`
return.** Call it, read the result back, and check `README.txt`.
