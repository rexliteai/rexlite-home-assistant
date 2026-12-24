"""Amplifiers, HDMI switches and projectors (rexlite/av_serial).

The platform lists the hub's serial ports and adds a device once it answered:
on RS-232 / RS-485, or a projector by its address on the LAN. Every device
becomes a Home Assistant media player (``media_player.py``) with power, volume,
mute and input, so whatever plays to a speaker can also play to an amplifier
that has no network port.

Home Assistant itself only covers a few brands over RS-232. Nothing here adds a
requirement: a hub's own port is opened with the serial library Home Assistant
ships, imported when a device needs it, and a serial server on the LAN with
plain asyncio. REXLiTE AI, and the tunnel it carries, loads without either.

Devices are kept in ``.storage/rexlite_av_serial`` (private). One is removed
the way Home Assistant removes a device (``async_remove_config_entry_device``),
which is what the platform's own removal, with its e-mail code, asks for.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import os
import secrets
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

from .av_projector import PJLINK, PROJECTORS, PjlinkDriver, open_projector
from .av_serial_protocol import (
    AMPLIFIERS,
    BAUD_RATES,
    CUSTOM_ACTIONS,
    CUSTOM_INPUTS,
    CUSTOM_KINDS,
    INTERFACES,
    LAN,
    MAIN,
    PARITIES,
    RS232,
    RS485,
    AvSerialError,
    Bus,
    Device,
    Driver,
    Line,
    Opener,
    open_line,
)
from .const import DOMAIN
from .rs485_protocol import GatewayError, gateway_host, gateway_port

_LOGGER = logging.getLogger(__name__)

DATA_KEY = "rexlite_av_serial"
STORE_KEY = "rexlite_av_serial"
STORE_VERSION = 1
PLATFORM = "media_player"
ACTIONS = ("options", "devices", "add", "update")
IDENTIFIER = "av_serial:"
DEVICE_LIMIT = 32
NAME_MAX = 64
DRIVERS: dict[str, type[Driver]] = {
    driver.brand: driver for driver in (*AMPLIFIERS, *PROJECTORS)
}
# How telling a failure is when a device was tried in more than one way.
_TELLING = (
    "av_serial_unreachable",
    "av_serial_no_answer",
    "av_serial_closed",
    "av_serial_busy",
    "av_serial_password",
)
# The platform waits a minute for an answer.
TRY_SECONDS = 50
# USB sticks another integration is for; an amplifier is never behind one.
_RADIO_DOMAINS = frozenset(
    (
        "enocean",
        "homeassistant_connect_zbt2",
        "homeassistant_sky_connect",
        "homeassistant_yellow",
        "zha",
        "zwave_js",
    )
)

# A new zone to show: the device, its saved record and the zone.
Player = tuple[Device, dict[str, Any], str]


def _component(name: str):
    # Not a static import: REXLiTE AI must load when this integration is
    # missing or failed its setup (tests/test_manifest_dependencies.py).
    return __import__(f"homeassistant.components.{name}", fromlist=("__name__",))


def clean_name(value: Any) -> str:
    text = " ".join("".join(c for c in str(value or "") if c.isprintable()).split())
    if not text or len(text) > NAME_MAX:
        raise AvSerialError("av_serial_invalid", f"名稱需為 1–{NAME_MAX} 個字")
    return text


def clean_password(value: Any) -> str:
    """As makers accept it: up to 32 letters, digits and signs."""

    text = str(value or "").strip()
    if len(text) > 32 or not (text.isascii() and text.isprintable()):
        raise AvSerialError(
            "av_serial_invalid", "密碼只能用英文、數字和符號，最多 32 個字"
        )
    return text


def driver_for(record: dict[str, Any]) -> Driver:
    """A projector whose own port is closed is spoken to with PJLink."""

    if record["line"].get("protocol") == PJLINK:
        return PjlinkDriver(record)
    return DRIVERS[record["brand"]](record)


def port_label(path: str, description: str = "", maker: str = "") -> str:
    """What an installer recognises: COM1 on the case, or the adapter's name."""

    name = Path(path).name
    if name.startswith("ttyS") and name[4:].isdigit():
        return f"COM{int(name[4:]) + 1}"
    if maker and description.lower().startswith(maker.lower()):
        maker = ""
    return " ".join(part for part in (maker, description) if part).strip() or name


