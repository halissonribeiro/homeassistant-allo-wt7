"""Door speaker (talkback) for the Intelbras Allo wT7.

Exposes the outdoor station's speaker as a media player, so audio files and
text-to-speech can be played to whoever is at the door:

    action: tts.speak
    target: {entity_id: tts.google_translate_pt_br}
    data:
      media_player_entity_id: media_player.allo_wt7_alto_falante
      message: "Olá! No momento não podemos atender."

Any source FFmpeg can read is accepted (media source, local file under an
allowed path, or http URL). It is converted to 8 kHz mono G.711 A-law and
streamed over the QUII talk channel.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from homeassistant.components import media_source
from homeassistant.components.ffmpeg import get_ffmpeg_manager
from homeassistant.components.media_player import (
    BrowseMedia,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
    async_process_play_media_url,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .client import AlloWT7Error
from .coordinator import AlloWT7Coordinator
from .entity import AlloWT7Entity
from .quii import QuIIStreamError
from .talk import SAMPLE_RATE

_LOGGER = logging.getLogger(__name__)

# Longest announcement accepted, in seconds (keeps a wrong URL from holding
# the door speaker open forever).
MAX_DURATION_S = 60
FFMPEG_TIMEOUT_S = 30
DEFAULT_VOLUME = 0.75


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the door speaker."""
    async_add_entities(
        [AlloWT7Speaker(entry.runtime_data, entry, get_ffmpeg_manager(hass).binary)]
    )


async def convert_to_alaw(
    ffmpeg_binary: str, source: str, gain: float = 1.0
) -> bytes:
    """Decode any FFmpeg input to 8 kHz mono G.711 A-law."""
    process = await asyncio.create_subprocess_exec(
        ffmpeg_binary,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        source,
        "-t",
        str(MAX_DURATION_S),
        "-ac",
        "1",
        "-ar",
        str(SAMPLE_RATE),
        "-af",
        f"volume={gain:.2f},alimiter=limit=0.9",
        "-f",
        "alaw",
        "-",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            process.communicate(), timeout=FFMPEG_TIMEOUT_S
        )
    except TimeoutError as err:
        process.kill()
        await process.wait()
        raise HomeAssistantError("Timed out converting audio for the door speaker") from err
    if process.returncode != 0 or not stdout:
        detail = stderr.decode(errors="replace").strip().splitlines()[-1:] or [""]
        raise HomeAssistantError(f"Could not convert audio: {detail[0]}")
    return stdout


class AlloWT7Speaker(AlloWT7Entity, MediaPlayerEntity):
    """Plays audio and TTS on the wT7 outdoor station."""

    _attr_should_poll = False
    _attr_icon = "mdi:account-voice"
    _attr_translation_key = "door_speaker"
    _attr_media_content_type = MediaType.MUSIC
    _attr_supported_features = (
        MediaPlayerEntityFeature.PLAY_MEDIA
        | MediaPlayerEntityFeature.BROWSE_MEDIA
        | MediaPlayerEntityFeature.VOLUME_SET
    )

    def __init__(
        self,
        coordinator: AlloWT7Coordinator,
        entry: ConfigEntry,
        ffmpeg_binary: str,
    ) -> None:
        super().__init__(coordinator, entry)
        self._ffmpeg_binary = ffmpeg_binary
        self._attr_unique_id = f"{self._device_key}_door_speaker"
        self._attr_state = MediaPlayerState.IDLE
        self._attr_volume_level = DEFAULT_VOLUME

    @property
    def available(self) -> bool:
        """Talkback needs the same TLS pin as live video (stream key)."""
        return self._coordinator.video_tls_fingerprint_configured

    async def async_set_volume_level(self, volume: float) -> None:
        """Software gain applied when converting (0.0-1.0 -> 0x-2x)."""
        self._attr_volume_level = volume
        self.async_write_ha_state()

    async def async_browse_media(
        self,
        media_content_type: MediaType | str | None = None,
        media_content_id: str | None = None,
    ) -> BrowseMedia:
        return await media_source.async_browse_media(
            self.hass,
            media_content_id,
            content_filter=lambda item: item.media_content_type.startswith("audio/"),
        )

    async def async_play_media(
        self, media_type: MediaType | str, media_id: str, **kwargs: Any
    ) -> None:
        if media_source.is_media_source_id(media_id):
            resolved = await media_source.async_resolve_media(
                self.hass, media_id, self.entity_id
            )
            media_id = resolved.url
        source = async_process_play_media_url(self.hass, media_id)

        # volume_level 0.5 = unchanged; 1.0 = 2x (the wT7 speaker is quiet).
        gain = 2 * (self._attr_volume_level or 0.0)
        alaw = await convert_to_alaw(self._ffmpeg_binary, source, gain)

        self._attr_state = MediaPlayerState.PLAYING
        self.async_write_ha_state()
        try:
            await self._coordinator.async_play_alaw(alaw)
        except (QuIIStreamError, AlloWT7Error) as err:
            raise HomeAssistantError(f"Door speaker failed: {err}") from err
        finally:
            self._attr_state = MediaPlayerState.IDLE
            self.async_write_ha_state()
