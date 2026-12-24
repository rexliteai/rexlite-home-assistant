"""Projectors on the LAN and on RS-232, against devices that answer like them."""

from __future__ import annotations

import asyncio
import hashlib
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))

import test_av_serial as base  # noqa: E402 - the hub and the wires are shared

m, p = base.m, base.p
j = sys.modules[f"{base.NAME}.av_projector"]
j.time = p.time

IP = "192.168.1.50"
LIST = (
    "SOURCELIST=30 HDMI1 A0 HDMI2 10 Computer1 41 Video 51 USB Display "
    "52 USB 53 LAN 56 Screen Mirroring1"
)
CONNECT = b"ESC/VP.net\x10\x03\x00\x00\x00\x00"


class Projector(base.Fake):
    """A device that knows when somebody new is on the line."""

    speed = 0

    @property
    def wire(self) -> base.Wire | None:
        return self._wire

    @wire.setter
    def wire(self, wire: base.Wire | None) -> None:
        self._wire = wire
        if wire is not None:
            self._partial = b""
            self.greet()

    def greet(self) -> None:
        """What it does with a new connection."""

    def later(self, seconds: float, job: Any, *args: Any) -> None:
        asyncio.get_running_loop().call_later(seconds, job, *args)


class Epson(Projector):
    """ESC/VP21; ``lan`` wants the ESC/VP.net greeting first."""

    def __init__(self, *, lan: bool = False, awake: bool = True, **traits: Any) -> None:
        self.lan, self.power = lan, "01" if awake else "04"
        self.password = traits.pop("password", "")
        self.status = traits.pop("status", 0x20)
        self.names = traits.pop("names", True)
        self.speaker = traits.pop("speaker", True)
        # Older models say nothing until the lamp is warm.
        self.silent = traits.pop("silent", False)
        self.warm, self.cool = 20, 10
        self.packets: list[bytes] = []
        self.values = {"VOL": "121", "MUTE": "OFF", "SOURCE": "30"}
        super().__init__()

    def greet(self) -> None:
        self.greeted = not self.lan

    def hear(self, data: bytes) -> None:
        if self.greeted:
            super().hear(data)
            return
        self.packets.append(data)
        status = self.status
        if status == 0x20 and self.password:
            given = data[18:34].rstrip(b"\0").decode() if data[15] else ""
            status = 0x20 if given == self.password else 0x43 if given else 0x41
        self.greeted = status == 0x20
        self.say(b"ESC/VP.net\x10\x03\x00\x00" + bytes((status, 0)))
        if not self.greeted:
            self.wire.cut()

    def becomes(self, power: str) -> None:
        self.power = power
        if self.silent:
            self.say(":")

    def on(self, text: str) -> None:
        if self.silent and self.power in ("02", "03"):
            return
        name, _, value = text.rstrip("?").partition(" ")
        if name == "PWR":
            if value == "ON" and self.power in ("00", "04"):
                self.power = "02"
                self.later(self.warm, self.becomes, "01")
            elif value == "OFF" and self.power == "01":
                self.power = "03"
                self.later(self.cool, self.becomes, "04")
            elif value:
                self.say("ERR\r:")
                return
            if not (value and self.silent):
                self.say(f"PWR={self.power}\r:" if not value else ":")
        elif self.power != "01" or (name == "VOL" and not self.speaker):
            self.say("ERR\r:")
        elif name == "SOURCELIST":
            self.say(f"{LIST}\r:" if self.names else "ERR\r:")
        elif name == "SOURCE" and value and value not in ("30", "A0", "10", "56"):
            self.say("ERR\r:")
        elif name in self.values:
            if value == "INC":
                value = str(int(self.values[name]) + 12)
            if value:
                self.values[name] = value
                self.say(":")
            else:
                # Reports of its own come in between.
                self.say("IMEVENT=0001 03 00000002 00000000 T1 F1\r:")
                self.say(f"{name}={self.values[name]}\r:")
        else:
            self.say("ERR\r:")


