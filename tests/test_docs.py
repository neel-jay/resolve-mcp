"""Keep CLAUDE.md's tool table honest.

The previous CLAUDE.md advertised six tools that server.py never registered
(get_fusion_comp, get_media_pool_folders, create_media_pool_folder,
get_clip_property, get_render_jobs, delete_render_job). The tool table is the
first thing a model reads, so drift there sends every session looking for
tools that do not exist.
"""

import re
from pathlib import Path

from resolve_mcp.server import TOOLS

CLAUDE_MD = Path(__file__).parent.parent / "CLAUDE.md"


def documented_tools() -> set[str]:
    text = CLAUDE_MD.read_text()
    match = re.search(r"<!-- TOOL-TABLE-START.*?-->(.*?)<!-- TOOL-TABLE-END -->", text, re.S)
    assert match, "CLAUDE.md is missing its TOOL-TABLE markers"
    return set(re.findall(r"`(\w+)`", match.group(1)))


def registered_tools() -> set[str]:
    return {t.name for t in TOOLS}


def test_no_documented_tool_is_missing():
    missing = documented_tools() - registered_tools()
    assert not missing, (
        f"CLAUDE.md documents tools that server.py does not register: {sorted(missing)}"
    )


def test_no_registered_tool_is_undocumented():
    undocumented = registered_tools() - documented_tools()
    assert not undocumented, (
        f"server.py registers tools missing from CLAUDE.md's table: {sorted(undocumented)}"
    )


def test_every_tool_has_a_description():
    # Guards against empty or placeholder descriptions. Length is not the
    # point: "Delete a track" is complete. What matters is that the
    # description exists and says more than the tool name already does.
    for t in TOOLS:
        assert t.description, f"{t.name} has no description"
        normalised = t.description.lower().replace(" ", "_").rstrip(".")
        assert normalised != t.name, f"{t.name}'s description just restates its name"


def test_required_args_are_declared_in_schema():
    for t in TOOLS:
        props = set(t.inputSchema.get("properties", {}))
        for required in t.inputSchema.get("required", []):
            assert required in props, f"{t.name}: '{required}' is required but not in properties"


def test_tool_names_are_unique():
    names = [t.name for t in TOOLS]
    assert len(names) == len(set(names))
