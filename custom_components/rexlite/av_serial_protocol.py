"""RS-232 / RS-485 control of amplifiers, receivers and HDMI switches.

Plain asyncio without Home Assistant, so every driver is tested against a fake
device. ``av_serial.py`` keeps the devices, ``media_player.py`` shows them and
``av_projector.py`` adds the projectors, which are also reached over the LAN.

A line is a serial port of the hub (USB adapter or built-in COM port) or a
transparent TCP serial server on the LAN; either may be RS-232 or RS-485.
Devices on the same RS-485 line share one connection, and only one of them is
talked to at a time: a two-wire bus is half duplex.

Protocols, all from the makers' command lists:

- Onkyo / Integra / Pioneer: ISCP, 9600 8N1 (``!1PWR01`` ends with CR, answers
  end with 1Ah)
- Denon / Marantz: AVR control protocol, 9600 8N1 (``ZMON`` ends with CR)
- YAMAHA RX-V / RX-A since 2010: YNCA, 9600 8N1 (``@MAIN:PWR=On`` CR LF)
- ATEN VS481B: 19200 8N1 (``sw i02`` CR, answered by ``Command OK``)
- anything else: the codes from its manual, typed as text or HEX
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import importlib
import logging
import re
import struct
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, ClassVar

_LOGGER = logging.getLogger(__name__)

RS232, RS485, LAN = "rs232", "rs485", "lan"
INTERFACES = (RS232, RS485, LAN)
BAUD_RATES = (1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200)
PARITIES = ("N", "E", "O")
MAIN = "main"
ZONES = (MAIN, "zone2", "zone3")
ZONE_LABELS = {"zone2": "Zone 2", "zone3": "Zone 3"}

OPEN_TIMEOUT = 6
RECONNECT_SECONDS = (3, 5, 10, 20, 30)
# A long answer (the receiver information of an Onkyo) may take this long.
LONG_ANSWER = 14
# A device that answered nothing in this many polls is shown as offline.
SILENT_POLLS = 3
# How often an order is repeated until the device reports it as done.
TRIES = {"power": 4, "source": 4, "mute": 3}
RETRY_SECONDS = 0.6
# An order waits this long for a projector that is still warming up.
WARM_UP = 90
# Linux: let a built-in UART drive the RS-485 direction pin itself.
_TIOCGRS485, _TIOCSRS485 = 0x542E, 0x542F
_RS485_ENABLED, _RS485_RTS_ON_SEND = 1, 2


class AvSerialError(Exception):
    """A device could not be reached, understood or controlled."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class Line:
    """Where a device is wired and how the line talks."""

    interface: str = RS232
    port: str = ""
    host: str = ""
    tcp_port: int = 0
    baud: int = 9600
    parity: str = "N"
    # A projector on the LAN: how it is greeted, and the password it asks for.
    protocol: str = ""
    password: str = field(default="", repr=False)

    @property
    def key(self) -> str:
        if self.interface == LAN:
            return f"lan:{self.host}"
        return f"tcp:{self.host}:{self.tcp_port}" if self.host else f"port:{self.port}"

    def seconds_for(self, count: int) -> float:
        """Time ``count`` bytes spend on the wire."""

        return count * (10 if self.parity == "N" else 11) / self.baud


@dataclass(frozen=True, slots=True)
class Frame:
    """One command: how long to wait for the answer, and to stay quiet after.

    ``topic`` is for answers that do not say what they are about.
    """

    data: bytes
    timeout: float = 0.6
    pause: float = 0.06
    topic: str = ""


@dataclass(slots=True)
class ZoneState:
    power: bool | None = None
    volume: float | None = None
    muted: bool | None = None
    source: str | None = None


def _clamp(value: float) -> float:
    return min(1.0, max(0.0, value))


def _distinct(names: dict[str, str], known: dict[str, str]) -> dict[str, str]:
    """Two inputs the owner gave the same name stay two choices."""

    often = Counter(names.values())
    return {
        code: name if often[name] == 1 else f"{name} ({known.get(code, code)})"
        for code, name in names.items()
    }


# ── Drivers ─────────────────────────────────────────────────────────────────


