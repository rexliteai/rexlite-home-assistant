"""Discovery identity, exclusion and bounded concurrency checks."""

import asyncio
import importlib.util
import sys
import types
import unittest
from ipaddress import ip_address
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

PATH = Path(__file__).parents[1] / "custom_components/rexlite/device_discovery.py"
package = types.ModuleType("rexlite_discovery_tests")
package.__path__ = [str(PATH.parent)]
sys.modules[package.__name__] = package
spec = importlib.util.spec_from_file_location(f"{package.__name__}.discovery", PATH)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def info(**changes):
    return SimpleNamespace(
        ssdp_location="http://192.168.68.1:1900/description.xml",
        upnp={
            "manufacturer": "TP-Link",
            "modelName": "X55",
            "friendlyName": "TP-Link Router",
            "presentationURL": "http://192.168.68.1",
            **changes,
        },
    )


class CandidateTests(unittest.TestCase):
    def test_deco_uses_actual_presentation_address(self):
        row = m.deco_candidate(info(), set())
        self.assertEqual(row["host"], "http://192.168.68.1")
        self.assertEqual(row["handler"], "tplink_deco")

    def test_existing_deco_and_other_tplink_router_are_not_pending(self):
        self.assertIsNone(m.deco_candidate(info(), {"192.168.68.1"}))
        self.assertIsNone(m.deco_candidate(info(modelName="Archer AX55"), set()))
        self.assertIsNone(m.deco_candidate(info(manufacturer="Unknown"), set()))

    def test_never_suggest_unsafe_credential_destinations(self):
        for value in (
            "http://127.0.0.1",
            "http://169.254.169.254",
            "http://8.8.8.8",
            "http://user:password@192.168.1.1",
            "javascript:alert(1)",
            "http://192.168.1.1:99999",
            "http://0.0.0.0",
            "http://224.0.0.1",
        ):
            self.assertEqual(m.local_origin(value), "")


def speaker(
    name="B&W Formation Wedge", kind="_airplay._tcp.local.", host="192.168.1.40", **text
):
    return SimpleNamespace(
        name=f"{name}.{kind}",
        type=kind,
        port=7000,
        decoded_properties=text,
        parsed_addresses=lambda: [host] if host else [],
    )


class AirPlaySpeakerTests(unittest.TestCase):
    def test_a_speaker_of_any_brand_is_added_by_its_address(self):
        row = m.airplay_candidate(
            speaker(manufacturer="Bowers & Wilkins", model="Formation Wedge")
        )
        self.assertEqual(
            (row["handler"], row["host"], row["name"]),
            ("apple_tv", "192.168.1.40", "B&W Formation Wedge"),
        )
        self.assertEqual(row["manufacturer"], "Bowers & Wilkins")
        older = m.airplay_candidate(
            speaker("AABBCCDDEEFF@展示區", "_raop._tcp.local.", am="Marshall Stanmore")
        )
        self.assertEqual((older["name"], older["id"]), ("展示區", row["id"]))

    def test_apple_and_sonos_are_found_another_way(self):
        for text in (
            {"model": "AppleTV14,1"},
            {"model": "AudioAccessory5,1"},
            {"am": "AirPort10,115"},
            {"model": "MacBookPro18,3"},
            {"model": "Mac14,3"},
            {"model": "iMac21,1"},
            {"model": "iPhone16,2"},
            {"model": "S27", "manufacturer": "Sonos"},
        ):
            self.assertIsNone(m.airplay_candidate(speaker(**text)), text)
        for model in ("Mackie CR-X", "McIntosh MB50", "Marantz AV7705"):
            self.assertIsNotNone(m.airplay_candidate(speaker(model=model)), model)

    def test_only_addresses_of_the_home_are_offered(self):
        for host in ("8.8.8.8", "169.254.10.2", "127.0.0.1", ""):
            self.assertIsNone(m.airplay_candidate(speaker(host=host)), host)

    def test_speakers_already_there_or_with_a_better_way_are_known(self):
        def entry(**data):
            return SimpleNamespace(data=data, options={})

        def flow(handler, host):
            return {"handler": handler, "context": {"rexlite_host": host}}

        hosts = m.known_hosts(
            [
                entry(host="http://192.168.1.5:80"),
                entry(address="192.168.1.6"),
                entry(),
            ],
            [flow("heos", "192.168.1.7"), flow("homekit_controller", "192.168.1.8")],
        )
        self.assertEqual(hosts, {"192.168.1.5", "192.168.1.6", "192.168.1.7"})