class Pjlink(Projector):
    def __init__(self, *, level: int = 2, awake: bool = True, **traits: Any) -> None:
        self.level, self.power = level, "1" if awake else "0"
        self.password = traits.pop("password", "")
        self.modern = traits.pop("modern", False)  # Refuses MD5.
        self.sound_alone = traits.pop("sound_alone", False)
        self.maker = traits.pop("maker", "EPSON")
        self.model = traits.pop("model", "EPSON L210SF")
        self.names = {"11": "Computer1", "32": "HDMI1", "33": "HDMI2", "3A": "HDMI2"}
        self.source, self.mute, self.steps = "32", "30", 0
        super().__init__()

    def greet(self) -> None:
        self.sealed = not self.password
        self.say("PJLINK 1 498e4a67\r" if self.password else "PJLINK 0\r")

    def on(self, text: str) -> None:
        if not self.sealed:
            if text == "PJLINK 2" and self.modern:
                self.say("PJLINK 2 3db25e10f69c47a85adb24cf361897e0\r")
                return
            seal, _, order = text.partition("%")
            good = hashlib.md5(f"498e4a67{self.password}".encode()).hexdigest()
            if self.modern:
                mixed = bytes(
                    a ^ b
                    for a, b in zip(
                        bytes.fromhex(seal[:32] or "00"),
                        bytes.fromhex("3db25e10f69c47a85adb24cf361897e0"),
                        strict=False,
                    )
                ).hex()
                good = hashlib.sha256(f"{mixed}{self.password}".encode()).hexdigest()
                good = seal[:32] + good
            if seal != good:
                self.say("PJLINK ERRA\r")
                return
            self.sealed, text = True, f"%{order}"
        level, name, value = text[1], text[2:6], text[7:]
        self.say(f"%{level}{name}={self.answer(int(level), name, value)}\r")

    def answer(self, level: int, name: str, value: str) -> str:
        if level > self.level:
            return "ERR1"
        told = {"CLSS": str(self.level), "INF1": self.maker, "INF2": self.model}
        if name in told:
            return told[name]
        if name == "POWR":
            if value == "?":
                return self.power
            self.power = value
            return "OK"
        if self.power != "1":
            return "ERR3"
        if name == "INST":
            codes = [c for c in self.names if level == 2 or c[1].isdigit()]
            return " ".join(codes)
        if name == "INNM":
            return self.names[value[1:]]
        if name == "INPT":
            if value == "?":
                return self.source
            self.source = value
            return "OK"
        if name == "AVMT":
            if value == "?":
                return self.mute
            if value[0] == "2" and not self.sound_alone:
                return "ERR2"
            self.mute = value
            return "OK"
        if name == "SVOL":
            self.steps += 1 if value == "1" else -1
            return "OK"
        return "ERR1"


class Benq(Projector):
    speed = 9600

    def __init__(self) -> None:
        super().__init__()
        self.values = {"pow": "on", "mute": "off", "sour": "hdmi"}
        self.volume = 5
        self.echo = True

    def on(self, text: str) -> None:
        if not text:
            return
        name, value = text.strip("*#").split("=")
        if name == "modelname":
            self.say("*MODELNAME=LK936ST#\r\n")
        elif name == "vol":
            self.volume += 1 if value == "+" else -1
            self.say(f"*VOL={self.volume}#\r\n")
        elif name == "sour" and value == "rgb":
            self.say("*Unsupported item#\r\n")
        else:
            if value != "?":
                self.values[name] = value
            self.say(f"*{name.upper()}={self.values[name].upper()}#\r\n>")


class Optoma(Projector):
    speed = 19200

    def __init__(self, *, reads_mute: bool = True, end: str = "\r") -> None:
        super().__init__()
        self.power, self.source, self.muted, self.volume = True, "7", False, 5
        self.reads_mute, self.mark = reads_mute, end

    def on(self, text: str) -> None:
        number, value = text[3:].split(" ")
        answer = "P"
        if number == "124":
            answer = f"OK{int(self.power)}"
        elif number == "121":
            answer = f"Ok{self.source}"
        elif number == "356":
            answer = f"OK{int(self.muted)}" if self.reads_mute else "F"
        elif number == "00":
            self.power = value == "1"
            self.say("INFO1\r")
        elif number == "80":
            self.muted = value == "1"
        elif number == "140":
            self.volume += 1 if value == "18" else -1
        elif number == "12":
            self.source = {"1": "7", "15": "8", "5": "2"}.get(value, self.source)
        self.say(answer + self.mark)