class Driver:
    """Speaks one maker's protocol; holds what the device reported."""

    brand: ClassVar[str] = ""
    label: ClassVar[str] = ""
    maker: ClassVar[str] = ""
    kind: str = "receiver"
    baud: ClassVar[int] = 9600
    zone_names: ClassVar[tuple[str, ...]] = (MAIN,)
    # Whether the device answers at all; without that, states are assumed.
    talks: ClassVar[bool] = True
    poll_seconds: ClassVar[float] = 10
    # How it is reached over the LAN: protocol and port, the best one first.
    ways: ClassVar[tuple[tuple[str, int], ...]] = ()
    # The speeds makers ship it with, tried in turn unless one was picked.
    speeds: ClassVar[tuple[int, ...]] = ()
    # Ends an answer that came without an end mark, once the line is quiet.
    closing: ClassVar[bytes] = b""

    def __init__(self, record: dict[str, Any] | None = None) -> None:
        record = record or {}
        self.features = frozenset(("power", "volume", "step", "mute", "source"))
        self.model = str(record.get("model") or "")
        self.zones = tuple(
            zone
            for zone in self.zone_names
            if zone == MAIN or zone in (record.get("zones") or ())
        )
        self.sources: dict[str, str] = {
            str(code): str(name) for code, name in (record.get("sources") or {}).items()
        } or self.default_sources()
        self.states = {zone: ZoneState() for zone in self.zone_names}
        self.refused = False
        self.topic = ""
        self._buffer = b""

    @classmethod
    def known_sources(cls) -> dict[str, str]:
        """Every input the protocol can name."""

        return {}

    @classmethod
    def default_sources(cls) -> dict[str, str]:
        """The inputs offered until the device tells its own."""

        return cls.known_sources()

    # What is sent ------------------------------------------------------------

    def hello(self) -> list[Frame]:
        """Who are you? Any understood answer means the device is there."""

        return []

    def details(self) -> Iterable[Frame]:
        """Asked once, after ``hello`` was answered."""

        return []

    @property
    def curious(self) -> bool:
        """``details`` has to be asked again once the device is on."""

        return False

    @property
    def waiting(self) -> bool:
        """It got an order and says nothing until that is done."""

        return False

    @property
    def changing(self) -> bool:
        """It is warming up or cooling down and takes no other order."""

        return self.waiting

    def learned(self) -> dict[str, Any]:
        """What it told about itself, worth keeping for the next start."""

        return {}

    def question(self, zone: str, what: str) -> list[Frame]:
        """Ask one state: power, volume, mute or source."""

        return []

    def command(self, zone: str, action: str, value: Any = None) -> list[Frame]:
        raise AvSerialError("av_serial_unsupported", "這台設備沒有這個功能")

    # What is heard -----------------------------------------------------------

    def feed(self, data: bytes) -> bool:
        """Read what arrived; True once a whole message was understood."""

        return False

    @property
    def reading(self) -> bool:
        """Part of a message has arrived and the rest is still coming."""

        return bool(self._buffer)

    def forget(self) -> None:
        """The line was cut: nothing half-read and nothing known stays."""

        self._buffer = b""
        for state in self.states.values():
            state.power = state.volume = state.muted = state.source = None

    def source_label(self, code: str) -> str:
        """The input's name; one we did not list is learned when it is used."""

        if code not in self.sources:
            self.sources[code] = self.known_sources().get(code, code)
        return self.sources[code]

    def source_code(self, label: str) -> str:
        for code, name in self.sources.items():
            if name == label:
                return code
        raise AvSerialError("av_serial_source", "這台設備沒有這個輸入")

    def source_list(self, zone: str) -> list[str]:
        return list(dict.fromkeys(self.sources.values()))

    def done(self, zone: str, action: str, value: Any) -> bool | None:
        """Did the device do it? None when it does not report this."""

        state = self.states[zone]
        now = {"power": state.power, "mute": state.muted, "source": state.source}
        reported = now.get(action)
        return None if reported is None else reported == value

    def assume(self, zone: str, action: str, value: Any) -> None:
        """A device that never answers is taken at its word."""

    def _lines(self, data: bytes, pattern: bytes) -> list[str]:
        """Whole messages out of the stream; the rest waits for more bytes."""

        parts = re.split(pattern, self._buffer + data)
        # Noise without any terminator must not grow for ever.
        self._buffer = parts.pop()[-4096:]
        return [part.decode("utf-8", "replace").strip() for part in parts if part]


class OnkyoDriver(Driver):
    """Onkyo, Integra and Pioneer (2016 and later) over ISCP."""

    brand, label, maker = "onkyo", "Onkyo／Integra／Pioneer", "Onkyo"
    zone_names = ZONES
    CODES: ClassVar[dict[str, dict[str, str]]] = {
        MAIN: {"power": "PWR", "volume": "MVL", "mute": "AMT", "source": "SLI"},
        "zone2": {"power": "ZPW", "volume": "ZVL", "mute": "ZMT", "source": "SLZ"},
        "zone3": {"power": "PW3", "volume": "VL3", "mute": "MT3", "source": "SL3"},
    }
    MEANING: ClassVar[dict[str, tuple[str, str]]] = {
        code: (zone, what)
        for zone, codes in CODES.items()
        for what, code in codes.items()
    }
    KNOWN: ClassVar[dict[str, str]] = {
        "00": "STB/DVR",
        "01": "CBL/SAT",
        "02": "GAME",
        "03": "AUX",
        "04": "GAME 2",
        "05": "PC",
        "06": "VIDEO 7",
        "10": "BD/DVD",
        "11": "STRM BOX",
        "12": "TV",
        "20": "TV/TAPE",
        "21": "TAPE 2",
        "22": "PHONO",
        "23": "CD",
        "24": "FM",
        "25": "AM",
        "26": "TUNER",
        "27": "MUSIC SERVER",
        "28": "INTERNET RADIO",
        "29": "USB",
        "2A": "USB (Rear)",
        "2B": "NET",
        "2C": "USB (Toggle)",
        "2D": "AirPlay",
        "2E": "BLUETOOTH",
        "2F": "USB DAC",
        "30": "MULTI CH",
        "40": "UNIVERSAL PORT",
        "41": "LINE",
        "42": "LINE 2",
        "44": "OPTICAL",
        "45": "COAXIAL",
        "55": "HDMI 5",
        "56": "HDMI 6",
        "57": "HDMI 7",
    }
    USUAL: ClassVar[tuple[str, ...]] = (
        *("10", "01", "02", "11", "05", "03", "00", "12"),
        *("23", "22", "26", "2B", "2E", "29"),
    )
    # A zone can also follow whatever the main zone plays.
    FOLLOW, FOLLOW_CODE = "SOURCE", "80"

    def __init__(self, record: dict[str, Any] | None = None) -> None:
        super().__init__(record)
        limits = (record or {}).get("volume") or {}
        # Raw steps at 100 %: the receiver's own limit once it told us.
        self.volume_max = {
            zone: int(limits.get(zone) or 0) or 80 for zone in self.zone_names
        }

    @classmethod
    def known_sources(cls) -> dict[str, str]:
        return cls.KNOWN

    @classmethod
    def default_sources(cls) -> dict[str, str]:
        return {code: cls.KNOWN[code] for code in cls.USUAL}

    def source_list(self, zone: str) -> list[str]:
        labels = super().source_list(zone)
        return labels if zone == MAIN else [*labels, self.FOLLOW]

    @staticmethod
    def _frame(code: str, param: str, **timing: float) -> Frame:
        return Frame(f"!1{code}{param}\r".encode("ascii"), **timing)

    def hello(self) -> list[Frame]:
        return [self._frame("PWR", "QSTN", timeout=1.0) for _ in range(2)]

    def details(self) -> list[Frame]:
        # Models with a network port describe their zones, inputs and volume.
        return [self._frame("NRI", "QSTN", timeout=1.5)]

    def question(self, zone: str, what: str) -> list[Frame]:
        return [self._frame(self.CODES[zone][what], "QSTN")]

    def command(self, zone: str, action: str, value: Any = None) -> list[Frame]:
        codes = self.CODES[zone]
        if action == "power":
            # The receiver ignores an input change right after it is switched on.
            param = "01" if value else "00"
            return [self._frame(codes["power"], param, pause=1.0 if value else 0.3)]
        if action == "volume":
            steps = round(_clamp(value) * self.volume_max[zone])
            return [self._frame(codes["volume"], f"{steps:02X}")]
        if action == "step":
            return [self._frame(codes["volume"], "UP" if value > 0 else "DOWN")]
        if action == "mute":
            return [self._frame(codes["mute"], "01" if value else "00")]
        if action == "source":
            follows = value == self.FOLLOW and zone != MAIN
            code = self.FOLLOW_CODE if follows else self.source_code(value)
            return [self._frame(codes["source"], code)]
        return super().command(zone, action, value)

    def feed(self, data: bytes) -> bool:
        self._buffer += data
        understood = False
        while (start := self._buffer.find(b"!1")) >= 0:
            message = self._buffer[start + 2 :]
            # The receiver information is a page of XML that may hold line ends.
            ends = (
                re.compile(rb"\x1a|</response>")
                if message.startswith(b"NRI<")
                else re.compile(rb"[\x1a\r\n]")
            )
            end = ends.search(message)
            if end is None:
                self._buffer = self._buffer[start:][-65536:]
                return understood
            self._buffer = message[end.end() :]
            text = message[: end.start()].decode("utf-8", "replace")
            code, param = text[:3], text[3:].strip()
            if param == "QSTN" or not re.fullmatch(r"[A-Z0-9]{3}", code):
                continue  # Our own question, heard back from the adapter.
            understood = True
            if code == "NRI":
                self._information(param)
            elif code in self.MEANING:
                self._apply(*self.MEANING[code], param)
        self._buffer = b"!" if self._buffer.endswith(b"!") else b""
        return understood

    def _apply(self, zone: str, what: str, param: str) -> None:
        state = self.states[zone]
        if param == "N/A":
            self.refused = True
        elif what == "power" and param in ("00", "01"):
            state.power = param == "01"
        elif what == "mute" and param in ("00", "01"):
            state.muted = param == "01"
        elif what == "volume" and re.fullmatch(r"[0-9A-F]{2}", param):
            raw = int(param, 16)
            if raw > self.volume_max[zone]:
                self.volume_max[zone] = 100 if raw <= 100 else 200
            state.volume = _clamp(raw / self.volume_max[zone])
        elif what == "source" and re.fullmatch(r"[0-9A-F]{2}", param):
            if param == "7F":  # The zone's input is off.
                state.source = None
            elif param == self.FOLLOW_CODE:
                state.source = self.FOLLOW
            else:
                state.source = self.source_label(param)

    def _information(self, xml: str) -> None:
        model = re.search(r"<model>([^<]{1,64})</model>", xml)
        if model:
            self.model = html.unescape(model.group(1)).strip()
        named: dict[str, str] = {}
        for tag in re.findall(r"<selector\b[^>]*>", xml):
            item = dict(re.findall(r'(\w+)="([^"]*)"', tag))
            code = item.get("id", "").upper()
            name = html.unescape(item.get("name", "")).strip()
            if item.get("value") == "1" and name and code not in ("", self.FOLLOW_CODE):
                named[code] = name
        if named:
            self.sources = _distinct(named, self.KNOWN)
        for tag in re.findall(r"<zone\b[^>]*>", xml):
            item = dict(re.findall(r'(\w+)="([^"]*)"', tag))
            zone = {"1": MAIN, "2": "zone2", "3": "zone3"}.get(item.get("id", ""))
            limit = item.get("volmax", "")
            if zone and limit.isdigit() and 0 < int(limit) <= 200:
                self.volume_max[zone] = int(limit)


