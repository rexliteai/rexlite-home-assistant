"""Run amplifiers and an EPSON projector inside a real Home Assistant.

The whole integration is loaded: its config entry, the media player platform
that only exists once there is a device, the device page and its removal. Only
the cloud tunnel is replaced (nothing is contacted). The amplifier is a fake one
behind a real TCP serial server or, with the serial library of this Home
Assistant installed, behind a real terminal device; the projector is a fake one
on a real network port.
"""

import asyncio
import contextlib
import importlib
import itertools
import json
import os
import sys
import tempfile
import types
from pathlib import Path
from types import SimpleNamespace

from homeassistant import bootstrap, config_entries, loader
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

ROOT = Path(__file__).parents[1]


class Amplifier:
    """An Onkyo on a serial server, one connection at a time."""

    def __init__(self):
        self.values = {"PWR": "00", "MVL": "28", "AMT": "00", "SLI": "02"}
        self.orders = []
        self.lines = 0

    def answer(self, data: bytes) -> bytes:
        answers = b""
        for command in data.decode().split("\r"):
            code, param = command[2:5], command[5:]
            if code in self.values:
                if param != "QSTN":
                    self.orders.append(command)
                    self.values[code] = param
                answers += f"!1{code}{self.values[code]}\x1a\r\n".encode()
        return answers

    async def serve(self, reader, writer):
        self.lines += 1
        with contextlib.suppress(ConnectionError, asyncio.IncompleteReadError):
            while data := await reader.readuntil(b"\r"):
                writer.write(self.answer(data))
                await writer.drain()
        writer.close()


class Projector:
    """An EPSON with a password that needs a second to warm up."""

    HELLO = b"ESC/VP.net\x10\x03\x00\x00"
    LIST = "SOURCELIST=30 HDMI1 A0 HDMI2 53 LAN"

    def __init__(self):
        self.power, self.source, self.orders = "04", "30", []

    def warm(self):
        self.power = "01"

    def answer(self, order: str) -> str:
        name, _, value = order.rstrip("?").partition(" ")
        if value:
            self.orders.append(order)
        if name == "PWR":
            if value == "ON":
                self.power = "02"
                asyncio.get_running_loop().call_later(1, self.warm)
            elif value:
                self.power = "04"
            return "" if value else f"PWR={self.power}\r"
        if self.power != "01":
            return "ERR\r"
        if name == "SOURCE" and value:
            self.source = value
            return ""
        answers = {"SOURCE": f"SOURCE={self.source}", "SOURCELIST": self.LIST}
        return f"{answers.get(name, 'ERR')}\r"

    async def serve(self, reader, writer):
        with contextlib.suppress(ConnectionError, asyncio.IncompleteReadError):
            head = await reader.readexactly(16)
            given = await reader.readexactly(18 * head[15])
            good = given[2:].rstrip(b"\0") == b"Rex2026"
            writer.write(self.HELLO + (b"\x20\x00" if good else b"\x41\x00"))
            while good:
                order = (await reader.readuntil(b"\r")).decode().strip()
                writer.write(f"{self.answer(order)}:".encode())
                await writer.drain()
        writer.close()


class Connection:
    def __init__(self, admin=True):
        self.user = SimpleNamespace(is_admin=admin)
        self.answer = asyncio.get_running_loop().create_future()

    def send_result(self, _msg_id, result):
        self.answer.set_result(result)

    def send_error(self, _msg_id, code, message):
        self.answer.set_result((code, message))


def read_store(path: Path) -> tuple[dict, int]:
    return json.loads(path.read_text(encoding="utf-8")), path.stat().st_mode & 0o777


async def ask(hass, action, **fields):
    handler, schema = hass.data[websocket_api.DOMAIN]["rexlite/av_serial"]
    connection = Connection()
    message = {"id": 7, "type": "rexlite/av_serial", "action": action, **fields}
    handler(hass, connection, schema(message))
    return await asyncio.wait_for(connection.answer, 60)


def rejected(hass, **fields) -> bool:
    _handler, schema = hass.data[websocket_api.DOMAIN]["rexlite/av_serial"]
    try:
        schema({"id": 1, "type": "rexlite/av_serial", **fields})
    except Exception as err:  # noqa: BLE001 - voluptuous, or probatio since 2026.9
        return type(err).__name__.endswith("Invalid")
    return False


