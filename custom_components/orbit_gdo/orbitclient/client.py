"""Async client for the Skylink Orbit Home cloud (REST login + MQTT)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Callable
from typing import Any

import aiohttp

from . import const
from .exceptions import (
    OrbitAuthError,
    OrbitCannotConnect,
    OrbitCommandError,
    OrbitError,
    OrbitTimeout,
)
from .models import DoorState, OrbitAccount, OrbitDevice
from .transport import MqttTransport, build_default_transport

_LOGGER = logging.getLogger(__name__)

#: Called (on the event loop) with the merged device after every state push.
DeviceCallback = Callable[[OrbitDevice], None]


def sign(timestamp: str, cmd: str, req_data: str) -> str:
    """REQ-SIGNATURE as computed by the app: md5(ts+cmd+data+secret), "+"-joined."""
    raw = f"{timestamp}+{cmd}+{req_data}+{const.API_SIGN_SECRET}"
    return hashlib.md5(raw.encode()).hexdigest()  # noqa: S324 - vendor protocol


def parse_api_body(text: str) -> dict[str, Any]:
    """Parse a REST body. The server emits the invalid literal ``"result":00``."""
    text = text.strip().replace('"result":00', '"result":0')
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    return data


class OrbitClient:
    """Talks to the Orbit cloud on behalf of the Home Assistant integration.

    Usage: :meth:`async_connect` (login + MQTT), then :meth:`async_get_devices`
    and the command helpers. State pushes are delivered to ``on_update``.
    Never imports Home Assistant, so it can be tested standalone.
    """

    def __init__(
        self,
        email: str,
        password: str,
        *,
        session: aiohttp.ClientSession,
        timeout: float = const.DEFAULT_TIMEOUT,
        transport_factory: Callable[[], MqttTransport] | None = None,
    ) -> None:
        self._email = email.strip()
        self._password = password
        self._session = session
        self._timeout = timeout
        self._transport_factory = transport_factory or build_default_transport

        self.account: OrbitAccount | None = None
        self._transport: MqttTransport | None = None
        self._devices: dict[str, OrbitDevice] = {}
        self._pending_get: asyncio.Future[list[dict[str, Any]]] | None = None
        self._get_lock = asyncio.Lock()
        self._connect_lock = asyncio.Lock()
        #: Strong refs to fire-and-forget resyncs so they aren't GC'd mid-flight.
        self._tasks: set[asyncio.Task[None]] = set()
        #: False after any (re)connect until a full device list has arrived:
        #: pushes may have been missed meanwhile, so door state is suspect.
        self._synced = False
        #: Replaced (after being set) on every device update; door moves wait on it.
        self._changed = asyncio.Event()
        #: One door move at a time: a move is several presses watched in sequence.
        self._move_lock = asyncio.Lock()
        self._move_task: asyncio.Task[Any] | None = None
        self.on_update: DeviceCallback | None = None

    # ---- Properties -------------------------------------------------------

    @property
    def acc_no(self) -> str | None:
        return self.account.acc_no if self.account else None

    @property
    def devices(self) -> dict[str, OrbitDevice]:
        return self._devices

    @property
    def is_connected(self) -> bool:
        return self._transport is not None and self._transport.is_connected

    # ---- REST -------------------------------------------------------------

    async def async_login(self) -> OrbitAccount:
        """Validate credentials via REST and return the account number."""
        data = await self._api(
            const.CMD_LOGIN,
            self._email,
            {
                "username": self._email,
                "password": self._password,
                "app_sys": "gcm",
                "app_brand": "00",
                "pn_token": "",
            },
        )
        result = data.get("result")
        if result != const.RESULT_OK:
            message = data.get("message") or "login failed"
            if result == const.RESULT_BAD_SIGNATURE:
                raise OrbitCannotConnect(f"API rejected request signature: {message}")
            raise OrbitAuthError(f"{message} (result={result})")
        acc_no = data.get("acc_no")
        if not acc_no:
            raise OrbitError("login succeeded but returned no account number")
        self.account = OrbitAccount(
            acc_no=str(acc_no), alias_name=data.get("alias_name")
        )
        _LOGGER.debug("Orbit login OK (acc_no=%s)", acc_no)
        return self.account

    async def _api(
        self, cmd: str, req_data: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        ts = str(int(time.time()) * 1000)
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
            "REQ-TIMESTAMP": ts,
            "REQ-CMD": cmd,
            "REQ-DATA": req_data,
            "REQ-SIGNATURE": sign(ts, cmd, req_data),
        }
        try:
            async with self._session.post(
                const.API_URL,
                params={"cmd": cmd},
                data=json.dumps(body),
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=self._timeout),
            ) as resp:
                if resp.status >= 400:
                    raise OrbitCannotConnect(f"API HTTP {resp.status} for {cmd}")
                text = await resp.text()
        except TimeoutError as err:
            raise OrbitTimeout(f"timeout calling {cmd}") from err
        except aiohttp.ClientError as err:
            raise OrbitCannotConnect(f"connection error calling {cmd}: {err}") from err
        try:
            return parse_api_body(text)
        except ValueError as err:
            raise OrbitCannotConnect(
                f"unparseable response to {cmd}: {text[:200]!r}"
            ) from err

    # ---- MQTT lifecycle ---------------------------------------------------

    def _topic(self, template: str) -> str:
        assert self.acc_no is not None
        return template.format(acc_no=self.acc_no)

    async def async_connect(self) -> None:
        """Log in (if needed) and open the MQTT session.

        A session that has dropped is replaced with a fresh one rather than
        waiting on paho's background reconnect: paho gives up for good when the
        broker refuses the credentials, and a fresh connect surfaces that as
        :class:`OrbitAuthError` (so Home Assistant can start reauth).
        """
        async with self._connect_lock:
            if self.account is None:
                await self.async_login()
            if self._transport is not None:
                if self._transport.is_connected:
                    return
                await self._close_transport()
            self._mark_stale()
            transport = self._transport_factory()
            await transport.async_connect(
                username=self.acc_no,
                password=self._password,
                topics=[
                    self._topic(const.TOPIC_GET_RESULT),
                    self._topic(const.TOPIC_UPDATE_RESULT),
                ],
                on_message=self._handle_message,
                on_connect=self._handle_connect,
            )
            self._transport = transport

    async def async_disconnect(self) -> None:
        for task in self._tasks:
            task.cancel()
        await self._close_transport()

    async def _close_transport(self) -> None:
        transport, self._transport = self._transport, None
        if transport is not None:
            await transport.async_disconnect()

    def _spawn_refresh(self) -> None:
        task = asyncio.get_running_loop().create_task(self._safe_refresh())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _mark_stale(self) -> None:
        """Distrust cached state after a session gap: resync before a press."""
        self._synced = False

    def _handle_connect(self) -> None:
        # After a (paho background) reconnect, resync so no push is missed.
        if self._devices:
            self._mark_stale()
            self._spawn_refresh()

    async def _safe_refresh(self) -> None:
        try:
            devices = await self.async_get_devices()
        except OrbitError as err:
            _LOGGER.debug("Background resync failed: %s", err)
            return
        for device in list(devices.values()):
            self._notify(device)

    # ---- Inbound ------------------------------------------------------------

    def _handle_message(self, topic: str, payload: bytes) -> None:
        try:
            message = json.loads(payload)
        except (ValueError, TypeError):
            _LOGGER.debug("Ignoring non-JSON MQTT payload on %s", topic)
            return
        if not isinstance(message, dict):
            return
        data = message.get("data")

        if topic == self._topic(const.TOPIC_GET_RESULT):
            hubs = (
                [d for d in data if isinstance(d, dict)]
                if isinstance(data, list)
                else []
            )
            fut = self._pending_get
            if fut is not None and not fut.done():
                fut.set_result(hubs)
            else:
                self._replace_devices(hubs, notify=True)
        elif topic == self._topic(const.TOPIC_UPDATE_RESULT) and isinstance(data, dict):
            self._apply_update(data)

    def _replace_devices(self, hubs: list[dict[str, Any]], *, notify: bool) -> None:
        devices: dict[str, OrbitDevice] = {}
        for hub in hubs:
            try:
                device = OrbitDevice.from_dict(hub)
            except (KeyError, TypeError, ValueError) as err:
                _LOGGER.warning("Skipping unparseable Orbit hub: %s", err)
                continue
            devices[device.device_id] = device
        self._devices = devices
        self._wake_waiters()
        if notify:
            for device in devices.values():
                self._notify(device)

    def _apply_update(self, data: dict[str, Any]) -> None:
        hub_id = data.get("hub_id")
        existing = self._devices.get(str(hub_id)) if hub_id else None
        if existing is None:
            _LOGGER.debug("Push for unknown hub %s; requesting full list", hub_id)
            self._spawn_refresh()
            return
        updated = existing.merged_with(data)
        self._devices[updated.device_id] = updated
        self._notify(updated)

    def _wake_waiters(self) -> None:
        changed, self._changed = self._changed, asyncio.Event()
        changed.set()

    def _notify(self, device: OrbitDevice) -> None:
        self._wake_waiters()
        if self.on_update is not None:
            self.on_update(device)

    # ---- Requests -----------------------------------------------------------

    async def async_get_devices(self) -> dict[str, OrbitDevice]:
        """Request and return the full device list."""
        await self.async_connect()
        async with self._get_lock:
            loop = asyncio.get_running_loop()
            self._pending_get = loop.create_future()
            try:
                await self._publish(self._topic(const.TOPIC_GET), "{}")
                async with asyncio.timeout(self._timeout):
                    hubs = await self._pending_get
            except TimeoutError as err:
                raise OrbitTimeout("no device list received from Orbit cloud") from err
            finally:
                self._pending_get = None
        self._replace_devices(hubs, notify=False)
        self._synced = True
        return self._devices

    async def _async_fresh_state(self) -> None:
        """Make sure door state is current before deciding on a press."""
        await self.async_connect()
        if not self._synced:
            await self.async_get_devices()

    async def async_send_ctrl(self, device_id: str, cmd: int) -> None:
        """Publish a raw ``ctrlgdo`` command for a hub."""
        await self.async_connect()
        payload = {
            "data": {
                "hub_id": device_id,
                "desired": {
                    "mdev": {
                        "ctrlgdo": {"cmd": cmd, "ts": str(int(time.time() * 1000))}
                    }
                },
            }
        }
        await self._publish(
            self._topic(const.TOPIC_DESIRE), json.dumps(payload, separators=(",", ":"))
        )

    async def _publish(self, topic: str, payload: str) -> None:
        assert self._transport is not None
        await self._transport.async_publish(topic, payload)

    # ---- High-level commands -------------------------------------------------

    async def async_press_button(self, device_id: str) -> None:
        """Equivalent to pressing the wall button (toggle)."""
        await self.async_send_ctrl(device_id, const.CTRL_PRESS)

    def _door_state(self, device_id: str) -> DoorState:
        device = self._devices.get(device_id)
        return device.door_state if device else DoorState.UNKNOWN

    async def _async_wait_for_change(self, device_id: str, old: DoorState) -> DoorState:
        """Wait for the hub to report a door state other than ``old``."""
        try:
            async with asyncio.timeout(const.PRESS_RESPONSE_TIMEOUT):
                while (state := self._door_state(device_id)) is old:
                    await self._changed.wait()
        except TimeoutError as err:
            raise OrbitCommandError(
                f"the door did not respond to a button press (still {old.value})"
            ) from err
        return state

    async def _async_move(self, device_id: str, target: DoorState) -> None:
        """Press the toggle until the door travels toward ``target``.

        The hub has one toggle: CLOSED/OPEN start the door, a moving door
        stops, and a stopped door reverses its last direction. So a door
        stopped part-way, or moving the wrong way, can need up to three
        presses (one of which briefly moves it the wrong way, exactly as the
        wall button would). Each press waits for the hub to report the result,
        so no press is ever made on a guess.
        """
        done = (
            (DoorState.OPEN, DoorState.OPENING)
            if target is DoorState.OPENING
            else (DoorState.CLOSED, DoorState.CLOSING)
        )
        async with self._move_lock:
            self._move_task = asyncio.current_task()
            try:
                await self._async_press_toward(device_id, done, target)
            finally:
                self._move_task = None

    async def _async_press_toward(
        self, device_id: str, done: tuple[DoorState, ...], target: DoorState
    ) -> None:
        await self._async_fresh_state()
        for _ in range(const.MAX_PRESSES_PER_MOVE):
            state = self._door_state(device_id)
            if state in done:
                return
            if state is DoorState.UNKNOWN:
                raise OrbitCommandError("the door's position is unknown")
            if state is DoorState.STOPPED:
                # The hub can miss a press that lands right after a stop.
                await asyncio.sleep(const.PRESS_SETTLE)
            await self.async_press_button(device_id)
            await self._async_wait_for_change(device_id, state)
        if self._door_state(device_id) not in done:
            raise OrbitCommandError(
                f"the door did not start {target.value} after "
                f"{const.MAX_PRESSES_PER_MOVE} button presses"
            )

    async def async_open_door(self, device_id: str) -> None:
        """Open the door; no-op if already open/opening."""
        await self._async_move(device_id, DoorState.OPENING)

    async def async_close_door(self, device_id: str) -> None:
        """Close the door; no-op if already closed/closing."""
        await self._async_move(device_id, DoorState.CLOSING)

    async def async_stop_door(self, device_id: str) -> None:
        """Stop a moving door; no-op otherwise.

        Cancels an open/close still pressing its way toward a target first,
        so it can't press again after the stop.
        """
        move = self._move_task
        if move is not None and move is not asyncio.current_task():
            move.cancel()
        await self._async_fresh_state()
        device = self._devices.get(device_id)
        if device and device.door_state in (DoorState.OPENING, DoorState.CLOSING):
            await self.async_press_button(device_id)

    async def async_set_light(self, device_id: str, on: bool) -> None:
        """Turn the opener light on/off (state is not reported by the hub)."""
        await self.async_send_ctrl(
            device_id, const.CTRL_LIGHT_ON if on else const.CTRL_LIGHT_OFF
        )
