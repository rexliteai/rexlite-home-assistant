"""Projectors on the LAN and on RS-232 (the core is ``av_serial_protocol.py``).

Protocols, all from the makers' and JBMIA's command lists:

- EPSON: ESC/VP21 (``PWR ON`` ends with CR, every answer with ``:``), 9600 8N1;
  on the LAN the same commands after an ESC/VP.net greeting, TCP 3629
- BenQ: ``*pow=on#`` between two CR, at the speed chosen in its menu; on the LAN
  the same commands, TCP 8000
- Optoma: ``~0000 1`` ends with CR, answered by ``P``, ``F`` or ``OK`` and a
  value, 9600 or 19200 8N1; on the LAN the same commands, TCP 23
- every other maker, and these when their own port is closed: PJLink class 1
  and 2, TCP 4352

A projector takes no orders while it warms up or cools down, and some say
nothing at all until they are done: ``changing`` and ``waiting`` make the core
hold the next order back.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import logging
import re
import secrets
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Iterator
from ipaddress import ip_address
from typing import Any, ClassVar

from .av_serial_protocol import (
    LAN,
    MAIN,
    OPEN_TIMEOUT,
    AvSerialError,
    Driver,
    Frame,
    Line,
    Opener,
    closed_projector,
    open_line,
)

_LOGGER = logging.getLogger(__name__)

ESCVP, PJLINK, PLAIN = "escvp", "pjlink", "plain"
ESCVP_PORT, PJLINK_PORT = 3629, 4352
_HELLO, _CONNECT = 1, 3
_OK, _NO_PASSWORD, _WRONG_PASSWORD, _BUSY = 0x20, 0x41, 0x43, 0x53
_PROJECTOR_NAME = 3


# ── Greeting a projector on the LAN ─────────────────────────────────────────


def _password_error(password: str) -> AvSerialError:
    return AvSerialError(
        "av_serial_password",
        "密碼不對，請輸入投影機網路選單裡設定的密碼"
        if password
        else "這台投影機有密碼，請輸入投影機網路選單裡設定的密碼",
    )


def escvp_packet(kind: int, password: str = "") -> bytes:
    """An ESC/VP.net request; the password is the only header it may need."""

    header = b""
    if password:
        header = b"\x01\x01" + password.encode("ascii")[:16].ljust(16, b"\0")
    return b"ESC/VP.net\x10" + bytes((kind, 0, 0, 0, len(header) // 18)) + header


async def _connect(reader: asyncio.StreamReader, writer: Any, password: str) -> None:
    """EPSON: after this the line carries plain ESC/VP21."""

    writer.write(escvp_packet(_CONNECT, password))
    await writer.drain()
    head = await reader.readexactly(16)
    if not head.startswith(b"ESC/VP.net"):
        raise closed_projector()
    await reader.readexactly(18 * head[15])
    status = head[14]
    if status in (_NO_PASSWORD, _WRONG_PASSWORD):
        raise _password_error(password)
    if status == _BUSY:
        raise AvSerialError("av_serial_busy", "投影機忙碌中，請稍後再試")
    if status != _OK:
        raise closed_projector()


async def _connect_openly(
    reader: asyncio.StreamReader, writer: Any, password: str
) -> None:
    # A password nobody asked for is never sent.
    await _connect(reader, writer, "")


async def _pjlink_line(reader: asyncio.StreamReader) -> str:
    return (await reader.readuntil(b"\r")).decode("ascii", "replace").strip()


def pjlink_md5(random: str, password: str) -> str:
    """What PJLink signs in with since 2005."""

    text = f"{random}{password}".encode()
    return hashlib.md5(text, usedforsecurity=False).hexdigest()


def pjlink_sha256(theirs: str, ours: str, password: str) -> str:
    """What PJLink 2.10 (2024) signs in with."""

    pairs = zip(bytes.fromhex(theirs), bytes.fromhex(ours), strict=True)
    mixed = bytes(one ^ other for one, other in pairs).hex()
    return ours + hashlib.sha256(f"{mixed}{password}".encode()).hexdigest()


async def _md5_seal(_reader: Any, _writer: Any, random: str, password: str) -> str:
    return pjlink_md5(random, password)


async def _sha256_seal(
    reader: asyncio.StreamReader, writer: Any, _random: str, password: str
) -> str:
    writer.write(b"PJLINK 2\r")
    await writer.drain()
    answer = await _pjlink_line(reader)
    found = re.fullmatch(r"PJLINK 2 ([0-9a-fA-F]{32})", answer)
    if not found:  # It only knows the older way, which was refused.
        raise _password_error(password)
    return pjlink_sha256(found[1], secrets.token_hex(16), password)


async def _sign_in(
    seal: Callable[..., Awaitable[str]],
    reader: asyncio.StreamReader,
    writer: Any,
    password: str,
) -> None:
    """PJLink: the first command proves that the password is known."""

    greeting = (await _pjlink_line(reader)).split()
    if greeting[:2] == ["PJLINK", "0"]:
        return
    if greeting[:2] != ["PJLINK", "1"] or len(greeting) < 3:
        raise closed_projector()
    if not password:
        raise _password_error("")
    sealed = await seal(reader, writer, greeting[2], password)
    writer.write(f"{sealed}%1POWR ?\r".encode("ascii"))
    await writer.drain()
    if (await _pjlink_line(reader)).upper().startswith("PJLINK"):
        raise _password_error(password)


# Tried in turn, each on a new connection, as long as the password is refused.
GREETINGS: dict[str, tuple[Callable[..., Awaitable[None]], ...]] = {
    ESCVP: (_connect_openly, _connect),
    PJLINK: (
        functools.partial(_sign_in, _md5_seal),
        functools.partial(_sign_in, _sha256_seal),
    ),
}


async def open_projector(
    opener: Opener, line: Line
) -> tuple[asyncio.StreamReader, Any]:
    """Open a line; a projector on the LAN is greeted before it takes orders."""

    greetings = GREETINGS.get(line.protocol)
    if not greetings:
        return await opener(line)
    problem = closed_projector()
    for greet in greetings:
        reader, writer = await opener(line)
        try:
            async with asyncio.timeout(OPEN_TIMEOUT):
                await greet(reader, writer, line.password)
            return reader, writer
        except AvSerialError as err:
            problem = err
        except (OSError, EOFError, TimeoutError, asyncio.LimitOverrunError):
            problem = closed_projector()
        except BaseException:
            writer.close()
            raise
        writer.close()
        if problem.code != "av_serial_password" or not line.password:
            break
    raise problem


# ── Drivers ─────────────────────────────────────────────────────────────────


def _clean(name: str) -> str:
    return " ".join("".join(c for c in name if c.isprintable()).split())[:40]


def _tidy(name: str) -> str:
    """``HDMI1`` as people write it: ``HDMI 1``."""

    return re.sub(r"(?<=[A-Za-z])(\d)$", r" \1", _clean(name))


class ProjectorDriver(Driver):
    """What all projectors have in common."""

    kind = "projector"
    can: ClassVar[frozenset[str]] = frozenset(("power", "step", "mute", "source"))
    # It may say nothing for this long after it was switched on or off.
    switching: ClassVar[float] = 45

    def __init__(self, record: dict[str, Any] | None = None) -> None:
        super().__init__(record)
        learned = (record or {}).get("learned") or {}
        # "own" once it told its inputs or model, "none" when it cannot.
        self.listed = str(learned.get("listed") or "")
        self.lacks = frozenset(learned.get("lacks") or ())
        self.features = self.can - self.lacks
        self._quiet_until = 0.0
        self._strikes: Counter[str] = Counter()

    @property
    def curious(self) -> bool:
        return not self.listed

    @property
    def waiting(self) -> bool:
        return time.monotonic() < self._quiet_until

    def learned(self) -> dict[str, Any]:
        return {"listed": self.listed, "lacks": sorted(self.lacks)}

    def forget(self) -> None:
        super().forget()
        self._quiet_until = 0.0

    def assume(self, zone: str, action: str, value: Any) -> None:
        if action == "power":
            self.states[zone].power = bool(value)

    def _without(self, *features: str) -> None:
        self.lacks |= frozenset(features)
        self.features = self.can - self.lacks

    def _switch(self) -> None:
        """An order that may take its time was given."""

        self._quiet_until = time.monotonic() + self.switching


class EpsonDriver(ProjectorDriver):
    """EPSON, the same ESC/VP21 on RS-232 and on the LAN."""

    brand, label, maker = "epson", "EPSON", "EPSON"
    can = frozenset(("power", "volume", "step", "mute", "source"))
    ways = ((ESCVP, ESCVP_PORT), (PJLINK, PJLINK_PORT))
    KNOWN: ClassVar[dict[str, str]] = {
        "30": "HDMI 1",
        "A0": "HDMI 2",
        "80": "HDBaseT",
        "10": "Computer 1",
        "20": "Computer 2",
        "41": "Video",
        "42": "S-Video",
        "51": "USB Display",
        "52": "USB",
        "53": "LAN",
        "56": "Screen Mirroring 1",
        "59": "Screen Mirroring 2",
        "58": "Spotlight",
    }
    # Offered until the projector names its own; an older one cannot.
    USUAL: ClassVar[tuple[str, ...]] = ("30", "A0", "10", "41")
    ASK: ClassVar[dict[str, str]] = {
        "power": "PWR?",
        "volume": "VOL?",
        "mute": "MUTE?",
        "source": "SOURCE?",
    }

    def __init__(self, record: dict[str, Any] | None = None) -> None:
        super().__init__(record)
        self._power = ""

    @classmethod
    def known_sources(cls) -> dict[str, str]:
        return cls.KNOWN

    @classmethod
    def default_sources(cls) -> dict[str, str]:
        return {code: cls.KNOWN[code] for code in cls.USUAL}

    def source_label(self, code: str) -> str:
        # An older one answers with what it detected on the input: 11, 14, 1F.
        group = f"{code[:1]}0"
        if code not in self.sources and group in self.sources:
            return self.sources[group]
        return super().source_label(code)

    def forget(self) -> None:
        super().forget()
        self._power = ""

    @property
    def changing(self) -> bool:
        return self.waiting or self._power in ("02", "03")

    @staticmethod
    def _frame(text: str, topic: str, timeout: float = 3.0) -> Frame:
        return Frame(f"{text}\r".encode("ascii"), timeout=timeout, topic=topic)

    def hello(self) -> list[Frame]:
        return [self._frame("PWR?", "power?") for _ in range(2)]

    def details(self) -> list[Frame]:
        return [self._frame("SOURCELIST?", "list?")]

    def question(self, zone: str, what: str) -> list[Frame]:
        return [self._frame(self.ASK[what], f"{what}?")]

    def command(self, zone: str, action: str, value: Any = None) -> list[Frame]:
        if action == "power":
            self._switch()
            return [self._frame(f"PWR {'ON' if value else 'OFF'}", action, 2.0)]
        if action == "volume":
            return [self._frame(f"VOL {round(min(1, max(0, value)) * 255)}", action)]
        if action == "step":
            return [self._frame(f"VOL {'INC' if value > 0 else 'DEC'}", action)]
        if action == "mute":
            return [self._frame(f"MUTE {'ON' if value else 'OFF'}", action)]
        if action == "source":
            code = self.source_code(value)
            return [self._frame(f"SOURCE {code}", f"source {code}", 6.0)]
        return super().command(zone, action, value)

    def feed(self, data: bytes) -> bool:
        self._buffer += data
        understood = False
        while b":" in self._buffer:
            message, self._buffer = self._buffer.split(b":", 1)
            understood = self._message(message.decode("latin-1")) or understood
        self._buffer = self._buffer[-4096:]
        return understood

    def _message(self, message: str) -> bool:
        """Everything before one ``:``; nothing at all there means "done"."""

        text = " ".join(re.sub(r"[^ -~]+", " ", message).split())
        if "IMEVENT" in text:
            return False  # It reports a change by itself; the next poll sees it.
        self._quiet_until = 0.0
        if not text:
            # Not the answer to a question, only to the order before it.
            return not self.topic.endswith("?")
        if text.endswith("ERR"):
            self._refuse()
            return True
        found = re.search(r"([A-Z]+)=(.*)$", text)
        if not found:
            return False
        name, value = found[1], found[2].strip()
        state = self.states[MAIN]
        if name == "PWR":
            self._power = value
            state.power = value in ("01", "02")
        elif name == "VOL" and value.isdigit():
            state.volume = min(int(value), 255) / 255
        elif name == "MUTE":
            state.muted = value == "ON"
        elif name == "SOURCE":
            state.source = self.source_label(value.upper())
        elif name == "SOURCELIST":
            codes = re.findall(r"(?:^| )([0-9A-F]{2}) (.+?)(?= [0-9A-F]{2} |$)", value)
            if codes:
                self.sources = {code: _tidy(label) for code, label in codes}
                self.listed = "own"
        self._strikes.pop(self.topic, None)
        return True

    def _refuse(self) -> None:
        self.refused = True
        if self._power != "01":
            return  # In standby it refuses nearly everything.
        what, _, code = self.topic.partition(" ")
        if what == "list?":
            self.listed = "none"
        elif what == "source" and self.listed != "own" and len(self.sources) > 1:
            self.sources.pop(code, None)
        elif what in ("volume?", "mute?"):
            self._strikes[what] += 1
            if self._strikes[what] >= 2:
                # A home cinema model without a speaker, for one.
                self._without(*(("volume", "step") if what[0] == "v" else ("mute",)))


class BenqDriver(ProjectorDriver):
    """BenQ; its speed is a setting in its own menu."""

    brand, label, maker = "benq", "BenQ", "BenQ"
    baud = 115200
    speeds = (115200, 9600, 19200, 38400, 57600)
    ways = ((PJLINK, PJLINK_PORT), (PLAIN, 8000))
    KNOWN: ClassVar[dict[str, str]] = {
        "hdmi": "HDMI 1",
        "hdmi2": "HDMI 2",
        "hdmi3": "HDMI 3",
        "typec": "USB-C",
        "rgb": "Computer 1",
        "rgb2": "Computer 2",
        "ypbr": "Component",
        "vid": "Video",
        "svid": "S-Video",
        "dp": "DisplayPort",
        "sdi": "SDI",
        "hdbaset": "HDBaseT",
        "network": "Network",
        "wireless": "Wireless",
        "usbdisplay": "USB Display",
        "usbreader": "USB",
        "smartsystem": "Smart System",
    }
    USUAL: ClassVar[tuple[str, ...]] = ("hdmi", "hdmi2", "rgb")
    ASK: ClassVar[dict[str, str]] = {"power": "pow", "mute": "mute", "source": "sour"}

    @classmethod
    def known_sources(cls) -> dict[str, str]:
        return cls.KNOWN

    @classmethod
    def default_sources(cls) -> dict[str, str]:
        return {code: cls.KNOWN[code] for code in cls.USUAL}

    @staticmethod
    def _frame(text: str, topic: str, timeout: float = 1.0) -> Frame:
        # Some models repeat the order before they answer it.
        data = f"\r*{text}#\r".encode("ascii")
        return Frame(data, timeout=timeout, pause=0.2, topic=topic)

    def hello(self) -> list[Frame]:
        return [self._frame("pow=?", "power?") for _ in range(2)]

    def details(self) -> list[Frame]:
        return [self._frame("modelname=?", "list?")]

    def question(self, zone: str, what: str) -> list[Frame]:
        name = self.ASK.get(what)
        return [self._frame(f"{name}=?", f"{what}?")] if name else []

    def command(self, zone: str, action: str, value: Any = None) -> list[Frame]:
        if action == "power":
            self._switch()
            return [self._frame(f"pow={'on' if value else 'off'}", action, 2.0)]
        if action == "step":
            return [self._frame(f"vol={'+' if value > 0 else '-'}", action)]
        if action == "mute":
            return [self._frame(f"mute={'on' if value else 'off'}", action)]
        if action == "source":
            code = self.source_code(value)
            return [self._frame(f"sour={code}", f"source {code}", 2.0)]
        return super().command(zone, action, value)

    def feed(self, data: bytes) -> bool:
        understood = False
        state = self.states[MAIN]
        for line in self._lines(data, rb"[\r\n#]+"):
            text = line.lower()
            if "unsupported item" in text or "illegal format" in text:
                understood = self.refused = True
                self._never()
            elif "block item" in text:
                understood = self.refused = True
            elif found := re.search(r"\*(\w+)=(.*)$", line):
                name, value = found[1].lower(), found[2].strip()
                if value == "?":
                    continue  # Our own question, repeated.
                understood = True
                if name == "pow":
                    state.power = value.lower() == "on"
                elif name == "mute":
                    state.muted = value.lower() == "on"
                elif name == "sour":
                    state.source = self.source_label(value.lower())
                elif name == "modelname":
                    self.model, self.listed = value[:64], "own"
        if understood:
            self._quiet_until = 0.0
        return understood

    def _never(self) -> None:
        """This model has no such command, whatever its state."""

        what, _, code = self.topic.partition(" ")
        if what == "list?":
            self.listed = "none"
        elif what == "source" and len(self.sources) > 1:
            self.sources.pop(code, None)
        elif what.rstrip("?") in ("step", "mute"):
            self._without(what.rstrip("?"))


class OptomaDriver(ProjectorDriver):
    """Optoma; ``00`` addresses every projector on the line."""

    brand, label, maker = "optoma", "Optoma", "Optoma"
    speeds = (9600, 19200, 115200, 38400, 57600)
    ways = ((PJLINK, PJLINK_PORT), (PLAIN, 23))
    # Not every model ends its answers with CR.
    closing = b"\r"
    KNOWN: ClassVar[dict[str, str]] = {
        "1": "HDMI 1",
        "15": "HDMI 2",
        "5": "VGA 1",
        "6": "VGA 2",
        "10": "Video",
    }
    USUAL: ClassVar[tuple[str, ...]] = ("1", "15", "5")
    # An input is read back with another number than it is picked with.
    SHOWN: ClassVar[dict[str, str]] = {
        "1": "DVI",
        "2": "VGA 1",
        "3": "VGA 2",
        "4": "S-Video",
        "5": "Video",
        "6": "BNC",
        "7": "HDMI 1",
        "8": "HDMI 2",
        "9": "Wireless",
        "10": "Component",
        "11": "USB",
        "12": "Network Display",
        "13": "USB Display",
        "14": "HDMI 3",
        "15": "DisplayPort",
        "16": "HDBaseT",
    }
    ASK: ClassVar[dict[str, str]] = {
        "power": "124 1",
        "mute": "356 1",
        "source": "121 1",
    }

    def __init__(self, record: dict[str, Any] | None = None) -> None:
        super().__init__(record)
        self.listed = "none"  # It has no way to tell its inputs.

    @classmethod
    def known_sources(cls) -> dict[str, str]:
        return cls.KNOWN

    @classmethod
    def default_sources(cls) -> dict[str, str]:
        return {code: cls.KNOWN[code] for code in cls.USUAL}

    @staticmethod
    def _frame(text: str, topic: str, timeout: float = 1.0) -> Frame:
        data = f"~00{text}\r".encode("ascii")
        return Frame(data, timeout=timeout, pause=0.1, topic=topic)

    def hello(self) -> list[Frame]:
        return [self._frame(self.ASK["power"], "power?") for _ in range(2)]

    def question(self, zone: str, what: str) -> list[Frame]:
        text = self.ASK.get(what)
        return [self._frame(text, f"{what}?")] if text else []

    def command(self, zone: str, action: str, value: Any = None) -> list[Frame]:
        if action == "power":
            self._switch()
            return [self._frame(f"00 {1 if value else 2}", action, 2.0)]
        if action == "step":
            return [self._frame(f"140 {18 if value > 0 else 17}", action)]
        if action == "mute":
            topic = f"mute {'on' if value else 'off'}"
            return [self._frame(f"80 {1 if value else 2}", topic)]
        if action == "source":
            code = self.source_code(value)
            return [self._frame(f"12 {code}", f"source {code}", 2.0)]
        return super().command(zone, action, value)

    def feed(self, data: bytes) -> bool:
        understood = False
        for line in self._lines(data, rb"[\r\n]+"):
            # Anything else is a report of its own (INFO1), or our own order.
            text = re.sub(r"[^ -~]+", "", line).strip().upper()
            found = re.search(r"(?:^|[^A-Z0-9])(P|F|OK ?\d+)$", text)
            if not found:
                continue
            understood = True
            if found[1] == "F":
                self.refused = True
            elif found[1] == "P":
                self._passed()
            else:
                self._read(str(int(found[1][2:])))
        if understood:
            self._quiet_until = 0.0
        return understood

    def _passed(self) -> None:
        """Older models cannot be asked for this; it did as it was told."""

        what, _, value = self.topic.partition(" ")
        if what == "mute":
            self.states[MAIN].muted = value == "on"
        elif what == "source":
            self.states[MAIN].source = self.source_label(value)

    def _read(self, value: str) -> None:
        state = self.states[MAIN]
        if self.topic == "power?":
            state.power = value == "1"
        elif self.topic == "mute?":
            state.muted = value == "1"
        elif self.topic == "source?" and value in self.SHOWN:
            state.source = self.SHOWN[value]


class PjlinkDriver(ProjectorDriver):
    """Any projector with PJLink, class 1 or 2."""

    brand, label = "pjlink", "其他投影機"
    ways = ((PJLINK, PJLINK_PORT),)
    KINDS: ClassVar[dict[str, str]] = {
        "1": "RGB",
        "2": "Video",
        "3": "Digital",
        "4": "Storage",
        "5": "Network",
        "6": "Internal",
    }
    # EPSON prints what is behind its numbers; class 1 has no names.
    EPSON: ClassVar[dict[str, str]] = {
        "11": "Computer 1",
        "12": "Computer 2",
        "21": "Video",
        "32": "HDMI 1",
        "33": "HDMI 2",
        "41": "USB",
        "44": "Spotlight",
        "52": "LAN",
        "53": "USB Display",
        "57": "Screen Mirroring 1",
        "58": "Screen Mirroring 2",
    }
    ASK: ClassVar[dict[str, str]] = {"power": "POWR", "mute": "AVMT", "source": "INPT"}

    def __init__(self, record: dict[str, Any] | None = None) -> None:
        super().__init__(record)
        learned = (record or {}).get("learned") or {}
        self.made_by = str(learned.get("maker") or "")
        self.level = 2 if learned.get("class") == 2 else 1
        # Whether it only mutes picture and sound together.
        self.together = bool(learned.get("together"))
        self._power = ""
        self._shut = False
        if self.level == 1:
            self._without("step")

    def learned(self) -> dict[str, Any]:
        return {
            **super().learned(),
            "maker": self.made_by,
            "class": self.level,
            "together": self.together,
        }

    def forget(self) -> None:
        super().forget()
        self._power = ""

    @property
    def changing(self) -> bool:
        return self.waiting or self._power in ("2", "3")

    @staticmethod
    def _frame(level: int, text: str, topic: str) -> Frame:
        return Frame(f"%{level}{text}\r".encode("ascii"), timeout=2.5, topic=topic)

    def hello(self) -> list[Frame]:
        return [self._frame(1, "POWR ?", "power?") for _ in range(2)]

    def details(self) -> Iterator[Frame]:
        for name in ("CLSS", "INF1", "INF2"):
            yield self._frame(1, f"{name} ?", name)
        yield self._frame(self.level, "INST ?", "list?")
        if self.level == 2 and self.listed == "own":
            for code in list(self.sources):
                yield self._frame(2, f"INNM ?{code}", f"name {code}")
            often = Counter(self.sources.values())
            self.sources = {
                code: name if often[name] == 1 else f"{name} ({code})"
                for code, name in self.sources.items()
            }

    def question(self, zone: str, what: str) -> list[Frame]:
        name = self.ASK.get(what)
        if not name:
            return []
        level = self.level if what == "source" else 1
        return [self._frame(level, f"{name} ?", f"{what}?")]

    def command(self, zone: str, action: str, value: Any = None) -> list[Frame]:
        if action == "power":
            self._switch()
            return [self._frame(1, f"POWR {1 if value else 0}", action)]
        if action == "step":
            return [self._frame(2, f"SVOL {1 if value > 0 else 0}", action)]
        if action == "mute":
            both = self.together or (not value and self._shut)
            text = f"AVMT {3 if both else 2}{1 if value else 0}"
            return [self._frame(1, text, action)]
        if action == "source":
            code = self.source_code(value)
            level = 1 if re.fullmatch(r"[1-5][1-9]", code) else 2
            return [self._frame(level, f"INPT {code}", f"source {code}")]
        return super().command(zone, action, value)

    def feed(self, data: bytes) -> bool:
        understood = False
        for line in self._lines(data, rb"[\r\n]+"):
            found = re.search(r"%[12]([A-Z0-9]{4})=(.*)$", line, re.IGNORECASE)
            if not found:
                continue
            understood = True
            self._quiet_until = 0.0
            name, value = found[1].upper(), found[2].strip()
            if re.fullmatch(r"ERR ?[1-4A]", value):
                self._refuse(name)
            elif value != "OK":
                self._told(name, value)
        return understood

    def _refuse(self, name: str) -> None:
        self.refused = True
        if name == "INST" and self._power == "1":
            self.listed = "none"
        elif name == "SVOL" and self._power == "1":
            self._without("step")
        elif name == "AVMT" and self.topic == "mute":
            self.together = True  # The next try mutes the picture as well.

    def _told(self, name: str, value: str) -> None:
        state = self.states[MAIN]
        if name == "POWR":
            self._power = value
            state.power = value in ("1", "3")
        elif name == "INPT":
            state.source = self.source_label(value.upper())
        elif name == "AVMT":
            state.muted = value in ("21", "31")
            self._shut = value == "31"
        elif name == "CLSS" and value[:1] >= "2" and self.level == 1:
            self.level = 2
            self.lacks -= {"step"}
            self.features = self.can - self.lacks
        elif name == "INF1":
            self.made_by = value[:32]
        elif name == "INF2":
            self.model = value[:64]
        elif name == "INST":
            codes = re.findall(r"\b[1-6][1-9A-Z]\b", value.upper())
            if codes:
                self.sources = {code: self._plain_name(code, codes) for code in codes}
                self.listed = "own"
        elif name == "INNM" and self.topic.startswith("name ") and value:
            self.sources[self.topic[5:]] = _tidy(value)

    def _plain_name(self, code: str, codes: list[str]) -> str:
        if self.made_by.upper().startswith("EPSON") and code in self.EPSON:
            return self.EPSON[code]
        same = [other for other in codes if other[0] == code[0]]
        kind = self.KINDS[code[0]]
        return kind if len(same) == 1 else f"{kind} {same.index(code) + 1}"


PROJECTORS: tuple[type[ProjectorDriver], ...] = (
    EpsonDriver,
    BenqDriver,
    OptomaDriver,
    PjlinkDriver,
)


# ── Finding them on the LAN ─────────────────────────────────────────────────


def escvp_name(data: bytes) -> str | None:
    """The name in an EPSON's answer to a hello; None when it is not one."""

    if len(data) < 16 or not data.startswith(b"ESC/VP.net") or data[14] != _OK:
        return None
    for at in range(16, min(len(data), 16 + 18 * data[15]), 18):
        if data[at] == _PROJECTOR_NAME:
            name = data[at + 2 : at + 18].partition(b"\0")[0]
            return _clean(name.decode("ascii", "replace"))
    return ""