async def state_of(hass, entity_id, wanted):
    for _ in range(400):
        found = hass.states.get(entity_id)
        if found and wanted(found):
            return found
        await asyncio.sleep(0.02)
    raise AssertionError(f"{entity_id} is {hass.states.get(entity_id)}")


def without_cloud(package):
    """The entry sets up as usual, with a tunnel that contacts nobody."""

    class Coordinator:
        def __init__(self, *_args):
            self.data = SimpleNamespace(connected=True)

        async def async_start(self):
            return None

        async def async_shutdown(self):
            return None

    async def accept(*_args, **_kwargs):
        return None

    package.REXLiTECoordinator = Coordinator
    package.async_validate_gateway_credentials = accept
    package.async_get_clientsession = lambda _hass: None
    # Its own sensors need the real coordinator.
    package.PLATFORMS = []


def new_entry():
    fields = {
        "version": 1,
        "minor_version": 1,
        "domain": "rexlite",
        "title": "REXLiTE AI",
        "data": {"agent_id": "rexlite-test", "agent_auth_token": "synthetic"},
        "options": {},
        "source": "user",
        "unique_id": "rexlite-test",
        "discovery_keys": types.MappingProxyType({}),
        "subentries_data": (),
    }
    return config_entries.ConfigEntry(**fields)


async def start_home_assistant(directory):
    hass = HomeAssistant(directory)
    loader.async_setup(hass)
    hass.config.skip_pip = True
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    await bootstrap.async_load_base_functionality(hass)
    assert await async_setup_component(hass, "homeassistant", {})
    # Its web server and what builds on it are not needed here.
    hass.config.components.update(("http", "webhook", "websocket_api", "file_upload"))
    hass.http = SimpleNamespace(register_view=lambda _view: None)
    return hass


