"""Tests for the shared live-video hub and the local RTSP server."""

from __future__ import annotations

import asyncio
import base64

from custom_components.allo_wt7.live import RtspServer, VideoHub, split_nals

SPS = bytes([0x67, 0x42, 0xC0, 0x1E, 0xAA])
PPS = bytes([0x68, 0xCE, 0x3C, 0x80])
IDR = bytes([0x65]) + b"\x11" * 3000  # big enough to need FU-A fragments
P_SLICE = bytes([0x41]) + b"\x22" * 50


def _annexb(*nals: bytes) -> bytes:
    return b"".join(b"\x00\x00\x00\x01" + nal for nal in nals)


class _Source:
    """Fake monitor session: counts opens/closes, yields frames forever."""

    def __init__(self) -> None:
        self.opened = 0
        self.closed = 0

    async def frames(self):
        self.opened += 1
        try:
            while True:
                yield _annexb(SPS, PPS, IDR)
                await asyncio.sleep(0.01)
                yield _annexb(P_SLICE)
                await asyncio.sleep(0.01)
        finally:
            self.closed += 1


def _hub(source: _Source, changes: list[int] | None = None) -> VideoHub:
    hub: VideoHub

    def on_change() -> None:
        if changes is not None:
            changes.append(hub.live_count)

    hub = VideoHub(source.frames, asyncio.create_task, on_change, linger=0.05)
    return hub


def test_split_nals_handles_3_and_4_byte_start_codes() -> None:
    data = b"\x00\x00\x00\x01" + SPS + b"\x00\x00\x01" + PPS
    assert split_nals(data) == [SPS, PPS]


async def test_hub_runs_one_session_and_stops_after_last_consumer() -> None:
    source = _Source()
    changes: list[int] = []
    hub = _hub(source, changes)
    got: list[bytes] = []

    a = hub.add_consumer(lambda f, n, t: got.append(f), live=True)
    b = hub.add_consumer(lambda *_: None, live=False)  # snapshot decoder
    assert await hub.wait_ready(1)
    assert hub.sps == SPS and hub.pps == PPS
    assert source.opened == 1  # shared, not one session per consumer
    assert hub.live_count == 1

    hub.remove_consumer(a)
    assert hub.live_count == 0
    assert changes == [1, 0]
    hub.remove_consumer(b)
    await asyncio.sleep(0.2)  # linger, then the monitor session closes
    assert not hub.running
    assert source.closed == 1
    assert got


async def test_hub_reconnect_within_linger_reuses_session() -> None:
    source = _Source()
    hub = _hub(source)
    cid = hub.add_consumer(lambda *_: None, live=True)
    await hub.wait_ready(1)
    hub.remove_consumer(cid)
    cid = hub.add_consumer(lambda *_: None, live=True)
    await asyncio.sleep(0.15)
    assert hub.running and source.opened == 1
    hub.remove_consumer(cid)
    await hub.async_stop()


async def test_hub_reports_end_and_clears_live_state() -> None:
    changes: list[int] = []
    ended: list[Exception | None] = []

    async def short():
        yield _annexb(SPS, PPS, IDR)

    hub = VideoHub(short, asyncio.create_task, lambda: changes.append(hub.live_count))
    hub.add_consumer(lambda *_: None, ended.append, live=True)
    await asyncio.sleep(0.05)
    assert len(ended) == 1 and ended[0] is not None
    assert hub.live_count == 0
    assert changes[-1] == 0


async def _rtsp(reader, writer, cseq: int, line: str, extra: str = "") -> tuple[str, bytes]:
    writer.write(f"{line} RTSP/1.0\r\nCSeq: {cseq}\r\n{extra}\r\n".encode())
    await writer.drain()
    head = (await reader.readuntil(b"\r\n\r\n")).decode()
    body = b""
    for h in head.split("\r\n"):
        if h.lower().startswith("content-length:"):
            body = await reader.readexactly(int(h.split(":")[1]))
    return head, body


