"""Tests for inlining take_photo captures as MCP ImageContent blocks.

``_photo_contents`` turns a take_photo text receipt (whose JSON carries
``image_path``) into text + an inline ``ImageContent`` JPEG so LLM
clients actually see the frame. Every failure mode must degrade to the
original text-only receipt — a broken image must never break the tool
call itself. Only files inside the capture directory are eligible, since
``image_path`` originates in a device response.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

from mcp.types import ImageContent, TextContent

from stackchan_mcp import capture_server
from stackchan_mcp.stdio_server import (
    _PHOTO_INLINE_MAX_BYTES,
    _dispatch_mcp_tool,
    _photo_contents,
)

#: Minimal JPEG-ish payload; content is never decoded, only base64'd.
_FAKE_JPEG = b"\xff\xd8\xff\xe0fake-jpeg-body\xff\xd9"


@pytest.fixture()
def capture_dir(tmp_path, monkeypatch):
    """Point the capture directory at tmp_path so fixtures count as inside it."""
    root = tmp_path / "captures"
    root.mkdir()
    monkeypatch.setattr(capture_server, "CAPTURE_DIR", str(root))
    return root


def _receipt(image_path) -> str:
    return json.dumps({"success": True, "image_path": str(image_path)})


def test_inlines_image_alongside_text(capture_dir):
    photo = capture_dir / "capture.jpg"
    photo.write_bytes(_FAKE_JPEG)

    out = _photo_contents(_receipt(photo))

    assert len(out) == 2
    text, image = out
    assert isinstance(text, TextContent)
    assert json.loads(text.text)["image_path"] == str(photo)
    assert isinstance(image, ImageContent)
    assert image.mimeType == "image/jpeg"
    assert base64.b64decode(image.data) == _FAKE_JPEG


def test_receipt_without_image_path_stays_text_only(capture_dir):
    out = _photo_contents(json.dumps({"success": False, "error": "no frame"}))

    assert len(out) == 1
    assert isinstance(out[0], TextContent)


def test_missing_file_degrades_to_text_only(capture_dir):
    out = _photo_contents(_receipt(capture_dir / "gone.jpg"))

    assert len(out) == 1
    assert isinstance(out[0], TextContent)


def test_path_outside_capture_dir_is_refused(capture_dir, tmp_path):
    outside = tmp_path / "secret.txt"
    outside.write_bytes(b"not yours to inline")

    out = _photo_contents(_receipt(outside))

    assert len(out) == 1
    assert isinstance(out[0], TextContent)


def test_symlink_escaping_capture_dir_is_refused(capture_dir, tmp_path):
    target = tmp_path / "outside.jpg"
    target.write_bytes(_FAKE_JPEG)
    link = capture_dir / "sneaky.jpg"
    try:
        link.symlink_to(target)
    except OSError as exc:
        # Windows needs Developer Mode or admin rights to create symlinks.
        pytest.skip(f"cannot create symlinks here: {exc}")

    out = _photo_contents(_receipt(link))

    assert len(out) == 1


def test_oversize_file_is_not_inlined(capture_dir):
    photo = capture_dir / "huge.jpg"
    photo.write_bytes(b"\xff\xd8" + b"x" * _PHOTO_INLINE_MAX_BYTES)

    out = _photo_contents(_receipt(photo))

    assert len(out) == 1


def test_non_jpeg_content_is_not_inlined(capture_dir):
    photo = capture_dir / "odd.jpg"
    photo.write_bytes(b"GIF89a not actually a jpeg")

    out = _photo_contents(_receipt(photo))

    assert len(out) == 1


def test_non_string_image_path_degrades_to_text_only(capture_dir):
    out = _photo_contents(json.dumps({"success": True, "image_path": 1}))

    assert len(out) == 1
    assert isinstance(out[0], TextContent)


def test_empty_file_is_not_inlined(capture_dir):
    photo = capture_dir / "empty.jpg"
    photo.write_bytes(b"")

    out = _photo_contents(_receipt(photo))

    assert len(out) == 1


def test_non_json_receipt_degrades_to_text_only(capture_dir):
    out = _photo_contents("took a photo (not json)")

    assert len(out) == 1
    assert out[0].text == "took a photo (not json)"


class _FakeEsp32:
    """Answers take_photo's nested ESP32 call with a canned receipt."""

    device_connected = True

    def __init__(self, receipt: str):
        self._receipt = receipt
        self.calls: list[tuple[str, dict]] = []

    async def call_tool(self, name, arguments, *, device_id=None):
        self.calls.append((name, arguments))
        return {"content": [{"type": "text", "text": self._receipt}]}, None

    def get_status(self):  # pragma: no cover - not used here
        return {}