async def check_players(directory) -> None:
    hass = await start_home_assistant(directory)
    integration = await loader.async_get_integration(hass, "rexlite")
    package = await hass.async_add_executor_job(integration.get_component)
    without_cloud(package)
    amplifier = Amplifier()
    server = await asyncio.start_server(amplifier.serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    av_serial = importlib.import_module(f"{package.__name__}.av_serial")
    protocol = importlib.import_module(f"{package.__name__}.av_serial_protocol")
    # The real check only lets a private address through.
    av_serial.gateway_host = str

    entry = new_entry()
    await hass.config_entries.async_add(entry)
    await hass.async_block_till_done()
    assert entry.state is config_entries.ConfigEntryState.LOADED, entry.state
    assert "rexlite/av_serial" in hass.data[websocket_api.DOMAIN]
    assert entry.supports_remove_device
    assert "media_player" not in hass.config.components  # Nothing to show yet.

    for wrong in (
        {"action": "remove"},
        {"action": "add", "brand": "bose"},
        {"action": "add", "port": 70000},
        {"action": "add", "interface": "usb"},
        {"action": "add", "address": 300},
        {"action": "add", "codes": {"format": "hex", "explode": "00"}},
    ):
        assert rejected(hass, **wrong), wrong
    options = await ask(hass, "options")
    assert [brand["id"] for brand in options["brands"]][:2] == ["onkyo", "denon"]
    assert options["devices"] == [] and isinstance(options["ports"], list), options

    server_line = {"host": "127.0.0.1", "port": port}
    refused = await ask(hass, "add", brand="onkyo", name="x", host="127.0.0.1", port=1)
    assert refused[0] == "av_serial_unreachable", refused
    # This receiver never describes itself; the usual inputs are offered.
    protocol.OnkyoDriver.details = lambda self: []
    added = await ask(
        hass,
        "add",
        brand="onkyo",
        name="展示區擴大機",
        interface="rs485",
        **server_line,
    )
    device = added["device"]
    await hass.async_block_till_done()
    registry, entities = dr.async_get(hass), er.async_get(hass)
    page = registry.async_get(device["deviceId"])
    assert page and page.name == "展示區擴大機", page
    assert ("rexlite", f"av_serial:{device['id']}") in page.identifiers
    (player,) = er.async_entries_for_device(entities, page.id)
    entity_id = player.entity_id
    assert entity_id.startswith("media_player."), entity_id
    state = await state_of(hass, entity_id, lambda item: item.state == "off")
    assert state.attributes["friendly_name"] == "展示區擴大機", state.attributes
    assert state.attributes["device_class"] == "receiver", state.attributes

    async def call(service, **data):
        await hass.services.async_call(
            "media_player", service, {"entity_id": entity_id, **data}, blocking=True
        )

    await call("turn_on")
    state = await state_of(hass, entity_id, lambda item: item.attributes.get("source"))
    assert state.state == "on" and "CBL/SAT" in state.attributes["source_list"], state
    await call("select_source", source="CBL/SAT")
    await call("volume_set", volume_level=0.5)
    await call("volume_mute", is_volume_muted=True)
    state = await state_of(
        hass, entity_id, lambda item: item.attributes.get("is_volume_muted")
    )
    assert state.attributes["source"] == "CBL/SAT", state
    assert abs(state.attributes["volume_level"] - 0.5) < 0.02, state
    # On a busy machine an answer comes late, and the same order goes out again.
    orders = [order[:5] for order, _again in itertools.groupby(amplifier.orders)]
    assert orders == ["!1PWR", "!1SLI", "!1MVL", "!1AMT"], amplifier.orders
    # Songs go to what plays them; the amplifier itself takes no address.
    assert not state.attributes["supported_features"] & 512, state

    # The platform's rename, then a reload: one line, the same player and name.
    registry.async_update_device(page.id, name_by_user="辦公室擴大機")
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await state_of(hass, entity_id, lambda item: item.state == "on")
    assert amplifier.lines == 2, amplifier.lines  # Added, and opened again once.
    listed = (await ask(hass, "devices"))["devices"]
    assert [item["name"] for item in listed] == ["辦公室擴大機"], listed

    # Removing it the way the platform does.
    component = await integration.async_get_component()
    hub = SimpleNamespace(identifiers={("rexlite", "rexlite-test")})
    assert not await component.async_remove_config_entry_device(hass, entry, hub)
    assert await component.async_remove_config_entry_device(hass, entry, page)
    registry.async_remove_device(page.id)
    await hass.async_block_till_done()
    assert registry.async_get(page.id) is None
    assert entities.async_get(entity_id) is None
    assert hass.states.get(entity_id) is None
    assert (await ask(hass, "devices")) == {"devices": []}
    assert entry.state is config_entries.ConfigEntryState.LOADED
    stored, mode = await hass.async_add_executor_job(
        read_store, Path(directory, ".storage", av_serial.STORE_KEY)
    )
    assert stored["data"] == {"devices": []} and mode == 0o600, (stored, oct(mode))

    # One that never answers, on codes from its manual: a restart keeps how it
    # was left. Its codes reach the same server, which has no answer for them.
    codes = {"on": "PWR1", "off": "PWR0", "inputs": [{"name": "MOD", "code": "IN2"}]}
    typed = {"brand": "custom", "name": "泳池電視", "codes": codes, **server_line}
    assert rejected(hass, action="add", kind="switch", **typed)
    added = await ask(hass, "add", kind="tv", **typed)
    await hass.async_block_till_done()
    (player,) = er.async_entries_for_device(entities, added["device"]["deviceId"])
    entity_id = player.entity_id
    state = await state_of(hass, entity_id, lambda item: item.state == "off")
    assert state.attributes["assumed_state"] is True, state.attributes
    # The platform and the home's own page tell a television by this.
    assert state.attributes["device_class"] == "tv", state.attributes
    assert player.original_device_class == "tv", player
    await call("select_source", source="MOD")
    await state_of(hass, entity_id, lambda item: item.state == "on")
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    state = await state_of(hass, entity_id, lambda item: item.state == "on")
    assert state.attributes["source"] == "MOD", state
    assert state.attributes["device_class"] == "tv", state

    assert await hass.config_entries.async_unload(entry.entry_id)
    server.close()
    await hass.async_stop(force=True)


async def check_projector(directory) -> None:
    hass = await start_home_assistant(directory)
    integration = await loader.async_get_integration(hass, "rexlite")
    package = await hass.async_add_executor_job(integration.get_component)
    without_cloud(package)
    projector = Projector()
    server = await asyncio.start_server(projector.serve, "127.0.0.1", 0)
    av_serial = importlib.import_module(f"{package.__name__}.av_serial")
    av_projector = importlib.import_module(f"{package.__name__}.av_projector")
    av_serial.gateway_host = str
    port = server.sockets[0].getsockname()[1]
    av_projector.EpsonDriver.ways = (("escvp", port),)
    entry = new_entry()
    await hass.config_entries.async_add(entry)
    await hass.async_block_till_done()

    where = {"brand": "epson", "interface": "lan", "host": "127.0.0.1"}
    assert rejected(hass, action="add", **where, password="x" * 33)
    refused = await ask(hass, "add", name="會議室投影機", **where)
    assert refused[0] == "av_serial_password", refused
    added = await ask(hass, "add", name="會議室投影機", password="Rex2026", **where)
    device = added["device"]
    assert device["line"]["password"] is True and "Rex2026" not in str(added), added
    await hass.async_block_till_done()
    page = dr.async_get(hass).async_get(device["deviceId"])
    assert (page.name, page.manufacturer) == ("會議室投影機", "EPSON"), page
    (player,) = er.async_entries_for_device(er.async_get(hass), page.id)
    entity_id = player.entity_id
    state = await state_of(hass, entity_id, lambda item: item.state == "off")
    # Home Assistant knows projectors since the summer of 2026.
    look = state.attributes.get("device_class"), state.attributes.get("icon")
    assert look in (("projector", None), (None, "mdi:projector")), look

    async def call(service, **data):
        await hass.services.async_call(
            "media_player", service, {"entity_id": entity_id, **data}, blocking=True
        )

    # One scene: on, and the input at once. The input waits for the lamp.
    await call("turn_on")
    await call("select_source", source="HDMI 2")
    assert projector.orders == ["PWR ON", "SOURCE A0"], projector.orders
    state = await state_of(
        hass, entity_id, lambda item: "LAN" in item.attributes.get("source_list", ())
    )
    assert (state.state, state.attributes["source"]) == ("on", "HDMI 2"), state
    await call("turn_off")
    await state_of(hass, entity_id, lambda item: item.state == "off")
    stored, mode = await hass.async_add_executor_job(
        read_store, Path(directory, ".storage", av_serial.STORE_KEY)
    )
    line = stored["data"]["devices"][0]["line"]
    assert line["password"] == "Rex2026" and mode == 0o600, (line, oct(mode))
    assert await component_removes(hass, integration, entry, page)
    assert await hass.config_entries.async_unload(entry.entry_id)
    server.close()
    await hass.async_stop(force=True)


async def component_removes(hass, integration, entry, page) -> bool:
    component = await integration.async_get_component()
    return await component.async_remove_config_entry_device(hass, entry, page)


async def check_serial_port() -> None:
    """A real terminal device through the library Home Assistant ships."""

    protocol = sys.modules["custom_components.rexlite.av_serial_protocol"]
    try:
        library = protocol.serial_library()
    except protocol.AvSerialError:
        print("no serial library here: the serial port check was skipped")
        return
    amplifier = Amplifier()
    ours, theirs = os.openpty()
    loop = asyncio.get_running_loop()
    loop.add_reader(ours, lambda: os.write(ours, amplifier.answer(os.read(ours, 512))))
    try:
        for interface in (protocol.RS232, protocol.RS485):
            line = protocol.Line(interface=interface, port=os.ttyname(theirs))
            driver = protocol.OnkyoDriver({})
            driver.details = lambda: []
            bus = protocol.Bus(line)
            device = protocol.Device(driver, bus)
            bus.devices.append(device)
            await bus.open()
            assert await device.identify(), interface
            await device.send("main", "power", True)
            await device.send("main", "source", "CBL/SAT")
            assert driver.states["main"].source == "CBL/SAT", interface
            await bus.close()
    finally:
        loop.remove_reader(ours)
        os.close(ours)
        os.close(theirs)
    print(f"serial port checked with {library.__name__}")


async def main(directory: str) -> None:
    await check_players(directory)
    await check_projector(str(Path(directory, "another-hub")))
    await check_serial_port()
    print("Amplifiers and projectors runtime check passed")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as config:
        folder = Path(config, "custom_components")
        folder.mkdir()
        folder.joinpath("rexlite").symlink_to(ROOT / "custom_components/rexlite")
        Path(config, "another-hub").mkdir()
        sys.path.insert(0, config)
        asyncio.run(main(config))
