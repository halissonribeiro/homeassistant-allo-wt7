"""Unit tests for the live camera entity's framing and lifecycle helpers."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.allo_wt7.camera import AlloWT7LiveCamera, _mjpeg_part


def _camera(fingerprint_configured: bool = True) -> AlloWT7LiveCamera:
    coordinator = SimpleNamespace(
        video_tls_fingerprint_configured=fingerprint_configured,
        device_info=None,
        async_video_frames=None,
    )
    entry = SimpleNamespace(unique_id="umid1", entry_id="e1")
    return AlloWT7LiveCamera(coordinator, entry, "/usr/bin/ffmpeg")


class _FakeReader:
    """Minimal asyncio.StreamReader stand-in yielding fixed chunks then EOF."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)

    async def read(self, _n: int) -> bytes:
        return self._chunks.pop(0) if self._chunks else b""


def test_mjpeg_part_frames_the_jpeg() -> None:
    part = _mjpeg_part(b"\xff\xd8body\xff\xd9")
    assert part.startswith(b"--frame\r\nContent-Type: image/jpeg\r\n")
    assert b"Content-Length: 8\r\n\r\n" in part
    assert part.endswith(b"\xff\xd9\r\n")


def test_available_follows_fingerprint_configuration() -> None:
    assert _camera(True).available is True
    assert _camera(False).available is False


def test_is_streaming_tracks_live_viewers_only() -> None:
    cam = _camera()
    # Fresh, and after a snapshot-style subscribe/unsubscribe, it is idle.
    assert cam.is_streaming is False
    cam._subscribers.add(object())  # a snapshot reader shares the decoder
    assert cam.is_streaming is False  # but does not count as streaming
    cam._live_viewers = 1
    assert cam.is_streaming is True
    cam._live_viewers = 0
    assert cam.is_streaming is False


async def test_subscribe_without_fingerprint_raises() -> None:
    cam = _camera(fingerprint_configured=False)
    with pytest.raises(HomeAssistantError):
        await cam._subscribe()


async def test_read_jpegs_splits_concatenated_frames() -> None:
    cam = _camera()
    queue: asyncio.Queue = asyncio.Queue()
    cam._subscribers.add(queue)

    jpeg_a = b"\xff\xd8" + b"AAAA" + b"\xff\xd9"
    jpeg_b = b"\xff\xd8" + b"BBBBBB" + b"\xff\xd9"
    # Split across chunk boundaries to exercise the buffering.
    reader = _FakeReader([jpeg_a + jpeg_b[:3], jpeg_b[3:]])

    await cam._read_jpegs(reader)

    assert cam._last_frame == jpeg_b
    assert queue.get_nowait() == jpeg_a
    assert queue.get_nowait() == jpeg_b


def test_publish_drops_oldest_when_queue_is_full() -> None:
    cam = _camera()
    queue: asyncio.Queue = asyncio.Queue(maxsize=1)
    cam._subscribers.add(queue)
    cam._publish(b"first")
    cam._publish(b"second")  # must evict "first", not block
    assert queue.get_nowait() == b"second"
    assert queue.empty()


class _FakeTransport:
    def __init__(self) -> None:
        self.closing = False

    def is_closing(self) -> bool:
        return self.closing


class _FakeResponse:
    """web.StreamResponse stand-in that can simulate a vanished viewer."""

    def __init__(self, *_args, fail_after: int | None = None, **_kwargs) -> None:
        self.parts: list[bytes] = []
        self.fail_after = fail_after

    async def prepare(self, _request) -> None:
        return None

    async def write(self, data: bytes) -> None:
        if self.fail_after is not None and len(self.parts) >= self.fail_after:
            raise ConnectionResetError("Cannot write to closing transport")
        self.parts.append(data)