class _FakeGateway:
    def __init__(self, receipt: str):
        self.esp32 = _FakeEsp32(receipt)


@pytest.mark.asyncio
async def test_dispatch_take_photo_returns_image_block(capture_dir):
    photo = capture_dir / "capture.jpg"
    photo.write_bytes(_FAKE_JPEG)
    gateway = _FakeGateway(_receipt(photo))

    out = await _dispatch_mcp_tool("take_photo", {}, gateway)

    assert gateway.esp32.calls[0][0] == "self.camera.take_photo"
    assert [type(c) for c in out] == [TextContent, ImageContent]
    assert base64.b64decode(out[1].data) == _FAKE_JPEG


@pytest.mark.asyncio
async def test_dispatch_take_photo_with_numeric_path_still_replies(capture_dir):
    gateway = _FakeGateway(json.dumps({"success": True, "image_path": 1}))

    out = await _dispatch_mcp_tool("take_photo", {}, gateway)

    assert [type(c) for c in out] == [TextContent]


@pytest.mark.asyncio
async def test_dispatch_other_tools_stay_text_only(capture_dir):
    photo = capture_dir / "capture.jpg"
    photo.write_bytes(_FAKE_JPEG)
    gateway = _FakeGateway(_receipt(photo))

    out = await _dispatch_mcp_tool("i2c_scan", {}, gateway)

    assert [type(c) for c in out] == [TextContent]


class _FakeStream:
    def __init__(self, running: bool):
        self.running = running
        self.touched = 0

    def status(self):
        return {"physical_running": self.running}

    def touch(self):
        self.touched += 1


def _frame(sequence: int, device_id: str = "dev-1"):
    from stackchan_mcp.camera_stream import CameraFrame

    return CameraFrame(
        sequence=sequence,
        device_id=device_id,
        captured_at_ms=sequence,
        encoded_at_ms=sequence,
        received_at_ms=sequence,
        width=320,
        height=240,
        quality=40,
        jpeg=_FAKE_JPEG,
    )


async def _streaming_gateway(running: bool, frames: list):
    from stackchan_mcp.camera_stream import LatestCameraFrameStore

    gateway = _FakeGateway(json.dumps({"error": "device asked"}))
    gateway.esp32.camera_stream = _FakeStream(running)
    gateway.esp32.camera_frames = LatestCameraFrameStore()
    for frame in frames:
        await gateway.esp32.camera_frames.publish(frame)
    return gateway


@pytest.mark.asyncio
async def test_take_photo_uses_the_stream_while_it_runs(capture_dir, monkeypatch):
    import stackchan_mcp.stdio_server as stdio_server

    monkeypatch.setattr(stdio_server, "_STREAM_PHOTO_WAIT_S", 0.01)
    gateway = await _streaming_gateway(True, [_frame(1)])

    out = await _dispatch_mcp_tool("take_photo", {"question": "何が見える？"}, gateway)

    assert gateway.esp32.calls == []  # the firmware refuses while streaming
    assert gateway.esp32.camera_stream.touched == 1
    assert [type(c) for c in out] == [TextContent, ImageContent]
    receipt = json.loads(out[0].text)
    assert receipt["source"] == "camera_stream"
    assert receipt["question"] == "何が見える？"
    assert Path(receipt["image_path"]).read_bytes() == _FAKE_JPEG
    assert base64.b64decode(out[1].data) == _FAKE_JPEG


@pytest.mark.asyncio
async def test_take_photo_waits_for_a_newer_frame(capture_dir):
    import asyncio

    gateway = await _streaming_gateway(True, [_frame(1)])
    from dataclasses import replace

    newer = replace(_frame(2), jpeg=_FAKE_JPEG + b"new")

    async def publish_later():
        await asyncio.sleep(0.05)
        await gateway.esp32.camera_frames.publish(newer)

    task = asyncio.create_task(publish_later())
    out = await _dispatch_mcp_tool("take_photo", {"question": "q"}, gateway)
    await task

    assert base64.b64decode(out[1].data) == _FAKE_JPEG + b"new"


@pytest.mark.asyncio
async def test_take_photo_asks_the_device_when_no_stream_runs(capture_dir):
    gateway = await _streaming_gateway(False, [_frame(1)])

    await _dispatch_mcp_tool("take_photo", {"question": "q"}, gateway)

    assert gateway.esp32.calls[0][0] == "self.camera.take_photo"