def pjlink_answer(data: bytes) -> str | None:
    """PJLink class 2 answers the search with nothing but its MAC address."""

    return "" if re.match(rb"%2ACKN=[0-9A-Fa-f:]{12,17}", data) else None


async def pjlink_about(host: str, opener: Opener = open_line) -> dict[str, str]:
    """Maker and model of a projector that lets everybody ask."""

    line = Line(interface=LAN, host=host, tcp_port=PJLINK_PORT, protocol=PJLINK)
    about = {}
    writer = None
    try:
        async with asyncio.timeout(4):
            reader, writer = await open_projector(opener, line)
            for key, name in (("manufacturer", "INF1"), ("model", "INF2")):
                writer.write(f"%1{name} ?\r".encode("ascii"))
                await writer.drain()
                value = (await _pjlink_line(reader)).partition("=")[2]
                if value and not re.fullmatch(r"ERR ?[1-4A]", value):
                    about[key] = value[:64]
    except (AvSerialError, OSError, EOFError, TimeoutError, asyncio.LimitOverrunError):
        pass  # It has a password, or is busy: it is listed without a model.
    finally:
        if writer is not None:
            writer.close()
    return about


class _Ear(asyncio.DatagramProtocol):
    def __init__(self, heard: Callable[[bytes, str], None]) -> None:
        self._heard = heard

    def datagram_received(self, data: bytes, addr: tuple[Any, ...]) -> None:
        self._heard(data, str(addr[0]))

    def error_received(self, exc: Exception) -> None:
        """A network without broadcast: nobody answers then."""


