"""攝影機設定 in Home Assistant backups: the settings only, never recordings.

Frigate runs in its own container, so its configuration file is not part of a
Home Assistant backup. Right before HA writes one (``async_pre_backup`` in
backup.py) the hub copies the camera part of Frigate's configuration (its
cameras, their go2rtc restreams and Frigate's camera groups) into its private
storage (``.storage/rexlite.camera_backup``), so the backup carries it; once
the backup is written the copy is removed (``async_post_backup``).

A copy found when HA starts came back with a restored backup (or with a backup
that was cut off). The hub then waits for Frigate and writes the copy back as
one ``restore`` camera job (frigate_bridge ``start_restore``): the backup's
cameras replace Frigate's own and Frigate restarts once. A hub that takes over
from another (換機還原) records the old hub's cameras without being set up
again, and license plate cameras report to it.

Recordings, snapshots and Frigate's event database are not part of a backup.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

_LOGGER = logging.getLogger(__name__)

DATA_KEY = "rexlite_camera_backup"
EXPORT_KEY = "rexlite.camera_backup"
STATE_KEY = "rexlite.camera_restore"
# The backup format this version writes and reads (frigate_bridge).
BACKUP_VERSION = 1
# A backup waits this long for Frigate's settings, then goes without them.
EXPORT_SECONDS = 20
# While Frigate is not up yet (a hub still being installed) the copy waits.
WAIT_SECONDS = 60
# Between failed attempts, and how many before the copy is given up.
RETRY_SECONDS = 120
MAX_ATTEMPTS = 3


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _error(err: BaseException, fallback: str) -> dict:
    return {
        "code": str(getattr(err, "code", "") or "camera_backup_failed"),
        "message": str(getattr(err, "message", "") or fallback),
    }


class CameraBackup:
    """Puts 攝影機設定 into backups and back into Frigate after a restore."""

    def __init__(
        self,
        *,
        bridge: Any,
        export_store: Any,
        state_store: Any,
        create_task: Callable,
        sleep: Callable[[float], Any] = asyncio.sleep,
        new_id: Callable[[], str] = lambda: str(uuid.uuid4()),
    ) -> None:
        self.bridge = bridge
        self.export_store = export_store
        self.state_store = state_store
        self.create_task = create_task
        self.sleep = sleep
        self.new_id = new_id
        self.state: dict[str, Any] = {}
        self.loaded = False
        self.task: Any = None

    async def load(self) -> None:
        if self.loaded:
            return
        stored = await self.state_store.async_load() or {}
        self.state = {
            key: stored.get(key) if isinstance(stored.get(key), dict) else None
            for key in ("pending", "restore", "lastExport")
        }
        # Frigate answered here once: from then on a backup without it is missed.
        self.state["frigateSeen"] = stored.get("frigateSeen") is True
        self.loaded = True

    async def _save(self) -> None:
        try:
            await self.state_store.async_save(self.state)
        except Exception:  # noqa: BLE001 - the next change saves again
            _LOGGER.warning("Camera backup state could not be saved", exc_info=True)

    async def _restore_state(self, **fields: Any) -> None:
        self.state["restore"] = {**(self.state.get("restore") or {}), **fields}
        await self._save()

    # Backups -----------------------------------------------------------------

    async def export(self) -> None:
        """Copy 攝影機設定 into the backup being made; never raises.

        A restored copy not written back yet goes in as it is: Frigate does
        not have those cameras yet, and the backup must not lose them.
        """

        try:
            await self.load()
            saved, error = self.state.get("pending"), None
            if saved is None:
                try:
                    saved = await asyncio.wait_for(
                        self.bridge.camera_backup(), EXPORT_SECONDS
                    )
                except TimeoutError as err:
                    error = _error(err, "Frigate 沒有回應")
                except Exception as err:  # noqa: BLE001 - backups go on without it
                    error = _error(err, "無法讀取 Frigate 設定")
                else:
                    self.state["frigateSeen"] = True
                    saved = saved and {**saved, "savedAt": _now()}
                if error and self._never_had_frigate(error):
                    # A hub without Frigate has no camera settings to keep.
                    error = None
            if saved:
                await self.export_store.async_save(saved)
            else:
                await self.export_store.async_remove()
            self.state["lastExport"] = {
                "at": _now(),
                "ok": error is None,
                "cameras": len(saved.get("cameras") or {}) if saved else 0,
                "error": error,
            }
            await self._save()
        except Exception:  # noqa: BLE001 - a backup never fails for this
            _LOGGER.warning("Camera settings not added to the backup", exc_info=True)

    def _never_had_frigate(self, error: dict) -> bool:
        """Frigate is not found and never was: not a missed backup."""

        return (
            error.get("code") == "frigate_unreachable"
            and not self.state.get("frigateSeen")
            and not getattr(self.bridge, "version", "")
        )

    async def discard(self) -> None:
        """The backup is written: its copy goes (one left behind means a restore)."""

        try:
            await self.export_store.async_remove()
        except Exception:  # noqa: BLE001 - never fail a finished backup
            _LOGGER.warning("Camera backup copy could not be removed", exc_info=True)

    # Restores ----------------------------------------------------------------

    async def resume(self) -> None:
        """When HA has started: write back a copy a restored backup brought."""

        try:
            await self.load()
            saved = await self.export_store.async_load()
            if isinstance(saved, dict) and saved.get("cameras"):
                self.state["pending"] = saved
                self.state["restore"] = {
                    "state": "waiting",
                    "at": _now(),
                    "savedAt": saved.get("savedAt"),
                    "frigate": saved.get("frigate"),
                    "cameras": len(saved["cameras"]),
                    "attempts": 0,
                    "jobId": None,
                    "startedAt": None,
                    "finishedAt": None,
                    "result": None,
                    "error": None,
                }
                await self._save()
            if saved is not None:
                await self.export_store.async_remove()
            restore = self.state.get("restore") or {}
            if self.state.get("pending") and restore.get("state") == "running":
                # HA restarted mid-job; the job is retried.
                await self._restore_state(state="waiting")
            if self.state.get("pending"):
                self.task = self.create_task(
                    self._write_back(), "REXLiTE camera settings restore"
                )
        except Exception:  # noqa: BLE001 - never break HA's start
            _LOGGER.exception("Restored camera settings could not be resumed")

    async def _write_back(self) -> None:
        try:
            await self._write_back_loop()
        except Exception as err:  # noqa: BLE001 - the state must not hang
            _LOGGER.exception("Restored camera settings could not be written back")
            await self._give_up(_error(err, "攝影機設定還原失敗"))

    async def _write_back_loop(self) -> None:
        while saved := self.state.get("pending"):
            version = saved.get("version")
            if not isinstance(version, int) or version > BACKUP_VERSION:
                await self._give_up(
                    {
                        "code": "camera_backup_unsupported",
                        "message": "備份的攝影機設定格式較新，請更新 REXLiTE AI",
                    }
                )
                return
            try:
                await self.bridge.api()
            except Exception as err:  # noqa: BLE001 - Frigate may come up later
                await self._restore_state(
                    state="waiting", error=_error(err, "找不到主機上的 Frigate")
                )
                await self.sleep(WAIT_SECONDS)
                continue
            job_id = self.new_id()
            try:
                await self.bridge.start_restore(saved, job_id)
            except Exception as err:  # noqa: BLE001 - another camera job runs
                if getattr(err, "code", None) != "frigate_busy":
                    await self._failed(_error(err, "攝影機設定還原失敗"))
                    continue
                await self.sleep(WAIT_SECONDS)
                continue
            await self._restore_state(
                state="running", jobId=job_id, startedAt=_now(), error=None
            )
            task = self.bridge.active
            if task is not None:
                with contextlib.suppress(Exception):
                    await task
            job = self.bridge.jobs.get(job_id) or {}
            if job.get("state") == "completed":
                self.state["pending"] = None
                await self._restore_state(
                    state="done",
                    finishedAt=_now(),
                    result=job.get("result"),
                    error=None,
                )
                return
            await self._failed(
                job.get("error")
                or {"code": "frigate_failed", "message": "攝影機設定還原失敗"}
            )

    async def _failed(self, error: dict) -> None:
        attempts = int((self.state.get("restore") or {}).get("attempts") or 0) + 1
        if attempts >= MAX_ATTEMPTS:
            await self._give_up(error, attempts)
            return
        await self._restore_state(
            state="waiting", attempts=attempts, finishedAt=_now(), error=error
        )
        await self.sleep(RETRY_SECONDS)

    async def _give_up(self, error: dict, attempts: int | None = None) -> None:
        """Frigate keeps what it has; restoring the backup again tries anew."""

        self.state["pending"] = None
        fields: dict[str, Any] = {"state": "failed", "finishedAt": _now()}
        if attempts is not None:
            fields["attempts"] = attempts
        await self._restore_state(**fields, error=error)

    # Status --------------------------------------------------------------------

    async def snapshot(self) -> dict:
        """``rexlite/backup/extras``: what backups keep besides HA's own files."""

        await self.load()
        restore = self.state.get("restore")
        return {
            "version": BACKUP_VERSION,
            "cameras": {
                "lastExport": self.state.get("lastExport"),
                "restore": (
                    {
                        key: restore.get(key)
                        for key in (
                            "state",
                            "at",
                            "savedAt",
                            "cameras",
                            "attempts",
                            "startedAt",
                            "finishedAt",
                            "result",
                            "error",
                        )
                    }
                    if restore
                    else None
                ),
            },
        }