def _live_camera(monkeypatch, response: _FakeResponse) -> AlloWT7LiveCamera:
    from custom_components.allo_wt7 import camera as camera_mod

    cam = _camera()
    states: list[bool] = []
    cam.async_write_ha_state = lambda: states.append(cam.is_streaming)
    cam.hass = object()
    cam.entity_id = "camera.allo_wt7_live_video"
    cam.states = states

    async def _subscribe():
        queue: asyncio.Queue = asyncio.Queue()
        cam._subscribers.add(queue)
        return queue

    async def _unsubscribe(queue):
        cam._subscribers.discard(queue)

    cam._subscribe = _subscribe
    cam._unsubscribe = _unsubscribe
    monkeypatch.setattr(camera_mod.web, "StreamResponse", lambda **_kw: response)
    return cam


async def test_viewer_disconnect_returns_to_idle(monkeypatch) -> None:
    response = _FakeResponse(fail_after=1)
    cam = _live_camera(monkeypatch, response)
    request = SimpleNamespace(transport=_FakeTransport())

    task = asyncio.create_task(cam.handle_async_mjpeg_stream(request))
    await asyncio.sleep(0)
    assert cam.is_streaming is True
    cam._publish(b"\xff\xd8a\xff\xd9")
    cam._publish(b"\xff\xd8b\xff\xd9")  # write fails: viewer closed the tab
    await asyncio.wait_for(task, timeout=1)

    assert cam.is_streaming is False
    assert cam.states == [True, False]
    assert not cam._subscribers


async def test_closing_transport_stops_viewer(monkeypatch) -> None:
    cam = _live_camera(monkeypatch, _FakeResponse())
    transport = _FakeTransport()
    request = SimpleNamespace(transport=transport)

    task = asyncio.create_task(cam.handle_async_mjpeg_stream(request))
    await asyncio.sleep(0)
    cam._publish(b"\xff\xd8a\xff\xd9")
    await asyncio.sleep(0)
    transport.closing = True
    cam._publish(b"\xff\xd8b\xff\xd9")
    await asyncio.wait_for(task, timeout=1)

    assert cam.is_streaming is False


async def test_stalled_source_closes_viewer(monkeypatch) -> None:
    from custom_components.allo_wt7 import camera as camera_mod

    monkeypatch.setattr(camera_mod, "FRAME_WAIT_TIMEOUT_S", 0.05)
    cam = _live_camera(monkeypatch, _FakeResponse())
    request = SimpleNamespace(transport=_FakeTransport())

    task = asyncio.create_task(cam.handle_async_mjpeg_stream(request))
    await asyncio.sleep(0)
    cam._publish(b"\xff\xd8a\xff\xd9")
    await asyncio.wait_for(task, timeout=1)  # no further frames arrive

    assert cam.is_streaming is False


async def test_stream_end_error_closes_viewer(monkeypatch) -> None:
    cam = _live_camera(monkeypatch, _FakeResponse())
    request = SimpleNamespace(transport=_FakeTransport())

    task = asyncio.create_task(cam.handle_async_mjpeg_stream(request))
    await asyncio.sleep(0)
    cam._publish(b"\xff\xd8a\xff\xd9")
    await asyncio.sleep(0)
    cam._publish_error(HomeAssistantError("Allo wT7 video stream ended"))
    await asyncio.wait_for(task, timeout=1)

    assert cam.is_streaming is False


async def test_native_stream_source_and_state(socket_enabled) -> None:
    from homeassistant.components.camera import CameraEntityFeature

    cam = _camera()
    assert cam.supported_features & CameraEntityFeature.STREAM
    url = await cam.stream_source()
    assert url is not None and url.startswith("rtsp://127.0.0.1:")
    assert await cam.stream_source() == url  # started once, stable
    # A player on the RTSP feed is what makes the camera "streaming".
    cam._hub._consumers[1] = type("C", (), {"live": True, "kind": "ffmpeg"})()
    assert cam.is_streaming is True
    cam._hub._consumers.clear()
    assert cam.is_streaming is False
    await cam._rtsp.stop()