class SpeakerListTests(unittest.IsolatedAsyncioTestCase):
    async def test_each_speaker_once_and_only_while_it_answers(self):
        services = {
            "_airplay._tcp.local.": [
                speaker("客廳", host="192.168.1.40", model="Bose Smart Soundbar"),
                speaker("已關機", host="192.168.1.41", model="JBL Bar"),
                speaker("也有 Cast", host="192.168.1.42", model="Marshall Acton"),
                speaker("已加入", host="192.168.1.43", model="HK Citation"),
            ],
            "_raop._tcp.local.": [
                speaker("A1@客廳", "_raop._tcp.local.", "192.168.1.40", am="Bose")
            ],
            "_googlecast._tcp.local.": [
                speaker(kind="_googlecast._tcp.local.", host="192.168.1.42")
            ],
        }
        homekit = SimpleNamespace(
            cached_services=lambda _aiozc, kind: [(row, 0) for row in services[kind]]
        )
        zeroconf = SimpleNamespace(async_get_async_instance=AsyncMock())
        entries = [SimpleNamespace(data={"address": "192.168.1.43"}, options={})]
        hass = SimpleNamespace(
            config_entries=SimpleNamespace(async_entries=lambda: entries)
        )

        async def online(host, _port):
            return host != "192.168.1.41"

        with (
            patch.dict(sys.modules, {f"{m.__package__}.homekit_accessories": homekit}),
            patch.object(m, "_component", lambda _name: zeroconf),
            patch.object(m, "endpoint_online", online),
        ):
            found = await m.DeviceDiscovery(hass)._airplay_speakers([])
        self.assertEqual([item["name"] for item in found], ["客廳"])


class ProjectorListTests(unittest.IsolatedAsyncioTestCase):
    async def test_projectors_are_called_and_those_in_use_are_left_out(self):
        called = []

        class Search:
            def __init__(self, online):
                assert online is m.endpoint_online

            async def call(self, targets):
                called.append(targets)

            async def found(self, skip):
                hosts = [f"192.168.1.{number}" for number in (50, 51, 52)]
                return [{"host": host} for host in hosts if host not in skip]

        entries = [SimpleNamespace(data={"host": "192.168.1.51"}, options={})]
        network = SimpleNamespace(
            async_get_ipv4_broadcast_addresses=AsyncMock(
                return_value={ip_address("192.168.1.255")}
            )
        )
        store = SimpleNamespace(DATA_KEY="devices")
        hass = SimpleNamespace(
            config_entries=SimpleNamespace(async_entries=lambda: entries),
            data={"devices": SimpleNamespace(hosts=lambda: {"192.168.1.52"})},
        )
        modules = {
            f"{m.__package__}.av_projector": SimpleNamespace(ProjectorSearch=Search),
            f"{m.__package__}.av_serial": store,
        }
        with (
            patch.dict(sys.modules, modules),
            patch.object(m, "_component", lambda _name: network),
        ):
            scanner = m.DeviceDiscovery(hass)
            self.assertEqual(await scanner._found_projectors(), [])
            await scanner._call_projectors()
            await scanner._call_projectors()
            rows = await scanner._found_projectors()
        self.assertEqual(called, [["192.168.1.255"]] * 2)
        self.assertEqual([row["host"] for row in rows], ["192.168.1.50"])