class Hub(base.Hub):
    """Projectors by (address, port); a port nobody listens on is closed."""

    async def open(self, line: Any) -> tuple[asyncio.StreamReader, base.Wire]:
        if line.interface != "lan":
            device = self.devices.get(line.port)
            if isinstance(device, Projector) and device.speed:
                device.dead = device.speed != line.baud
            return await super().open(line)
        self.opened.append(line)
        device = self.devices.get((line.host, line.tcp_port))
        if device is None:
            if any(key[0] == line.host for key in self.devices):
                raise p.closed_projector()
            raise m.AvSerialError("av_serial_unreachable", "連不上投影機")
        wire = base.Wire(device)
        self.wires.append(wire)
        return wire.reader, wire


class ProjectorTests(unittest.IsolatedAsyncioTestCase):
    loop_factory = base.Clock

    async def hub(self, devices: dict[Any, Any], store: Any = None) -> Hub:
        hub = await Hub(devices, store).start()
        self.addAsyncCleanup(hub.manager.stop)
        return hub

    async def refused(self, job: Any, code: str) -> str:
        with self.assertRaises(m.AvSerialError) as caught:
            await job
        self.assertEqual(caught.exception.code, code)
        return caught.exception.message

    async def lan(self, hub: Hub, brand: str = "epson", **fields: Any) -> Any:
        line = {"interface": "lan", "host": IP, "path": None}
        return await hub.add(**{"brand": brand, "name": "投影機", **line, **fields})

    # EPSON ---------------------------------------------------------------------

    async def test_an_epson_on_the_lan_is_added_switched_on_and_tells_its_inputs(self):
        epson = Epson(lan=True, awake=False)
        hub = await self.hub({(IP, 3629): epson})
        view = await self.lan(hub)
        self.assertEqual(epson.packets, [CONNECT])
        self.assertEqual((view["kind"], view["online"]), ("projector", True))
        self.assertEqual(
            view["line"],
            {
                "interface": "lan",
                "host": IP,
                "port": 3629,
                "protocol": "escvp",
                "password": False,
            },
        )
        device = hub.manager.devices[view["id"]]
        state = device.driver.states["main"]
        self.assertIs(state.power, False)
        self.assertEqual(view["inputs"], ["HDMI 1", "HDMI 2", "Computer 1", "Video"])
        await device.send("main", "power", True)
        self.assertIs(state.power, True)
        # Picked right after switching it on: it waits until the lamp is warm.
        await device.send("main", "source", "HDMI 2")
        self.assertEqual(epson.power, "01")
        self.assertEqual((epson.values["SOURCE"], state.source), ("A0", "HDMI 2"))
        await base.until(lambda: "LAN" in device.driver.source_list("main"))
        self.assertEqual(
            device.driver.source_list("main"),
            [
                *("HDMI 1", "HDMI 2", "Computer 1", "Video", "USB Display"),
                *("USB", "LAN", "Screen Mirroring 1"),
            ],
        )
        await base.until(lambda: hub.store.data["devices"][0]["sources"].get("53"))
        self.assertEqual(hub.store.data["devices"][0]["learned"]["listed"], "own")
        await device.send("main", "volume", 0.5)
        self.assertEqual(epson.values["VOL"], "128")
        self.assertAlmostEqual(state.volume, 128 / 255)
        await device.send("main", "step", 1)
        self.assertAlmostEqual(state.volume, 140 / 255)
        await device.send("main", "mute", True)
        self.assertEqual((epson.values["MUTE"], state.muted), ("ON", True))
        # Switched off with the remote.
        epson.power = "04"
        await device.refresh()
        self.assertIs(state.power, False)

    async def test_an_epson_with_a_password(self):
        epson = Epson(lan=True, password="Rex2026")
        hub = await self.hub({(IP, 3629): epson})
        message = await self.refused(self.lan(hub), "av_serial_password")
        self.assertIn("有密碼", message)
        message = await self.refused(
            self.lan(hub, password="wrong"), "av_serial_password"
        )
        self.assertIn("密碼不對", message)
        self.assertTrue(all(wire.closed for wire in hub.wires))
        epson.packets.clear()
        view = await self.lan(hub, password="Rex2026")
        # Only sent once it was asked for, on a connection of its own.
        self.assertEqual(epson.packets[0], CONNECT)
        self.assertEqual(
            epson.packets[1],
            CONNECT[:-1] + b"\x01" + b"\x01\x01Rex2026" + bytes(9),
        )
        self.assertIs(view["line"]["password"], True)
        self.assertNotIn("Rex2026", repr((view, hub.opened)))
        listed = await hub.manager.handle({"action": "options"})
        self.assertNotIn("Rex2026", repr(listed))
        # The rest of the settings can change without typing it again.
        epson.password = "New1"
        change = {"action": "update", "device": view["id"]}
        same = await hub.manager.handle(change)
        self.assertTrue(same["device"]["online"])
        await hub.manager.handle({**change, "password": "New1"})
        self.assertEqual(hub.store.data["devices"][0]["line"]["password"], "New1")
        self.assertEqual(
            await self.refused(
                hub.manager.handle({**change, "password": "密碼"}), "av_serial_invalid"
            ),
            "密碼只能用英文、數字和符號，最多 32 個字",
        )

    async def test_an_epson_that_only_leaves_pjlink_open(self):
        epson = Epson(lan=True, status=0x45)
        pjlink = Pjlink(password="Rex2026")
        hub = await self.hub({(IP, 3629): epson, (IP, 4352): pjlink})
        await self.refused(self.lan(hub), "av_serial_password")
        view = await self.lan(hub, password="Rex2026")
        self.assertEqual((view["brand"], view["model"]), ("epson", "EPSON L210SF"))
        self.assertEqual(
            (view["line"]["protocol"], view["line"]["port"]), ("pjlink", 4352)
        )
        self.assertEqual(
            view["inputs"], ["Computer 1", "HDMI 1", "HDMI 2 (33)", "HDMI 2 (3A)"]
        )
        self.assertEqual(view["features"], ["mute", "power", "source", "step"])
        device = hub.manager.devices[view["id"]]
        await device.send("main", "source", "HDMI 2 (3A)")
        self.assertIn("%2INPT 3A", pjlink.sent)
        await device.send("main", "source", "Computer 1")
        self.assertIn("%1INPT 11", pjlink.sent)
        await device.send("main", "step", 1)
        self.assertEqual(pjlink.steps, 1)
        # An EPSON mutes the picture together with the sound.
        await device.send("main", "mute", True)
        self.assertEqual(pjlink.mute, "31")
        await device.send("main", "mute", False)
        self.assertEqual(pjlink.mute, "30")
        saved = hub.store.data["devices"][0]["learned"]
        self.assertEqual((saved["maker"], saved["class"]), ("EPSON", 2))
        await base.until(lambda: hub.store.data["devices"][0]["learned"]["together"])

    async def test_a_projector_that_is_closed_or_not_there(self):
        hub = await self.hub({(IP, 3629): Epson(lan=True, status=0x45)})
        message = await self.refused(self.lan(hub), "av_serial_closed")
        self.assertIn("PJLink", message)
        await self.refused(self.lan(hub, host="192.168.1.99"), "av_serial_unreachable")
        for host in ("8.8.8.8", "127.0.0.1", "projector", ""):
            message = await self.refused(self.lan(hub, host=host), "av_serial_invalid")
            self.assertNotIn("閘道", message)
        await self.refused(self.lan(hub, "onkyo"), "av_serial_invalid")
        await self.refused(hub.add(brand="pjlink"), "av_serial_invalid")
        self.assertIsNone(hub.store.data)

    async def test_an_older_epson_is_silent_until_the_lamp_is_warm(self):
        epson = Epson(awake=False, silent=True, names=False)
        hub = await self.hub({base.USB: epson})
        view = await hub.add(brand="epson")
        self.assertEqual(hub.opened[0].baud, 9600)
        device = hub.manager.devices[view["id"]]
        state = device.driver.states["main"]
        epson.sent.clear()
        await device.send("main", "power", True)
        self.assertEqual((epson.sent, state.power), (["PWR ON"], True))
        await asyncio.sleep(15)
        self.assertEqual(epson.sent, ["PWR ON"])  # It is left alone meanwhile.
        self.assertTrue(device.online)
        await device.send("main", "source", "HDMI 2")
        self.assertEqual((epson.power, state.source), ("01", "HDMI 2"))
        # It has no list of its own, so what it refuses is not offered again.
        await self.refused(device.send("main", "source", "Video"), "av_serial_source")
        self.assertNotIn("Video", device.driver.source_list("main"))
        epson.sent.clear()
        await device.send("main", "power", False)
        self.assertEqual((epson.sent, state.power), (["PWR OFF"], False))
        message = await self.refused(
            device.send("main", "power", True), "av_serial_busy"
        )
        self.assertIn("散熱", message)
        await asyncio.sleep(30)
        await device.send("main", "power", True)
        self.assertEqual(epson.power, "02")

    async def test_an_epson_without_a_speaker_has_no_volume(self):
        epson = Epson(speaker=False)
        hub = await self.hub({base.USB: epson})
        view = await hub.add(brand="epson")
        device = hub.manager.devices[view["id"]]
        await base.until(lambda: "volume" not in device.driver.features)
        self.assertEqual(sorted(device.driver.features), ["mute", "power", "source"])
        await base.until(
            lambda: (
                hub.store.data["devices"][0]["learned"]["lacks"] == ["step", "volume"]
            )
        )
        await hub.manager.stop()
        again = await self.hub({base.USB: Epson(speaker=False)}, hub.store)
        listed = await again.manager.handle({"action": "devices"})
        self.assertEqual(listed["devices"][0]["features"], ["mute", "power", "source"])

    async def test_a_lamp_that_never_answers_again_is_offline(self):
        epson = Epson(awake=False, silent=True)
        hub = await self.hub({base.USB: epson})
        view = await hub.add(brand="epson")
        device = hub.manager.devices[view["id"]]
        epson.dead = True
        await device.send("main", "power", True)
        self.assertTrue(device.online)
        await base.until(lambda: not device.online, 120)

    # PJLink --------------------------------------------------------------------

    async def test_any_projector_with_pjlink_class_1(self):
        nec = Pjlink(level=1, maker="NEC", model="PA703W", sound_alone=True)
        nec.names = {"11": "", "31": "", "32": "", "51": ""}
        nec.source = "31"
        hub = await self.hub({(IP, 4352): nec})
        view = await self.lan(hub, "pjlink")
        self.assertEqual(view["model"], "PA703W")
        self.assertEqual(view["inputs"], ["RGB", "Digital 1", "Digital 2", "Network"])
        self.assertEqual(view["features"], ["mute", "power", "source"])
        self.assertFalse([text for text in nec.sent if text.startswith("%2")])
        device = hub.manager.devices[view["id"]]
        await device.send("main", "mute", True)
        self.assertEqual(nec.mute, "21")  # The picture stays.
        nec.mute = "31"  # Now somebody shut both, with the remote.
        await device.refresh()
        await device.send("main", "mute", False)
        self.assertEqual(nec.mute, "30")

    async def test_the_newer_way_to_sign_in(self):
        self.assertEqual(
            j.pjlink_sha256(
                "3db25e10f69c47a85adb24cf361897e0",
                "c14b279e603d8a5f17e849ba360f2dc5",
                "JBMIAProjectorLink",
            ),
            "c14b279e603d8a5f17e849ba360f2dc5"
            "70ab129eac6924d4c129c9c4fcf45be42e1e776325a66db67e5b6eee50f2a692",
        )
        modern = Pjlink(password="JBMIAProjectorLink", modern=True)
        hub = await self.hub({(IP, 4352): modern})
        await self.refused(
            self.lan(hub, "pjlink", password="wrong"), "av_serial_password"
        )
        view = await self.lan(hub, "pjlink", password="JBMIAProjectorLink")
        self.assertTrue(view["online"])

    async def test_a_projector_that_hangs_up_is_called_back(self):
        pjlink = Pjlink()
        hub = await self.hub({(IP, 4352): pjlink})
        view = await self.lan(hub, "pjlink")
        device = hub.manager.devices[view["id"]]
        seen = []
        device.listeners.append(lambda: seen.append(device.online))
        for connections in (2, 3):
            await asyncio.sleep(25)
            hub.wires[-1].cut()
            await device.send("main", "source", "HDMI 1")
            self.assertEqual((len(hub.wires), device.online), (connections, True))
        self.assertNotIn(False, seen)
        # Off the network for good: only now it is offline.
        hub.devices.clear()
        await asyncio.sleep(25)
        hub.wires[-1].cut()
        await base.until(lambda: not device.online)

    async def test_one_projector_is_added_once_and_comes_back_after_a_restart(self):
        store = base.Store()
        hub = await self.hub({(IP, 4352): Pjlink()}, store)
        view = await self.lan(hub, name="會議室投影機")
        message = await self.refused(self.lan(hub, "pjlink"), "av_serial_port_used")
        self.assertIn("會議室投影機", message)
        self.assertEqual(hub.manager.hosts(), {IP})
        await hub.manager.stop()
        again = await self.hub({(IP, 4352): Pjlink()}, store)
        listed = await again.manager.handle({"action": "devices"})
        self.assertEqual(listed["devices"][0]["inputs"], view["inputs"])
        self.assertIn("step", listed["devices"][0]["features"])
        device = again.manager.devices[view["id"]]
        await base.until(lambda: device.driver.states["main"].source == "HDMI 1")

    # BenQ and Optoma -------------------------------------------------------------

    async def test_a_benq_at_the_speed_its_menu_says(self):
        benq = Benq()
        hub = await self.hub({base.USB: benq})
        view = await hub.add(brand="benq")
        self.assertEqual([line.baud for line in hub.opened], [115200, 9600])
        self.assertEqual((view["model"], view["line"]["baud"]), ("LK936ST", 9600))
        self.assertEqual(view["inputs"], ["HDMI 1", "HDMI 2", "Computer 1"])
        device = hub.manager.devices[view["id"]]
        state = device.driver.states["main"]
        await device.send("main", "source", "HDMI 2")
        self.assertEqual((benq.values["sour"], state.source), ("hdmi2", "HDMI 2"))
        await self.refused(
            device.send("main", "source", "Computer 1"), "av_serial_source"
        )
        self.assertEqual(device.driver.source_list("main"), ["HDMI 1", "HDMI 2"])
        await device.send("main", "step", -1)
        await device.send("main", "mute", True)
        self.assertEqual((benq.volume, state.muted), (4, True))
        await device.send("main", "power", False)
        self.assertEqual((benq.values["pow"], state.power), ("off", False))
        # Picked by hand, only that speed is tried.
        await hub.manager.remove(view["id"])
        hub.opened.clear()
        await self.refused(hub.add(brand="benq", baud=57600), "av_serial_no_answer")
        self.assertEqual([line.baud for line in hub.opened], [57600])
        # A serial server keeps its own speed: one try is enough.
        hub.opened.clear()
        hub.devices["192.168.1.60"] = base.Quiet()
        server = {"path": None, "host": "192.168.1.60", "port": 4001}
        await self.refused(hub.add(brand="benq", **server), "av_serial_no_answer")
        self.assertEqual(len(hub.opened), 1)

    async def test_a_benq_on_the_lan_without_pjlink(self):
        hub = await self.hub({(IP, 8000): Benq()})
        view = await self.lan(hub, "benq")
        self.assertEqual((view["line"]["port"], view["model"]), (8000, "LK936ST"))

    async def test_an_optoma_whatever_its_answers_end_with(self):
        for end, reads_mute in (("\r", True), ("", False)):
            optoma = Optoma(end=end, reads_mute=reads_mute)
            hub = await self.hub({base.USB: optoma})
            view = await hub.add(brand="optoma")
            self.assertEqual(view["line"]["baud"], 19200)
            device = hub.manager.devices[view["id"]]
            state = device.driver.states["main"]
            self.assertEqual((state.power, state.source), (True, "HDMI 1"))
            await device.send("main", "source", "HDMI 2")
            self.assertEqual((optoma.source, state.source), ("8", "HDMI 2"))
            await device.send("main", "mute", True)
            self.assertEqual((optoma.muted, state.muted), (True, True))
            await device.send("main", "step", 1)
            self.assertEqual(optoma.volume, 6)
            await device.send("main", "power", False)
            self.assertEqual((optoma.power, state.power), (False, False))

    async def test_what_the_platform_can_offer(self):
        hub = await self.hub({})
        options = await hub.manager.handle({"action": "options"})
        brands = {item["id"]: item for item in options["brands"]}
        self.assertEqual(
            brands["epson"],
            {
                "id": "epson",
                "label": "EPSON",
                "baud": 9600,
                "custom": False,
                "kind": "projector",
                "lan": True,
                "serial": True,
            },
        )
        self.assertFalse(brands["pjlink"]["serial"])
        self.assertFalse(brands["denon"]["lan"])


