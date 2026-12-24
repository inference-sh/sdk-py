"""Drive a sandbox's desktop from Anthropic's computer-use tool.

``AnthropicComputer(sandbox).run(tool_input)`` takes the input of a
``computer`` tool call (``{"action": "left_click", "coordinate": [x, y]}``)
and returns the tool result's content blocks: a text block with what the
action reports, and the screenshot after it as an image block. Every action
maps onto one ``sandbox.desktop.act``; coordinates are the screenshot's
pixels on both sides, so they pass through unchanged.

``tool_param()`` is the tool definition for a request, sized from a first
screenshot.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Dict, List, Optional, Tuple

from .sandbox import SandboxError

_CLICKS = {
    "left_click": ("left", 1),
    "right_click": ("right", 1),
    "middle_click": ("middle", 1),
    "double_click": ("left", 2),
    "triple_click": ("left", 3),
}


def _point(value: Any, name: str) -> Tuple[int, int]:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise SandboxError(f"{name} must be [x, y]")
    return int(value[0]), int(value[1])


def action_for(tool_input: Dict[str, Any], max_side: Optional[int] = None) -> Tuple[Optional[Dict[str, Any]], float]:
    """The desktop action for one computer tool call, and how long to wait
    before it (``wait``). A ``wait`` alone is a screenshot after the pause."""
    a = tool_input.get("action")
    out: Dict[str, Any] = {"screenshot": True}
    pause = 0.0
    if "coordinate" in tool_input and tool_input["coordinate"] is not None:
        out["x"], out["y"] = _point(tool_input["coordinate"], "coordinate")
    if a in _CLICKS:
        out["kind"] = "click"
        out["button"], out["count"] = _CLICKS[a]
        if tool_input.get("text"):
            out["keys"] = tool_input["text"]
    elif a == "mouse_move":
        out["kind"] = "move"
    elif a == "left_click_drag":
        out["kind"] = "drag"
        out["x"], out["y"] = _point(tool_input.get("start_coordinate"), "start_coordinate")
        out["to_x"], out["to_y"] = _point(tool_input.get("coordinate"), "coordinate")
    elif a in ("left_mouse_down", "left_mouse_up"):
        out["kind"] = "down" if a == "left_mouse_down" else "up"
    elif a == "scroll":
        out["kind"] = "scroll"
        out["direction"] = tool_input.get("scroll_direction") or "down"
        out["amount"] = int(tool_input.get("scroll_amount") or 3)
        if tool_input.get("text"):
            out["keys"] = tool_input["text"]
    elif a == "type":
        out["kind"] = "type"
        out["text"] = tool_input.get("text") or ""
    elif a == "key":
        out["kind"] = "key"
        out["keys"] = tool_input.get("text") or ""
    elif a == "hold_key":
        out["kind"] = "key"
        out["keys"] = tool_input.get("text") or ""
        out["hold_ms"] = int(float(tool_input.get("duration") or 1) * 1000)
    elif a == "wait":
        pause = float(tool_input.get("duration") or 1)
        out = {"kind": "screenshot"}
    elif a in ("screenshot", "cursor_position"):
        out = {"kind": "screenshot"}
    elif a == "zoom":
        r = tool_input.get("region")
        if not isinstance(r, (list, tuple)) or len(r) != 4:
            raise SandboxError("zoom needs region [x1, y1, x2, y2]")
        x1, y1, x2, y2 = (int(v) for v in r)
        out = {"kind": "screenshot", "region": {"x": x1, "y": y1, "w": x2 - x1, "h": y2 - y1}}
    else:
        raise SandboxError(f"unknown computer action {a!r}")
    if max_side:
        out["max_side"] = max_side
    return out, pause


def content_for(tool_input: Dict[str, Any], result: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The tool result's content blocks for a desktop action's result."""
    shot = dict(result.get("screenshot") or {})
    data = shot.pop("data", None)
    facts = {k: v for k, v in result.items() if k != "screenshot"}
    if shot:
        facts["screenshot"] = shot
    if tool_input.get("action") == "cursor_position":
        cur = result.get("cursor") or {}
        blocks: List[Dict[str, Any]] = [{"type": "text", "text": f"X={cur.get('x')},Y={cur.get('y')}"}]
    else:
        blocks = [{"type": "text", "text": json.dumps(facts)}]
    if data:
        blocks.append({"type": "image", "source": {"type": "base64", "media_type": shot.get("content_type", "image/jpeg"), "data": data}})
    return blocks


class AnthropicComputer:
    """Anthropic's ``computer`` tool on a ``Sandbox``'s desktop."""

    def __init__(self, sandbox: Any, *, max_side: Optional[int] = None) -> None:
        self.sandbox = sandbox
        self.max_side = max_side

    def tool_param(self, tool_type: str = "computer_20250124", name: str = "computer") -> Dict[str, Any]:
        """The tool for a Messages request, its display the screenshot's size."""
        res = self.sandbox.desktop.screenshot(max_side=self.max_side)
        img = res.get("image") or {}
        return {"type": tool_type, "name": name, "display_width_px": img.get("w"), "display_height_px": img.get("h")}

    def run(self, tool_input: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Do one computer tool call; returns its result's content blocks."""
        action, pause = action_for(tool_input, self.max_side)
        if pause:
            time.sleep(pause)
        return content_for(tool_input, self.sandbox.desktop.act(action))


class AsyncAnthropicComputer:
    """Async ``AnthropicComputer`` on an ``AsyncSandbox``."""

    def __init__(self, sandbox: Any, *, max_side: Optional[int] = None) -> None:
        self.sandbox = sandbox
        self.max_side = max_side

    async def tool_param(self, tool_type: str = "computer_20250124", name: str = "computer") -> Dict[str, Any]:
        res = await self.sandbox.desktop.screenshot(max_side=self.max_side)
        img = res.get("image") or {}
        return {"type": tool_type, "name": name, "display_width_px": img.get("w"), "display_height_px": img.get("h")}

    async def run(self, tool_input: Dict[str, Any]) -> List[Dict[str, Any]]:
        action, pause = action_for(tool_input, self.max_side)
        if pause:
            await asyncio.sleep(pause)
        return content_for(tool_input, await self.sandbox.desktop.act(action))