class DenonDriver(Driver):
    """Denon and Marantz receivers."""

    brand, label, maker = "denon", "Denon／Marantz", "Denon"
    zone_names = ZONES
    PREFIX: ClassVar[dict[str, str]] = {"zone2": "Z2", "zone3": "Z3"}
    KNOWN: ClassVar[dict[str, str]] = {
        "SAT/CBL": "CBL/SAT",
        "BD": "Blu-ray",
        "DVD": "DVD",
        "GAME": "GAME",
        "GAME1": "GAME 1",
        "GAME2": "GAME 2",
        "MPLAY": "Media Player",
        "8K": "8K",
        "AUX1": "AUX 1",
        "AUX2": "AUX 2",
        "AUX": "AUX",
        "TV": "TV Audio",
        "CD": "CD",
        "PHONO": "Phono",
        "TUNER": "Tuner",
        "NET": "NET",
        "BT": "Bluetooth",
        "USB/IPOD": "USB",
        # Models before about 2012.
        "DBS/SAT": "DBS/SAT",
        "TV/CBL": "TV/CBL",
        "SAT": "SAT",
        "DVR": "DVR",
        "HDP": "HDP",
        "VDP": "VDP",
        "VCR": "VCR",
        "VCR-1": "VCR 1",
        "VCR-2": "VCR 2",
        "VCR-3": "VCR 3",
        "V.AUX": "V.AUX",
        "CDR/TAPE1": "CDR/TAPE 1",
        "MD/TAPE2": "MD/TAPE 2",
        "DOCK": "DOCK",
        "IPOD": "iPod",
        "NET/USB": "NET/USB",
        "SPOTIFY": "Spotify",
        "IRADIO": "Internet Radio",
        "SERVER": "Media Server",
        "FAVORITES": "Favorites",
    }
    USUAL: ClassVar[tuple[str, ...]] = (
        *("SAT/CBL", "BD", "DVD", "GAME", "MPLAY", "AUX1", "TV"),
        *("CD", "PHONO", "TUNER", "NET", "BT"),
    )
    # The first letters of every message; anything else is noise.
    HEADS: ClassVar = re.compile(
        "PW|ZM|MV|MU|SI|SV|SD|SR|DC|MS|CV|PS|PV|TF|TP|TM|TR|NS|SS|VS|Z1|Z2|Z3|"
        "MN|SY|SP|EC|DI|BT|RM|UG|ST|OP|HD|CK"
    )
    FOLLOW = "SOURCE"

    def __init__(self, record: dict[str, Any] | None = None) -> None:
        super().__init__(record)
        self.volume_max = 98.0
        # "PW" is the whole receiver, "ZM" the main zone (not on old models).
        self._awake: bool | None = None
        self._main_on: bool | None = None

    @classmethod
    def known_sources(cls) -> dict[str, str]:
        return cls.KNOWN

    @classmethod
    def default_sources(cls) -> dict[str, str]:
        return {code: cls.KNOWN[code] for code in cls.USUAL}

    def source_list(self, zone: str) -> list[str]:
        labels = super().source_list(zone)
        return labels if zone == MAIN else [*labels, self.FOLLOW]

    def forget(self) -> None:
        super().forget()
        self._awake = self._main_on = None

    @staticmethod
    def _frame(text: str, **timing: float) -> Frame:
        return Frame(f"{text}\r".encode("ascii"), **timing)

    def hello(self) -> list[Frame]:
        return [self._frame("PW?", timeout=1.0) for _ in range(2)]

    def question(self, zone: str, what: str) -> list[Frame]:
        if zone == MAIN:
            codes = {"power": "PW ZM", "volume": "MV", "mute": "MU", "source": "SI"}
            return [self._frame(f"{code}?") for code in codes[what].split()]
        if what == "mute":
            return [self._frame(f"{self.PREFIX[zone]}MU?")]
        # Power, input and volume of a zone are answered together.
        return [self._frame(f"{self.PREFIX[zone]}?", pause=0.3)]

    def command(self, zone: str, action: str, value: Any = None) -> list[Frame]:
        main = zone == MAIN
        prefix = self.PREFIX.get(zone, "")
        if action == "power":
            head = prefix or ("ZM" if self._main_on is not None else "PW")
            word = "ON" if value else "STANDBY" if head == "PW" else "OFF"
            # The protocol asks for a second of silence after switching on.
            return [self._frame(f"{head}{word}", pause=1.5 if value else 0.3)]
        if action == "volume":
            steps = round(_clamp(value) * self.volume_max * 2)
            half = "5" if steps % 2 and main else ""
            return [self._frame(f"{prefix or 'MV'}{steps // 2:02d}{half}")]
        if action == "step":
            return [self._frame(f"{prefix or 'MV'}{'UP' if value > 0 else 'DOWN'}")]
        if action == "mute":
            return [self._frame(f"{prefix}MU{'ON' if value else 'OFF'}")]
        if action == "source":
            follows = value == self.FOLLOW and not main
            code = self.FOLLOW if follows else self.source_code(value)
            return [self._frame(f"{prefix or 'SI'}{code}", pause=0.2)]
        return super().command(zone, action, value)

    def feed(self, data: bytes) -> bool:
        understood = False
        for text in self._lines(data, rb"[\r\n]+"):
            head, rest = text[:2], text[2:].strip()
            if not self.HEADS.match(text) or not text.isascii() or rest.endswith("?"):
                continue
            understood = True
            main = self.states[MAIN]
            if head == "PW" and rest in ("ON", "STANDBY"):
                self._awake = rest == "ON"
                self._power()
            elif head == "ZM" and rest in ("ON", "OFF"):
                self._main_on = rest == "ON"
                self._power()
            elif head == "MV" and rest.startswith("MAX"):
                self.volume_max = self._level(rest[3:].strip()) or self.volume_max
            elif head == "MV":
                self._volume(main, rest)
            elif head == "MU" and rest in ("ON", "OFF"):
                main.muted = rest == "ON"
            elif head == "SI" and rest:
                main.source = self.source_label(rest)
            elif head in ("Z2", "Z3"):
                self._zone(self.states["zone2" if head == "Z2" else "zone3"], rest)
        return understood

    def _power(self) -> None:
        main = self._awake is not False and self._main_on is not False
        self.states[MAIN].power = main
        if self._awake is False:
            for state in self.states.values():
                if state.power is not None:
                    state.power = False

    @staticmethod
    def _level(param: str) -> float | None:
        if not re.fullmatch(r"\d{2,3}", param):
            return None
        level = int(param) / (10 if len(param) == 3 else 1)
        return 0.0 if level == 99 else level  # 99 is "---" on older models.

    def _volume(self, state: ZoneState, param: str) -> None:
        level = self._level(param)
        if level is not None:
            state.volume = _clamp(level / self.volume_max)

    def _zone(self, state: ZoneState, param: str) -> None:
        if param in ("ON", "OFF"):
            state.power = param == "ON" and self._awake is not False
        elif param in ("MUON", "MUOFF"):
            state.muted = param == "MUON"
        elif re.fullmatch(r"\d{2,3}", param):
            self._volume(state, param)
        elif param == self.FOLLOW:
            state.source = self.FOLLOW
        elif param in self.KNOWN or param in self.sources:
            state.source = self.source_label(param)