class VieraTests(unittest.IsolatedAsyncioTestCase):
    def test_a_television_is_named_by_itself(self):
        tv = info(
            friendlyName="43GX800_Series",
            manufacturer="Panasonic",
            modelName="Panasonic VIErA",
            modelNumber="TH-43GX800W",
        )
        tv.ssdp_location = "http://192.168.1.60:55000/nrc/ddd.xml"
        row = m.viera_candidate(tv)
        self.assertEqual(
            (row["id"], row["handler"], row["host"], row["port"]),
            ("panasonic_viera:192.168.1.60", "panasonic_viera", "192.168.1.60", 55000),
        )
        self.assertEqual((row["name"], row["model"]), ("43GX800 Series", "TH-43GX800W"))
        tv.upnp = {}
        self.assertEqual(m.viera_candidate(tv)["name"], "Panasonic VIERA")
        for location in ("http://8.8.8.8/x", "http://127.0.0.1/x", "", None):
            tv.ssdp_location = location
            self.assertIsNone(m.viera_candidate(tv), location)

    async def test_each_once_while_it_answers_and_not_the_ones_set_up(self):
        def television(host):
            return SimpleNamespace(
                ssdp_location=f"http://{host}:55000/nrc/ddd.xml",
                upnp={"friendlyName": host},
            )

        hosts = ("192.168.1.60", "192.168.1.60", "192.168.1.61", "192.168.1.62")
        ssdp = SimpleNamespace(
            async_get_discovery_info_by_st=AsyncMock(
                return_value=[television(host) for host in hosts]
            )
        )
        entries = [SimpleNamespace(data={"host": "192.168.1.61"}, options={})]
        hass = SimpleNamespace(
            config_entries=SimpleNamespace(async_entries=lambda: entries)
        )

        async def online(host, port):
            self.assertEqual(port, 55000)
            return host != "192.168.1.62"

        with (
            patch.object(m, "_component", lambda _name: ssdp),
            patch.object(m, "endpoint_online", online),
        ):
            rows = await m.DeviceDiscovery(hass)._viera_televisions()
        ssdp.async_get_discovery_info_by_st.assert_awaited_once_with(hass, m.VIERA_TYPE)
        self.assertEqual([row["host"] for row in rows], ["192.168.1.60"])


class EndpointTests(unittest.TestCase):
    def test_only_local_advertised_tcp_services_are_probed(self):
        self.assertEqual(m.discovery_endpoint(info()), ("192.168.68.1", 1900))
        for host in (
            "8.8.8.8",
            "127.0.0.1",
            "169.254.169.254",
            "router.local",
            "0.0.0.0",
        ):
            self.assertIsNone(
                m.discovery_endpoint(
                    SimpleNamespace(type="_http._tcp.local.", host=host, port=80)
                )
            )
        self.assertIsNone(
            m.discovery_endpoint(
                SimpleNamespace(
                    type="_service._udp.local.", host="192.168.1.2", port=9999
                )
            )
        )
        self.assertIsNone(
            m.discovery_endpoint(
                SimpleNamespace(type="_http._tcp.local.", host="192.168.1.2", port=0)
            )
        )


class ConnectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_success_closes_connection_and_failure_is_not_online(self):
        writer = SimpleNamespace(close=Mock(), wait_closed=AsyncMock())
        with patch.object(
            asyncio, "open_connection", AsyncMock(return_value=(None, writer))
        ):
            self.assertTrue(await m.endpoint_online("192.168.1.2", 80))
            writer.close.assert_called_once()
            writer.wait_closed.assert_awaited_once()
        with patch.object(asyncio, "open_connection", AsyncMock(side_effect=OSError())):
            self.assertFalse(await m.endpoint_online("192.168.1.2", 80))


class ScanTests(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_requests_share_scan_and_errors_can_retry(self):
        scanner = m.DeviceDiscovery(None)
        scanner._scan = AsyncMock(return_value={"flows": [], "candidates": []})
        results = await asyncio.gather(scanner.scan(), scanner.scan())
        self.assertEqual(results[0], results[1])
        scanner._scan.assert_awaited_once()
        scanner.finished = 0
        scanner._scan.side_effect = OSError()
        with self.assertRaises(OSError):
            await scanner.scan()
        scanner._scan.side_effect = None
        await scanner.scan()
        self.assertEqual(scanner._scan.await_count, 3)
