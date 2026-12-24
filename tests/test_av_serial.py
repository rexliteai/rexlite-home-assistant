"""RS-232 / RS-485 amplifiers and switches, against devices that answer like them."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import sys
import types
import unittest
from pathlib import Path
from typing import Any

PACKAGE = Path(__file__).parents[1] / "custom_components/rexlite"
NAME = "rexlite_av_serial_tests"


def load() -> tuple[Any, Any]:
    package = types.ModuleType(NAME)
    package.__path__ = [str(PACKAGE)]
    sys.modules[NAME] = package
    const = types.ModuleType(f"{NAME}.const")
    const.DOMAIN = "rexlite"
    sys.modules[const.__name__] = const
    for name in ("rs485_protocol", "av_serial_protocol", "av_projector", "av_serial"):
        spec = importlib.util.spec_from_file_location(
            f"{NAME}.{name}", PACKAGE / f"{name}.py"
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    return sys.modules[f"{NAME}.av_serial"], sys.modules[f"{NAME}.av_serial_protocol"]


m, p = load()
p.time = types.SimpleNamespace(monotonic=lambda: asyncio.get_running_loop().time())

USB = "/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_A50285BI-if00-port0"
ZIGBEE = "/dev/serial/by-id/usb-ITead_Sonoff_Zigbee_3.0_USB_Dongle_Plus-if00"
COM2 = "/dev/ttyS1"

NRI = (
    '!1NRI<?xml version="1.0" encoding="utf-8"?>\r\n<response status="ok">'
    '<device id="TX-NR7100"><brand>ONKYO</brand><model>TX-NR7100</model>'
    '<zonelist count="4"><zone id="1" value="1" name="Main" volmax="164" volstep="0"/>'
    '<zone id="2" value="1" name="Zone2" volmax="82" volstep="1"/>'
    '<zone id="3" value="0" name="Zone3" volmax="0" volstep="1"/></zonelist>'
    '<selectorlist count="4"><selector id="01" value="1" name="Apple TV" zone="3"/>'
    '<selector id="02" value="1" name="PC &amp; MOD" zone="3"/>'
    '<selector id="10" value="0" name="BD/DVD" zone="3"/>'
    '<selector id="23" value="1" name="PC &amp; MOD" zone="3"/>'
    '<selector id="80" value="1" name="SOURCE" zone="2"/></selectorlist>'
    "</device></response>\x1a\r\n"
)


class Clock(asyncio.SelectorEventLoop):
    """Waiting takes no time: when nothing is left to do, the clock jumps."""

    def __init__(self) -> None:
        super().__init__()
        self._now = 1000.0
        select = self._selector.select

        def jump(seconds: float | None) -> list[Any]:
            assert seconds is not None, "nothing would ever happen again"
            events = select(0)
            if not events:
                self._now += seconds
            return events

        self._selector.select = jump

    def time(self) -> float:
        return self._now


class Wire:
    """One end of a cable: what the driver writes reaches the fake device."""

    def __init__(self, device: Any) -> None:
        self.reader = asyncio.StreamReader()
        self.device = device
        self.closed = False
        device.wire = self

    def write(self, data: bytes) -> None:
        if self.closed:
            raise OSError("closed")
        self.device.hear(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        return None

    def cut(self) -> None:
        self.reader.feed_eof()


class Fake:
    """A device on a line; ``sent`` is every whole command it received."""

    end = b"\r"

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.dead = False
        self.echo = False
        self.wire: Wire | None = None
        self._partial = b""

    def hear(self, data: bytes) -> None:
        if self.echo:
            self.say(data)
        self._partial += data
        while self.end in self._partial:
            line, self._partial = self._partial.split(self.end, 1)
            text = line.decode("latin-1").strip()
            self.sent.append(text)
            if not self.dead:
                self.on(text)

    def say(self, data: bytes | str) -> None:
        data = data.encode() if isinstance(data, str) else data
        self.wire.reader.feed_data(data)

    def on(self, text: str) -> None:
        raise NotImplementedError


class Onkyo(Fake):
    def __init__(self, *, information: bool = True) -> None:
        super().__init__()
        self.values = {"PWR": "01", "MVL": "52", "AMT": "00", "SLI": "02"}
        self.values |= {"ZPW": "00", "ZVL": "29", "ZMT": "00", "SLZ": "80"}
        self.information = information
        self.deaf_inputs = 0

    def on(self, text: str) -> None:
        code, param = text[2:5], text[5:]
        if code == "NRI":
            if self.information:
                # Slow lines bring it in pieces.
                self.say(NRI[:200])
                asyncio.get_running_loop().call_soon(self.say, NRI[200:])
            return
        if code not in self.values:
            self.say(f"!1{code}N/A\x1a\r\n")
            return
        if param == "QSTN":
            pass
        elif param in ("UP", "DOWN"):
            step = 1 if param == "UP" else -1
            self.values[code] = f"{int(self.values[code], 16) + step:02X}"
        elif code == "SLI" and self.deaf_inputs:
            self.deaf_inputs -= 1  # Still waking up.
            return
        else:
            self.values[code] = param
        self.say(f"!1{code}{self.values[code]}\x1a\r\n")


class Denon(Fake):
    def __init__(self, *, zones: bool = True, main_zone: bool = True) -> None:
        super().__init__()
        self.awake, self.main = True, True
        self.volume, self.mute, self.input = "455", "OFF", "SAT/CBL"
        self.zone = {"on": False, "volume": "30", "mute": "OFF", "input": "SOURCE"}
        self.zones, self.main_zone = zones, main_zone

    def on(self, text: str) -> None:
        head, rest = text[:2], text[2:]
        if head == "PW":
            if rest != "?":
                self.awake = rest == "ON"
            self.say(f"PW{'ON' if self.awake else 'STANDBY'}\r")
        elif head == "ZM" and self.main_zone:
            if rest != "?":
                self.main = rest == "ON"
                self.awake = self.awake or self.main
            self.say(f"ZM{'ON' if self.main and self.awake else 'OFF'}\r")
        elif head == "MV":
            if rest == "UP":
                self.volume = "460"
            elif rest != "?":
                self.volume = rest
            self.say(f"MV{self.volume}\rMVMAX 80\r")
        elif head == "MU":
            self.mute = self.mute if rest == "?" else rest
            self.say(f"MU{self.mute}\r")
        elif head == "SI":
            if rest != "?":
                self.input = rest
            self.say(f"SI{self.input}\rSVOFF\r")
        elif head == "Z2" and self.zones:
            self.on_zone(rest)

    def on_zone(self, rest: str) -> None:
        zone = self.zone
        if rest in ("ON", "OFF"):
            zone["on"] = rest == "ON"
        elif rest.startswith("MU"):
            if rest != "MU?":
                zone["mute"] = rest[2:]
            self.say(f"Z2MU{zone['mute']}\r")
            return
        elif rest.isdigit():
            zone["volume"] = rest
        elif rest != "?":
            zone["input"] = rest
        self.say(f"Z2{'ON' if zone['on'] else 'OFF'}\r")
        self.say(f"Z2{zone['input']}\rZ2{zone['volume']}\rZ2HPFOFF\r")


class Yamaha(Fake):
    end = b"\r\n"

    def __init__(self) -> None:
        super().__init__()
        self.asleep = True
        self.values = {
            "MAIN": {"PWR": "On", "VOL": "-32.0", "MUTE": "Off", "INP": "HDMI1"},
            "ZONE2": {"PWR": "Standby", "VOL": "-40.0", "MUTE": "Off", "INP": "HDMI1"},
        }

    def on(self, text: str) -> None:
        if self.asleep:
            self.asleep = False  # The first command only wakes it.
            return
        unit, rest = text[1:].split(":", 1)
        name, value = rest.split("=", 1)
        if unit == "SYS" and name == "MODELNAME":
            self.say("@SYS:MODELNAME=RX-A1080\r\n")
        elif unit == "SYS" and name == "INPNAME":
            self.say("@SYS:INPNAMEHDMI1=Apple TV\r\n@SYS:INPNAMEHDMI2=MOD\r\n")
            self.say("@SYS:INPNAMEVAUX=V-AUX\r\n")
        elif unit not in self.values:
            self.say("@UNDEFINED\r\n")
        elif name == "MAXVOL":
            self.say(f"@{unit}:MAXVOL=0.0\r\n")
        elif name == "INP" and value == "TUNER":
            self.say("@RESTRICTED\r\n")
        else:
            if value.startswith("Up"):
                self.values[unit]["VOL"] = "-30.0"
            elif value != "?":
                self.values[unit][name] = value
            self.say(f"@{unit}:{name}={self.values[unit][name]}\r\n")


class Aten(Fake):
    def __init__(self) -> None:
        super().__init__()
        self.port, self.output = 1, "ON"

    def on(self, text: str) -> None:
        verdict = "Command OK"
        if text == "read":
            verdict += (
                f"\r\nInput: port{self.port}\r\nOutput: {self.output}\r\nMode: Next"
            )
        elif text.startswith("sw i0"):
            self.port = int(text[-1])
        elif text in ("sw on", "sw off"):
            self.output = text[3:].upper()
        else:
            verdict = "Command incorrect"
        self.say(f"{text} {verdict}\r\n")


class Quiet(Fake):
    """A device that never answers; its commands have no end mark."""

    def hear(self, data: bytes) -> None:
        self.sent.append(data.hex(" "))


class Store:
    def __init__(self, data: Any = None) -> None:
        self.data, self.saves = data, 0

    async def async_load(self) -> Any:
        return self.data

    async def async_save(self, data: Any) -> None:
        self.data, self.saves = data, self.saves + 1


class Hub:
    """The manager with lines that lead to fake devices."""

    def __init__(self, devices: dict[str, Fake], store: Store | None = None) -> None:
        self.devices = devices
        self.store = store or Store()
        self.opened: list[Any] = []
        self.wires: list[Wire] = []
        self.players: dict[tuple[str, str], Any] = {}
        self.forwards = 0
        self.manager = m.AvSerialManager(
            self.store,
            ports=self.ports,
            register=lambda entry, record: {"id": f"dev-{record['id']}"},
            opener=self.open,
        )

    async def ports(self) -> list[dict[str, Any]]:
        return [
            {"path": USB, "label": "FTDI FT232R USB UART", "usedBy": None},
            {"path": ZIGBEE, "label": "Sonoff", "usedBy": "Zigbee"},
            {"path": COM2, "label": "COM2", "usedBy": None},
        ]

    async def open(self, line: Any) -> tuple[asyncio.StreamReader, Wire]:
        self.opened.append(line)
        device = self.devices.get(line.port or line.host)
        if device is None:
            raise m.AvSerialError("av_serial_unreachable", "打不開")
        wire = Wire(device)
        self.wires.append(wire)
        return wire.reader, wire

    async def forward(self) -> None:
        self.forwards += 1
        self.manager.attach(self.show)

    def show(self, players: list[Any]) -> None:
        for device, record, zone in players:
            assert (record["id"], zone) not in self.players
            self.players[(record["id"], zone)] = device

    async def start(self) -> Hub:
        await self.manager.start("entry", self.forward)
        return self

    async def add(self, **fields: Any) -> dict[str, Any]:
        message = {"action": "add", "name": "擴大機", "path": USB, **fields}
        return (await self.manager.handle(message))["device"]


async def until(check: Any, seconds: float = 60) -> None:
    for _ in range(int(seconds / 0.05)):
        if check():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("it never happened")


class AvSerialTests(unittest.IsolatedAsyncioTestCase):
    loop_factory = Clock

    async def hub(self, devices: dict[str, Fake], store: Store | None = None) -> Hub:
        hub = await Hub(devices, store).start()
        self.addAsyncCleanup(hub.manager.stop)
        return hub

    async def refused(self, job: Any, code: str) -> str:
        with self.assertRaises(m.AvSerialError) as caught:
            await job
        self.assertEqual(caught.exception.code, code)
        return caught.exception.message

    # Onkyo / Integra / Pioneer ---------------------------------------------------

    async def test_an_onkyo_tells_its_model_inputs_zones_and_volume_limit(self):
        onkyo = Onkyo()
        hub = await self.hub({USB: onkyo})
        self.assertEqual(hub.forwards, 0)  # Nothing is loaded without a device.
        view = await hub.add(brand="onkyo", name=" 展示區  擴大機 ")
        self.assertEqual(view["name"], "展示區 擴大機")
        self.assertEqual(view["model"], "TX-NR7100")
        self.assertEqual(view["zones"], ["main", "zone2"])
        self.assertEqual(
            view["inputs"], ["Apple TV", "PC & MOD (GAME)", "PC & MOD (CD)"]
        )
        self.assertTrue(view["online"])
        self.assertEqual(view["deviceId"], f"dev-{view['id']}")
        self.assertEqual(hub.opened[0].baud, 9600)
        self.assertEqual(
            sorted(zone for _, zone in hub.players), ["main", "zone2"], hub.players
        )
        device = hub.manager.devices[view["id"]]
        main, zone = device.driver.states["main"], device.driver.states["zone2"]
        self.assertAlmostEqual(main.volume, 0x52 / 164)
        self.assertEqual((main.power, main.muted), (True, False))
        self.assertEqual(main.source, "PC & MOD (GAME)")
        self.assertIs(zone.power, False)
        saved = hub.store.data["devices"][0]
        self.assertEqual(saved["volume"]["zone2"], 82)
        self.assertEqual(saved["line"]["path"], USB)

    async def test_onkyo_zones_are_driven_with_their_own_commands(self):
        onkyo = Onkyo()
        hub = await self.hub({USB: onkyo})
        view = await hub.add(brand="onkyo")
        device = hub.manager.devices[view["id"]]
        onkyo.sent.clear()
        await device.send("main", "source", "Apple TV")
        await device.send("main", "volume", 0.25)
        await device.send("main", "mute", True)
        await device.send("main", "step", 1)
        await device.send("zone2", "power", True)
        await device.send("zone2", "volume", 0.5)
        await device.send("zone2", "source", "SOURCE")
        orders = [text for text in onkyo.sent if not text.endswith("QSTN")]
        self.assertEqual(
            orders,
            [
                "!1SLI01",
                "!1MVL29",
                "!1AMT01",
                "!1MVLUP",
                "!1ZPW01",
                "!1ZVL29",
                "!1SLZ80",
            ],
        )
        state = device.driver.states["zone2"]
        self.assertEqual((state.power, state.source), (True, "SOURCE"))
        self.assertIn("SOURCE", device.driver.source_list("zone2"))
        self.assertNotIn("SOURCE", device.driver.source_list("main"))
        await self.refused(device.send("main", "source", "SOURCE"), "av_serial_source")

    async def test_an_input_is_asked_for_again_while_the_receiver_wakes_up(self):
        onkyo = Onkyo()
        hub = await self.hub({USB: onkyo})
        view = await hub.add(brand="onkyo")
        device = hub.manager.devices[view["id"]]
        onkyo.deaf_inputs = 2
        await device.send("main", "source", "Apple TV")
        self.assertEqual(onkyo.values["SLI"], "01")
        onkyo.deaf_inputs = 99
        message = await self.refused(
            device.send("main", "source", "PC & MOD (CD)"), "av_serial_refused"
        )
        self.assertEqual(message, "設備沒有切換到這個輸入")

    async def test_an_older_onkyo_keeps_the_usual_inputs_and_learns_the_scale(self):
        onkyo = Onkyo(information=False)
        onkyo.values["MVL"] = "5A"
        hub = await self.hub({USB: onkyo})
        view = await hub.add(brand="onkyo")
        self.assertIn("CBL/SAT", view["inputs"])
        self.assertEqual(view["model"], "")
        device = hub.manager.devices[view["id"]]
        self.assertAlmostEqual(device.driver.states["main"].volume, 0.9)
        # The knob and the remote are heard without asking.
        seen = []
        device.listeners.append(
            lambda: seen.append(device.driver.states["main"].source)
        )
        onkyo.say("!1SLI41\x1a\r\n")
        await until(lambda: seen)
        self.assertEqual(seen[-1], "LINE")
        await until(lambda: "41" in hub.store.data["devices"][0]["sources"])
        self.assertIn("LINE", device.driver.source_list("main"))

    # Denon / Marantz -----------------------------------------------------------

    async def test_a_denon_and_its_second_zone(self):
        denon = Denon()
        hub = await self.hub({USB: denon})
        view = await hub.add(brand="denon")
        self.assertEqual(view["zones"], ["main", "zone2"])
        device = hub.manager.devices[view["id"]]
        main = device.driver.states["main"]
        self.assertEqual((main.power, main.source), (True, "CBL/SAT"))
        await until(lambda: device.driver.volume_max == 80)
        denon.sent.clear()
        await device.send("main", "volume", 0.50625)
        await device.send("main", "source", "Media Player")
        await device.send("main", "mute", True)
        await device.send("main", "power", False)
        await device.send("zone2", "power", True)
        await device.send("zone2", "volume", 0.5)
        await device.send("zone2", "source", "Bluetooth")
        orders = [text for text in denon.sent if not text.endswith("?")]
        self.assertEqual(
            orders,
            ["MV405", "SIMPLAY", "MUON", "ZMOFF", "Z2ON", "Z240", "Z2BT"],
        )
        self.assertIs(main.power, False)
        zone = device.driver.states["zone2"]
        self.assertEqual((zone.power, zone.source), (True, "Bluetooth"))
        self.assertAlmostEqual(zone.volume, 0.5)

    async def test_a_denon_in_standby_and_one_without_zone_commands(self):
        denon = Denon()
        denon.awake = False
        hub = await self.hub({USB: denon})
        view = await hub.add(brand="denon")
        device = hub.manager.devices[view["id"]]
        self.assertIs(device.driver.states["main"].power, False)
        await device.send("main", "power", True)
        self.assertIn("ZMON", denon.sent)
        self.assertNotIn("PWON", denon.sent)

        old = Denon(zones=False, main_zone=False)
        old.input = "V.AUX"
        hub = await self.hub({USB: old})
        view = await hub.add(brand="denon")
        self.assertEqual(view["zones"], ["main"])
        self.assertIn("V.AUX", view["inputs"])
        device = hub.manager.devices[view["id"]]
        await device.send("main", "power", False)
        self.assertIs(device.driver.states["main"].power, False)
        await device.send("main", "power", True)
        self.assertIs(device.driver.states["main"].power, True)
        self.assertIn("PWSTANDBY", old.sent)
        self.assertIn("PWON", old.sent)

    # YAMAHA ----------------------------------------------------------------------

    async def test_a_yamaha_that_sleeps_and_has_named_inputs(self):
        yamaha = Yamaha()
        hub = await self.hub({USB: yamaha})
        view = await hub.add(brand="yamaha")
        self.assertEqual(view["model"], "RX-A1080")
        self.assertEqual(view["zones"], ["main", "zone2"])
        self.assertEqual(view["inputs"], ["Apple TV", "MOD", "V-AUX", "TUNER"])
        device = hub.manager.devices[view["id"]]
        main = device.driver.states["main"]
        self.assertEqual((main.power, main.source), (True, "Apple TV"))
        self.assertAlmostEqual(main.volume, 48.5 / 80.5)
        yamaha.sent.clear()
        await device.send("main", "source", "MOD")
        await device.send("main", "volume", 0.5)
        await device.send("main", "step", 1)
        await device.send("zone2", "power", True)
        orders = [text for text in yamaha.sent if not text.endswith("?")]
        self.assertEqual(
            orders,
            [
                "@MAIN:INP=HDMI2",
                "@MAIN:VOL=-40.0",
                "@MAIN:VOL=Up 2 dB",
                "@ZONE2:PWR=On",
            ],
        )
        await self.refused(device.send("main", "source", "TUNER"), "av_serial_refused")
        self.assertEqual(main.source, "MOD")

    # ATEN ------------------------------------------------------------------------

    async def test_the_aten_switch(self):
        aten = Aten()
        hub = await self.hub({USB: aten})
        view = await hub.add(brand="aten", name="切換器")
        self.assertEqual(hub.opened[0].baud, 19200)
        self.assertEqual(view["kind"], "switch")
        self.assertEqual(view["features"], ["power", "source"])
        self.assertEqual(view["inputs"], ["HDMI 1", "HDMI 2", "HDMI 3", "HDMI 4"])
        device = hub.manager.devices[view["id"]]
        state = device.driver.states["main"]
        self.assertEqual((state.power, state.source), (True, "HDMI 1"))
        await device.send("main", "source", "HDMI 3")
        self.assertEqual((aten.port, state.source), (3, "HDMI 3"))
        await device.send("main", "power", False)
        self.assertEqual((aten.output, state.power), ("OFF", False))
        # The next source was switched on and the switch followed it by itself.
        aten.port = 2
        await device.refresh()
        self.assertEqual(state.source, "HDMI 2")

    # Codes from a manual ---------------------------------------------------------

    def test_codes_are_read_the_way_manuals_print_them(self):
        def code(text: str, as_hex: bool, address: int | None = None) -> str:
            return p.custom_code(text, as_hex=as_hex, address=address).hex(" ")

        self.assertEqual(code("AA 01 0x0F,ff", True), "aa 01 0f ff")
        self.assertEqual(code("aa010f", True), "aa 01 0f")
        self.assertEqual(
            code("{ID} 06 00 01 00 02{CRC}", True, 1), "01 06 00 01 00 02 59 cb"
        )
        self.assertEqual(code("FA {ID} 10 {SUM}", True, 3), "fa 03 10 0d")
        self.assertEqual(code("FA {ID} 10 {XOR} FE", True, 3), "fa 03 10 e9 fe")
        self.assertEqual(code(r"PWR ON\r", False), b"PWR ON\r".hex(" "))
        self.assertEqual(
            code(r"#{ID}@AV 2>1\r\n", False, 12), b"#12@AV 2>1\r\n".hex(" ")
        )
        self.assertEqual(code(r"\x02ON\x03", False), "02 4f 4e 03")
        for text, as_hex in (("", True), ("A", True), ("XY", True), ("開", False)):
            with self.assertRaises(m.AvSerialError):
                code(text, as_hex)
        with self.assertRaises(m.AvSerialError) as caught:
            code("FA {ID}", True)
        self.assertIn("位址", caught.exception.message)

    async def test_two_devices_share_one_rs485_pair(self):
        quiet = Quiet()
        hub = await self.hub({USB: quiet})
        codes = {
            "format": "hex",
            "on": "FA {ID} 01 {SUM}",
            "off": "FA {ID} 00 {SUM}",
            "inputs": [{"name": "MOD", "code": "FA {ID} 11 {SUM}"}],
        }
        shared = {"brand": "custom", "interface": "rs485", "codes": codes}
        one = await hub.add(name="大廳", address=1, **shared)
        two = await hub.add(name="泳池", address=2, **shared)
        self.assertEqual(len(hub.opened), 1)
        self.assertTrue(one["assumed"] and one["online"])
        self.assertEqual(one["features"], ["power", "source"])
        self.assertEqual(quiet.sent, [])  # Nothing is switched to try it out.
        first, second = (hub.manager.devices[item["id"]] for item in (one, two))
        await first.send("main", "power", True)
        await second.send("main", "source", "MOD")
        self.assertEqual(quiet.sent, ["fa 01 01 fc", "fa 02 11 0d"])
        self.assertIs(first.driver.states["main"].power, True)
        self.assertEqual(second.driver.states["main"].source, "MOD")
        self.assertIs(second.driver.states["main"].power, True)
        # Nothing is read back, so what it was told outlives other codes and a
        # loose cable; an input that is gone does not.
        renamed = {**codes, "inputs": [{"name": "Apple TV", "code": "FA {ID} 11"}]}
        await hub.manager.update({"device": two["id"], "codes": renamed})
        self.assertIs(second.driver.states["main"].power, True)
        self.assertIsNone(second.driver.states["main"].source)
        first.lost()
        self.assertIs(first.driver.states["main"].power, True)
        await self.refused(first.send("main", "mute", True), "av_serial_unsupported")
        await self.refused(
            hub.add(name="餐廳", address=3, **{**shared, "baud": 19200}),
            "av_serial_port_used",
        )
        await hub.manager.remove(one["id"])
        self.assertFalse(hub.wires[0].closed)
        await second.send("main", "power", True)
        await hub.manager.remove(two["id"])
        self.assertTrue(hub.wires[0].closed)
        self.assertEqual(hub.store.data, {"devices": []})

    async def test_custom_codes_need_something_to_send(self):
        hub = await self.hub({USB: Quiet()})
        await self.refused(hub.add(brand="custom", codes={}), "av_serial_code")
        twice = [{"name": "PC", "code": "01"}, {"name": "PC", "code": "02"}]
        await self.refused(
            hub.add(brand="custom", codes={"format": "hex", "inputs": twice}),
            "av_serial_code",
        )
        view = await hub.add(brand="custom", codes={"mute": r"MUTE\r", "on": "1"})
        self.assertEqual(view["features"], ["mute"])

    async def test_a_device_on_typed_codes_is_what_it_was_added_as(self):
        hub = await self.hub({USB: Quiet(), COM2: Denon()})
        codes = {"on": "PWON", "off": "PWSTANDBY"}
        view = await hub.add(brand="custom", kind="projector", codes=codes)
        self.assertEqual(view["kind"], "projector")
        # Other codes say nothing about it, and neither does a restart.
        change = {"action": "update", "device": view["id"], "brand": "custom"}
        codes = {**codes, "mute": "MUTE"}
        changed = await hub.manager.handle({**change, "codes": codes})
        self.assertEqual(changed["device"]["kind"], "projector")
        self.assertEqual(changed["device"]["features"], ["mute", "power"])
        again = await self.hub({USB: Quiet()}, Store(hub.store.data))
        (device,) = (await again.manager.handle({"action": "devices"}))["devices"]
        self.assertEqual(device["kind"], "projector")
        # Unsaid it is an amplifier; a brand the hub knows needs no telling.
        await hub.manager.remove(view["id"])
        view = await hub.add(brand="custom", codes=codes)
        self.assertEqual(view["kind"], "receiver")
        view = await hub.add(brand="denon", path=COM2, kind="tv")
        self.assertEqual(view["kind"], "receiver")
        self.assertNotIn("kind", hub.store.data["devices"][-1])

    # The line --------------------------------------------------------------------

    async def test_an_echo_on_the_pair_is_not_an_answer(self):
        onkyo = Onkyo()
        onkyo.echo = True
        onkyo.dead = True
        hub = await self.hub({USB: onkyo})
        await self.refused(
            hub.add(brand="onkyo", interface="rs485"), "av_serial_no_answer"
        )
        self.assertTrue(hub.wires[-1].closed)
        for echo in (True, False):
            onkyo.dead, onkyo.echo = False, echo
            view = await hub.add(brand="onkyo", interface="rs485")
            # Without an echo, "!1PWR01" starts like the question "!1PWRQSTN".
            self.assertEqual(view["model"], "TX-NR7100")
            device = hub.manager.devices[view["id"]]
            await device.send("main", "source", "Apple TV")
            self.assertEqual(device.driver.states["main"].source, "Apple TV")
            await hub.manager.remove(view["id"])

    async def test_only_one_command_is_on_the_line_at_a_time(self):
        onkyo = Onkyo()
        hub = await self.hub({USB: onkyo})
        view = await hub.add(brand="onkyo", interface="rs485")
        device = hub.manager.devices[view["id"]]
        answers, asked = [], []
        said, heard = onkyo.say, onkyo.hear

        def hear(data: bytes) -> None:
            asked.append(len(answers))
            heard(data)

        def say(data: bytes | str) -> None:
            def later() -> None:
                answers.append(data)
                said(data)

            asyncio.get_running_loop().call_later(0.004, later)

        onkyo.hear, onkyo.say = hear, say
        await asyncio.gather(
            device.send("main", "volume", 0.3), device.send("zone2", "mute", True)
        )
        # Every command waited for the answer to the one before it.
        self.assertEqual(asked, list(range(len(asked))))

    async def test_rs232_carries_one_device_and_never_a_zigbee_stick(self):
        hub = await self.hub({USB: Onkyo(), COM2: Aten()})
        await hub.add(brand="onkyo", name="展示區擴大機")
        message = await self.refused(hub.add(brand="denon"), "av_serial_port_used")
        self.assertIn("展示區擴大機", message)
        await self.refused(hub.add(brand="denon", path=ZIGBEE), "av_serial_port_used")
        await self.refused(hub.add(brand="denon", path="/dev/ttyS7"), "av_serial_port")
        await self.refused(hub.add(brand="denon", path="/etc/passwd"), "av_serial_port")
        options = await hub.manager.handle({"action": "options"})
        ports = {item["path"]: item for item in options["ports"]}
        self.assertEqual(ports[USB]["device"], "展示區擴大機")
        self.assertIsNone(ports[COM2]["device"])
        self.assertEqual(
            [item["id"] for item in options["brands"]],
            [
                *("onkyo", "denon", "yamaha", "aten", "custom"),
                *("epson", "benq", "optoma", "pjlink"),
            ],
        )
        await hub.add(brand="aten", path=COM2, name="切換器")
        self.assertEqual(len(options["devices"]), 1)

    async def test_a_serial_server_must_be_on_the_lan(self):
        hub = await self.hub({"192.168.1.35": Onkyo()})
        server = {"path": None, "host": "192.168.1.35", "port": 4001}
        view = await hub.add(brand="onkyo", **server)
        self.assertEqual(view["line"]["host"], "192.168.1.35")
        self.assertEqual((hub.opened[0].tcp_port, hub.opened[0].port), (4001, ""))
        for host in ("8.8.8.8", "127.0.0.1", "amp.example"):
            message = await self.refused(
                hub.add(brand="onkyo", path=None, host=host, port=4001),
                "av_serial_invalid",
            )
            self.assertNotIn("閘道", message)
        await self.refused(hub.add(brand="onkyo", path=None), "av_serial_invalid")

    async def test_a_device_without_power_is_not_added(self):
        onkyo = Onkyo()
        onkyo.dead = True
        hub = await self.hub({USB: onkyo})
        await self.refused(hub.add(brand="onkyo"), "av_serial_no_answer")
        self.assertIsNone(hub.store.data)
        self.assertEqual(hub.players, {})
        self.assertTrue(hub.wires[0].closed)
        onkyo.dead = False
        self.assertTrue((await hub.add(brand="onkyo"))["online"])

    async def test_offline_and_back(self):
        onkyo = Onkyo()
        hub = await self.hub({USB: onkyo})
        view = await hub.add(brand="onkyo")
        device = hub.manager.devices[view["id"]]
        onkyo.dead = True
        for _ in range(p.SILENT_POLLS):
            self.assertTrue(device.online)
            await device.refresh()
        self.assertFalse(device.online)
        self.assertIsNone(device.driver.states["main"].power)
        await self.refused(device.send("main", "power", True), "av_serial_no_answer")
        onkyo.dead = False
        await device.refresh()
        self.assertTrue(device.online)
        # The adapter is pulled out and plugged in again.
        hub.wires[-1].cut()
        await until(lambda: not device.online)
        await until(lambda: device.driver.states["main"].source == "PC & MOD (GAME)")
        self.assertEqual((len(hub.wires), device.online), (2, True))

    async def test_saved_devices_come_back_after_a_restart(self):
        first = await self.hub({USB: Onkyo()})
        view = await first.add(brand="onkyo", name="展示區擴大機")
        await first.manager.stop()
        self.assertTrue(first.wires[0].closed)
        broken = {"id": "bad", "brand": "unknown", "name": "x", "line": {}}
        store = Store({"devices": [broken, *first.store.data["devices"]]})
        with self.assertLogs(m._LOGGER, "ERROR"):
            hub = await self.hub({USB: Onkyo()}, store)
        self.assertEqual(hub.forwards, 1)
        listed = await hub.manager.handle({"action": "devices"})
        self.assertEqual([item["id"] for item in listed["devices"]], [view["id"]])
        self.assertEqual(
            sorted(hub.players), [(view["id"], "main"), (view["id"], "zone2")]
        )
        device = hub.manager.devices[view["id"]]
        self.assertEqual(device.driver.source_list("main")[0], "Apple TV")
        await until(lambda: device.driver.states["main"].volume is not None)

    # Changes -------------------------------------------------------------------

    async def test_moving_a_device_keeps_it_when_the_new_port_is_wrong(self):
        onkyo = Onkyo()
        hub = await self.hub({USB: onkyo})
        view = await hub.add(brand="onkyo")
        device = hub.manager.devices[view["id"]]
        await self.refused(
            hub.manager.handle(
                {"action": "update", "device": view["id"], "path": COM2}
            ),
            "av_serial_unreachable",
        )
        self.assertEqual(hub.store.data["devices"][0]["line"]["path"], USB)
        await until(lambda: device.online and device.driver.states["main"].source)
        hub.devices[COM2] = Onkyo()
        moved = await hub.manager.handle(
            {"action": "update", "device": view["id"], "path": COM2}
        )
        self.assertEqual(moved["device"]["line"]["path"], COM2)
        self.assertIs(hub.manager.devices[view["id"]], device)
        await device.send("main", "source", "Apple TV")
        self.assertEqual(hub.devices[COM2].values["SLI"], "01")
        self.assertEqual(len(hub.players), 2)  # The players stay the same ones.
        await self.refused(
            hub.manager.handle({"action": "update", "device": "nobody"}),
            "av_serial_missing",
        )

    async def test_new_codes_replace_the_old_ones_without_reopening(self):
        quiet = Quiet()
        hub = await self.hub({USB: quiet})
        view = await hub.add(
            brand="custom", codes={"format": "hex", "on": "01", "off": "02"}
        )
        change = {"action": "update", "device": view["id"]}
        await self.refused(
            hub.manager.handle({**change, "codes": {"format": "hex", "on": "zz"}}),
            "av_serial_code",
        )
        await hub.manager.handle(
            {**change, "codes": {"format": "hex", "on": "03", "off": "04"}}
        )
        await hub.manager.devices[view["id"]].send("main", "power", True)
        self.assertEqual((quiet.sent, len(hub.opened)), (["03"], 1))

    # Helpers -------------------------------------------------------------------

    def test_ports_are_named_the_way_an_installer_knows_them(self):
        self.assertEqual(m.port_label("/dev/ttyS0"), "COM1")
        self.assertEqual(
            m.port_label(USB, "FT232R USB UART", "FTDI"), "FTDI FT232R USB UART"
        )
        self.assertEqual(m.port_label(USB, "FTDI Cable", "FTDI"), "FTDI Cable")
        self.assertTrue(m.port_label(USB).startswith("usb-FTDI"))
        settings = {"device": {"path": "/dev/ttyUSB0"}, "list": ["/dev/ttyACM0", 5]}
        self.assertEqual(
            m._dev_paths(types.MappingProxyType(settings)),
            ["/dev/ttyUSB0", "/dev/ttyACM0"],
        )

    async def test_the_hub_itself_is_never_removed(self):
        hub = await self.hub({USB: Quiet()})
        view = await hub.add(brand="custom", codes={"mute": "M"})
        hass = types.SimpleNamespace(data={m.DATA_KEY: hub.manager})

        def entry(value: str) -> Any:
            return types.SimpleNamespace(identifiers={("rexlite", value)})

        self.assertFalse(await m.async_remove_device(hass, entry("hub-1")))
        self.assertTrue(
            await m.async_remove_device(hass, entry(f"av_serial:{view['id']}"))
        )
        self.assertEqual(hub.manager.devices, {})


class LocalPortTests(unittest.IsolatedAsyncioTestCase):
    """Opening a port of the hub, with the library Home Assistant ships."""

    async def open_with(self, library: Any, **fields: Any) -> Any:
        before = p.serial_library
        p.serial_library = lambda: library
        try:
            return await p.open_line(p.Line(port=COM2, **fields))
        finally:
            p.serial_library = before

    async def test_the_line_settings_reach_the_library(self):
        asked, modes = [], []

        class Library:
            @staticmethod
            async def open_serial_connection(**settings: Any) -> Any:
                asked.append(settings)
                serial = types.SimpleNamespace(fileno=lambda: 7)
                transport = types.SimpleNamespace(serial=serial)
                return "reader", types.SimpleNamespace(transport=transport)

        before = p.set_rs485
        p.set_rs485 = lambda descriptor, enabled: modes.append((descriptor, enabled))
        try:
            await self.open_with(Library, interface="rs485", baud=4800, parity="E")
            await self.open_with(Library)
        finally:
            p.set_rs485 = before
        self.assertEqual(asked[0], {"url": COM2, "baudrate": 4800, "parity": "E"})
        self.assertEqual(modes, [(7, True), (7, False)])

    async def test_a_port_in_use_is_a_plain_message(self):
        class Busy(Exception):
            """serialx has errors that are no OSError."""

        class Library:
            @staticmethod
            async def open_serial_connection(**settings: Any) -> Any:
                raise Busy("Could not exclusively lock port")

        with self.assertRaises(m.AvSerialError) as caught:
            await self.open_with(Library)
        self.assertEqual(caught.exception.code, "av_serial_unreachable")

    async def test_a_serial_server_that_is_not_there(self):
        with contextlib.closing(asyncio.new_event_loop()):
            server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            server.close()
            await server.wait_closed()
        with self.assertRaises(m.AvSerialError) as caught:
            await p.open_line(p.Line(host="127.0.0.1", tcp_port=port))
        self.assertIn("序列伺服器", caught.exception.message)


if __name__ == "__main__":
    unittest.main()