class YamahaDriver(Driver):
    """YAMAHA RX-V, RX-A and similar receivers since 2010 (YNCA)."""

    brand, label, maker = "yamaha", "YAMAHA", "YAMAHA"
    zone_names = ZONES
    UNIT: ClassVar[dict[str, str]] = {MAIN: "MAIN", "zone2": "ZONE2", "zone3": "ZONE3"}
    NAME: ClassVar[dict[str, str]] = {
        "power": "PWR",
        "volume": "VOL",
        "mute": "MUTE",
        "source": "INP",
    }
    LOWEST, HIGHEST = -80.5, 16.5
    # INPNAME answers drop the punctuation the INP command needs.
    CODE_OF: ClassVar[dict[str, str]] = {"VAUX": "V-AUX", "MULTICH": "MULTI CH"}

    def __init__(self, record: dict[str, Any] | None = None) -> None:
        super().__init__(record)
        limits = (record or {}).get("volume") or {}
        self.volume_max = {
            zone: float(limits.get(zone) or self.HIGHEST) for zone in self.zone_names
        }
        self._named: dict[str, str] = {}

    @classmethod
    def known_sources(cls) -> dict[str, str]:
        codes = (
            *("HDMI1", "HDMI2", "HDMI3", "HDMI4", "HDMI5"),
            *("AV1", "AV2", "AV3", "AV4", "AUDIO1", "AUDIO2"),
            *("PHONO", "TUNER", "NET RADIO", "SERVER", "Bluetooth", "AirPlay"),
        )
        return {code: code for code in codes}

    @staticmethod
    def _frame(unit: str, name: str, value: str, **timing: float) -> Frame:
        timing.setdefault("pause", 0.12)
        return Frame(f"@{unit}:{name}={value}\r\n".encode(), **timing)

    def hello(self) -> list[Frame]:
        # In standby the first command only wakes the receiver and is lost.
        return [self._frame("SYS", "MODELNAME", "?", timeout=0.8) for _ in range(3)]

    def details(self) -> list[Frame]:
        return [
            self._frame("SYS", "INPNAME", "?", timeout=1.0, pause=0.8),
            *(self._frame(self.UNIT[zone], "MAXVOL", "?") for zone in self.zone_names),
        ]

    def question(self, zone: str, what: str) -> list[Frame]:
        return [self._frame(self.UNIT[zone], self.NAME[what], "?")]

    def command(self, zone: str, action: str, value: Any = None) -> list[Frame]:
        unit = self.UNIT[zone]
        if action == "power":
            word = "On" if value else "Standby"
            return [self._frame(unit, "PWR", word, pause=1.0 if value else 0.3)]
        if action == "volume":
            span = self.volume_max[zone] - self.LOWEST
            level = round((self.LOWEST + _clamp(value) * span) * 2) / 2
            return [self._frame(unit, "VOL", f"{level:.1f}")]
        if action == "step":
            return [self._frame(unit, "VOL", f"{'Up' if value > 0 else 'Down'} 2 dB")]
        if action == "mute":
            return [self._frame(unit, "MUTE", "On" if value else "Off")]
        if action == "source":
            return [self._frame(unit, "INP", self.source_code(value))]
        return super().command(zone, action, value)

    def feed(self, data: bytes) -> bool:
        understood = False
        for text in self._lines(data, rb"[\r\n]+"):
            if text in ("@UNDEFINED", "@RESTRICTED"):
                self.refused = understood = True
                continue
            found = re.fullmatch(r"@([A-Z0-9]+):([A-Z0-9]+)=(.*)", text)
            if found is None or found.group(3) == "?":
                continue
            understood = True
            self._apply(*found.groups())
        return understood

    def _apply(self, unit: str, name: str, value: str) -> None:
        if unit == "SYS":
            if name == "MODELNAME":
                self.model = value.strip()
            elif name.startswith("INPNAME") and value.strip():
                key = name[len("INPNAME") :]
                self._named[self.CODE_OF.get(key, key)] = value.strip()
                self.sources = _distinct({**self._named, "TUNER": "TUNER"}, {})
            return
        zone = next((key for key, item in self.UNIT.items() if item == unit), None)
        if zone is None:
            return
        state = self.states[zone]
        if name == "PWR":
            state.power = value == "On"
        elif name == "MUTE":
            state.muted = value != "Off"
        elif name == "INP":
            state.source = self.source_label(value)
        elif name in ("VOL", "MAXVOL"):
            try:
                level = float(value)
            except ValueError:
                return
            if name == "MAXVOL":
                self.volume_max[zone] = max(level, self.LOWEST + 1)
                return
            span = self.volume_max[zone] - self.LOWEST
            state.volume = _clamp((level - self.LOWEST) / span)


