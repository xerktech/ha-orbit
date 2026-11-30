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
        """Distrust cached state after a session gap.

        ``last_motion`` is dropped too: the door may have been moved and
        stopped while we weren't listening, so "reverse the last direction"
        would be a guess. From STOPPED the cover then refuses until it sees
        the door move again.
        """
        self._synced = False
        for device in self._devices.values():
            device.last_motion = None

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
            previous = self._devices.get(device.device_id)
            if previous is not None and device.last_motion is None:
                device.last_motion = previous.last_motion
            devices[device.device_id] = device
        self._devices = devices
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

    def _notify(self, device: OrbitDevice) -> None:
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

    def press_would_move(self, device_id: str) -> DoorState | None:
        """Predict the motion one button press starts, or None if unknowable.

        Observed: CLOSED -> OPENING, OPEN -> CLOSING, a moving door stops, and
        from STOPPED the door reverses its last direction of travel.
        """
        device = self._devices.get(device_id)
        if device is None:
            return None
        state = device.door_state
        if state is DoorState.CLOSED:
            return DoorState.OPENING
        if state is DoorState.OPEN:
            return DoorState.CLOSING
        if state is DoorState.STOPPED:
            if device.last_motion is DoorState.OPENING:
                return DoorState.CLOSING
            if device.last_motion is DoorState.CLOSING:
                return DoorState.OPENING
        return None

    async def _async_move(self, device_id: str, target: DoorState) -> None:
        await self._async_fresh_state()
        device = self._devices.get(device_id)
        state = device.door_state if device else DoorState.UNKNOWN
        done = (
            (DoorState.OPEN, DoorState.OPENING)
            if target is DoorState.OPENING
            else (DoorState.CLOSED, DoorState.CLOSING)
        )
        if state in done:
            return
        if self.press_would_move(device_id) is target:
            await self.async_press_button(device_id)
            return
        # A press would stop or reverse the door the wrong way. Never guess
        # with a garage door: the caller can stop it first and retry.
        raise OrbitCommandError(
            f"a button press would not {'open' if target is DoorState.OPENING else 'close'}"
            f" the door from its current state ({state.value})"
        )

    async def async_open_door(self, device_id: str) -> None:
        """Open the door; no-op if already open/opening."""
        await self._async_move(device_id, DoorState.OPENING)

    async def async_close_door(self, device_id: str) -> None:
        """Close the door; no-op if already closed/closing."""
        await self._async_move(device_id, DoorState.CLOSING)

    async def async_stop_door(self, device_id: str) -> None:
        """Stop a moving door; no-op otherwise."""
        await self._async_fresh_state()
        device = self._devices.get(device_id)
        if device and device.door_state in (DoorState.OPENING, DoorState.CLOSING):
            await self.async_press_button(device_id)

    async def async_set_light(self, device_id: str, on: bool) -> None:
        """Turn the opener light on/off (state is not reported by the hub)."""
        await self.async_send_ctrl(
            device_id, const.CTRL_LIGHT_ON if on else const.CTRL_LIGHT_OFF
        )
