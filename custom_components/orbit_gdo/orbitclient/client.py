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

#: What one toggle press can lead to from each state (observed on hardware),
#: including a moving door reaching its end just before the press lands.
_PRESS_RESULTS: dict[DoorState, frozenset[DoorState]] = {
    DoorState.CLOSED: frozenset({DoorState.OPENING}),
    DoorState.OPEN: frozenset({DoorState.CLOSING}),
    DoorState.OPENING: frozenset({DoorState.STOPPED, DoorState.CLOSING}),
    DoorState.CLOSING: frozenset({DoorState.STOPPED, DoorState.OPENING}),
    DoorState.STOPPED: frozenset({DoorState.OPENING, DoorState.CLOSING}),
}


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
        #: Held for each press until the hub reports its result, so nothing ever
        #: decides on state that a press still in flight is about to change.
        self._press_lock = asyncio.Lock()
        #: Bumped by every open/close/stop; a door command whose generation is
        #: no longer current stops pressing (the newest request wins).
        self._command_gen = 0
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
        """Distrust cached state after a session gap: resync before a press.

        The direction of travel is forgotten too: the door may have moved
        while we weren't listening, so which way a press goes is unknown.
        """
        self._synced = False
        for device in self._devices.values():
            device.last_motion = None
            # Entities derive their arrows from the direction: re-render now.
            self._notify(device)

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
            # A device list carries no direction of travel; keep what pushes
            # showed (cleared by _mark_stale when there was a gap).
            previous = self._devices.get(device.device_id)
            if previous is not None and device.last_motion is None:
                device.last_motion = previous.last_motion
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

    async def _async_wait_for_result(self, device_id: str, pressed: DoorState) -> None:
        """Wait for the hub to report the result of a press made in ``pressed``.

        Only a state a press can lead to counts. A moving door may reach its
        end on its own just before the press lands (OPENING -> OPEN, and the
        press then starts it CLOSING), so that end state is passed over rather
        than mistaken for the press's result.
        """
        expected = _PRESS_RESULTS[pressed]
        try:
            async with asyncio.timeout(const.PRESS_RESPONSE_TIMEOUT):
                while self._door_state(device_id) not in expected:
                    await self._changed.wait()
        except TimeoutError as err:
            # The press may have acted unseen: never decide on this cache again.
            self._mark_stale()
            raise OrbitCommandError(
                f"the door did not respond to a button press (was {pressed.value})"
            ) from err

    async def _async_drive(
        self, device_id: str, done: tuple[DoorState, ...], what: str
    ) -> None:
        """Press the toggle until the door state is in ``done``.

        The hub has one toggle: CLOSED/OPEN start the door, a moving door
        stops, and a stopped door reverses its last direction. So reaching a
        target can take up to three presses (start, stop, reverse - one of
        them briefly moving the door the wrong way, as the wall button would).
        Every press is decided on fresh state under ``_press_lock`` and its
        result is observed before anything else presses. A newer open, close
        or stop supersedes this one between presses; it then returns quietly.
        """
        self._command_gen += 1
        gen = self._command_gen
        for _ in range(const.MAX_PRESSES_PER_MOVE):
            async with self._press_lock:
                # Every iteration: a press that timed out (ours or a command
                # ahead of us in the lock) leaves the cache stale.
                await self._async_fresh_state()
                if gen != self._command_gen:
                    _LOGGER.debug("Door %s superseded by a newer command", what)
                    return
                state = self._door_state(device_id)
                if state is DoorState.STOPPED and state not in done:
                    # The hub can miss a press that lands right after a stop.
                    await asyncio.sleep(const.PRESS_SETTLE)
                    if gen != self._command_gen:
                        return
                    state = self._door_state(device_id)
                if state in done:
                    return
                if state is DoorState.UNKNOWN:
                    raise OrbitCommandError("the door's position is unknown")
                await self.async_press_button(device_id)
                await self._async_wait_for_result(device_id, state)
        if gen == self._command_gen and self._door_state(device_id) not in done:
            raise OrbitCommandError(
                f"could not {what} the door in {const.MAX_PRESSES_PER_MOVE} presses"
            )

    def press_direction(self, device_id: str) -> DoorState | None:
        """Which way one press starts a STOPPED door, or None if unknown.

        A stopped door reverses its last direction of travel.
        """
        device = self._devices.get(device_id)
        if device is None or device.door_state is not DoorState.STOPPED:
            return None
        return {
            DoorState.OPENING: DoorState.CLOSING,
            DoorState.CLOSING: DoorState.OPENING,
        }.get(device.last_motion)

    def cover_position(self, device_id: str) -> int | None:
        """The position the cover entity reports, chosen to grey its arrows.

        The hub reports no real position, only closed/open/moving/stopped.
        Home Assistant greys "open" at position 100 and "close" at 0 (it needs
        a number: newer frontends treat a missing position as "not fully
        open"). A stopped door reverses its last direction on the next press,
        so the other arrow would first drive it the wrong way and is greyed:
          - next press closes it: 100 - "open" greyed;
          - next press opens it: 0 - "close" greyed;
          - direction unknown (after a restart or a gap): 50 - both enabled,
            and open/close move it there with several presses.
        The cover's state stays "open" throughout; the Position sensor is the
        truthful one. Moving or unknown: no position.
        """
        state = self._door_state(device_id)
        if state is DoorState.STOPPED:
            return {DoorState.CLOSING: 100, DoorState.OPENING: 0}.get(
                self.press_direction(device_id), 50
            )
        return {DoorState.CLOSED: 0, DoorState.OPEN: 100}.get(state)

    async def async_toggle_door(self, device_id: str) -> None:
        """Press once, like the wall button; supersedes any open/close/stop."""
        self._command_gen += 1
        gen = self._command_gen
        async with self._press_lock:
            await self._async_fresh_state()
            if gen != self._command_gen:
                return
            state = self._door_state(device_id)
            if state is DoorState.STOPPED:
                # The hub can miss a press that lands right after a stop.
                await asyncio.sleep(const.PRESS_SETTLE)
                if gen != self._command_gen:
                    return
                state = self._door_state(device_id)
            if state is DoorState.UNKNOWN:
                raise OrbitCommandError("the door's position is unknown")
            await self.async_press_button(device_id)
            await self._async_wait_for_result(device_id, state)

    async def async_open_door(self, device_id: str) -> None:
        """Open the door; no-op if already open/opening."""
        await self._async_drive(device_id, (DoorState.OPEN, DoorState.OPENING), "open")

    async def async_close_door(self, device_id: str) -> None:
        """Close the door; no-op if already closed/closing."""
        await self._async_drive(
            device_id, (DoorState.CLOSED, DoorState.CLOSING), "close"
        )

    async def async_stop_door(self, device_id: str) -> None:
        """Stop a moving door; no-op if it isn't moving.

        Supersedes any open/close in progress or queued, then waits for a press
        still in flight to be reported before deciding whether to press.
        """
        await self._async_drive(
            device_id, (DoorState.STOPPED, DoorState.OPEN, DoorState.CLOSED), "stop"
        )

    async def async_set_light(self, device_id: str, on: bool) -> None:
        """Turn the opener light on/off (state is not reported by the hub)."""
        await self.async_send_ctrl(
            device_id, const.CTRL_LIGHT_ON if on else const.CTRL_LIGHT_OFF
        )