class AtenDriver(Driver):
    """ATEN VS481B, a 4-in 1-out HDMI switch."""

    brand, label, maker = "aten", "ATEN VS481B", "ATEN"
    kind = "switch"
    baud = 19200

    def __init__(self, record: dict[str, Any] | None = None) -> None:
        super().__init__(record)
        self.features = frozenset(("power", "source"))
        self.model = self.model or "VS481B"
        self._pending: tuple[str, Any] | None = None

    @classmethod
    def known_sources(cls) -> dict[str, str]:
        return {str(port): f"HDMI {port}" for port in range(1, 5)}

    def forget(self) -> None:
        super().forget()
        self._pending = None

    def hello(self) -> list[Frame]:
        return [Frame(b"read\r", timeout=1.0, pause=0.2) for _ in range(2)]

    def question(self, zone: str, what: str) -> list[Frame]:
        # One question answers everything.
        self._pending = None
        return [Frame(b"read\r", timeout=0.8, pause=0.2)] if what == "power" else []

    def command(self, zone: str, action: str, value: Any = None) -> list[Frame]:
        if action == "power":
            self._pending = (action, bool(value))
            return [Frame(f"sw {'on' if value else 'off'}\r".encode(), pause=0.2)]
        if action == "source":
            port = int(self.source_code(value))
            self._pending = (action, value)
            return [Frame(f"sw i{port:02d}\r".encode(), pause=0.2)]
        return super().command(zone, action, value)

    def feed(self, data: bytes) -> bool:
        understood = False
        state = self.states[MAIN]
        for line in self._lines(data, rb"[\r\n>]+"):
            text = line.lower()
            if "command incorrect" in text:
                self.refused = understood = True
                self._pending = None
                continue
            if "command ok" in text:
                understood = True
                if self._pending:
                    action, value = self._pending
                    if action == "power":
                        state.power = value
                    else:
                        state.source = value
                    self._pending = None
                continue
            # The manual does not print the answer of "read": both values are
            # read whatever stands between the word and its value.
            port = re.search(r"\binput\b\D{0,16}0?([1-4])\b", text)
            shown = re.search(r"\boutput\b\W{0,8}(on|off)\b", text)
            if port:
                state.source = self.source_label(port.group(1))
            if shown:
                state.power = shown.group(1) == "on"
            understood = understood or bool(port or shown)
        if understood and state.power is None:
            state.power = True  # It answered, so it has power.
        return understood


CUSTOM_ACTIONS = ("on", "off", "up", "down", "mute", "unmute")
CUSTOM_INPUTS = 16
CUSTOM_KINDS = ("receiver", "tv", "projector")


def custom_code(text: Any, *, as_hex: bool, address: int | None) -> bytes:
    """The bytes of one code from a manual.

    ``{ID}`` stands for the device address; ``{SUM}``, ``{XOR}`` and ``{CRC}``
    (Modbus, low byte first) for the checksum of everything before them.
    """

    source = str(text or "")
    if not source.strip() or len(source) > 400:
        raise AvSerialError("av_serial_code", "指令是空的，或太長")
    if "{ID}" in source and address is None:
        raise AvSerialError("av_serial_code", "指令用了 {ID}，請填設備位址")
    out = bytearray()
    for part in re.split(r"(\{(?:ID|SUM|XOR|CRC)\})", source):
        if part == "{ID}":
            out += bytes((address,)) if as_hex else str(address).encode("ascii")
        elif part == "{SUM}":
            out.append(sum(out) & 0xFF)
        elif part == "{XOR}":
            value = 0
            for byte in out:
                value ^= byte
            out.append(value)
        elif part == "{CRC}":
            out += _modbus_crc(bytes(out))
        elif as_hex:
            digits = re.sub(r"0[xX]|[\s,;:-]+", "", part)
            if len(digits) % 2 or re.search(r"[^0-9a-fA-F]", digits):
                raise AvSerialError("av_serial_code", f"「{source.strip()}」不是 HEX")
            out += bytes.fromhex(digits)
        else:
            out += _text_code(part)
    return bytes(out)


