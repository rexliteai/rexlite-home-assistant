"""Media players for the amplifiers, switches and projectors of av_serial.py.

Loaded only on a hub that has one (av_serial.py), after the cloud tunnel.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.media_player import (
    MediaPlayerDeviceClass,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from . import REXLiTEConfigEntry
from .av_serial import DATA_KEY, IDENTIFIER, AvSerialManager
from .av_serial_protocol import (
    MAIN,
    ZONE_LABELS,
    AvSerialError,
    CustomDriver,
    Device,
)
from .const import DOMAIN

FEATURES = {
    "power": MediaPlayerEntityFeature.TURN_ON | MediaPlayerEntityFeature.TURN_OFF,
    "volume": MediaPlayerEntityFeature.VOLUME_SET,
    "step": MediaPlayerEntityFeature.VOLUME_STEP,
    "mute": MediaPlayerEntityFeature.VOLUME_MUTE,
    "source": MediaPlayerEntityFeature.SELECT_SOURCE,
}
DEVICE_CLASSES = {
    "receiver": MediaPlayerDeviceClass.RECEIVER,
    "tv": MediaPlayerDeviceClass.TV,
    # Home Assistant knows projectors since the summer of 2026.
    "projector": getattr(MediaPlayerDeviceClass, "PROJECTOR", None),
}
ICONS = {"projector": "mdi:projector", "switch": "mdi:video-input-hdmi"}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: REXLiTEConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Show every zone of the saved devices, and of those added later."""

    manager: AvSerialManager = hass.data[DATA_KEY]
    manager.attach(
        lambda fresh: async_add_entities(
            REXLiTESerialPlayer(device, record, zone) for device, record, zone in fresh
        )
    )


class REXLiTESerialPlayer(MediaPlayerEntity, RestoreEntity):
    """One zone of an amplifier, or a switch, a projector or a television."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, device: Device, record: dict[str, Any], zone: str) -> None:
        self._device = device
        self._zone = zone
        self._attr_unique_id = f"av_serial_{record['id']}_{zone}"
        self._attr_name = None if zone == MAIN else ZONE_LABELS[zone]
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{IDENTIFIER}{record['id']}")}
        )
        self._attr_assumed_state = not device.driver.talks

    async def async_added_to_hass(self) -> None:
        self._device.listeners.append(self.async_write_ha_state)
        driver = self._device.driver
        if isinstance(driver, CustomDriver) and (
            last := await self.async_get_last_state()
        ):
            power = {MediaPlayerState.ON: True, MediaPlayerState.OFF: False}
            driver.resume(power.get(last.state), last.attributes.get("source"))

    async def async_will_remove_from_hass(self) -> None:
        if self.async_write_ha_state in self._device.listeners:
            self._device.listeners.remove(self.async_write_ha_state)

    @property
    def device_class(self) -> MediaPlayerDeviceClass | None:
        return DEVICE_CLASSES.get(self._device.driver.kind)

    @property
    def icon(self) -> str | None:
        kind = self._device.driver.kind
        return None if DEVICE_CLASSES.get(kind) else ICONS.get(kind)

    @property
    def available(self) -> bool:
        return self._device.online

    @property
    def supported_features(self) -> MediaPlayerEntityFeature:
        features = MediaPlayerEntityFeature(0)
        for name, flag in FEATURES.items():
            if name in self._device.driver.features:
                features |= flag
        return features

    @property
    def state(self) -> MediaPlayerState | None:
        driver = self._device.driver
        power = driver.states[self._zone].power
        if power is None and "power" not in driver.features:
            # A device nobody can switch from here is simply on.
            return MediaPlayerState.ON
        if power is None and driver.talks:
            return None
        return MediaPlayerState.ON if power else MediaPlayerState.OFF

    @property
    def volume_level(self) -> float | None:
        return self._device.driver.states[self._zone].volume

    @property
    def is_volume_muted(self) -> bool | None:
        return self._device.driver.states[self._zone].muted

    @property
    def source(self) -> str | None:
        return self._device.driver.states[self._zone].source

    @property
    def source_list(self) -> list[str] | None:
        return self._device.driver.source_list(self._zone) or None

    async def _send(self, action: str, value: Any = None) -> None:
        try:
            await self._device.send(self._zone, action, value)
        except AvSerialError as err:
            raise HomeAssistantError(err.message) from err

    async def async_turn_on(self) -> None:
        await self._send("power", True)

    async def async_turn_off(self) -> None:
        await self._send("power", False)

    async def async_set_volume_level(self, volume: float) -> None:
        await self._send("volume", volume)

    async def async_volume_up(self) -> None:
        await self._send("step", 1)

    async def async_volume_down(self) -> None:
        await self._send("step", -1)

    async def async_mute_volume(self, mute: bool) -> None:
        await self._send("mute", mute)

    async def async_select_source(self, source: str) -> None:
        await self._send("source", source)