class SearchTests(unittest.IsolatedAsyncioTestCase):
    loop_factory = base.Clock

    HELLO = (
        b"ESC/VP.net\x10\x01\x00\x00\x20\x03"
        + b"\x03\x01EB4F5A61".ljust(18, b"\0")
        + b"\x04\x0c".ljust(18, b"\0")
        + b"\x05\x21".ljust(18, b"\0")
    )

    async def search(self, **about: Any) -> tuple[Any, list[Any], set[str]]:
        sent: list[Any] = []
        gone: set[str] = set()

        async def online(host: str, _port: int) -> bool:
            return host not in gone

        async def ask(host: str) -> dict[str, str]:
            return about.get("about", {})

        search = j.ProjectorSearch(online, ask)
        self.ears: dict[int, Any] = {}

        class Ear:
            def sendto(self, words: bytes, target: Any) -> None:
                sent.append((words, target))

            def close(self) -> None:
                sent.append("closed")

        async def listen(protocol: Any, local_addr: Any, allow_broadcast: bool) -> Any:
            assert allow_broadcast
            if local_addr[1] in about.get("taken", ()):
                raise OSError("in use")
            self.ears[local_addr[1]] = protocol()
            return Ear(), None

        loop = asyncio.get_running_loop()
        watch = patch.object(loop, "create_datagram_endpoint", listen)
        watch.start()
        self.addCleanup(watch.stop)
        await search.call(["192.168.1.255"])
        return search, sent, gone

    async def test_epson_and_pjlink_projectors_are_found(self):
        search, sent, gone = await self.search(
            about={"manufacturer": "BenQ", "model": "LK936ST"}
        )
        calls = [
            (b"ESC/VP.net\x10\x01\x00\x00\x00\x00", ("192.168.1.255", 3629)),
            (b"%2SRCH\r", ("192.168.1.255", 4352)),
        ]
        self.assertEqual(sent, calls)
        epson, pjlink = self.ears[3629], self.ears[4352]
        # The hub hears itself, and strangers.
        epson.datagram_received(calls[0][0], ("192.168.1.2", 3629))
        pjlink.datagram_received(calls[1][0], ("192.168.1.2", 4352))
        epson.datagram_received(b"ESC/VP.net\x10\x01\x00\x00\x40\x00", (IP, 3629))
        epson.datagram_received(self.HELLO, ("8.8.8.8", 3629))
        self.assertEqual(await search.found(set()), [])
        epson.datagram_received(self.HELLO, (IP, 3629))
        pjlink.datagram_received(b"%2ACKN=00:26:ab:4f:5a:61\r", (IP, 4352))
        pjlink.datagram_received(b"%2ACKN=00:26:ab:00:00:01\r", ("192.168.1.51", 4352))
        pjlink.datagram_received(b"%2ACKN=00:26:ab:00:00:02\r", ("192.168.1.52", 4352))
        gone.add("192.168.1.52")
        rows = await search.found(set())
        self.assertEqual(
            [(row["handler"], row["host"], row["name"]) for row in rows],
            [
                ("epson", IP, "EPSON EB4F5A61"),
                ("pjlink", "192.168.1.51", "BenQ LK936ST"),
            ],
        )
        self.assertEqual(rows[0]["manufacturer"], "EPSON")
        self.assertEqual(len(await search.found({IP})), 1)  # In use already.
        await asyncio.sleep(2)
        self.assertEqual(sent, calls * 2)
        await asyncio.sleep(12)
        self.assertEqual(sent[4:], ["closed", "closed"])
        await asyncio.sleep(search.REMEMBER)
        self.assertEqual(await search.found(set()), [])

    async def test_a_port_that_is_taken_or_a_projector_with_a_password(self):
        search, sent, _gone = await self.search(taken=(3629,))
        self.assertEqual([port for _, (_, port) in sent], [4352])
        self.ears[4352].datagram_received(b"%2ACKN=00:26:AB:00:00:01\r", (IP, 4352))
        (row,) = await search.found(set())
        self.assertEqual((row["name"], row["manufacturer"]), ("投影機", ""))
        search.close()

    async def test_maker_and_model_are_only_asked_without_a_password(self):
        for password, expected in (
            ("", {"manufacturer": "EPSON", "model": "EPSON L210SF"}),
            ("secret", {}),
        ):
            device = Pjlink(password=password)
            hub = Hub({(IP, 4352): device})
            self.assertEqual(await j.pjlink_about(IP, hub.open), expected)
            self.assertTrue(hub.wires[-1].closed)


if __name__ == "__main__":
    unittest.main()