def _text_code(text: str) -> bytes:
    named = {"r": "\r", "n": "\n", "t": "\t", "0": "\0", "\\": "\\"}

    def value(found: re.Match[str]) -> str:
        code = found.group(1)
        return chr(int(code[1:], 16)) if code[0] == "x" else named[code]

    try:
        return re.sub(r"\\(x[0-9a-fA-F]{2}|[rnt0\\])", value, text).encode("latin-1")
    except UnicodeEncodeError:
        raise AvSerialError("av_serial_code", f"「{text}」有無法送出的字") from None


def _modbus_crc(data: bytes) -> bytes:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return struct.pack("<H", crc)


class CustomDriver(Driver):
    """Any other device, with the codes from its manual; nothing is read back."""

    brand, label, maker = "custom", "其他（自訂指令）", ""
    talks = False
    poll_seconds = 60

    def __init__(self, record: dict[str, Any] | None = None) -> None:
        super().__init__(record)
        # It cannot tell what it is, so whoever adds it does.
        if (kind := (record or {}).get("kind")) in CUSTOM_KINDS:
            self.kind = kind
        codes = (record or {}).get("codes") or {}
        address = (record or {}).get("address")
        as_hex = codes.get("format") == "hex"
        self.codes = {
            action: custom_code(codes[action], as_hex=as_hex, address=address)
            for action in CUSTOM_ACTIONS
            if str(codes.get(action) or "").strip()
        }
        self.inputs: dict[str, bytes] = {}
        for item in codes.get("inputs") or []:
            name = str(item.get("name") or "").strip()
            if not name or name in self.inputs:
                raise AvSerialError("av_serial_code", "每個輸入都要有不同的名稱")
            self.inputs[name] = custom_code(
                item.get("code"), as_hex=as_hex, address=address
            )
        if not self.codes and not self.inputs:
            raise AvSerialError("av_serial_code", "至少要填一個指令")
        self.sources = {name: name for name in self.inputs}
        needed = {"power": {"on", "off"}, "step": {"up", "down"}, "mute": {"mute"}}
        self.features = frozenset(
            name for name, codes in needed.items() if codes <= self.codes.keys()
        ) | (frozenset(("source",)) if self.inputs else frozenset())

    def command(self, zone: str, action: str, value: Any = None) -> list[Frame]:
        code = None
        if action == "power":
            code = self.codes.get("on" if value else "off")
        elif action == "step":
            code = self.codes.get("up" if value > 0 else "down")
        elif action == "mute":
            # One key that toggles is common; a second one is optional.
            toggle = self.codes.get("mute")
            code = toggle if value else self.codes.get("unmute", toggle)
        elif action == "source":
            code = self.inputs.get(str(value))
        if code is None:
            return super().command(zone, action, value)
        return [Frame(code, timeout=0.2, pause=0.15)]

    def assume(self, zone: str, action: str, value: Any) -> None:
        state = self.states[zone]
        if action == "power":
            state.power = bool(value)
        elif action == "mute":
            state.muted = bool(value)
        elif action == "source":
            state.source = str(value)
            # Whoever picks an input is looking at a device that is on.
            state.power = True if state.power is None else state.power

    def forget(self) -> None:
        """It never told anything: what it was last told still holds."""

    def resume(self, power: bool | None, source: str | None) -> None:
        """How it was left, before a restart or a change of its settings."""

        state = self.states[MAIN]
        if state.power is None and state.source is None:
            state.power = power
            state.source = source if source in self.inputs else None


AMPLIFIERS: tuple[type[Driver], ...] = (
    OnkyoDriver,
    DenonDriver,
    YamahaDriver,
    AtenDriver,
    CustomDriver,
)


# ── The line ────────────────────────────────────────────────────────────────


def serial_library() -> Any:
    """Home Assistant's serial library; it was replaced during 2026."""

    for name in ("serialx", "serial_asyncio_fast"):
        with contextlib.suppress(ImportError):
            return importlib.import_module(name)
    raise AvSerialError(
        "av_serial_unsupported", "這台主機的 Home Assistant 沒有序列埠元件，請先更新"
    )


def set_rs485(descriptor: int, enabled: bool) -> None:
    """Direction control of a built-in UART; USB adapters switch by themselves."""

    try:
        import fcntl

        words = list(
            struct.unpack("8I", fcntl.ioctl(descriptor, _TIOCGRS485, bytes(32)))
        )
        if bool(words[0] & _RS485_ENABLED) is enabled:
            return
        words[0] = _RS485_ENABLED | _RS485_RTS_ON_SEND if enabled else 0
        fcntl.ioctl(descriptor, _TIOCSRS485, struct.pack("8I", *words))
    except (ImportError, OSError):
        return


async def open_line(line: Line) -> tuple[asyncio.StreamReader, Any]:
    """Open the hub's port, the serial server or the projector."""

    if line.host:
        try:
            return await asyncio.wait_for(
                asyncio.open_connection(line.host, line.tcp_port), OPEN_TIMEOUT
            )
        except (OSError, TimeoutError) as err:
            if line.interface != LAN:
                raise AvSerialError(
                    "av_serial_unreachable", "連不上序列伺服器，請確認 IP 和 Port"
                ) from err
            if isinstance(err, ConnectionRefusedError):
                raise closed_projector() from err
            raise AvSerialError(
                "av_serial_unreachable", "連不上投影機，請確認 IP 位址和電源"
            ) from err
    library = await asyncio.to_thread(serial_library)
    try:
        reader, writer = await asyncio.wait_for(
            library.open_serial_connection(
                url=line.port, baudrate=line.baud, parity=line.parity
            ),
            OPEN_TIMEOUT,
        )
    except Exception as err:  # noqa: BLE001 - the library has errors of its own
        raise AvSerialError(
            "av_serial_unreachable", "連接埠打不開，可能已拔除或正被其他設備使用"
        ) from err
    with contextlib.suppress(Exception):
        set_rs485(writer.transport.serial.fileno(), line.interface == RS485)
    return reader, writer


