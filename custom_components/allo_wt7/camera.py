"""Live camera entity for the Intelbras Allo wT7."""

from __future__ import annotations

import asyncio
import logging
import time

from aiohttp import web
from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.components.ffmpeg import get_ffmpeg_manager
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.storage import Store

from .coordinator import AlloWT7Coordinator
from .entity import AlloWT7Entity
from .live import RtspServer, VideoHub
from .quii import QuIIStreamError

_LOGGER = logging.getLogger(__name__)
FRAME_WAIT_TIMEOUT_S = 20
# After the last WebRTC viewer closes, give go2rtc this long to release the
# RTSP feed on its own before dropping it (go2rtc can keep a producer open,
# e.g. through its ffmpeg audio-transcode source).
GO2RTC_RELEASE_S = 10
# A viewer whose socket stops accepting data (closed tab, backgrounded app,
# a proxy that keeps the upstream open) must not pin the entity on
# "streaming": give each write this long before treating the viewer as gone.
WRITE_TIMEOUT_S = 10
# The frontend only uses MJPEG when native streaming fails. In WebKit (Safari
# and the macOS/iOS apps) that MJPEG connection stays open after the viewer
# closes, so cap it: the picture freezes after this long (reopen to
# continue) and the camera always returns to idle on its own.
MAX_MJPEG_S = 180
MAX_JPEG_BUFFER = 16 * 1024 * 1024


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the wT7 live camera."""
    async_add_entities(
        [AlloWT7LiveCamera(entry.runtime_data, entry, get_ffmpeg_manager(hass).binary)]
    )


class AlloWT7LiveCamera(AlloWT7Entity, Camera):
    """Turn the wT7's QUII/H.264 video into a Home Assistant MJPEG feed."""

    _attr_should_poll = False
    _attr_content_type = "image/jpeg"
    _attr_frame_interval = 0.2
    _attr_icon = "mdi:video"
    _attr_translation_key = "live_video"
    # Native streaming (WebRTC via go2rtc, or HLS) from a local RTSP feed:
    # the player closes its connection reliably when the viewer goes away,
    # unlike an MJPEG image in WebKit (Safari, the macOS/iOS apps).
    _attr_supported_features = CameraEntityFeature.STREAM

    def __init__(
        self,
        coordinator: AlloWT7Coordinator,
        entry: ConfigEntry,
        ffmpeg_binary: str,
    ) -> None:
        super().__init__(coordinator, entry)
        # AlloWT7Entity.__init__ does not chain to Camera.__init__, so run it
        # explicitly; Camera sets up internal state (webrtc/stream providers)
        # that Home Assistant touches when the entity is added.
        Camera.__init__(self)
        # We override async_handle_async_webrtc_offer only to count viewer
        # sessions, then delegate to HA's provider (go2rtc). Camera.__init__
        # takes any override as a native WebRTC implementation, which would
        # skip go2rtc, so undo that detection.
        self._supports_native_async_webrtc = False
        self._webrtc_sessions: set[str] = set()
        self._release_handle: asyncio.TimerHandle | None = None
        self._ffmpeg_binary = ffmpeg_binary
        self._attr_unique_id = f"{self._device_key}_live_video"
        self._subscribers: set[asyncio.Queue[bytes | Exception]] = set()
        self._subscriber_lock = asyncio.Lock()
        self._worker_task: asyncio.Task[None] | None = None
        self._last_frame: bytes | None = None
        self._last_frame_at = 0.0
        # Count only live MJPEG viewers, not one-off snapshot reads, so the
        # entity's "streaming" state is accurate and flips back to idle when
        # the last live viewer closes.
        self._live_viewers = 0
        # One monitor session shared by RTSP clients and the JPEG decoder.
        self._hub = VideoHub(
            coordinator.async_video_frames,
            self._create_hub_task,
            self._live_state_changed,
            on_params=self._save_params,
        )
        self._params_store: Store | None = None
        self._rtsp = RtspServer(self._hub)
        self._rtsp_lock = asyncio.Lock()

    @property
    def available(self) -> bool:
        """The video key request requires a configured TLS certificate pin."""
        return self._coordinator.video_tls_fingerprint_configured

    @property
    def is_streaming(self) -> bool:
        """Report streaming while someone is watching.

        WebRTC (go2rtc) viewers are counted from the frontend's own sessions,
        which end when the player closes, not from go2rtc's RTSP connection,
        which go2rtc may keep open after the viewer left. HLS and other RTSP
        players, and MJPEG viewers, count while connected.
        """
        if self._webrtc_sessions or self._live_viewers > 0:
            return True
        return any(kind != "go2rtc" for kind in self._hub.live_kinds())

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        """Who keeps the video open (diagnostics)."""
        return {
            "webrtc_viewers": len(self._webrtc_sessions),
            "rtsp_clients": self._hub.live_kinds(),
            "mjpeg_viewers": self._live_viewers,
        }

    async def async_handle_async_webrtc_offer(
        self, offer_sdp: str, session_id: str, send_message
    ) -> None:
        """Count the WebRTC viewer, then hand the offer to HA's provider."""
        self._webrtc_sessions.add(session_id)
        self._cancel_release()
        self._live_state_changed()
        try:
            await super().async_handle_async_webrtc_offer(
                offer_sdp, session_id, send_message
            )
        except Exception:
            self._webrtc_sessions.discard(session_id)
            self._live_state_changed()
            raise

    @callback
    def close_webrtc_session(self, session_id: str) -> None:
        """The frontend closed its player: update state, release go2rtc."""
        super().close_webrtc_session(session_id)
        self._webrtc_sessions.discard(session_id)
        self._live_state_changed()
        if not self._webrtc_sessions and self.hass is not None:
            self._cancel_release()
            self._release_handle = self.hass.loop.call_later(
                GO2RTC_RELEASE_S, self._release_go2rtc
            )

    def _cancel_release(self) -> None:
        if self._release_handle is not None:
            self._release_handle.cancel()
            self._release_handle = None

    @callback
    def _release_go2rtc(self) -> None:
        """Drop go2rtc's RTSP feed if no WebRTC viewer is left."""
        self._release_handle = None
        if self._webrtc_sessions:
            return
        closed = self._rtsp.close_clients(lambda agent: agent.lower().startswith("go2rtc"))
        if closed:
            _LOGGER.debug(
                "Closed %d go2rtc feed(s) left open after the last viewer", closed
            )

    async def stream_source(self) -> str | None:
        """Local RTSP URL that Home Assistant's stream/go2rtc consume."""
        if not self._coordinator.video_tls_fingerprint_configured:
            return None
        async with self._rtsp_lock:
            if self._rtsp.url is None:
                await self._rtsp.start()
        return self._rtsp.url

    async def async_added_to_hass(self) -> None:
        """Load the cached H.264 parameters so players start immediately."""
        await super().async_added_to_hass()
        # Let the "stop live video" button reach this entity.
        self._coordinator.live_camera = self
        self._params_store = Store(
            self.hass, 1, f"allo_wt7.{self._entry.entry_id}.video"
        )
        try:
            data = await self._params_store.async_load()
            if data and data.get("sps") and data.get("pps"):
                self._hub.set_params(
                    bytes.fromhex(data["sps"]), bytes.fromhex(data["pps"])
                )
        except Exception:  # noqa: BLE001 - a bad cache only costs start time
            _LOGGER.debug("Ignoring unreadable Allo wT7 video cache")

    @callback
    def _save_params(self, sps: bytes, pps: bytes) -> None:
        if self._params_store is not None:
            self._params_store.async_delay_save(
                lambda: {"sps": sps.hex(), "pps": pps.hex()}, 1
            )

    def _create_hub_task(self, coro) -> asyncio.Task[None]:
        return self.hass.async_create_background_task(
            coro, name=f"allo_wt7_video_{self._entry.entry_id}"
        )

    def _live_state_changed(self) -> None:
        if self.hass is not None and self.entity_id:
            self.async_write_ha_state()

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Return a recent decoded frame, opening a short stream if needed."""
        if self._last_frame and time.monotonic() - self._last_frame_at < 2:
            return self._last_frame
        queue = await self._subscribe()
        try:
            return await self._next_frame(queue)
        finally:
            await self._unsubscribe(queue)

    async def handle_async_mjpeg_stream(
        self, request: web.Request
    ) -> web.StreamResponse | None:
        """Serve the live feed through Home Assistant's camera proxy endpoint."""
        queue = await self._subscribe()
        self._set_live_viewers(self._live_viewers + 1)
        response: web.StreamResponse | None = None
        try:
            first_frame = await self._next_frame(queue)
            response = web.StreamResponse(
                headers={
                    "Content-Type": "multipart/x-mixed-replace; boundary=frame",
                    "Cache-Control": "no-store",
                    "Pragma": "no-cache",
                }
            )
            await response.prepare(request)
            if not await _write_part(request, response, first_frame):
                return response

            deadline = time.monotonic() + MAX_MJPEG_S
            while True:
                if time.monotonic() >= deadline:
                    _LOGGER.debug("Allo wT7 MJPEG viewer reached its time limit")
                    break
                try:
                    item = await asyncio.wait_for(
                        queue.get(), timeout=FRAME_WAIT_TIMEOUT_S
                    )
                except TimeoutError:
                    _LOGGER.debug("Allo wT7 live video stalled; closing viewer")
                    break
                if isinstance(item, Exception):
                    break
                if not await _write_part(request, response, item):
                    break
        finally:
            self._set_live_viewers(self._live_viewers - 1)
            await self._unsubscribe(queue)
        return response

    def _set_live_viewers(self, count: int) -> None:
        """Update the live-viewer count and publish the streaming/idle state."""
        self._live_viewers = max(0, count)
        if self.hass is not None and self.entity_id:
            self.async_write_ha_state()

    async def async_stop_live_video(self) -> None:
        """Drop every viewer (MJPEG, RTSP, WebRTC) and go idle now."""
        self._webrtc_sessions.clear()
        self._cancel_release()
        # MJPEG handlers end on an error item; RTSP clients are disconnected.
        self._publish_error(HomeAssistantError("Live video stopped"))
        self._rtsp.close_clients(lambda _agent: True)
        await self._hub.async_stop()
        self._live_viewers = 0
        self._live_state_changed()

    async def async_will_remove_from_hass(self) -> None:
        """Stop the shared decoder when this config entry unloads."""
        self._publish_error(HomeAssistantError("Allo wT7 camera was reloaded"))
        task = self._worker_task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._cancel_release()
        await self._rtsp.stop()
        await self._hub.async_stop()
        await super().async_will_remove_from_hass()

    async def _subscribe(self) -> asyncio.Queue[bytes | Exception]:
        """Join the shared source or start it for the first viewer."""
        if not self._coordinator.video_tls_fingerprint_configured:
            raise HomeAssistantError(
                "Configure the monitor TLS SHA-256 fingerprint in the Allo wT7 options"
            )
        queue: asyncio.Queue[bytes | Exception] = asyncio.Queue(maxsize=1)
        async with self._subscriber_lock:
            self._subscribers.add(queue)
            if self._last_frame and time.monotonic() - self._last_frame_at < 2:
                queue.put_nowait(self._last_frame)
            if self._worker_task is None or self._worker_task.done():
                self._worker_task = self.hass.async_create_task(
                    self._run_stream(),
                    name=f"allo_wt7_video_{self._entry.entry_id}",
                )
        return queue

    async def _unsubscribe(self, queue: asyncio.Queue[bytes | Exception]) -> None:
        """Leave the shared source and stop it when its last viewer closes."""
        task: asyncio.Task[None] | None = None
        async with self._subscriber_lock:
            self._subscribers.discard(queue)
            if not self._subscribers and self._worker_task is not None:
                if not self._worker_task.done():
                    self._worker_task.cancel()
                task = self._worker_task
                self._worker_task = None
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)

    async def _next_frame(
        self, queue: asyncio.Queue[bytes | Exception]
    ) -> bytes:
        """Wait for a decoded frame or surface a safe, key-free error."""
        try:
            item = await asyncio.wait_for(queue.get(), timeout=FRAME_WAIT_TIMEOUT_S)
        except TimeoutError as err:
            raise HomeAssistantError("Timed out waiting for Allo wT7 video") from err
        if isinstance(item, Exception):
            raise HomeAssistantError(str(item)) from item
        return item

    async def _run_stream(self) -> None:
        """Run one QUII connection and FFmpeg process for all current viewers."""
        process: asyncio.subprocess.Process | None = None
        feed_task: asyncio.Task[None] | None = None
        read_task: asyncio.Task[None] | None = None
        try:
            process = await asyncio.create_subprocess_exec(
                self._ffmpeg_binary,
                "-hide_banner",
                "-loglevel",
                "error",
                "-fflags",
                "nobuffer",
                "-flags",
                "low_delay",
                "-f",
                "h264",
                "-i",
                "pipe:0",
                "-an",
                "-c:v",
                "mjpeg",
                "-q:v",
                "7",
                "-f",
                "image2pipe",
                "pipe:1",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            assert process.stdin is not None
            assert process.stdout is not None
            feed_task = self.hass.async_create_task(
                self._feed_video(process.stdin),
                name=f"allo_wt7_video_input_{self._entry.entry_id}",
            )
            read_task = self.hass.async_create_task(
                self._read_jpegs(process.stdout),
                name=f"allo_wt7_video_output_{self._entry.entry_id}",
            )
            done, _ = await asyncio.wait(
                {feed_task, read_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if read_task in done:
                await read_task
                raise QuIIStreamError("FFmpeg stopped before the monitor stream ended")

            await feed_task
            process.stdin.close()
            try:
                await process.stdin.wait_closed()
            except (BrokenPipeError, ConnectionResetError):
                pass
            await read_task
            # The monitor ended the stream cleanly: wake viewers so they close
            # (and the entity returns to idle) instead of waiting forever.
            self._publish_error(HomeAssistantError("Allo wT7 video stream ended"))
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - forward a safe message to viewers
            _LOGGER.warning("Allo wT7 live video stopped: %s", err)
            self._publish_error(HomeAssistantError(str(err)))
        finally:
            for task in (feed_task, read_task):
                if task is not None and not task.done():
                    task.cancel()
            await asyncio.gather(
                *(task for task in (feed_task, read_task) if task is not None),
                return_exceptions=True,
            )
            if process is not None and process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=3)
                except TimeoutError:
                    process.kill()
                    await process.wait()

    async def _feed_video(self, ffmpeg_input: asyncio.StreamWriter) -> None:
        """Pass complete H.264 frames from the shared session into FFmpeg."""
        queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=300)
        ended: list[Exception | None] = []

        def on_frame(frame: bytes, _nals: list[bytes], _ts_ms: int) -> None:
            if not queue.full():
                queue.put_nowait(frame)

        def on_end(error: Exception | None) -> None:
            ended.append(error)
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(None)

        cid = self._hub.add_consumer(on_frame, on_end, live=False)
        try:
            while (frame := await queue.get()) is not None:
                ffmpeg_input.write(frame)
                await ffmpeg_input.drain()
        finally:
            self._hub.remove_consumer(cid)
        if ended and ended[0] is not None:
            raise ended[0]

    async def _read_jpegs(self, ffmpeg_output: asyncio.StreamReader) -> None:
        """Split FFmpeg's image2pipe output into complete JPEG frames."""
        buffer = bytearray()
        while chunk := await ffmpeg_output.read(64 * 1024):
            buffer.extend(chunk)
            if len(buffer) > MAX_JPEG_BUFFER:
                raise HomeAssistantError("FFmpeg produced an oversized JPEG frame")
            while True:
                start = buffer.find(b"\xff\xd8")
                if start < 0:
                    if buffer.endswith(b"\xff"):
                        buffer[:] = b"\xff"
                    else:
                        buffer.clear()
                    break
                end = buffer.find(b"\xff\xd9", start + 2)
                if end < 0:
                    if start:
                        del buffer[:start]
                    break
                frame = bytes(buffer[start : end + 2])
                del buffer[: end + 2]
                self._publish_frame(frame)

    def _publish_frame(self, frame: bytes) -> None:
        self._last_frame = frame
        self._last_frame_at = time.monotonic()
        self._publish(frame)

    def _publish_error(self, error: Exception) -> None:
        self._publish(error)

    def _publish(self, item: bytes | Exception) -> None:
        for queue in tuple(self._subscribers):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(item)
            except asyncio.QueueFull:
                pass


def _client_gone(request: web.Request) -> bool:
    transport = request.transport
    return transport is None or transport.is_closing()


async def _write_part(
    request: web.Request, response: web.StreamResponse, frame: bytes
) -> bool:
    """Write one MJPEG part; return False once the viewer has gone away."""
    if _client_gone(request):
        return False
    try:
        await asyncio.wait_for(
            response.write(_mjpeg_part(frame)), timeout=WRITE_TIMEOUT_S
        )
    except (ConnectionError, TimeoutError, RuntimeError):
        return False
    return True


def _mjpeg_part(frame: bytes) -> bytes:
    return (
        b"--frame\r\n"
        b"Content-Type: image/jpeg\r\n"
        + f"Content-Length: {len(frame)}\r\n\r\n".encode("ascii")
        + frame
        + b"\r\n"
    )
