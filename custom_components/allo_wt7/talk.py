"""QUII talkback: play G.711 A-law audio on the wT7 door speaker.

Reconstructed from a capture of the Allo Plus app talking to an IDS9478AW
(firmware V401.R001.A310.00.G0077.B010). The talk channel is its own TCP
connection to port 34567, separate from the video one:

    setup 0xA9 with byte 9 = 0x02 (talk)       <- monitor answers 0xA9
    0x0B  login: channel 0xFFFF, auth data + SHA-256
    0x0C  audio parameters: 0xFFFF, 1, sample rate 8000
    0x0D  talk switch: 0xFFFF + 1 (off) / 0 (on)
    0xA2  audio record: first 32 payload bytes AES-encrypted, rest plain;
          inner header 00 00 01 F0 0E 02 <len LE16> + 640 bytes A-law (80 ms)
    0x00  keepalive, 0x07 close

The monitor only plays the audio while a live video session is open (the app
always has one); the coordinator takes care of that.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import struct
import time

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .quii import QUII_PORT, QUII_SETUP, QuIIStreamError, encode_device_password

SAMPLE_RATE = 8000
CHUNK_BYTES = 640  # 80 ms of 8 kHz A-law
ALAW_SILENCE = 0xD5
SETUP_TIMEOUT_S = 10
KEEPALIVE_INTERVAL_S = 5
_AES_IV = b"0" * 16
_TALK_MODE = 0x02
_CHANNEL_ALL = b"\xff\xff"

MSG_KEEPALIVE = 0x00
MSG_CLOSE = 0x07
MSG_LOGIN = 0x0B
MSG_AUDIO_PARAMS = 0x0C
MSG_TALK_SWITCH = 0x0D
MSG_AUDIO = 0xA2
_AUDIO_INNER = b"\x00\x00\x01\xf0\x0e\x02"
_AUDIO_PREFIX = 32


class QuIITalkClient:
    """One talk session: connect, switch talk on, stream A-law, close."""

    def __init__(
        self,
        host: str,
        stream_key: str,
        auth_code: str,
        client_id: str,
        *,
        username: str = "adminapp2",
        custom_id: str = "A0077G0077",
        port: int = QUII_PORT,
    ) -> None:
        key = stream_key.encode("ascii", errors="strict")
        if len(key) != 32:
            raise QuIIStreamError("The monitor did not return a 32-byte stream key")
        suffix = client_id.rsplit("-", 1)[-1]
        if not suffix or len(suffix) > 64:
            raise QuIIStreamError("Invalid QUII client identifier")
        self.host = host
        self.port = port
        self._key = key
        self._auth = (
            f"{username}&&{encode_device_password(auth_code)}".encode()
            + b"\x00"
            + custom_id.encode("ascii")
            + b"\x00"
            + suffix.encode("ascii")
            + b"\x00"
        )

    # ---------------------------------------------------------------- framing
    def _encrypt(self, data: bytes) -> bytes:
        enc = Cipher(algorithms.AES(self._key), modes.CBC(_AES_IV)).encryptor()
        return enc.update(data) + enc.finalize()

    def _decrypt(self, data: bytes) -> bytes:
        dec = Cipher(algorithms.AES(self._key), modes.CBC(_AES_IV)).decryptor()
        return dec.update(data) + dec.finalize()

    @staticmethod
    def _header(kind: int) -> bytearray:
        header = bytearray(32)
        header[0] = kind
        struct.pack_into("<Q", header, 1, int(time.time()))
        return header

    def _command(self, header: bytearray, params: bytes = b"") -> bytes:
        body_len = (len(params) + 32 + 15) // 16 * 16
        struct.pack_into("<H", header, 9, body_len)
        if params:
            struct.pack_into("<H", header, 11, len(params))
        digest = hashlib.sha256(bytes(header) + params).digest()
        body = params + digest + bytes(body_len - len(params) - len(digest))
        return self._encrypt(bytes(header)) + self._encrypt(body)

    def login_message(self) -> bytes:
        header = self._header(MSG_LOGIN)
        header[13:15] = _CHANNEL_ALL
        return self._command(header, self._auth)

    def audio_params_message(self) -> bytes:
        header = self._header(MSG_AUDIO_PARAMS)
        header[11:13] = _CHANNEL_ALL
        header[13] = 1
        struct.pack_into("<H", header, 15, SAMPLE_RATE)
        return self._command(header)

    def talk_switch_message(self, *, on: bool) -> bytes:
        header = self._header(MSG_TALK_SWITCH)
        header[11:13] = _CHANNEL_ALL
        header[13] = 0 if on else 1
        return self._command(header)

    def simple_message(self, kind: int) -> bytes:
        return self._command(self._header(kind))

    def audio_message(self, chunk: bytes) -> bytes:
        chunk = chunk.ljust(CHUNK_BYTES, bytes([ALAW_SILENCE]))
        payload = bytearray(_AUDIO_INNER + struct.pack("<H", len(chunk)) + chunk)
        payload[:_AUDIO_PREFIX] = self._encrypt(bytes(payload[:_AUDIO_PREFIX]))
        header = self._header(MSG_AUDIO)
        struct.pack_into("<h", header, 9, _AUDIO_PREFIX)
        struct.pack_into("<I", header, 11, len(payload))
        return self._encrypt(bytes(header)) + bytes(payload)

    # ---------------------------------------------------------------- session
    async def play(self, alaw: bytes) -> None:
        """Stream ``alaw`` (8 kHz mono G.711 A-law) to the door speaker."""
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port), timeout=SETUP_TIMEOUT_S
            )
        except (TimeoutError, OSError) as err:
            raise QuIIStreamError(
                f"Cannot connect to monitor at {self.host}:{self.port}"
            ) from err

        drain_task: asyncio.Task[None] | None = None
        try:
            setup = bytearray(32)
            setup[0] = QUII_SETUP
            setup[9] = _TALK_MODE
            writer.write(bytes(setup))
            await writer.drain()
            reply = await asyncio.wait_for(
                reader.readexactly(32), timeout=SETUP_TIMEOUT_S
            )
            if reply[0] != QUII_SETUP or reply[9] != 0:
                raise QuIIStreamError(f"QUII talk setup rejected (status {reply[9]})")
            if reply[10] != 2 or reply[11] != 1:
                raise QuIIStreamError("Unsupported QUII cipher or digest for talk")

            # The monitor's replies are not needed to talk; read and discard
            # them so its send buffer never fills up.
            drain_task = asyncio.create_task(_drain(reader))
            writer.write(
                self.login_message()
                + self.audio_params_message()
                + self.talk_switch_message(on=False)
            )
            await writer.drain()
            await asyncio.sleep(0.5)
            writer.write(self.talk_switch_message(on=True))
            await writer.drain()
            await asyncio.sleep(0.2)

            loop = asyncio.get_running_loop()
            start = last_keepalive = loop.time()
            for index, offset in enumerate(range(0, len(alaw), CHUNK_BYTES)):
                if drain_task.done():
                    raise QuIIStreamError("The monitor closed the talk channel")
                writer.write(self.audio_message(alaw[offset : offset + CHUNK_BYTES]))
                if loop.time() - last_keepalive >= KEEPALIVE_INTERVAL_S:
                    writer.write(self.simple_message(MSG_KEEPALIVE))
                    last_keepalive = loop.time()
                await writer.drain()
                # Real-time pacing: the monitor has a small playback buffer.
                delay = start + (index + 1) * CHUNK_BYTES / SAMPLE_RATE - loop.time()
                if delay > 0:
                    await asyncio.sleep(delay)

            await asyncio.sleep(0.3)
            writer.write(
                self.talk_switch_message(on=False) + self.simple_message(MSG_CLOSE)
            )
            await writer.drain()
            await asyncio.sleep(0.3)
        except asyncio.IncompleteReadError as err:
            raise QuIIStreamError("Incomplete QUII talk setup from monitor") from err
        except (TimeoutError, OSError) as err:
            raise QuIIStreamError("QUII talk channel failed") from err
        finally:
            if drain_task is not None:
                drain_task.cancel()
                await asyncio.gather(drain_task, return_exceptions=True)
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()


async def _drain(reader: asyncio.StreamReader) -> None:
    while await reader.read(4096):
        pass