def closed_projector() -> AvSerialError:
    """It is there, but its owner has not opened it to a controller."""

    return AvSerialError(
        "av_serial_closed", "請在投影機的網路選單開啟 PJLink 並設定密碼，再試一次"
    )


Opener = Callable[[Line], Awaitable[tuple[asyncio.StreamReader, Any]]]


def _cut_off() -> AvSerialError:
    return AvSerialError("av_serial_unreachable", "設備未連線，請確認線路")


class Bus:
    """One open line and the devices on it; one command at a time."""

    def __init__(self, line: Line, opener: Opener = open_line) -> None:
        self.line = line
        self.devices: list[Device] = []
        self.connected = asyncio.Event()
        self.error: AvSerialError | None = None
        self._opener = opener
        self._writer: Any = None
        self._opening = asyncio.Lock()
        self._reading: asyncio.Task | None = None
        self._tasks: list[asyncio.Task] = []
        self._turn = asyncio.Lock()
        self._owner: Device | None = None
        self._echo = self._held = b""
        self._heard = 0.0

    # Life of the connection ------------------------------------------------

    async def open(self) -> None:
        async with self._opening:
            if self._writer is None:
                reader, self._writer = await self._opener(self.line)
                self.error = None
                self.connected.set()
                self._reading = asyncio.create_task(self._read(reader))

    def start(self) -> None:
        """Keep the line open and the states fresh until ``close``."""

        if not self._tasks:
            self._tasks = [
                asyncio.create_task(self._keep_open()),
                asyncio.create_task(self._keep_fresh()),
            ]

    async def close(self) -> None:
        tasks = [*self._tasks, *([self._reading] if self._reading else [])]
        self._tasks, self._reading = [], None
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self._drop()

    async def _hang_up(self) -> None:
        writer, self._writer = self._writer, None
        self.connected.clear()
        self._echo = self._held = b""
        if writer is not None:
            with contextlib.suppress(Exception):
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), 2)

    async def _drop(self) -> None:
        await self._hang_up()
        for device in list(self.devices):
            device.lost()

    async def _keep_open(self) -> None:
        attempt = 0
        while True:
            opened = time.monotonic()
            try:
                await self.open()
                await asyncio.wait({self._reading})
                while self.line.interface == LAN and time.monotonic() - opened > 5:
                    # A projector may hang up on a quiet line; it is not gone
                    # as long as it takes the next call.
                    await self._hang_up()
                    opened = time.monotonic()
                    await self.open()
                    await asyncio.wait({self._reading})
                await self._drop()
            except AvSerialError as err:
                self.error = err
                if self.line.interface == LAN:
                    await self._drop()
            # A line that breaks at once is tried less and less often.
            attempt = 0 if time.monotonic() - opened > 30 else attempt + 1
            last = len(RECONNECT_SECONDS) - 1
            await asyncio.sleep(RECONNECT_SECONDS[min(attempt, last)])

    async def _keep_fresh(self) -> None:
        while True:
            await self.connected.wait()
            for device in list(self.devices):
                if self.connected.is_set() and device.due:
                    await device.refresh()
            await asyncio.sleep(0.5)

    # Talking ---------------------------------------------------------------

    async def _read(self, reader: asyncio.StreamReader) -> None:
        while True:
            try:
                data = await reader.read(1024)
            except Exception:  # noqa: BLE001 - the adapter was pulled out
                return
            if not data:
                return
            self._heard = time.monotonic()
            self._deliver(self._without_echo(data))

    def _deliver(self, data: bytes) -> None:
        # The answer belongs to whoever was asked. What a device says by itself
        # (its knob was turned) is offered to every driver on the line.
        if data:
            for device in [self._owner] if self._owner else list(self.devices):
                device.receive(data)

    def _without_echo(self, data: bytes) -> bytes:
        """Some two-wire adapters hear their own command first."""

        while self._echo and data:
            if self._echo[:1] != data[:1]:
                # No echo after all: what looked like one was the answer.
                data, self._echo, self._held = self._held + data, b"", b""
                break
            self._held += data[:1]
            self._echo, data = self._echo[1:], data[1:]
            if not self._echo:
                self._held = b""
        return data

    async def ask(self, device: Device, frame: Frame) -> bool:
        """Send one command and hear the answer out; True when there was one."""

        async with self._turn:
            used = self._writer
            try:
                return await self._exchange(device, frame)
            except AvSerialError:
                if self.line.interface != LAN or used is None:
                    raise
            # The projector had just hung up; it is being called back.
            for _ in range(30):
                if self._writer not in (None, used):
                    break
                await asyncio.sleep(0.1)
            return await self._exchange(device, frame)

    async def _exchange(self, device: Device, frame: Frame) -> bool:
        writer = self._writer
        if writer is None:
            raise self.error or _cut_off()
        two_wire = self.line.interface == RS485
        if two_wire:
            # Never talk while another device on the pair still does.
            for _ in range(50):
                if time.monotonic() - self._heard >= 0.02:
                    break
                await asyncio.sleep(0.01)
        self._owner = device
        self._echo, self._held = frame.data if two_wire else b"", b""
        device.answered.clear()
        device.driver.topic = frame.topic
        try:
            writer.write(frame.data)
            await asyncio.wait_for(writer.drain(), OPEN_TIMEOUT)
            sending = self.line.seconds_for(len(frame.data))
            answered = await self._answer(device, frame.timeout + sending)
            if self._held:  # Too short to be the whole echo: an answer.
                held, self._echo, self._held = self._held, b"", b""
                device.receive(held)
                answered = answered or device.answered.is_set()
            await asyncio.sleep(frame.pause)
        except Exception as err:  # noqa: BLE001 - cut off in the middle
            raise _cut_off() from err
        finally:
            self._owner = None
            self._echo = self._held = b""
        if not answered and self._writer is not writer:
            raise _cut_off()
        return answered

    async def _answer(self, device: Device, seconds: float) -> bool:
        deadline = time.monotonic() + LONG_ANSWER
        while True:
            try:
                await asyncio.wait_for(device.answered.wait(), seconds)
                return True
            except TimeoutError:
                # In the middle of a long answer: hear it out.
                fresh = time.monotonic() - self._heard < 0.5
                if device.driver.reading and fresh and time.monotonic() < deadline:
                    seconds = 0.25
                    continue
                if device.driver.reading and device.driver.closing:
                    device.receive(device.driver.closing)
                return device.answered.is_set()


