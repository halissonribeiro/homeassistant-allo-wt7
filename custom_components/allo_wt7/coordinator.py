"""Coordinator for the Allo wT7 integration.

This coordinator owns the OAC cache (on top of HA's storage helper) so
the cloud is hit at most every `oac_cache_ttl_s` seconds (12h default).
If the cloud is unreachable when the cache expires, the last known OAC keeps
being used on the LAN, so a cloud/internet outage does not lock you out.

Doorbell detection: a background asyncio task polls ``get.record.session``
+ ``get.record.message`` on the LAN every 2 s (adaptive).  When a new
picture filename appears (the wT7 saves one JPEG per ring), the coordinator
fires the ``allo_wt7_doorbell_ring`` event on the HA bus, tagged with the
config entry id so multiple monitors do not trigger each other's automations.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store

from .client import (
    AlloWT7AuthError,
    AlloWT7Client,
    AlloWT7ConnectionError,
    AlloWT7Error,
    AlloWT7RateLimitError,
    AlloWT7UnsupportedError,
    AlloWT7WrongPinError,
    DeviceInfo,
    SystemInfo,
    generate_client_id,
)
from .quii import QuIIAuthenticationError, QuIIStreamClient, QuIIStreamError
from .talk import QuIITalkClient
from .const import (
    CONF_DEVICE_TLS_SHA256,
    CONF_DOORBELL_ENABLED,
    CONF_DOORBELL_POLL_INTERVAL,
    CONF_EMAIL,
    CONF_MAX_UNLOCKS_PER_HOUR,
    CONF_MIN_SECONDS_BETWEEN_UNLOCKS,
    CONF_MONITOR_IP,
    CONF_MONITOR_RETRY_DELAY,
    CONF_NO_CLOUD_REFRESH,
    CONF_OAC_CACHE_TTL,
    CONF_PASSWORD,
    CONF_REQUEST_TIMEOUT,
    CONF_REQUIRE_PIN,
    CONF_UNLOCK_PIN,
    DEFAULT_DOORBELL_ENABLED,
    DEFAULT_DOORBELL_POLL_INTERVAL,
    DEFAULT_MAX_UNLOCKS_PER_HOUR,
    DEFAULT_MIN_SECONDS_BETWEEN_UNLOCKS,
    DEFAULT_MONITOR_RETRY_DELAY,
    DEFAULT_NO_CLOUD_REFRESH,
    DEFAULT_OAC_CACHE_TTL,
    DEFAULT_REQUEST_TIMEOUT,
    DOMAIN,
    EVENT_DOORBELL_RING,
    SIGNAL_UPDATE,
)

_LOGGER = logging.getLogger(__name__)

STORE_VERSION = 1

# --- Doorbell false-ring hardening -------------------------------------------
# The wT7 intermittently returns a TRUNCATED record list (a prefix of the full
# set, missing the newest pictures — observed 40 of 57 on a cold read).  The
# original "filename changed == ring" logic fired every time the computed newest
# filename oscillated between a truncated and a complete read, producing rings
# for pictures that were days old with nobody at the door.
#
# Fix: track a monotonic high-water mark by picture *starttime* and only fire on
# a strictly-newer record.  A truncated read can only ever drop at/below the
# mark, never exceed it, so it can never advance the mark or fire — the
# oscillation is gone.  This is deliberately TIMEZONE-AGNOSTIC: it compares the
# device's own fixed-width starttime strings against each other (lexical compare
# == chronological for 'YYYY-MM-DDtHH:MM:SSz') and never against host wall-clock.
# (An earlier draft used an absolute "is this picture recent?" check, but the
# wT7 runs on GMT-03:00 and its picture-stamp timezone could not be verified, so
# any absolute-time check risked silently suppressing EVERY real ring — strictly
# worse than the bug being fixed.)
#
# Startup baseline: a "stability warmup" establishes the high-water mark without
# firing.  It tracks the running max starttime and locks the baseline once that
# max stops climbing for STABLE_READS consecutive reads (so a truncated first
# read can't set a low baseline — the max climbs to the true newest on the next
# full read, then settles), bounded by MAX_POLLS so a flaky device can't stall
# warmup forever.  State is in-memory and re-warms on each restart; a doorbell
# pressed during the brief (~6-30 s) warmup is absorbed into the baseline and
# not notified (acceptable for a home doorbell, and avoids restored-state false
# notifications on restart).
DOORBELL_WARMUP_STABLE_READS = 3  # consecutive non-increasing reads -> lock baseline
DOORBELL_WARMUP_MAX_POLLS = 15    # hard cap on warmup reads (flaky-device backstop)

# --- Doorbell bandwidth: session reuse -------------------------------------
# Opening a fresh get.record.session forces the device to redo a full listing
# of every picture recorded today; at a 2s poll interval this is the
# dominant cost of doorbell polling (tens of GB/day of LAN traffic). We
# reuse the same session_id across polls (client.poll_last_picture) and only
# force a fresh one periodically, bounding the worst case where a reused
# session silently stops seeing new pictures (no protocol error, just no
# new data) to this many seconds of extra ring-detection latency — same
# order of magnitude as the post-ring throttle window below.
DOORBELL_SESSION_REFRESH_S = 30.0

# When the OAC cache expires while the cloud is down, keep using the cached OAC
# and retry the cloud no more often than this.
OAC_CLOUD_RETRY_S = 600.0

# The monitor's HTTP port is sometimes closed while idle (see client._post_lan),
# so a single failed round trip is normal; only this many in a row mark it
# unreachable. A success marks it reachable again at once.
LAN_FAILURES_BEFORE_UNREACHABLE = 3

# Model / firmware rarely change; re-read them over the LAN this often.
SYSTEM_INFO_REFRESH = timedelta(hours=12)

# Talkback: wait this long for the live video session to deliver a frame
# before starting to talk (the monitor ignores talk audio without video).
TALK_VIDEO_WARMUP_S = 5.0


class AlloWT7Coordinator:
    """Owns the OAC cache, exposes open_door() and doorbell ring detection.

    Nothing is refreshed on a schedule (the doorbell loop is its own task), so
    this is a plain object rather than a DataUpdateCoordinator.
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self._hass = hass
        self._entry = entry
        self._data = entry.data
        self._options = entry.options

        self._store: Store = Store(
            hass, STORE_VERSION, f"{DOMAIN}_{entry.entry_id}_oac"
        )
        self._oac: str | None = None
        self._oac_expires_at: float = 0.0
        # Live-video QUII stream key: kept only in memory, never persisted,
        # logged or exposed in diagnostics.
        self._stream_key: str | None = None
        self._stream_key_lock = asyncio.Lock()
        # One talkback at a time; a second announcement waits its turn.
        self._talk_lock = asyncio.Lock()
        self.device_info: DeviceInfo | None = None
        # Serializes cloud fetches so the doorbell loop and a door press that
        # both find the OAC expired trigger one login, not two.
        self._oac_lock = asyncio.Lock()

        # LAN reachability, fed by the client after every LAN round trip.
        # None until the first LAN call of this run.
        self.lan_reachable: bool | None = None
        self._lan_failures = 0
        # Read with get.system.info; None until read (or if unsupported).
        self.system_info: SystemInfo | None = None
        self._system_info_supported = True

        # Doorbell polling state
        self._doorbell_task: asyncio.Task | None = None
        self._last_picture_filename: str | None = None
        # Monotonic high-water mark by picture starttime (lexical compare works:
        # fixed-width 'YYYY-MM-DDtHH:MM:SSz').  Empty string sorts below any real
        # timestamp.  Only ever increases.  See _doorbell_poll_loop for the rules.
        self._high_water_starttime: str = ""
        # Stability-warmup state (establishes the baseline without firing).
        self._doorbell_baseline_locked: bool = False
        self._warmup_stable_reads: int = 0
        self._warmup_polls: int = 0
        # Reused get.record.session id (bandwidth optimization) + when it was
        # (re)opened, so we know when to force a periodic refresh.
        self._doorbell_session_id: str | None = None
        self._doorbell_session_opened_at: float = 0.0

        self._client = AlloWT7Client(
            async_get_clientsession(hass),
            request_timeout_s=self._opt(CONF_REQUEST_TIMEOUT, DEFAULT_REQUEST_TIMEOUT),
            monitor_retry_delay_s=self._opt(
                CONF_MONITOR_RETRY_DELAY, DEFAULT_MONITOR_RETRY_DELAY
            ),
            max_unlocks_per_hour=self._opt(
                CONF_MAX_UNLOCKS_PER_HOUR, DEFAULT_MAX_UNLOCKS_PER_HOUR
            ),
            min_seconds_between_unlocks=self._opt(
                CONF_MIN_SECONDS_BETWEEN_UNLOCKS,
                DEFAULT_MIN_SECONDS_BETWEEN_UNLOCKS,
            ),
            on_lan_result=self._on_lan_result,
        )

    def _opt(self, key: str, default: Any) -> Any:
        return self._options.get(key, self._data.get(key, default))

    async def async_setup(self) -> None:
        """Load persisted OAC + client_id from disk, then start doorbell polling."""
        stored = await self._store.async_load() or {}
        self._client.client_id = stored.get("client_id") or generate_client_id()
        self._oac = stored.get("oac")
        self._oac_expires_at = stored.get("expires_at", 0.0)
        device_info = stored.get("device_info") or {}
        if device_info:
            self.device_info = DeviceInfo(
                umid=device_info.get("umid", ""),
                model=device_info.get("model", ""),
                name=device_info.get("name", ""),
            )
        await self._save()

        if self._opt(CONF_DOORBELL_ENABLED, DEFAULT_DOORBELL_ENABLED):
            # background task (NOT awaited during bootstrap; auto-cancelled on
            # entry unload) — an infinite poll loop under async_create_task blocks
            # HA's startup phase and logs "waiting for tasks" warnings.
            self._doorbell_task = self._entry.async_create_background_task(
                self._hass,
                self._doorbell_poll_loop(),
                name=f"{DOMAIN}_doorbell_{self._entry.entry_id}",
            )
            _LOGGER.debug("Doorbell polling task created")

    @callback
    def async_start_system_info_refresh(self) -> None:
        """Read system info now and every SYSTEM_INFO_REFRESH.

        Called after the platforms are set up, so the device already exists in
        the registry when the first read lands.
        """
        self._entry.async_create_background_task(
            self._hass,
            self.async_refresh_system_info(),
            name=f"{DOMAIN}_system_info_{self._entry.entry_id}",
        )
        self._entry.async_on_unload(
            async_track_time_interval(
                self._hass, self._async_scheduled_system_info, SYSTEM_INFO_REFRESH
            )
        )

    @property
    def has_cached_oac(self) -> bool:
        return bool(self._oac)

    @property
    def video_tls_fingerprint_configured(self) -> bool:
        """Whether live video has a certificate pin configured."""
        return bool(self._opt(CONF_DEVICE_TLS_SHA256, ""))

    async def async_video_frames(self) -> AsyncIterator[bytes]:
        """Yield live H.264 frames after retrieving the key over pinned HTTPS."""
        for attempt in range(2):
            key, oac = await self._async_get_video_credentials(
                force_refresh=bool(attempt)
            )
            stream = QuIIStreamClient(
                self._data[CONF_MONITOR_IP],
                key,
                oac,
                self._client.client_id,
            )
            try:
                async for frame in stream.video_frames():
                    yield frame
                return
            except QuIIAuthenticationError:
                if attempt:
                    raise
                _LOGGER.warning("QUII rejected video credentials; refreshing once")

    async def async_play_alaw(self, alaw: bytes) -> None:
        """Play 8 kHz G.711 A-law audio on the door speaker.

        The monitor only plays talk audio while a live video session is open
        (as the Allo Plus app does), so a private video session is held open
        for the whole announcement and its frames are discarded.
        """
        async with self._talk_lock:
            key, oac = await self._async_get_video_credentials()
            host = self._data[CONF_MONITOR_IP]
            client_id = self._client.client_id
            video = QuIIStreamClient(host, key, oac, client_id)
            first_frame = asyncio.Event()

            async def _hold_video() -> None:
                async for _frame in video.video_frames():
                    first_frame.set()

            video_task = asyncio.create_task(_hold_video())
            try:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        asyncio.shield(first_frame.wait()), TALK_VIDEO_WARMUP_S
                    )
                if video_task.done():
                    # Surface the video error (auth, unreachable, ...).
                    video_task.result()
                    raise QuIIStreamError("The monitor closed the video session")
                await QuIITalkClient(host, key, oac, client_id).play(alaw)
            finally:
                video_task.cancel()
                await asyncio.gather(video_task, return_exceptions=True)

    async def _async_get_video_credentials(
        self, *, force_refresh: bool = False
    ) -> tuple[str, str]:
        """Return the in-memory stream key and a current OAC for QUII login."""
        async with self._stream_key_lock:
            if force_refresh:
                self._stream_key = None
            for attempt in range(2):
                oac = await self._ensure_oac(
                    force_refresh=force_refresh or bool(attempt)
                )
                if self._stream_key is not None:
                    return self._stream_key, oac
                try:
                    key = await self._client.get_stream_key(
                        self._data[CONF_MONITOR_IP],
                        oac,
                        self._opt(CONF_DEVICE_TLS_SHA256, ""),
                    )
                    self._stream_key = key
                    return key, oac
                except AlloWT7AuthError:
                    if attempt == 0:
                        _LOGGER.warning(
                            "Monitor rejected the OAC for video; refreshing once"
                        )
                        continue
                    raise
        raise RuntimeError("video credential retry loop fell through")

    @property
    def doorbell_polling_running(self) -> bool:
        return self._doorbell_task is not None and not self._doorbell_task.done()

    @property
    def signal_update(self) -> str:
        """Dispatcher signal sent when reachability or system info change."""
        return SIGNAL_UPDATE.format(self._entry.entry_id)

    @callback
    def _on_lan_result(self, ok: bool) -> None:
        if ok:
            self._lan_failures = 0
            reachable = True
        else:
            self._lan_failures += 1
            if self._lan_failures < LAN_FAILURES_BEFORE_UNREACHABLE:
                return
            reachable = False
        if reachable != self.lan_reachable:
            self.lan_reachable = reachable
            _LOGGER.info(
                "Monitor %s on the LAN", "reachable" if reachable else "unreachable"
            )
            async_dispatcher_send(self._hass, self.signal_update)

    async def _async_scheduled_system_info(self, _now: datetime) -> None:
        await self.async_refresh_system_info()

    async def async_refresh_system_info(self) -> None:
        """Read model/firmware over the LAN and mirror them in the device registry.

        Read-only and best effort: failures are logged, never raised, and a
        model that rejects the command is not asked again in this run.
        """
        if not self._system_info_supported:
            return
        try:
            oac = await self._ensure_oac()
            info = await self._client.get_system_info(
                self._data[CONF_MONITOR_IP], oac
            )
        except AlloWT7UnsupportedError as err:
            self._system_info_supported = False
            _LOGGER.debug("System info not available on this model: %s", err)
            return
        except (AlloWT7Error, HomeAssistantError) as err:
            _LOGGER.debug("Could not read system info: %s", err)
            return
        self.system_info = info
        device = dr.async_get(self._hass).async_get_device(
            identifiers={(DOMAIN, self._entry.unique_id or self._entry.entry_id)}
        )
        if device is not None:
            dr.async_get(self._hass).async_update_device(
                device.id,
                model=info.model or device.model,
                sw_version=info.version or device.sw_version,
            )
        async_dispatcher_send(self._hass, self.signal_update)

    async def _save(self) -> None:
        await self._store.async_save(
            {
                "client_id": self._client.client_id,
                "oac": self._oac,
                "expires_at": self._oac_expires_at,
                "device_info": (
                    {
                        "umid": self.device_info.umid,
                        "model": self.device_info.model,
                        "name": self.device_info.name,
                    }
                    if self.device_info
                    else None
                ),
            }
        )

    async def _ensure_oac(self, *, force_refresh: bool = False) -> str:
        """Return a usable OAC, fetching from the cloud only when needed.

        When the cache has expired (not on an explicit force_refresh) and the
        cloud cannot be reached, fall back to the cached OAC: the monitor is
        the real authority and answers 401 if it no longer accepts it, which
        is what triggers a forced refresh.

        In no-cloud-refresh mode the cached OAC is treated as permanent: the
        cloud is used only for the very first login and whenever the monitor
        rejects the OAC (force_refresh after a 401), so a working install
        never touches the cloud again.
        """
        if (
            not force_refresh
            and self._oac
            and (
                self._opt(CONF_NO_CLOUD_REFRESH, DEFAULT_NO_CLOUD_REFRESH)
                or time.time() < self._oac_expires_at
            )
        ):
            return self._oac
        stale_oac = self._oac
        async with self._oac_lock:
            # Another caller may have refreshed while we waited for the lock.
            if self._oac != stale_oac and self._oac:
                return self._oac
            try:
                oac, info = await self._client.fetch_oac(
                    self._data[CONF_EMAIL], self._data[CONF_PASSWORD]
                )
            except AlloWT7ConnectionError as err:
                if stale_oac and not force_refresh:
                    _LOGGER.warning(
                        "Cloud unreachable (%s); reusing cached OAC on the LAN", err
                    )
                    # Don't hit the cloud again on every doorbell poll.
                    self._oac_expires_at = time.time() + OAC_CLOUD_RETRY_S
                    return stale_oac
                raise HomeAssistantError(f"Allo wT7 cloud error: {err}") from err
            except AlloWT7Error as err:
                raise HomeAssistantError(f"Allo wT7 cloud error: {err}") from err
            self._oac = oac
            self.device_info = info
            ttl = self._opt(CONF_OAC_CACHE_TTL, DEFAULT_OAC_CACHE_TTL)
            self._oac_expires_at = time.time() + ttl
            await self._save()
            return oac

    async def async_open_door(self, lock_number: int) -> None:
        """Open the given door (1 = social, 2 = gate, ...).

        Every client error is translated to HomeAssistantError so the UI shows
        a readable message instead of a traceback.
        """
        # Entries created before the optional-PIN feature have no
        # CONF_REQUIRE_PIN key — default True so they keep sending the PIN.
        unlock_pin = (
            self._data.get(CONF_UNLOCK_PIN)
            if self._data.get(CONF_REQUIRE_PIN, True)
            else None
        )
        for attempt in range(2):
            oac = await self._ensure_oac(force_refresh=(attempt == 1))
            try:
                await self._client.open_door(
                    monitor_ip=self._data[CONF_MONITOR_IP],
                    oac=oac,
                    unlock_pin=unlock_pin,
                    lock_number=lock_number,
                )
                return
            except AlloWT7AuthError as err:
                if attempt == 0:
                    _LOGGER.warning(
                        "OAC may be expired (%s) — refreshing once", err
                    )
                    continue
                raise HomeAssistantError(
                    f"Allo wT7 rejected the credential: {err}"
                ) from err
            except AlloWT7UnsupportedError as err:
                # Permanent, model-specific: don't retry.
                raise HomeAssistantError(
                    "This wT7 model does not support the door-open command used "
                    "by the integration and may use a different protocol. See the "
                    "README ('Unsupported models')."
                ) from err
            except AlloWT7WrongPinError as err:
                raise HomeAssistantError(
                    "Allo wT7 rejected the unlock PIN; reconfigure the integration"
                ) from err
            except AlloWT7RateLimitError as err:
                raise HomeAssistantError(
                    f"Allo wT7 unlock rate limit reached: {err}"
                ) from err
            except AlloWT7Error as err:
                raise HomeAssistantError(f"Allo wT7 error: {err}") from err
        # unreachable, but keep type-checkers happy
        raise RuntimeError("open_door retry loop fell through")

    async def async_stop_doorbell_polling(self) -> None:
        """Cancel the background doorbell polling task (called on entry unload)."""
        if self._doorbell_task and not self._doorbell_task.done():
            self._doorbell_task.cancel()
            try:
                await self._doorbell_task
            except asyncio.CancelledError:
                pass
        self._doorbell_task = None
        _LOGGER.debug("Doorbell polling stopped")

    async def _doorbell_poll_loop(self) -> None:
        """Background loop: poll get.record.session/message, fire event on new picture.

        Adaptive interval:
        - Normal: ``doorbell_poll_interval_s`` (default 2 s).
        - After a ring is detected: 10 s for the next 30 s (throttle window).
        - On transient error: 5 s back-off; after 3 consecutive errors the OAC
          is force-refreshed from the cloud.
        """
        normal_interval: float = self._opt(
            CONF_DOORBELL_POLL_INTERVAL, DEFAULT_DOORBELL_POLL_INTERVAL
        )
        throttle_interval = 10.0   # seconds between polls right after a ring
        throttle_window = 30.0     # how long to stay in throttle mode
        error_backoff = 5.0        # sleep after a transient error
        max_consecutive_errors = 3

        throttle_until: float = 0.0
        consecutive_errors: int = 0

        _LOGGER.info(
            "Doorbell polling started (%.1f s normal, %.1f s throttled)",
            normal_interval,
            throttle_interval,
        )

        while True:
            try:
                now = time.monotonic()
                interval = throttle_interval if now < throttle_until else normal_interval
                await asyncio.sleep(interval)

                try:
                    oac = await self._ensure_oac()
                except Exception as exc:  # noqa: BLE001
                    _LOGGER.warning("Doorbell poll: cannot get OAC: %s", exc)
                    consecutive_errors += 1
                    continue

                now_mono = time.monotonic()
                if self._doorbell_session_id is not None and (
                    now_mono - self._doorbell_session_opened_at
                    > DOORBELL_SESSION_REFRESH_S
                ):
                    self._doorbell_session_id = None  # periodic forced refresh

                reused_session_id = self._doorbell_session_id
                filename, starttime, new_session_id, err = (
                    await self._client.poll_last_picture(
                        self._data[CONF_MONITOR_IP],
                        oac,
                        session_id=reused_session_id,
                    )
                )

                if err is not None:
                    consecutive_errors += 1
                    _LOGGER.debug(
                        "Doorbell poll transient error (%d/%d): %s",
                        consecutive_errors,
                        max_consecutive_errors,
                        err,
                    )
                    self._doorbell_session_id = None  # don't retry a bad session
                    if consecutive_errors >= max_consecutive_errors:
                        _LOGGER.info(
                            "Too many consecutive doorbell errors — forcing OAC refresh"
                        )
                        try:
                            await self._ensure_oac(force_refresh=True)
                        except Exception:  # noqa: BLE001
                            pass
                        consecutive_errors = 0
                    await asyncio.sleep(error_backoff)
                    continue

                consecutive_errors = 0
                if new_session_id != reused_session_id:
                    # A fresh session was (re)opened this round — either we
                    # asked for one, or the device rejected the reused one.
                    self._doorbell_session_opened_at = now_mono
                self._doorbell_session_id = new_session_id

                # A reused session legitimately returns "no data" when nothing
                # new has appeared since the last poll — that is a normal,
                # frequent outcome now (not just "empty/truncated read" as it
                # was when every poll relisted the whole day), so it must
                # still count as a (non-climbing) read for warmup purposes;
                # only the ring-fire check below is skipped when there's
                # nothing to compare.
                has_picture = bool(filename and starttime)

                if not self._doorbell_baseline_locked:
                    # Stability warmup: climb the running max to the true newest
                    # picture, then lock once it stops climbing for STABLE_READS
                    # consecutive reads.  A truncated read (or a reused session
                    # reporting nothing new) can only fail to climb (it never
                    # exceeds the true max), so it just counts toward stability
                    # rather than corrupting the baseline.  Never fires.
                    self._warmup_polls += 1
                    if has_picture and starttime > self._high_water_starttime:
                        self._high_water_starttime = starttime
                        self._last_picture_filename = filename
                        self._warmup_stable_reads = 0
                    else:
                        self._warmup_stable_reads += 1
                    if (
                        self._warmup_stable_reads >= DOORBELL_WARMUP_STABLE_READS
                        or self._warmup_polls >= DOORBELL_WARMUP_MAX_POLLS
                    ):
                        self._doorbell_baseline_locked = True
                        _LOGGER.info(
                            "Doorbell baseline locked at %s after %d poll(s)",
                            self._high_water_starttime,
                            self._warmup_polls,
                        )
                    else:
                        _LOGGER.debug(
                            "Doorbell warmup: high-water=%s stable=%d/%d poll=%d",
                            self._high_water_starttime,
                            self._warmup_stable_reads,
                            DOORBELL_WARMUP_STABLE_READS,
                            self._warmup_polls,
                        )
                    continue

                # Nothing to compare against the baseline this poll (reused
                # session reported no new records, or a truncated/empty read)
                # -> never lower the mark, just wait for the next poll.
                if not has_picture:
                    continue

                if starttime > self._high_water_starttime:
                    # Strictly newer than the locked baseline (and than every
                    # picture seen since) -> a genuinely new record appeared ->
                    # a real ring.  Advance the mark (monotonic, never lowered).
                    self._high_water_starttime = starttime
                    self._last_picture_filename = filename
                    _LOGGER.info(
                        "Doorbell ring detected (new picture %s @ %s)",
                        filename,
                        starttime,
                    )
                    throttle_until = time.monotonic() + throttle_window
                    self._hass.bus.async_fire(
                        EVENT_DOORBELL_RING,
                        {
                            "entry_id": self._entry.entry_id,
                            "filename": filename,
                            "starttime": starttime,
                        },
                    )
                # else: starttime <= high-water -> truncated/stale/duplicate read.
                # Ignore it and keep the mark; this is the case that used to
                # generate false rings.

            except asyncio.CancelledError:
                _LOGGER.debug("Doorbell poll loop cancelled")
                break
            except AlloWT7UnsupportedError as exc:
                # This firmware doesn't implement the record-session command;
                # retrying forever only spams the log. Disable polling for the
                # lifetime of this entry.
                _LOGGER.warning(
                    "Doorbell polling disabled — device does not support it (%s)",
                    exc,
                )
                break
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Unexpected error in doorbell poll loop")
                await asyncio.sleep(error_backoff)