class ProjectorSearch:
    """Calls every projector on the LAN: EPSON's own call, and PJLink's.

    Both are answered to the port they were sent to. A PJLink projector waits up
    to ten seconds before it answers, so the ears stay open after a search and
    what they hear is part of the next one.
    """

    CALLS: ClassVar[tuple[tuple[int, bytes, Callable[[bytes], str | None]], ...]] = (
        (ESCVP_PORT, escvp_packet(_HELLO), escvp_name),
        (PJLINK_PORT, b"%2SRCH\r", pjlink_answer),
    )
    LISTEN = 12
    REMEMBER = 900

    def __init__(
        self,
        online: Callable[[str, int], Awaitable[bool]],
        about: Callable[[str], Awaitable[dict[str, str]]] = pjlink_about,
    ) -> None:
        self._online = online
        self._about = about
        # By address: which port answered, when, and the name it gave.
        self._heard: dict[str, tuple[int, float, str]] = {}
        self._ears: dict[int, asyncio.DatagramTransport] = {}
        self._timers: list[asyncio.TimerHandle] = []

    async def call(self, targets: Iterable[str]) -> None:
        """Ask who is there; ``targets`` are the broadcast addresses."""

        loop = asyncio.get_running_loop()
        for timer in self._timers:
            timer.cancel()
        for port, words, read in self.CALLS:
            if port not in self._ears:
                heard = functools.partial(self._answer, port, read)
                try:
                    ear, _ = await loop.create_datagram_endpoint(
                        lambda heard=heard: _Ear(heard),
                        local_addr=("0.0.0.0", port),
                        allow_broadcast=True,
                    )
                except OSError:
                    _LOGGER.debug("Port %s is taken; not searched", port)
                    continue
                self._ears[port] = ear
            self._shout(port, words, list(targets))
        # Broadcasts get lost, Wi-Fi drops them first.
        self._timers = [
            loop.call_later(1.5, self._shout, port, words, list(targets))
            for port, words, _ in self.CALLS
        ]
        self._timers.append(loop.call_later(self.LISTEN, self.close))

    def _shout(self, port: int, words: bytes, targets: list[str]) -> None:
        if ear := self._ears.get(port):
            for target in targets:
                with contextlib.suppress(OSError):
                    ear.sendto(words, (target, port))

    def _answer(
        self, port: int, read: Callable[[bytes], str | None], data: bytes, host: str
    ) -> None:
        name = read(data)
        if name is None or not ip_address(host).is_private:
            return
        known = self._heard.get(host)
        if known and known[0] == ESCVP_PORT and port != ESCVP_PORT:
            name, port = known[2], ESCVP_PORT  # EPSON's own answer says more.
        if known or len(self._heard) < 64:
            self._heard[host] = (port, time.monotonic(), name)

    def close(self) -> None:
        for timer in self._timers:
            timer.cancel()
        self._timers = []
        ears, self._ears = self._ears, {}
        for ear in ears.values():
            ear.close()

    async def found(self, skip: set[str]) -> list[dict[str, Any]]:
        """Those that still answer and are not in use yet."""

        now = time.monotonic()
        self._heard = {
            host: heard
            for host, heard in sorted(self._heard.items())
            if now - heard[1] < self.REMEMBER
        }
        results = await asyncio.gather(
            *(
                self._describe(host, port, name)
                for host, (port, _, name) in self._heard.items()
                if host not in skip
            )
        )
        return [item for item in results if item]

    async def _describe(self, host: str, port: int, name: str) -> dict[str, Any] | None:
        if not await self._online(host, port):
            return None
        handler, about = "epson", {"manufacturer": "EPSON"}
        if port == PJLINK_PORT:
            handler, about = "pjlink", await self._about(host)
            name = about.get("model", "")
        maker = about.get("manufacturer", "")
        if maker and not name.lower().startswith(maker.lower()):
            name = f"{maker} {name}".strip()
        return {
            "id": f"{handler}:{host}",
            "handler": handler,
            "name": name or "投影機",
            "host": host,
            "port": port,
            "manufacturer": maker,
            "model": about.get("model", ""),
            "source": "projector",
            "installed": True,
        }