class Device:
    """One amplifier or switch on a line."""

    def __init__(self, driver: Driver, bus: Bus) -> None:
        self.driver = driver
        self.bus = bus
        self.answered = asyncio.Event()
        self.online = False
        self.listeners: list[Callable[[], None]] = []
        self._silent = 0
        self._next_poll = 0.0
        self._busy = asyncio.Lock()
        self._shown: Any = None

    @property
    def due(self) -> bool:
        return time.monotonic() >= self._next_poll

    def rebind(self, driver: Driver, bus: Bus) -> None:
        """The same device with other settings; whoever watches it stays."""

        if isinstance(driver, CustomDriver) and isinstance(self.driver, CustomDriver):
            left = self.driver.states[MAIN]
            driver.resume(left.power, left.source)
        self.driver, self.bus = driver, bus
        known = driver.states[MAIN].power is not None or not driver.talks
        self.online = known and bus.connected.is_set()
        self._silent, self._next_poll = 0, 0.0
        self.changed()

    def receive(self, data: bytes) -> None:
        try:
            understood = self.driver.feed(data)
        except Exception:  # noqa: BLE001 - line noise must not stop the reader
            _LOGGER.debug("Unreadable answer from %s", self.driver.brand, exc_info=True)
            return
        if understood:
            self._silent = 0
            self.online = True
            self.answered.set()
            self.changed()

    def lost(self) -> None:
        self.online = False
        self._silent = 0
        self._next_poll = 0.0
        self.driver.forget()
        self.changed()

    def changed(self) -> None:
        shown = (
            self.online,
            self.driver.model,
            self.driver.features,
            tuple(self.driver.sources.items()),
            tuple(
                (item.power, item.volume, item.muted, item.source)
                for item in self.driver.states.values()
            ),
        )
        if shown == self._shown:
            return
        self._shown = shown
        for listener in list(self.listeners):
            listener()

    async def _ask_zone(self, zone: str) -> bool:
        """Read one zone; what is switched off has nothing more to tell."""

        driver = self.driver
        answered = False
        for frame in driver.question(zone, "power"):
            answered = await self.bus.ask(self, frame) or answered
        if not answered or not driver.states[zone].power or driver.changing:
            return answered
        for what in ("volume", "mute", "source"):
            if what in driver.features:
                for frame in driver.question(zone, what):
                    await self.bus.ask(self, frame)
        return True

    async def identify(self) -> bool:
        """Is the device there, and what does it have?"""

        driver = self.driver
        if not driver.talks:
            self.online = True
            return True
        for frame in driver.hello():
            if await self.bus.ask(self, frame):
                break
        else:
            return False
        for frame in driver.details():
            await self.bus.ask(self, frame)
        for zone in driver.zone_names:
            await self._ask_zone(zone)
        driver.refused = False
        driver.zones = tuple(
            zone
            for zone in driver.zone_names
            if zone == MAIN or driver.states[zone].power is not None
        )
        self._next_poll = time.monotonic() + driver.poll_seconds
        return True

    async def refresh(self) -> None:
        driver = self.driver
        self._next_poll = time.monotonic() + driver.poll_seconds
        if not driver.talks:
            self.online = True
            self.changed()
            return
        if driver.waiting:
            self._next_poll = time.monotonic() + 1
            return
        answered = False
        try:
            for zone in driver.zones:
                answered = await self._ask_zone(zone) or answered
            if answered and driver.curious and driver.states[MAIN].power:
                for frame in driver.details():
                    await self.bus.ask(self, frame)
                self.changed()
        except AvSerialError:
            return
        if answered:
            if driver.changing:
                self._next_poll = time.monotonic() + 2
            return
        self._silent += 1
        if self._silent >= SILENT_POLLS and self.online:
            self.online = False
            self.driver.forget()
            self.changed()

    async def _settled(self, action: str, value: Any) -> None:
        """Hold an order back until a projector has warmed up."""

        power = self.driver.states[MAIN].power
        if action == "power" and power is value:
            return
        if power is False:
            raise AvSerialError(
                "av_serial_busy",
                "投影機還在散熱，請稍後再開機" if action == "power" else "投影機已關機",
            )
        deadline = time.monotonic() + WARM_UP
        while self.driver.changing and time.monotonic() < deadline:
            if not self.online:
                raise _cut_off()
            await asyncio.sleep(0.5)

    async def send(self, zone: str, action: str, value: Any = None) -> None:
        """Do it and see that it was done; a receiver that wakes up needs time."""

        driver = self.driver
        async with self._busy:
            tries = TRIES.get(action, 1) if driver.talks else 1
            heard = False
            for attempt in range(tries):
                if attempt:
                    await asyncio.sleep(RETRY_SECONDS * attempt)
                if driver.changing:
                    await self._settled(action, value)
                driver.refused = False
                heard = False
                for frame in driver.command(zone, action, value):
                    heard = await self.bus.ask(self, frame) or heard
                if not driver.talks or (driver.waiting and not heard):
                    # Taken at its word: it never answers, or not before the
                    # order is done.
                    driver.assume(zone, action, value)
                    self.online = True
                    self.changed()
                    return
                refused = driver.refused
                what = "volume" if action == "step" else action
                for frame in driver.question(zone, what):
                    heard = await self.bus.ask(self, frame) or heard
                done = heard and driver.done(zone, action, value) is not False
                if done and not refused:
                    if action == "power" and value:
                        # Its volume and input can be read once it is awake.
                        self._next_poll = time.monotonic() + 1.5
                    return
            if not heard:
                raise AvSerialError(
                    "av_serial_no_answer", "設備沒有回應，請確認電源和線路"
                )
            raise AvSerialError(
                "av_serial_refused",
                "設備沒有切換到這個輸入"
                if action == "source"
                else "設備沒有照做，請再試一次",
            )