class AvSerialManager:
    """The saved devices, their open lines and their media players."""

    def __init__(
        self,
        store: Any,
        *,
        ports: Callable[[], Awaitable[list[dict[str, Any]]]],
        register: Callable[[str, dict[str, Any]], dict[str, str]] | None = None,
        opener: Opener = open_line,
    ) -> None:
        self._store = store
        self._ports = ports
        self._register = register
        self._opener = opener
        self._records: list[dict[str, Any]] | None = None
        self._buses: dict[str, Bus] = {}
        self._changing = asyncio.Lock()
        self._entry_id = ""
        self._forward: Callable[[], Awaitable[None]] | None = None
        self._add_players: Callable[[list[Player]], None] | None = None
        self._shown: set[tuple[str, str]] = set()
        self._saving: set[asyncio.Task] = set()
        self.devices: dict[str, Device] = {}

    # Storage -----------------------------------------------------------------

    async def _load(self) -> list[dict[str, Any]]:
        if self._records is None:
            stored = await self._store.async_load()
            found = stored.get("devices") if isinstance(stored, dict) else None
            self._records = [item for item in found or [] if isinstance(item, dict)]
        return self._records

    async def _save(self) -> None:
        await self._store.async_save({"devices": self._records})

    async def _saved(self, device_id: Any) -> dict[str, Any]:
        for record in await self._load():
            if record["id"] == device_id:
                return record
        raise AvSerialError("av_serial_missing", "找不到這台設備，請重新整理")

    # With the config entry -----------------------------------------------------

    @property
    def platform_loaded(self) -> bool:
        return self._add_players is not None

    async def start(self, entry_id: str, forward: Callable[[], Awaitable[None]]):
        """Open the saved devices; without any, no platform is loaded at all."""

        async with self._changing:
            self._entry_id, self._forward = entry_id, forward
            for record in await self._load():
                try:
                    self._launch(record)
                except Exception:  # noqa: BLE001 - one bad record, not the rest
                    _LOGGER.exception("Could not start %s", record.get("name"))
            if self.devices:
                await self._show()

    async def stop(self) -> None:
        async with self._changing:
            self._forward = self._add_players = None
            self._shown.clear()
            self.devices.clear()
            buses, self._buses = list(self._buses.values()), {}
            await asyncio.gather(*(bus.close() for bus in buses))

    def attach(self, add_players: Callable[[list[Player]], None]) -> None:
        """media_player.py is ready to show players."""

        self._add_players = add_players
        self._show_new()

    async def _show(self) -> None:
        if self._add_players is None and self._forward is not None:
            await self._forward()
        else:
            self._show_new()

    def _show_new(self) -> None:
        fresh: list[Player] = []
        for record in self._records or []:
            device = self.devices.get(record["id"])
            if device is None:
                continue
            self._registered(record)
            for zone in device.driver.zones:
                if (record["id"], zone) not in self._shown:
                    self._shown.add((record["id"], zone))
                    fresh.append((device, record, zone))
        if fresh and self._add_players:
            self._add_players(fresh)

    def _registered(self, record: dict[str, Any]) -> dict[str, str]:
        """Its entry in Home Assistant's device list: id and name in use."""

        if self._register is None or not self._entry_id:
            return {}
        return self._register(self._entry_id, record)

    # Lines ---------------------------------------------------------------------

    @staticmethod
    def _line(record: dict[str, Any]) -> Line:
        line = record["line"]
        return Line(
            interface=line.get("interface") or RS232,
            port=line.get("path") or "",
            host=line.get("host") or "",
            tcp_port=int(line.get("port") or 0),
            baud=int(line.get("baud") or 9600),
            parity=line.get("parity") or "N",
            protocol=line.get("protocol") or "",
            password=line.get("password") or "",
        )

    def _bus(self, line: Line) -> Bus:
        if line.key not in self._buses:
            opener = functools.partial(open_projector, self._opener)
            self._buses[line.key] = Bus(line, opener)
        return self._buses[line.key]

    def hosts(self) -> set[str]:
        """The projectors on the LAN that are in use already."""

        lines = [record["line"] for record in self._records or []]
        return {line["host"] for line in lines if line.get("interface") == LAN}

    def _launch(self, record: dict[str, Any], device: Device | None = None) -> None:
        """Start a saved device, or the given one again with its saved settings."""

        driver, bus = driver_for(record), self._bus(self._line(record))
        if device is None:
            device = Device(driver, bus)
            self._watch(device, record)
        else:
            device.rebind(driver, bus)
        bus.devices.append(device)
        bus.start()

    def _watch(self, device: Device, record: dict[str, Any]) -> None:
        self.devices[record["id"]] = device

        def learned() -> None:
            # What the device told about itself since, or an input it was seen
            # on, is known from now on.
            news = self._told(device.driver)
            if device.driver.talks and any(
                value != record.get(key) for key, value in news.items()
            ):
                record.update(news)
                task = asyncio.ensure_future(self._save())
                self._saving.add(task)
                task.add_done_callback(self._saving.discard)

        device.listeners.insert(0, learned)

    @staticmethod
    def _told(driver: Driver) -> dict[str, Any]:
        """What a device tells about itself, as it is saved."""

        news: dict[str, Any] = {"sources": dict(driver.sources)}
        if driver.kind == "projector":
            # Off, it says little; its model may come with the first evening.
            news |= {"model": driver.model, "learned": driver.learned()}
        return news

    async def _leave(self, device: Device) -> None:
        """Off its line; a line nobody uses is closed."""

        bus = device.bus
        with contextlib.suppress(ValueError):
            bus.devices.remove(device)
        if not bus.devices and self._buses.get(bus.line.key) is bus:
            del self._buses[bus.line.key]
            await bus.close()

    async def _check_free(self, line: Line, driver: Driver, own_id: str) -> None:
        """One device per line, except devices told apart on an RS-485 pair."""

        for record in await self._load():
            other = self._line(record)
            if record["id"] == own_id or other.key != line.key:
                continue
            # Two receivers of one brand have no address to tell them apart.
            if line != other or line.interface != RS485 or driver.talks:
                raise AvSerialError(
                    "av_serial_port_used",
                    f"這個 IP 已加入「{record['name']}」"
                    if line.interface == LAN
                    else f"這個連接埠已接「{record['name']}」",
                )
        if not line.port:
            return
        ports = {item["path"]: item for item in await self._ports()}
        if line.port not in ports:
            raise AvSerialError(
                "av_serial_port", "找不到這個連接埠，請確認轉接線已插上"
            )
        if used_by := ports[line.port].get("usedBy"):
            raise AvSerialError("av_serial_port_used", f"這個連接埠已給 {used_by} 使用")

    # What the platform asks ------------------------------------------------------

    def _view(self, record: dict[str, Any]) -> dict[str, Any]:
        device = self.devices.get(record["id"])
        driver = device.driver if device else driver_for(record)
        entry = self._registered(record) if device else {}
        # The password stays here; the platform only learns that there is one.
        line = {**record["line"], "password": bool(record["line"].get("password"))}
        return {
            "id": record["id"],
            "deviceId": entry.get("id"),
            "name": entry.get("name") or record["name"],
            "brand": record["brand"],
            "model": driver.model,
            "kind": driver.kind,
            "line": line,
            "address": record.get("address"),
            "codes": record.get("codes"),
            "zones": list(driver.zones),
            "inputs": driver.source_list(MAIN),
            "features": sorted(driver.features),
            "assumed": not driver.talks,
            "online": bool(device and device.online),
        }

    async def listed(self, _msg: dict[str, Any]) -> dict[str, Any]:
        # A brand only a newer REXLiTE AI knows stays saved, unlisted.
        known = [item for item in await self._load() if item["brand"] in DRIVERS]
        return {"devices": [self._view(record) for record in known]}

    async def options(self, msg: dict[str, Any]) -> dict[str, Any]:
        brands = [
            {
                "id": driver.brand,
                "label": driver.label,
                "baud": driver.baud,
                "custom": not driver.talks,
                "kind": driver.kind,
                "lan": bool(driver.ways),
                "serial": driver is not PjlinkDriver,
            }
            for driver in DRIVERS.values()
        ]
        names = {
            self._line(record).port: record["name"] for record in await self._load()
        }
        ports = [
            {**item, "device": names.get(item["path"])} for item in await self._ports()
        ]
        return {"brands": brands, "ports": ports, **await self.listed(msg)}

    def _draft(self, msg: dict[str, Any], old: dict[str, Any]) -> dict[str, Any]:
        """The record this request describes, with every field checked."""

        brand = msg.get("brand") or old.get("brand")
        if brand not in DRIVERS:
            raise AvSerialError("av_serial_invalid", "請選擇品牌")
        previous = old.get("line") or {}
        draft = {
            "id": old.get("id") or secrets.token_hex(4),
            "brand": brand,
            "name": old.get("name") or clean_name(msg.get("name")),
        }
        if (msg.get("interface") or previous.get("interface")) == LAN:
            return {**draft, "line": self._lan(DRIVERS[brand], msg, previous)}
        if DRIVERS[brand] is PjlinkDriver:
            raise AvSerialError("av_serial_invalid", "這種投影機只能用網路連線")
        if previous.get("interface") == LAN:
            previous = {}
        path, host = msg.get("path"), msg.get("host")
        if not path and not host:
            path, host = previous.get("path"), previous.get("host")
        if brand != old.get("brand"):
            previous = {**previous, "baud": None}  # That was the other one's speed.
        line: dict[str, Any] = {
            "interface": msg.get("interface") or previous.get("interface") or RS232,
            "baud": msg.get("baud") or previous.get("baud") or DRIVERS[brand].baud,
            "parity": msg.get("parity") or previous.get("parity") or "N",
        }
        if host:
            try:
                line["host"] = gateway_host(host)
                line["port"] = gateway_port(msg.get("port") or previous.get("port"))
            except GatewayError as err:
                raise AvSerialError(
                    "av_serial_invalid", err.message.replace("閘道", "序列伺服器")
                ) from err
        elif path:
            line["path"] = str(path)
        else:
            raise AvSerialError("av_serial_invalid", "請選擇連接埠")
        draft["line"] = line
        if not DRIVERS[brand].talks:
            draft["codes"] = msg.get("codes") or old.get("codes") or {}
            address = msg.get("address", old.get("address"))
            if address is not None:
                draft["address"] = address
            if kind := msg.get("kind") or old.get("kind"):
                draft["kind"] = kind
        return draft

    @staticmethod
    def _lan(
        driver: type[Driver], msg: dict[str, Any], previous: dict[str, Any]
    ) -> dict[str, Any]:
        """A projector by its address; how it is spoken to is found out."""

        if not driver.ways:
            raise AvSerialError("av_serial_invalid", "這個品牌不能用網路連線")
        if previous.get("interface") != LAN:
            previous = {}
        try:
            host = gateway_host(msg.get("host") or previous.get("host") or "")
        except GatewayError as err:
            raise AvSerialError(
                "av_serial_invalid", err.message.replace("閘道", "投影機")
            ) from err
        password = msg.get("password", previous.get("password"))
        return {"interface": LAN, "host": host, "password": clean_password(password)}

    def _lines(
        self, draft: dict[str, Any], msg: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """Every way to reach it: its protocols on the LAN, its usual speeds."""

        line, driver = draft["line"], DRIVERS[draft["brand"]]
        if line["interface"] == LAN:
            return [
                {**line, "protocol": protocol, "port": port}
                for protocol, port in driver.ways
            ]
        # A serial server has a speed of its own that is not set from here.
        if msg.get("baud") or line.get("host") or not driver.speeds:
            return [line]
        return [
            {**line, "baud": baud}
            for baud in dict.fromkeys((line["baud"], *driver.speeds))
        ]

    async def _find(self, draft: dict[str, Any], msg: dict[str, Any]) -> Device:
        """The device on the first line it answers on; ``draft`` keeps that one."""

        problem = AvSerialError("av_serial_no_answer", "設備沒有回應，請再試一次")
        rank = -1
        try:
            async with asyncio.timeout(TRY_SECONDS):
                for line in self._lines(draft, msg):
                    draft["line"] = line
                    try:
                        return await self._try(draft)
                    except AvSerialError as err:
                        if err.code not in _TELLING:
                            raise  # Another way would end the same.
                        if (telling := _TELLING.index(err.code)) > rank:
                            problem, rank = err, telling
        except TimeoutError:
            pass
        raise problem

    async def _try(self, draft: dict[str, Any]) -> Device:
        """The device, once it answered, on a line that is left open."""

        driver, line = driver_for(draft), self._line(draft)
        await self._check_free(line, driver, draft["id"])
        bus = self._bus(line)
        device = Device(driver, bus)
        bus.devices.append(device)
        try:
            if not bus.connected.is_set():
                await bus.open()
            if not await device.identify():
                raise AvSerialError(
                    "av_serial_no_answer",
                    "設備沒有回應，請確認電源和線路"
                    if driver.kind == "projector"
                    else "設備沒有回應，請確認電源、線路和鮑率",
                )
        except BaseException:
            await self._leave(device)
            raise
        draft["model"], draft["zones"] = driver.model, list(driver.zones)
        if driver.talks:
            draft |= self._told(driver)
        if isinstance(limits := getattr(driver, "volume_max", None), dict):
            draft["volume"] = dict(limits)
        return device

    async def add(self, msg: dict[str, Any]) -> dict[str, Any]:
        async with self._changing:
            if self._forward is None:
                raise AvSerialError("av_serial_busy", "主機還在啟動，請稍後再試")
            records = await self._load()
            if len(records) >= DEVICE_LIMIT:
                raise AvSerialError("av_serial_limit", f"最多 {DEVICE_LIMIT} 台設備")
            record = self._draft(msg, {})
            device = await self._find(record, msg)
            self._watch(device, record)
            records.append(record)
            device.bus.start()
            await self._save()
            await self._show()
            return {"device": self._view(record)}

    async def update(self, msg: dict[str, Any]) -> dict[str, Any]:
        """Other settings for a saved device; the old ones stay if they fail."""

        async with self._changing:
            record = await self._saved(msg.get("device"))
            device = self.devices.get(record["id"])
            if device is None:
                raise AvSerialError("av_serial_busy", "主機還在啟動，請稍後再試")
            draft = self._draft(msg, record)
            # How a projector is spoken to was found out, not asked for.
            asked = {key: record["line"].get(key) for key in draft["line"]}
            if (draft["brand"], draft["line"]) == (record["brand"], asked):
                # Same line, so it stays open; codes are checked by the driver.
                if not device.driver.talks:
                    device.rebind(DRIVERS[draft["brand"]](draft), device.bus)
                    self._replace(record, draft)
            else:
                await self._leave(device)
                try:
                    tried = await self._find(draft, msg)
                except BaseException:
                    self._launch(record, device)
                    raise
                self._replace(record, draft)
                bus = tried.bus
                bus.devices[bus.devices.index(tried)] = device
                device.rebind(tried.driver, bus)
                bus.start()
            await self._save()
            await self._show()
            return {"device": self._view(record)}

    @staticmethod
    def _replace(record: dict[str, Any], draft: dict[str, Any]) -> None:
        record.clear()
        record.update(draft)

    async def remove(self, device_id: str) -> bool:
        """Forget a device; Home Assistant asks for it from its device page."""

        async with self._changing:
            records = await self._load()
            device = self.devices.pop(device_id, None)
            if device is not None:
                await self._leave(device)
            self._shown = {key for key in self._shown if key[0] != device_id}
            kept = [record for record in records if record["id"] != device_id]
            if len(kept) != len(records):
                records[:] = kept
                await self._save()
            return True

    async def handle(self, msg: dict[str, Any]) -> dict[str, Any]:
        jobs = {
            "options": self.options,
            "devices": self.listed,
            "add": self.add,
            "update": self.update,
        }
        return await jobs[msg["action"]](msg)


# ── Home Assistant ──────────────────────────────────────────────────────────


async def async_start_devices(hass: Any, entry: Any) -> None:
    """Open the saved devices of this hub (called with the config entry)."""

    manager: AvSerialManager | None = hass.data.get(DATA_KEY)
    if manager is not None:
        await manager.start(
            entry.entry_id,
            lambda: hass.config_entries.async_forward_entry_setups(entry, [PLATFORM]),
        )


async def async_stop_devices(hass: Any, entry: Any) -> bool:
    """Close every line, so a reload or another integration can open it."""

    manager: AvSerialManager | None = hass.data.get(DATA_KEY)
    if manager is None:
        return True
    unloaded = True
    if manager.platform_loaded:
        unloaded = await hass.config_entries.async_unload_platforms(entry, [PLATFORM])
    await manager.stop()
    return unloaded


async def async_remove_device(hass: Any, device_entry: Any) -> bool:
    """Only a device added here can be removed, never the hub itself."""

    manager: AvSerialManager | None = hass.data.get(DATA_KEY)
    for domain, value in device_entry.identifiers:
        if domain == DOMAIN and str(value).startswith(IDENTIFIER) and manager:
            return await manager.remove(str(value)[len(IDENTIFIER) :])
    return False


def _dev_paths(value: Any) -> list[str]:
    """Every /dev path somewhere in an integration's settings."""

    if isinstance(value, str):
        return [value] if value.startswith("/dev/") else []
    if isinstance(value, Mapping):
        value = list(value.values())
    if isinstance(value, (list, tuple)):
        return [path for item in value for path in _dev_paths(item)]
    return []


def _by_id_ports() -> list[dict[str, str]]:
    """Without Home Assistant's usb integration: the adapters Linux names."""

    with contextlib.suppress(OSError):
        return [
            {"path": str(item), "label": port_label(str(item))}
            for item in sorted(Path("/dev/serial/by-id").iterdir())
        ]
    return []


async def hub_ports(hass: Any) -> list[dict[str, Any]]:
    """The hub's serial ports, and what already uses each of them."""

    radios: set[str] = set()
    try:
        usb = _component("usb")
        found = []
        for port in await usb.async_scan_serial_ports(hass):
            path, maker = port.device, port.manufacturer or ""
            label = port_label(path, port.description or "", maker)
            found.append({"path": path, "label": label})
            if hasattr(port, "vid") and any(
                matcher["domain"] in _RADIO_DOMAINS
                for matcher in usb.async_get_usb_matchers_for_device(hass, port)
            ):
                radios.add(path)
    except Exception:  # noqa: BLE001 - an older or unloaded usb integration
        _LOGGER.debug("The usb integration listed no ports", exc_info=True)
        found = await hass.async_add_executor_job(_by_id_ports)
    settings = [
        (path, entry.title or entry.domain)
        for entry in hass.config_entries.async_entries()
        if entry.domain != DOMAIN
        for path in [*_dev_paths(entry.data), *_dev_paths(entry.options)]
    ]

    def with_users() -> list[dict[str, Any]]:
        users = {os.path.realpath(path): title for path, title in settings}
        return [
            {
                **item,
                "usedBy": users.get(os.path.realpath(item["path"]))
                or ("Zigbee／Z-Wave" if item["path"] in radios else None),
            }
            for item in found
        ]

    return await hass.async_add_executor_job(with_users)


def register_av_serial(hass: Any) -> AvSerialManager:
    import voluptuous as vol
    from homeassistant.components import websocket_api
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers.storage import Store

    if DATA_KEY in hass.data:
        return hass.data[DATA_KEY]

    def register(entry_id: str, record: dict[str, Any]) -> dict[str, str]:
        device = dr.async_get(hass).async_get_or_create(
            config_entry_id=entry_id,
            identifiers={(DOMAIN, f"{IDENTIFIER}{record['id']}")},
            name=record["name"],
            manufacturer=DRIVERS[record["brand"]].maker
            or (record.get("learned") or {}).get("maker")
            or None,
            model=record.get("model") or None,
        )
        return {"id": device.id, "name": device.name_by_user or device.name or ""}

    manager = AvSerialManager(
        Store(hass, STORE_VERSION, STORE_KEY, private=True),
        ports=lambda: hub_ports(hass),
        register=register,
    )
    hass.data[DATA_KEY] = manager

    async def stopping(_event: Any) -> None:
        await manager.stop()

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stopping)

    text = vol.All(str, vol.Length(max=256))
    code = vol.All(str, vol.Length(max=400))

    @websocket_api.websocket_command(
        {
            vol.Required("type"): "rexlite/av_serial",
            vol.Required("action"): vol.In(ACTIONS),
            vol.Optional("device"): text,
            vol.Optional("brand"): vol.In(tuple(DRIVERS)),
            vol.Optional("name"): text,
            vol.Optional("kind"): vol.In(CUSTOM_KINDS),
            vol.Optional("interface"): vol.In(INTERFACES),
            vol.Optional("path"): text,
            vol.Optional("host"): text,
            vol.Optional("password"): vol.All(str, vol.Length(max=32)),
            vol.Optional("port"): vol.All(int, vol.Range(min=1, max=65535)),
            vol.Optional("baud"): vol.In(BAUD_RATES),
            vol.Optional("parity"): vol.In(PARITIES),
            vol.Optional("address"): vol.Any(
                None, vol.All(int, vol.Range(min=0, max=255))
            ),
            vol.Optional("codes"): {
                vol.Optional("format"): vol.In(("text", "hex")),
                **{vol.Optional(action): code for action in CUSTOM_ACTIONS},
                vol.Optional("inputs"): vol.All(
                    [{vol.Required("name"): text, vol.Required("code"): code}],
                    vol.Length(max=CUSTOM_INPUTS),
                ),
            },
        }
    )
    @websocket_api.require_admin
    @websocket_api.async_response
    async def av_serial(hass, connection, msg):
        try:
            result = await manager.handle(msg)
        except AvSerialError as err:
            connection.send_error(msg["id"], err.code, err.message)
            return
        except Exception:  # noqa: BLE001 - a serial problem must not reach the tunnel
            _LOGGER.exception("Serial device %s failed", msg.get("action"))
            connection.send_error(msg["id"], "av_serial_failed", "沒有完成，請再試一次")
            return
        connection.send_result(msg["id"], result)

    websocket_api.async_register_command(hass, av_serial)
    return manager