async def test_stream_source_needs_fingerprint() -> None:
    assert await _camera(fingerprint_configured=False).stream_source() is None


async def test_webrtc_viewers_drive_state_not_go2rtc_feed(socket_enabled) -> None:
    from custom_components.allo_wt7 import camera as camera_mod

    cam = _camera()
    states: list[bool] = []
    cam.hass = SimpleNamespace(loop=asyncio.get_running_loop())
    cam.entity_id = "camera.allo_wt7_live_video"
    cam.async_write_ha_state = lambda: states.append(cam.is_streaming)
    assert cam._supports_native_async_webrtc is False  # keep HA's go2rtc provider

    # go2rtc's RTSP feed alone does not mean anyone is watching.
    cam._hub._consumers[1] = type("C", (), {"live": True, "kind": "go2rtc"})()
    assert cam.is_streaming is False

    offers: list[str] = []

    async def fake_offer(self, offer_sdp, session_id, send_message):
        offers.append(session_id)

    closed: list[str] = []
    orig_offer = camera_mod.Camera.async_handle_async_webrtc_offer
    orig_close = camera_mod.Camera.close_webrtc_session
    camera_mod.Camera.async_handle_async_webrtc_offer = fake_offer
    camera_mod.Camera.close_webrtc_session = lambda self, sid: closed.append(sid)
    try:
        await cam.async_handle_async_webrtc_offer("sdp", "s1", lambda _m: None)
        assert offers == ["s1"] and cam.is_streaming is True
        assert cam.extra_state_attributes["webrtc_viewers"] == 1

        released: list[bool] = []
        cam._rtsp.close_clients = lambda match: released.append(match("go2rtc/1.9.14")) or 1
        cam.close_webrtc_session("s1")
        assert closed == ["s1"]
        assert cam.is_streaming is False  # idle as soon as the player closes
        assert states[-1] is False
        assert cam._release_handle is not None
        cam._release_handle.cancel()
        cam._release_go2rtc()  # what the timer runs
        assert released == [True]  # go2rtc's lingering feed is dropped
    finally:
        camera_mod.Camera.async_handle_async_webrtc_offer = orig_offer
        camera_mod.Camera.close_webrtc_session = orig_close
        cam._hub._consumers.clear()


async def test_mjpeg_viewer_is_capped(monkeypatch) -> None:
    from custom_components.allo_wt7 import camera as camera_mod

    monkeypatch.setattr(camera_mod, "MAX_MJPEG_S", 0.05)
    cam = _live_camera(monkeypatch, _FakeResponse())
    request = SimpleNamespace(transport=_FakeTransport())

    async def feeder():
        while True:
            cam._publish(b"\xff\xd8a\xff\xd9")
            await asyncio.sleep(0.01)

    feed = asyncio.create_task(feeder())
    try:
        await asyncio.wait_for(cam.handle_async_mjpeg_stream(request), timeout=1)
    finally:
        feed.cancel()
    assert cam.is_streaming is False


async def test_stop_live_video_drops_viewers_and_goes_idle(monkeypatch) -> None:
    cam = _live_camera(monkeypatch, _FakeResponse())
    request = SimpleNamespace(transport=_FakeTransport())
    task = asyncio.create_task(cam.handle_async_mjpeg_stream(request))
    await asyncio.sleep(0)
    cam._publish(b"\xff\xd8a\xff\xd9")
    await asyncio.sleep(0)
    cam._webrtc_sessions.add("s1")
    assert cam.is_streaming is True

    closed: list[bool] = []
    cam._rtsp.close_clients = lambda match: closed.append(match("go2rtc/1")) or 1
    await cam.async_stop_live_video()

    await asyncio.wait_for(task, timeout=1)
    assert cam.is_streaming is False
    assert closed == [True]
    assert cam.states[-1] is False