async def test_rtsp_server_streams_h264_and_releases_session(socket_enabled) -> None:
    source = _Source()
    changes: list[int] = []
    hub = _hub(source, changes)
    server = RtspServer(hub)
    await server.start()
    url = server.url
    assert url and url.startswith("rtsp://127.0.0.1:")

    reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
    head, sdp = await _rtsp(reader, writer, 1, f"DESCRIBE {url}")
    assert "200 OK" in head
    assert b"H264/90000" in sdp
    assert base64.b64encode(SPS) in sdp
    head, _ = await _rtsp(
        reader, writer, 2, f"SETUP {url}/trackID=0",
        "Transport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n",
    )
    assert "interleaved=0-1" in head
    head, _ = await _rtsp(reader, writer, 3, f"PLAY {url}/", "Session: 1\r\n")
    assert "200 OK" in head
    assert hub.live_count == 1

    # First RTP packet carries the SPS (stream starts on a keyframe).
    magic = await reader.readexactly(4)
    assert magic[:1] == b"$" and magic[1] == 0
    packet = await reader.readexactly(int.from_bytes(magic[2:], "big"))
    assert packet[12] == SPS[0]

    writer.close()
    for _ in range(50):
        if hub.live_count == 0:
            break
        await asyncio.sleep(0.02)
    assert hub.live_count == 0  # player gone -> camera idle
    await asyncio.sleep(0.2)
    assert source.closed == 1  # and the monitor session is released
    await server.stop()
    assert server.url is None


async def test_rtsp_rejects_wrong_path(socket_enabled) -> None:
    hub = _hub(_Source())
    server = RtspServer(hub)
    await server.start()
    reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
    head, _ = await _rtsp(reader, writer, 1, f"DESCRIBE rtsp://127.0.0.1:{server.port}/nope")
    assert "404" in head
    writer.close()
    await server.stop()


def test_client_kind() -> None:
    from custom_components.allo_wt7.live import client_kind

    assert client_kind("go2rtc/1.9.14") == "go2rtc"
    assert client_kind("Lavf61.7.100") == "ffmpeg"
    assert client_kind("VLC") == "rtsp"


async def test_rtsp_close_clients_drops_go2rtc_feed(socket_enabled) -> None:
    source = _Source()
    hub = _hub(source)
    server = RtspServer(hub)
    await server.start()
    url = server.url
    reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
    ua = "User-Agent: go2rtc/1.9.14\r\n"
    await _rtsp(reader, writer, 1, f"DESCRIBE {url}", ua)
    await _rtsp(reader, writer, 2, f"SETUP {url}/trackID=0",
                ua + "Transport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n")
    await _rtsp(reader, writer, 3, f"PLAY {url}/", ua + "Session: 1\r\n")
    assert hub.live_kinds() == ["go2rtc"]

    assert server.close_clients(lambda agent: agent.startswith("ffmpeg")) == 0
    assert server.close_clients(lambda agent: agent.startswith("go2rtc")) == 1
    for _ in range(50):
        if hub.live_count == 0:
            break
        await asyncio.sleep(0.02)
    assert hub.live_count == 0
    writer.close()
    await server.stop()


async def test_rtsp_answers_fast_and_keeps_alive_while_monitor_starts(
    socket_enabled, monkeypatch
) -> None:
    from custom_components.allo_wt7 import live

    monkeypatch.setattr(live, "DESCRIBE_WAIT_S", 0.05)
    monkeypatch.setattr(live, "KEEPALIVE_S", 0.05)

    async def slow_frames():
        await asyncio.sleep(0.5)  # key fetch + login + first keyframe
        while True:
            yield _annexb(SPS, PPS, IDR)
            await asyncio.sleep(0.01)

    params: list[tuple[bytes, bytes]] = []
    hub = VideoHub(slow_frames, asyncio.create_task, linger=0.05,
                   on_params=lambda s, p: params.append((s, p)))
    server = RtspServer(hub)
    await server.start()
    url = server.url
    reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
    head, sdp = await asyncio.wait_for(_rtsp(reader, writer, 1, f"DESCRIBE {url}"), 0.3)
    assert "200 OK" in head and b"sprop-parameter-sets" not in sdp
    await _rtsp(reader, writer, 2, f"SETUP {url}/trackID=0",
                "Transport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n")
    await _rtsp(reader, writer, 3, f"PLAY {url}/", "Session: 1\r\n")
    magic = await asyncio.wait_for(reader.readexactly(4), 0.3)
    assert magic[:1] == b"$" and magic[1] == 1  # RTCP keepalive before video
    for _ in range(100):
        if params:
            break
        await asyncio.sleep(0.02)
    assert params == [(SPS, PPS)]  # learned and reported for the cache

    # A later player gets the full SDP immediately.
    reader2, writer2 = await asyncio.open_connection("127.0.0.1", server.port)
    head, sdp = await asyncio.wait_for(_rtsp(reader2, writer2, 1, f"DESCRIBE {url}"), 0.3)
    assert base64.b64encode(SPS) in sdp
    writer.close()
    writer2.close()
    await server.stop()
    await hub.async_stop()