async def async_export_cameras(hass: Any) -> None:
    """``async_pre_backup``: 攝影機設定 into the backup; never raises."""

    if keeper := hass.data.get(DATA_KEY):
        await keeper.export()


async def async_discard_camera_export(hass: Any) -> None:
    """``async_post_backup``: the copy made for the backup goes; never raises."""

    if keeper := hass.data.get(DATA_KEY):
        await keeper.discard()


def register_camera_backup(hass: Any, bridge: Any) -> CameraBackup:
    """Once per HA instance: the keeper, its status command, the resume."""

    import voluptuous as vol
    from homeassistant.components import websocket_api
    from homeassistant.helpers.start import async_at_started
    from homeassistant.helpers.storage import Store

    if DATA_KEY in hass.data:
        return hass.data[DATA_KEY]
    keeper = hass.data[DATA_KEY] = CameraBackup(
        bridge=bridge,
        export_store=Store(hass, 1, EXPORT_KEY, private=True),
        state_store=Store(hass, 1, STATE_KEY, private=True),
        create_task=lambda coro, name: hass.async_create_background_task(coro, name),
    )

    @websocket_api.websocket_command({vol.Required("type"): "rexlite/backup/extras"})
    @websocket_api.require_admin
    @websocket_api.async_response
    async def extras(hass: Any, connection: Any, msg: dict) -> None:
        try:
            result = await keeper.snapshot()
        except Exception:  # noqa: BLE001 - never break the admin websocket
            connection.send_error(
                msg["id"], "backup_extras_failed", "無法讀取攝影機設定備份狀態"
            )
        else:
            connection.send_result(msg["id"], result)

    websocket_api.async_register_command(hass, extras)

    async def resume(_hass: Any) -> None:
        await keeper.resume()

    async_at_started(hass, resume)
    return keeper
