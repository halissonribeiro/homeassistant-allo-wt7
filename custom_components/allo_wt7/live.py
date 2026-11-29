"""Shared live-video source and a local RTSP server for Home Assistant.

One QUII session with the monitor feeds every consumer (Home Assistant's
stream/go2rtc via RTSP, the snapshot decoder, MJPEG viewers). The session is
opened when the first consumer arrives and closed when the last one leaves,
so the camera's "streaming" state follows what is really being watched.

The RTSP server binds to 127.0.0.1 on a random port with a random path and
serves the monitor's H.264 as-is (no transcoding). Home Assistant's player
(WebRTC through go2rtc, or HLS) closes its connection reliably when the
viewer goes away, unlike a browser's MJPEG image.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import random
import struct
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass

_LOGGER = logging.getLogger(__name__)

MAX_RTP_PAYLOAD = 1400
PT_VIDEO = 96
READY_TIMEOUT_S = 20
# Home Assistant's stream worker (and go2rtc) give up on an RTSP source that
# is silent for ~5 s. The monitor needs longer than that to hand out the
# stream key, log in and send the first keyframe, so DESCRIBE answers within
# this budget (with cached or in-band parameters) and an RTCP keepalive is
# sent every second until the first video arrives.
DESCRIBE_WAIT_S = 2.5
KEEPALIVE_S = 1.0
SESSION_QUEUE_PACKETS = 2000
# Keep the monitor session briefly after the last consumer leaves, so a
# player that reconnects (HLS restart, codec probe then play) reuses it.
LINGER_S = 2.0

NAL_IDR = 5
NAL_SPS = 7
NAL_PPS = 8


def split_nals(annexb: bytes) -> list[bytes]:
    """Split an Annex-B buffer into NAL units (start codes removed)."""
    nals: list[bytes] = []
    i = 0
    n = len(annexb)
    start = -1
    while i + 3 <= n:
        if annexb[i] == 0 and annexb[i + 1] == 0 and (
            annexb[i + 2] == 1
            or (i + 4 <= n and annexb[i + 2] == 0 and annexb[i + 3] == 1)
        ):
            sc = 3 if annexb[i + 2] == 1 else 4
            if start >= 0:
                nals.append(annexb[start:i])
            start = i + sc
            i += sc
            continue
        i += 1
    if 0 <= start < n:
        nals.append(annexb[start:])
    return [nal for nal in nals if nal]


@dataclass
class _Consumer:
    on_frame: Callable[[bytes, list[bytes], int], None]
    on_end: Callable[[Exception | None], None] | None
    live: bool
    kind: str = ""


class VideoHub:
    """Run one monitor video session for all current consumers."""

    def __init__(
        self,
        frames: Callable[[], AsyncIterator[bytes]],
        create_task: Callable[..., asyncio.Task[None]],
        on_live_change: Callable[[], None] | None = None,
        *,
        linger: float = LINGER_S,
        on_params: Callable[[bytes, bytes], None] | None = None,
    ) -> None:
        self._frames = frames
        self._create_task = create_task
        self._on_live_change = on_live_change
        self._linger = linger
        self._on_params = on_params
        self._reported: tuple[bytes, bytes] | None = None
        self._consumers: dict[int, _Consumer] = {}
        self._next_id = 0
        self._task: asyncio.Task[None] | None = None
        self._stop_handle: asyncio.TimerHandle | None = None
        self.sps: bytes | None = None
        self.pps: bytes | None = None
        self._ready = asyncio.Event()
        self.last_error: str | None = None

    @property
    def live_count(self) -> int:
        """Consumers that represent someone watching (not snapshots)."""
        return sum(1 for c in self._consumers.values() if c.live)

    def live_kinds(self) -> list[str]:
        """Kinds of the live consumers (for diagnostics and state)."""
        return [c.kind for c in self._consumers.values() if c.live]

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def add_consumer(
        self,
        on_frame: Callable[[bytes, list[bytes], int], None],
        on_end: Callable[[Exception | None], None] | None = None,
        *,
        live: bool,
        kind: str = "",
    ) -> int:
        """Register a consumer; start the monitor session if needed."""
        self._next_id += 1
        cid = self._next_id
        self._consumers[cid] = _Consumer(on_frame, on_end, live, kind)
        if self._stop_handle is not None:
            self._stop_handle.cancel()
            self._stop_handle = None
        if not self.running:
            # SPS/PPS are kept from earlier sessions (they don't change for a
            # device), so a new player gets its SDP without waiting.
            self._task = self._create_task(self._run())
        if live:
            self._notify_live()
        return cid

    def remove_consumer(self, cid: int) -> None:
        """Unregister a consumer; stop the session when none are left."""
        consumer = self._consumers.pop(cid, None)
        if consumer is None:
            return
        if consumer.live:
            self._notify_live()
        if not self._consumers and self.running and self._stop_handle is None:
            loop = asyncio.get_running_loop()
            self._stop_handle = loop.call_later(self._linger, self._stop_if_unused)

    def _stop_if_unused(self) -> None:
        self._stop_handle = None
        if not self._consumers and self._task is not None:
            self._task.cancel()

    def set_params(self, sps: bytes, pps: bytes) -> None:
        """Seed SPS/PPS cached from an earlier run."""
        self.sps, self.pps = sps, pps
        self._reported = (sps, pps)
        self._ready.set()

    @property
    def has_params(self) -> bool:
        return bool(self.sps and self.pps)

    async def wait_ready(self, timeout: float = READY_TIMEOUT_S) -> bool:
        """Wait until SPS/PPS are known (needed for the RTSP SDP)."""
        try:
            await asyncio.wait_for(self._ready.wait(), timeout)
        except TimeoutError:
            return False
        return True

    async def async_stop(self) -> None:
        """Stop the session regardless of consumers (entity removal)."""
        if self._stop_handle is not None:
            self._stop_handle.cancel()
            self._stop_handle = None
        task = self._task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def _notify_live(self) -> None:
        if self._on_live_change is not None:
            self._on_live_change()

    async def _run(self) -> None:
        error: Exception | None = None
        try:
            async for frame in self._frames():
                nals = split_nals(frame)
                for nal in nals:
                    nal_type = nal[0] & 0x1F
                    if nal_type == NAL_SPS:
                        self.sps = nal
                    elif nal_type == NAL_PPS:
                        self.pps = nal
                if self.sps and self.pps:
                    self._ready.set()
                    if (self.sps, self.pps) != self._reported:
                        self._reported = (self.sps, self.pps)
                        if self._on_params is not None:
                            self._on_params(self.sps, self.pps)
                ts_ms = int(time.monotonic() * 1000)
                for consumer in tuple(self._consumers.values()):
                    try:
                        consumer.on_frame(frame, nals, ts_ms)
                    except Exception:  # noqa: BLE001 - one bad consumer must not stop others
                        _LOGGER.exception("Allo wT7 video consumer failed")
            error = ConnectionError("The monitor ended the video stream")
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - reported to consumers
            error = err
            self.last_error = str(err)
            _LOGGER.warning("Allo wT7 live video stopped: %s", err)
        finally:
            self._task = None
            consumers = list(self._consumers.values())
            self._consumers.clear()
            had_live = any(c.live for c in consumers)
            for consumer in consumers:
                if consumer.on_end is not None:
                    try:
                        consumer.on_end(error)
                    except Exception:  # noqa: BLE001
                        _LOGGER.exception("Allo wT7 video consumer failed to close")
            if had_live:
                self._notify_live()


def client_kind(user_agent: str) -> str:
    """Classify an RTSP client: go2rtc (WebRTC), HA stream (HLS) or other."""
    agent = user_agent.lower()
    if agent.startswith("go2rtc"):
        return "go2rtc"
    if agent.startswith("lavf"):
        return "ffmpeg"
    return "rtsp"


def _fragment(nal: bytes):
    """Yield (rtp_payload, is_last) for one H.264 NAL (RFC 6184 FU-A)."""
    if len(nal) <= MAX_RTP_PAYLOAD:
        yield nal, True
        return
    nal_type = nal[0] & 0x1F
    indicator = bytes([(nal[0] & 0xE0) | 28])
    data = nal[1:]
    step = MAX_RTP_PAYLOAD - 2
    for i in range(0, len(data), step):
        start, end = i == 0, i + step >= len(data)
        header = bytes([(0x80 if start else 0) | (0x40 if end else 0) | nal_type])
        yield indicator + header + data[i : i + step], end


class _RtspSession:
    """One RTSP client that has issued PLAY."""

    def __init__(self, writer: asyncio.StreamWriter) -> None:
        self.writer = writer
        self.channel = 0
        self.queue: asyncio.Queue[bytes | None] = asyncio.Queue(SESSION_QUEUE_PACKETS)
        self.seq = random.randint(0, 0xFFFF)
        self.ssrc = random.getrandbits(32)
        self.ts_base = random.getrandbits(32)
        self.ts0: int | None = None
        self.got_keyframe = False
        self.consumer_id: int | None = None
        self.user_agent = ""
        self.packets = 0
        self.octets = 0
        self.last_ts = 0
        self.last_sr = 0.0

    def on_frame(self, _frame: bytes, nals: list[bytes], ts_ms: int) -> None:
        if not nals:
            return
        if not self.got_keyframe:
            if not any((nal[0] & 0x1F) in (NAL_SPS, NAL_IDR) for nal in nals):
                return
            self.got_keyframe = True
        if self.ts0 is None:
            self.ts0 = ts_ms
        ts = (self.ts_base + (ts_ms - self.ts0) * 90) & 0xFFFFFFFF
        self.last_ts = ts
        packets: list[bytes] = []
        for idx, nal in enumerate(nals):
            last_nal = idx == len(nals) - 1
            for payload, last_frag in _fragment(nal):
                packets.append(self._rtp(ts, last_nal and last_frag, payload))
                self.seq = (self.seq + 1) & 0xFFFF
                self.packets += 1
                self.octets += len(payload)
        packets.extend(self._sender_report())
        for packet in packets:
            try:
                self.queue.put_nowait(packet)
            except asyncio.QueueFull:
                # Client too slow: drop and resync on the next keyframe.
                self.got_keyframe = False
                return

    def on_end(self, _error: Exception | None) -> None:
        self.consumer_id = None
        try:
            self.queue.put_nowait(None)
        except asyncio.QueueFull:
            self.writer.close()

    def _rtp(self, ts: int, marker: bool, payload: bytes) -> bytes:
        header = struct.pack(
            ">BBHII",
            0x80,
            (0x80 if marker else 0) | PT_VIDEO,
            self.seq,
            ts,
            self.ssrc,
        )
        body = header + payload
        return struct.pack(">cBH", b"$", self.channel, len(body)) + body

    def _sender_report(self) -> list[bytes]:
        """RTCP sender report (~1/s) so clients can place timestamps."""
        now = time.time()
        if now - self.last_sr < 1.0:
            return []
        self.last_sr = now
        ntp = int((now + 2208988800) * (1 << 32)) & 0xFFFFFFFFFFFFFFFF
        report = struct.pack(
            ">BBHIQIII",
            0x80,
            200,
            6,
            self.ssrc,
            ntp,
            self.last_ts,
            self.packets & 0xFFFFFFFF,
            self.octets & 0xFFFFFFFF,
        )
        return [struct.pack(">cBH", b"$", self.channel + 1, len(report)) + report]


class RtspServer:
    """Serve a VideoHub as rtsp://127.0.0.1:<random port>/<random path>."""

    def __init__(self, hub: VideoHub) -> None:
        self._hub = hub
        self.path = "/" + base64.urlsafe_b64encode(os.urandom(12)).decode()
        self.port: int | None = None
        self._server: asyncio.Server | None = None
        self._clients: set[asyncio.Task[None]] = set()
        self._sessions: set[_RtspSession] = set()

    @property
    def url(self) -> str | None:
        if self.port is None:
            return None
        return f"rtsp://127.0.0.1:{self.port}{self.path}"

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    def close_clients(self, match: Callable[[str], bool]) -> int:
        """Drop playing clients whose User-Agent matches; return how many."""
        closed = 0
        for session in tuple(self._sessions):
            if session.consumer_id is not None and match(session.user_agent):
                session.writer.close()
                closed += 1
        return closed

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            for task in tuple(self._clients):
                task.cancel()
            await asyncio.gather(*self._clients, return_exceptions=True)
            await self._server.wait_closed()
            self._server = None
            self.port = None

    def _matches(self, url: str) -> bool:
        path = url.split("://", 1)[-1]
        path = "/" + path.split("/", 1)[1] if "/" in path else "/"
        path = path.split("?", 1)[0].rstrip("/")
        return path == self.path or path.startswith(self.path + "/")

    def _sdp(self) -> str:
        sps = self._hub.sps or b""
        pps = self._hub.pps or b""
        b64 = lambda data: base64.b64encode(data).decode()  # noqa: E731
        if sps and pps:
            fmtp = (
                f"a=fmtp:{PT_VIDEO} packetization-mode=1; "
                f"profile-level-id={sps[1:4].hex()}; "
                f"sprop-parameter-sets={b64(sps)},{b64(pps)}"
            )
        else:
            # Parameters not known yet: the decoder takes them in-band.
            fmtp = f"a=fmtp:{PT_VIDEO} packetization-mode=1"
        return (
            "\r\n".join(
                [
                    "v=0",
                    "o=- 0 0 IN IP4 127.0.0.1",
                    "s=Allo wT7",
                    "c=IN IP4 0.0.0.0",
                    "t=0 0",
                    f"m=video 0 RTP/AVP {PT_VIDEO}",
                    f"a=rtpmap:{PT_VIDEO} H264/90000",
                    fmtp,
                    "a=control:trackID=0",
                ]
            )
            + "\r\n"
        )

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._clients.add(task)
        session = _RtspSession(writer)
        sender: asyncio.Task[None] | None = None
        try:
            while True:
                first = await reader.read(1)
                if not first:
                    break
                if first == b"$":  # interleaved RTCP from the client: skip
                    header = await reader.readexactly(3)
                    await reader.readexactly(struct.unpack(">H", header[1:])[0])
                    continue
                head = first + await reader.readuntil(b"\r\n\r\n")
                lines = head.decode(errors="replace").split("\r\n")
                method, url = (lines[0].split(" ") + ["", ""])[:2]
                headers: dict[str, str] = {}
                for line in lines[1:]:
                    if ":" in line:
                        key, value = line.split(":", 1)
                        headers[key.strip().lower()] = value.strip()
                if length := int(headers.get("content-length", "0") or 0):
                    await reader.readexactly(length)
                cseq = headers.get("cseq", "0")
                if "user-agent" in headers:
                    session.user_agent = headers["user-agent"]
                out: dict[str, str] = {}
                body = ""
                status = "200 OK"

                if method != "OPTIONS" and not self._matches(url):
                    status = "404 Not Found"
                elif method == "OPTIONS":
                    out["Public"] = "OPTIONS, DESCRIBE, SETUP, PLAY, TEARDOWN, GET_PARAMETER"
                elif method == "DESCRIBE":
                    # Start warming the monitor session now (as a non-live
                    # consumer that lingers briefly) so PLAY finds it running,
                    # but answer quickly: clients time out after ~5 s.
                    probe = self._hub.add_consumer(lambda *_: None, live=False)
                    try:
                        if not self._hub.has_params:
                            await self._hub.wait_ready(DESCRIBE_WAIT_S)
                    finally:
                        self._hub.remove_consumer(probe)
                    body = self._sdp()
                    out["Content-Type"] = "application/sdp"
                    out["Content-Base"] = url.rstrip("/") + "/"
                elif method == "SETUP":
                    transport = headers.get("transport", "")
                    if "interleaved" not in transport and "TCP" not in transport.upper():
                        status = "461 Unsupported Transport"
                    else:
                        out["Transport"] = "RTP/AVP/TCP;unicast;interleaved=0-1"
                        out["Session"] = "1;timeout=60"
                elif method == "PLAY":
                    out["Session"] = "1"
                    if session.consumer_id is None:
                        session.consumer_id = self._hub.add_consumer(
                            session.on_frame,
                            session.on_end,
                            live=True,
                            kind=client_kind(session.user_agent),
                        )
                        self._sessions.add(session)
                        sender = asyncio.create_task(self._send_loop(session))
                elif method == "GET_PARAMETER":
                    out["Session"] = "1"
                elif method == "TEARDOWN":
                    self._write(writer, cseq, status, out, body)
                    break
                else:
                    status = "405 Method Not Allowed"
                self._write(writer, cseq, status, out, body)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, asyncio.LimitOverrunError):
            pass
        finally:
            self._sessions.discard(session)
            if session.consumer_id is not None:
                self._hub.remove_consumer(session.consumer_id)
                session.consumer_id = None
            if sender is not None:
                sender.cancel()
            writer.close()
            if task is not None:
                self._clients.discard(task)

    @staticmethod
    def _write(
        writer: asyncio.StreamWriter,
        cseq: str,
        status: str,
        headers: dict[str, str],
        body: str,
    ) -> None:
        lines = [f"RTSP/1.0 {status}", f"CSeq: {cseq}", "Server: allo_wt7"]
        lines += [f"{key}: {value}" for key, value in headers.items()]
        data = body.encode()
        if data:
            lines.append(f"Content-Length: {len(data)}")
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode() + data)

    @staticmethod
    async def _send_loop(session: _RtspSession) -> None:
        try:
            while True:
                if session.ts0 is None:
                    # No video yet (monitor still connecting): keep the
                    # client's read timeout from firing with RTCP reports.
                    try:
                        packet = await asyncio.wait_for(
                            session.queue.get(), KEEPALIVE_S
                        )
                    except TimeoutError:
                        session.last_sr = 0.0
                        for report in session._sender_report():
                            session.writer.write(report)
                        await session.writer.drain()
                        continue
                else:
                    packet = await session.queue.get()
                if packet is None:
                    session.writer.close()
                    return
                session.writer.write(packet)
                if session.queue.empty():
                    await session.writer.drain()
        except ConnectionError:
            session.writer.close()
