"""Real HA storage, WebSocket and start-up checks for 攝影機設定 in backups.

One hub copies its cameras for a backup; the copy goes with the backup's
``.storage`` to a second hub (as HA's restore copies the configuration
folder), which writes the cameras back into its own Frigate once HA started.
"""

import asyncio
import json
import logging
import os
import shutil
import sys
import tempfile
import types
from pathlib import Path
from unittest.mock import AsyncMock

from homeassistant.auth.models import User
from homeassistant.components.websocket_api.connection import ActiveConnection
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, __version__
from homeassistant.core import HomeAssistant

sys.path.insert(0, str(Path(__file__).parent))
import test_camera_backup as t  # noqa: E402 - the scripted Frigate and go2rtc

cb = t.cb
ADMIN = User(name="Admin", perm_lookup=None, is_owner=True)
EXPORT = Path(".storage") / cb.EXPORT_KEY


async def start_hass(directory: str, frigate: t.RawFrigate):
    hass = HomeAssistant(directory)
    hass.auth = types.SimpleNamespace(async_get_user=AsyncMock(return_value=ADMIN))
    bridge = t.base.bridge(frigate)
    keeper = cb.register_camera_backup(hass, bridge)
    assert cb.register_camera_backup(hass, bridge) is keeper
    return hass, keeper


async def websocket_extras(hass) -> dict:
    responses = asyncio.Queue()

    def send(message):
        responses.put_nowait(
            json.loads(message) if isinstance(message, bytes | str) else message
        )

    options = (
        {"remote": None}
        if "remote" in ActiveConnection.__init__.__code__.co_varnames
        else {}
    )
    connection = ActiveConnection(
        logging.getLogger(__name__),
        hass,
        send,
        ADMIN,
        types.SimpleNamespace(id="test"),
        **options,
    )
    connection.async_handle({"id": 1, "type": "rexlite/backup/extras"})
    result = await asyncio.wait_for(responses.get(), 5)
    assert result["success"], result
    return result["result"]


async def main() -> None:
    with tempfile.TemporaryDirectory() as old, tempfile.TemporaryDirectory() as new:
        # The old hub: one camera, its restreams and a camera group.
        old_frigate = t.RawFrigate(groups=t.GROUPS)
        hass, _keeper = await start_hass(old, old_frigate)
        await cb.async_export_cameras(hass)
        copy_path = Path(old) / EXPORT
        stored = json.loads(copy_path.read_text())
        assert stored["key"] == cb.EXPORT_KEY, stored
        assert list(stored["data"]["cameras"]) == [t.CAMERA], stored
        assert stored["data"]["streams"] == t.STREAMS, "passwords kept"
        # Private storage: only HA's own user reads camera passwords.
        assert os.stat(copy_path).st_mode & 0o077 == 0, oct(os.stat(copy_path).st_mode)
        (Path(new) / ".storage").mkdir()
        shutil.copy(copy_path, Path(new) / EXPORT)  # what the backup carries
        await cb.async_discard_camera_export(hass)
        assert not copy_path.exists(), "the copy stays only inside the backup"
        extras = await websocket_extras(hass)
        assert extras["cameras"]["lastExport"]["ok"], extras
        assert extras["cameras"]["lastExport"]["cameras"] == 1, extras
        assert extras["cameras"]["restore"] is None, extras
        await hass.async_stop(force=True)

        # The new hub after 換機還原: Frigate's sample camera only.
        new_frigate = t.new_hub()
        hass, keeper = await start_hass(new, new_frigate)
        assert keeper.task is None, "nothing happens before HA has started"
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        for _ in range(100):
            if keeper.task is not None:
                break
            await asyncio.sleep(0.01)
        await asyncio.wait_for(keeper.task, 10)
        assert new_frigate.config["cameras"] == stored["data"]["cameras"]
        assert new_frigate.config["go2rtc"]["streams"] == t.STREAMS
        assert new_frigate.config["camera_groups"] == t.GROUPS
        assert new_frigate.restarts == 1
        assert not (Path(new) / EXPORT).exists()
        extras = await websocket_extras(hass)
        restored = extras["cameras"]["restore"]
        assert restored["state"] == "done", restored
        assert restored["cameras"] == 1 and restored["result"]["added"] == 1, restored
        state = json.loads((Path(new) / ".storage" / cb.STATE_KEY).read_text())
        assert state["data"]["pending"] is None, state
        await hass.async_stop(force=True)
    print(f"camera backup runtime check passed on Home Assistant {__version__}")


if __name__ == "__main__":
    asyncio.run(main())
