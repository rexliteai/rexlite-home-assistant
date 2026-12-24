"""Bounded, administrator-only LAN discovery on the selected HA host."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime
from ipaddress import ip_address
from itertools import chain
from time import monotonic
from urllib.parse import urlsplit

_LOGGER = logging.getLogger(__name__)

DATA_KEY = "rexlite_device_discovery"
ROUTER_SEARCH_TYPES = (
    "urn:schemas-upnp-org:device:InternetGatewayDevice:1",
    "urn:schemas-upnp-org:device:InternetGatewayDevice:2",
)
CALLBACK_SETUP_TIMEOUT = 2
# What Home Assistant's panasonic_viera integration talks to.
VIERA_TYPE = "urn:panasonic-com:service:p00NetworkControl:1"
AIRPLAY_TYPES = ("_airplay._tcp.local.", "_raop._tcp.local.")
CAST_TYPE = "_googlecast._tcp.local."
# Home Assistant finds Apple's own devices, and Sonos has an integration.
_APPLE_MODEL = re.compile(
    r"apple ?tv|audioaccessory|airport|iphone|ipad|ipod|i?mac[a-z]*\d", re.IGNORECASE
)
_OTHER_WAY = frozenset(("apple", "apple inc.", "sonos"))


def _component(name: str):
    # Not a static import: REXLiTE AI must load when this integration is
    # missing or failed its setup (tests/test_manifest_dependencies.py).
    return __import__(f"homeassistant.components.{name}", fromlist=("__name__",))


def local_origin(value: str) -> str:
    """Never offer credentials to public, malformed or credential-bearing URLs."""
    try:
        url = urlsplit(value)
        address = ip_address(url.hostname or "")
        if (
            url.scheme not in {"http", "https"}
            or url.username
            or url.password
            or not address.is_private
            or address.is_loopback
            or address.is_link_local
            or address.is_unspecified
            or address.is_multicast
        ):
            return ""
        host = f"[{address}]" if address.version == 6 else str(address)
        return f"{url.scheme}://{host}" + (f":{url.port}" if url.port else "")
    except ValueError:
        return ""


def deco_candidate(info, configured_hosts: set[str]) -> dict | None:
    data = info.upnp
    maker = str(data.get("manufacturer", "")).lower().replace("-", "")
    model = str(data.get("modelName", ""))[:100]
    name = str(data.get("friendlyName", ""))[:160]
    if "tplink" not in maker or not (
        "deco" in f"{name} {model}".lower()
        or re.fullmatch(r"(?:X|XE|BE|M|E|S|P)\d{1,4}(?:[ -].*)?", model, re.I)
    ):
        return None
    host = local_origin(str(data.get("presentationURL", "")))
    host = host or local_origin(info.ssdp_location)
    if not host or urlsplit(host).hostname in configured_hosts:
        return None
    return {
        "id": f"tplink_deco:{host}",
        "handler": "tplink_deco",
        "name": f"TP-Link Deco {model}".strip(),
        "host": host,
        "source": "ssdp",
    }


def airplay_candidate(info) -> dict | None:
    """A speaker of any brand that plays through AirPlay.

    Bowers & Wilkins, Marshall, JBL, Bose, Samsung soundbars and the like have no
    integration of their own. Home Assistant's Apple TV integration plays to them
    but only looks for Apple's devices by itself; it takes the address by hand.
    """

    def text(*names: str) -> str:
        found = (str(properties.get(name) or "").strip() for name in names)
        return next(filter(None, found), "")[:100]

    properties = info.decoded_properties
    model, maker = text("model", "am"), text("manufacturer")
    if _APPLE_MODEL.match(model) or maker.lower() in _OTHER_WAY:
        return None
    host = next(
        (value for value in info.parsed_addresses() if local_origin(f"http://{value}")),
        "",
    )
    if not host or not info.port:
        return None
    # "AABBCCDDEEFF@Living Room._raop._tcp.local." names the speaker after the @.
    name = info.name.removesuffix(f".{info.type}").split("@", 1)[-1][:160]
    return {
        "id": f"apple_tv:{host}",
        "handler": "apple_tv",
        "name": name or model or host,
        "host": host,
        "port": info.port,
        "manufacturer": maker,
        "model": model,
        "source": "zeroconf",
        "installed": True,
    }


def viera_candidate(info) -> dict | None:
    """A Panasonic VIERA television of before Google TV.

    Home Assistant controls them but does not look for them, though they announce
    their remote control like any other UPnP device.
    """

    origin = local_origin(info.ssdp_location or "")
    if not origin:
        return None
    url, data = urlsplit(origin), info.upnp
    name = str(data.get("friendlyName") or "").replace("_", " ").strip()[:160]
    model = str(data.get("modelNumber") or "").strip()[:100]
    return {
        "id": f"panasonic_viera:{url.hostname}",
        "handler": "panasonic_viera",
        "name": name or model or "Panasonic VIERA",
        "host": url.hostname,
        "port": url.port or 80,
        "manufacturer": "Panasonic",
        "model": model,
        "source": "ssdp",
        "installed": True,
    }


def known_hosts(entries, flows: list[dict]) -> set[str]:
    """Addresses that are set up already, or that offer a better way to add."""

    settings = [{**entry.data, **entry.options} for entry in entries]
    # Its HomeKit side only shows a speaker, so AirPlay is still offered.
    settings += [
        flow.get("context", {})
        for flow in flows
        if flow.get("handler") != "homekit_controller"
    ]
    keys = ("host", "address", "ip_address", "rexlite_host")
    return {
        urlsplit(value).hostname or value if "://" in value else value
        for item in settings
        for key in keys
        if isinstance(value := item.get(key), str)
    }


def discovery_endpoint(info) -> tuple[str, int] | None:
    """Probe only the advertised LAN service, never guessed ports or subnets."""
    location = getattr(info, "ssdp_location", None)
    if location:
        origin = local_origin(location)
        if not origin:
            return None
        url = urlsplit(origin)
        return url.hostname, url.port or (443 if url.scheme == "https" else 80)
    if "._tcp." not in str(getattr(info, "type", "")):
        return None
    host, port = str(getattr(info, "host", "")), getattr(info, "port", None)
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        return None
    origin = local_origin(
        f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"
    )
    return (host, port) if origin else None


async def endpoint_online(host: str, port: int) -> bool:
    """A new TCP handshake; cached announcements are not liveness evidence."""
    writer = None
    try:
        async with asyncio.timeout(1.5):
            _, writer = await asyncio.open_connection(host, port)
            return True
    except (TimeoutError, OSError):
        return False
    finally:
        if writer:
            writer.close()
            try:
                async with asyncio.timeout(0.2):
                    await writer.wait_closed()
            except (TimeoutError, OSError):
                pass


async def online_discovery_flows(hass) -> list[dict]:
    from homeassistant.helpers.service_info.ssdp import SsdpServiceInfo
    from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

    manager = hass.config_entries.flow
    targets = {}
    for info_type in (SsdpServiceInfo, ZeroconfServiceInfo):
        observations = []
        manager.async_progress_by_init_data_type(
            info_type,
            lambda info, observations=observations: observations.append(info) is None,
        )
        for info in observations:
            endpoint = discovery_endpoint(info)
            if endpoint is None or (endpoint not in targets and len(targets) >= 128):
                continue
            matches = manager.async_progress_by_init_data_type(
                info_type, lambda other, info=info: other is info
            )
            targets.setdefault(endpoint, {}).update(
                (flow["flow_id"], flow)
                for flow in matches
                if flow.get("context", {}).get("source") in {"ssdp", "zeroconf"}
            )
    semaphore = asyncio.Semaphore(16)
    verified = {}

    async def check(endpoint, flows):
        async with semaphore:
            if await endpoint_online(*endpoint):
                for flow_id, flow in flows.items():
                    verified[flow_id] = {
                        **flow,
                        "context": {
                            **flow.get("context", {}),
                            "rexlite_online": True,
                            "rexlite_host": endpoint[0],
                            "rexlite_seen_at": datetime.now(UTC).isoformat(),
                        },
                    }

    try:
        async with asyncio.timeout(6):
            async with asyncio.TaskGroup() as group:
                for endpoint, flows in targets.items():
                    group.create_task(check(endpoint, flows))
    except TimeoutError:
        pass  # Keep only completed positive checks; never resurrect cached flows.
    active = {flow["flow_id"] for flow in manager.async_progress()}
    return [flow for key, flow in verified.items() if key in active]


class DeviceDiscovery:
    def __init__(self, hass):
        self.hass = hass
        self.lock = asyncio.Lock()
        self.result = None
        self.finished = 0.0
        self.projectors = None

    async def scan(self):
        async with self.lock:
            if self.result is not None and monotonic() - self.finished < 15:
                return self.result
            result = await self._scan()
            self.result, self.finished = result, monotonic()
            return result

    async def _airplay_speakers(self, flows: list[dict]) -> list[dict]:
        """Speakers only AirPlay reaches, once each and only while they answer."""
        from .homekit_accessories import cached_services

        zeroconf = _component("zeroconf")
        aiozc = await zeroconf.async_get_async_instance(self.hass)
        skip = known_hosts(self.hass.config_entries.async_entries(), flows)
        # Google Cast adds every Cast speaker of the home by itself.
        for info, _seen in cached_services(aiozc, CAST_TYPE):
            skip.update(info.parsed_addresses())
        found = {}
        for service_type in AIRPLAY_TYPES:
            for info, _seen in cached_services(aiozc, service_type):
                candidate = airplay_candidate(info)
                if candidate and candidate["host"] not in skip:
                    found.setdefault(candidate["id"], candidate)
        return await self._answering(found)

    @staticmethod
    async def _answering(found: dict[str, dict]) -> list[dict]:
        rows = list(found.values())[:32]
        online = await asyncio.gather(
            *(endpoint_online(item["host"], item["port"]) for item in rows)
        )
        return [item for item, here in zip(rows, online, strict=True) if here]

    async def _viera_televisions(self) -> list[dict]:
        ssdp = _component("ssdp")
        # Its Google TV or DLNA side is no better way: it is offered next to them.
        skip = known_hosts(self.hass.config_entries.async_entries(), [])
        # Home Assistant asks a television it has not read yet to describe itself.
        async with asyncio.timeout(3):
            known = await ssdp.async_get_discovery_info_by_st(self.hass, VIERA_TYPE)
        found = {}
        for info in known:
            candidate = viera_candidate(info)
            if candidate and candidate["host"] not in skip:
                found.setdefault(candidate["id"], candidate)
        return await self._answering(found)

    async def _call_projectors(self) -> None:
        """No projector says by itself that it is there; they have to be called."""
        from .av_projector import ProjectorSearch

        if self.projectors is None:
            self.projectors = ProjectorSearch(endpoint_online)
        network = _component("network")
        targets = await network.async_get_ipv4_broadcast_addresses(self.hass)
        await self.projectors.call([str(target) for target in targets])

    async def _found_projectors(self) -> list[dict]:
        from .av_serial import DATA_KEY

        if self.projectors is None:
            return []
        # One with Google TV or Cast built in still has a lamp and inputs of its own.
        skip = known_hosts(self.hass.config_entries.async_entries(), [])
        if manager := self.hass.data.get(DATA_KEY):
            skip |= manager.hosts()
        return await self.projectors.found(skip)

    async def _scan(self):
        ssdp, zeroconf = _component("ssdp"), _component("zeroconf")
        SSDP_SCANNER = _component("ssdp.const").SSDP_SCANNER
        from homeassistant.loader import (
            IntegrationNotFound,
            async_get_integration,
            async_get_zeroconf,
        )
        from zeroconf.asyncio import AsyncServiceBrowser

        candidates, warnings = {}, []
        configured = {
            urlsplit(str(entry.data.get("host", ""))).hostname
            for entry in self.hass.config_entries.async_entries("tplink_deco")
        }
        receiving = False

        async def found(info, change):
            # Registration replays cached devices; only fresh network replies count.
            if receiving and change != ssdp.SsdpChange.BYEBYE:
                candidate = deco_candidate(info, configured)
                if candidate:
                    candidates[candidate["id"]] = candidate

        try:
            await self._call_projectors()
        except Exception:  # noqa: BLE001 - only this list is missing then
            _LOGGER.debug("Projectors could not be called", exc_info=True)
        cancels, browser = [], None
        try:
            async with asyncio.timeout(15):
                scanner = self.hass.data.get("ssdp", {}).get(SSDP_SCANNER)
                if scanner:
                    # The HA callback API replays cached device descriptions before
                    # registering. A broad match waits on unrelated/offline devices.
                    # Limit Deco identification to gateway advertisements and never
                    # let replay prevent native SSDP and mDNS probes from running.
                    for search_type in ROUTER_SEARCH_TYPES:
                        try:
                            async with asyncio.timeout(CALLBACK_SETUP_TIMEOUT):
                                cancels.append(
                                    await ssdp.async_register_callback(
                                        self.hass, found, {"ST": search_type}
                                    )
                                )
                        except (TimeoutError, OSError):
                            if "部分路由器辨識逾時" not in warnings:
                                warnings.append("部分路由器辨識逾時")
                    receiving = True
                    await scanner.async_scan()
                else:
                    warnings.append("SSDP 探索尚未啟用")
                try:
                    types = list(await async_get_zeroconf(self.hass))
                    if types:
                        instance = await zeroconf.async_get_async_instance(self.hass)
                        browser = AsyncServiceBrowser(
                            instance.zeroconf, types, handlers=[lambda **kwargs: None]
                        )
                except (ImportError, KeyError, RuntimeError, OSError):
                    warnings.append("mDNS 探索暫時不可用")
                await asyncio.sleep(5)
        except (TimeoutError, OSError):
            warnings.append("部分探索逾時，請稍後重試")
        finally:
            receiving = False
            for cancel in cancels:
                cancel()
            if browser:
                await browser.async_cancel()
        if candidates:
            try:
                await async_get_integration(self.hass, "tplink_deco")
                installed = True
            except IntegrationNotFound:
                installed = False
            for candidate in candidates.values():
                candidate["installed"] = installed
        flows = await online_discovery_flows(self.hass)

        async def listed(what, search):
            try:
                return await search
            except Exception:  # noqa: BLE001 - only this list is missing then
                _LOGGER.debug("%s could not be listed", what, exc_info=True)
                return []

        others = await asyncio.gather(
            listed("AirPlay speakers", self._airplay_speakers(flows)),
            listed("VIERA televisions", self._viera_televisions()),
            listed("Projectors", self._found_projectors()),
        )
        return {
            "flows": flows,
            "candidates": [
                {**c, "online": True, "seenAt": datetime.now(UTC).isoformat()}
                for c in chain(candidates.values(), *others)
            ],
            "warnings": warnings,
            "scannedAt": datetime.now(UTC).isoformat(),
        }


def register_device_discovery(hass):
    import voluptuous as vol
    from homeassistant.components import websocket_api

    if DATA_KEY in hass.data:
        return
    scanner = hass.data[DATA_KEY] = DeviceDiscovery(hass)

    @websocket_api.websocket_command({vol.Required("type"): "rexlite/discovery/scan"})
    @websocket_api.require_admin
    @websocket_api.async_response
    async def scan(hass, connection, msg):
        try:
            result = await scanner.scan()
        except Exception:  # noqa: BLE001 - discovery must not interrupt the tunnel
            connection.send_error(
                msg["id"], "discovery_failed", "設備搜尋失敗，請確認主機探索服務"
            )
            return
        connection.send_result(msg["id"], result)

    websocket_api.async_register_command(hass, scan)
