"""Client tests: REST signing/login via aioresponses, MQTT via a fake transport."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re

import pytest
from aioresponses import aioresponses

from orbitclient import (
    DoorState,
    OrbitAuthError,
    OrbitCannotConnect,
    OrbitClient,
    OrbitCommandError,
    OrbitTimeout,
    const,
)
from orbitclient.client import parse_api_body, sign

API = re.compile(r"^https://iot\.skyhm\.net:8444/skylinkhub_crm/skyhm_api_s\.jsp.*$")
ACC = "8000000001"
HUB = {
    "hub_id": "HUB1",
    "hub_name": "Single Door",
    "type": "GDO",
    "online": True,
    "reported": {"mdev": {"door": 4, "rssi": -60}},
}


class FakeTransport:
    """In-memory broker: records publishes, answers /get with a hub list."""

    def __init__(self, hubs=None, *, answer_get=True):
        self.hubs = hubs if hubs is not None else [HUB]
        self.answer_get = answer_get
        self.published: list[tuple[str, dict]] = []
        self.topics: list[str] = []
        self.username = self.password = None
        self._on_message = None
        self.connected = False

    @property
    def is_connected(self):
        return self.connected

    async def async_connect(
        self, *, username, password, topics, on_message, on_connect
    ):
        self.username, self.password, self.topics = username, password, topics
        self._on_message = on_message
        self.connected = True

    async def async_publish(self, topic, payload):
        self.published.append((topic, json.loads(payload)))
        if topic.endswith("/get") and self.answer_get:
            body = json.dumps({"data": self.hubs}).encode()
            asyncio.get_running_loop().call_soon(
                self._on_message, f"skylink/things/client/{ACC}/get/result", body
            )

    async def async_disconnect(self):
        self.connected = False

    def push(self, data):
        self._on_message(
            f"skylink/things/client/{ACC}/update/result",
            json.dumps({"data": data}).encode(),
        )


class DoorSim(FakeTransport):
    """FakeTransport whose hub behaves like the real opener's single toggle.

    Observed on hardware: CLOSED -> OPENING, OPEN -> CLOSING, a moving door
    stops, and a stopped door reverses its last direction of travel. Each
    press takes effect after ``delay`` and is answered with a state push, as
    the hub does (~1s on hardware).
    """

    CODES = {"opening": 0, "open": 1, "stopped": 2, "closing": 3, "closed": 4}

    def __init__(self, state="closed", last=None, *, responsive=True, delay=0.0):
        super().__init__([{**HUB, "reported": {"mdev": {"door": self.CODES[state]}}}])
        self.state, self.last, self.responsive = state, last, responsive
        self.delay = delay
        self.before_press = None  # hook: e.g. the door reaching its end first

    def _report(self):
        code = self.CODES[self.state]
        self.hubs = [{**HUB, "reported": {"mdev": {"door": code}}}]
        self.push({"hub_id": "HUB1", "reported": {"mdev": {"door": code}}})

    def set(self, state):
        """The door changes on its own (wall button, end of travel)."""
        self.state = state
        if state in ("opening", "closing"):
            self.last = state
        self._report()

    async def async_publish(self, topic, payload):
        await super().async_publish(topic, payload)
        if not topic.endswith("/desire") or not self.responsive:
            return
        if json.loads(payload)["data"]["desired"]["mdev"]["ctrlgdo"]["cmd"] != 0:
            return
        loop = asyncio.get_running_loop()
        if self.delay:
            loop.call_later(self.delay, self._press)
        else:
            loop.call_soon(self._press)

    def _press(self):
        if self.before_press:
            self.before_press()
            self.before_press = None
        if self.state in ("opening", "closing"):
            self.last, self.state = self.state, "stopped"
        elif self.state == "stopped":
            self.state = "closing" if self.last == "opening" else "opening"
        else:
            self.state = "opening" if self.state == "closed" else "closing"
        if self.state != "stopped":
            self.last = self.state
        self._report()


#: Read before the fixture below shrinks it for the simulated hub.
REAL_PRESS_RESPONSE_TIMEOUT = const.PRESS_RESPONSE_TIMEOUT


def test_press_timeout_outlasts_the_pre_close_warning():
    """Real hub: a press that starts the door closing is reported up to ~11.5s
    later (the opener's pre-close warning). A shorter timeout abandons a
    multi-press open halfway and leaves the door closing (seen 2026-11-30)."""
    assert REAL_PRESS_RESPONSE_TIMEOUT >= 20


@pytest.fixture(autouse=True)
def _fast_presses(monkeypatch):
    monkeypatch.setattr(const, "PRESS_SETTLE", 0.01)
    monkeypatch.setattr(const, "PRESS_RESPONSE_TIMEOUT", 0.5)


def _login_ok(m):
    m.post(
        API,
        # Byte-for-byte shape of a real reply, incl. the invalid "result":00.
        body='\n\r\n{"result":00,"message":"Success","acc_no":"'
        + ACC
        + '","alias_name":"Test User"}',
    )


def _client(session, transport):
    return OrbitClient(
        " user@example.com ", "pw", session=session, transport_factory=lambda: transport
    )


# ---- REST -------------------------------------------------------------------


def test_sign_matches_app_algorithm():
    expected = hashlib.md5(
        b"1700000000000+act_login+a@b.c+8uHDSF77ueRmLlKkl67"
    ).hexdigest()
    assert sign("1700000000000", "act_login", "a@b.c") == expected


def test_parse_api_body_fixes_invalid_result_literal():
    assert parse_api_body('\n{"result":00,"x":1}\n') == {"result": 0, "x": 1}


async def test_login_sends_signed_request(session):
    with aioresponses() as m:
        _login_ok(m)
        client = _client(session, FakeTransport())
        account = await client.async_login()
        assert account.acc_no == ACC and account.alias_name == "Test User"

        ((key, calls),) = m.requests.items()
        assert key[1].query["cmd"] == "act_login"
        headers = calls[0].kwargs["headers"]
        body = json.loads(calls[0].kwargs["data"])
        assert body["username"] == "user@example.com"  # stripped
        assert body["app_sys"] == "gcm" and body["app_brand"] == "00"
        assert headers["REQ-CMD"] == "act_login"
        assert headers["REQ-DATA"] == "user@example.com"
        assert headers["REQ-SIGNATURE"] == sign(
            headers["REQ-TIMESTAMP"], "act_login", "user@example.com"
        )


async def test_login_rejected_is_auth_error(session):
    with aioresponses() as m:
        m.post(API, body='{"result":11,"message":"Login Name Does Not Exist"}')
        with pytest.raises(OrbitAuthError, match="Does Not Exist"):
            await _client(session, FakeTransport()).async_login()


async def test_bad_signature_is_connect_error(session):
    with aioresponses() as m:
        m.post(API, body='{"result":25,"message":"Invalid Request Signature"}')
        with pytest.raises(OrbitCannotConnect):
            await _client(session, FakeTransport()).async_login()


async def test_http_error_is_connect_error(session):
    with aioresponses() as m:
        m.post(API, status=502)
        with pytest.raises(OrbitCannotConnect):
            await _client(session, FakeTransport()).async_login()


# ---- MQTT -------------------------------------------------------------------


async def test_connect_and_get_devices(session):
    t = FakeTransport()
    with aioresponses() as m:
        _login_ok(m)
        client = _client(session, t)
        devices = await client.async_get_devices()
    assert t.username == ACC and t.password == "pw"
    assert t.topics == [
        f"skylink/things/client/{ACC}/get/result",
        f"skylink/things/client/{ACC}/update/result",
    ]
    assert t.published == [(f"skylink/things/client/{ACC}/get", {})]
    assert devices["HUB1"].door_state is DoorState.CLOSED


async def test_get_devices_timeout(session):
    t = FakeTransport(answer_get=False)
    with aioresponses() as m:
        _login_ok(m)
        client = OrbitClient(
            "u", "p", session=session, timeout=0.05, transport_factory=lambda: t
        )
        with pytest.raises(OrbitTimeout):
            await client.async_get_devices()


async def _ready(session, t):
    with aioresponses() as m:
        _login_ok(m)
        client = _client(session, t)
        await client.async_get_devices()
    t.published.clear()
    return client


def _cmds(t):
    return [
        p["data"]["desired"]["mdev"]["ctrlgdo"]["cmd"]
        for topic, p in t.published
        if topic.endswith("/desire")
    ]


async def test_push_updates_and_notifies(session):
    t = FakeTransport()
    client = await _ready(session, t)
    seen = []
    client.on_update = seen.append
    t.push({"hub_id": "HUB1", "reported": {"mdev": {"door": 0}}})
    assert client.devices["HUB1"].door_state is DoorState.OPENING
    assert seen and seen[-1].device_id == "HUB1"


async def test_command_payload_shape(session):
    t = DoorSim()
    client = await _ready(session, t)
    await client.async_open_door("HUB1")
    ((topic, payload),) = t.published
    assert topic == f"skylink/things/client/{ACC}/desire"
    assert payload["data"]["hub_id"] == "HUB1"
    ctrl = payload["data"]["desired"]["mdev"]["ctrlgdo"]
    assert ctrl["cmd"] == const.CTRL_PRESS and ctrl["ts"].isdigit()
    assert client.devices["HUB1"].door_state is DoorState.OPENING


async def test_open_close_are_idempotent(session):
    t = DoorSim()
    client = await _ready(session, t)
    await client.async_close_door("HUB1")  # already closed
    assert t.published == []
    t.state = "open"
    t.push({"hub_id": "HUB1", "reported": {"mdev": {"door": 1}}})
    await client.async_open_door("HUB1")  # already open
    assert t.published == []
    await client.async_close_door("HUB1")
    assert _cmds(t) == [0] and t.state == "closing"


@pytest.mark.parametrize(
    ("state", "last", "action", "presses", "final"),
    [
        # The reported bug: stopped while closing, then "close" was refused.
        ("stopped", "closing", "close", 3, "closing"),  # reopens, stops, closes
        ("stopped", "closing", "open", 1, "opening"),
        ("stopped", "opening", "open", 3, "opening"),
        ("stopped", "opening", "close", 1, "closing"),
        ("opening", "opening", "close", 2, "closing"),  # stop, then reverse
        ("closing", "closing", "open", 2, "opening"),
        ("closed", None, "open", 1, "opening"),
        ("open", None, "close", 1, "closing"),
    ],
)
async def test_move_reaches_target_from_any_state(
    session, state, last, action, presses, final
):
    t = DoorSim(state, last)
    client = await _ready(session, t)
    await getattr(client, f"async_{action}_door")("HUB1")
    assert _cmds(t) == [0] * presses
    assert t.state == final
    assert client.devices["HUB1"].door_state.value == final


async def test_move_from_stopped_needs_no_known_direction(session):
    """After a restart the last direction is unknown; observe instead of guess."""
    for last in ("opening", "closing"):
        t = DoorSim("stopped", last)
        client = await _ready(session, t)
        await client.async_close_door("HUB1")
        assert t.state == "closing"


async def test_unresponsive_hub_fails_after_one_press(session):
    t = DoorSim("stopped", "closing", responsive=False)
    client = await _ready(session, t)
    with pytest.raises(OrbitCommandError, match="did not respond"):
        await client.async_close_door("HUB1")
    assert _cmds(t) == [0]  # never presses blind


async def test_unknown_door_state_refuses(session):
    t = FakeTransport(hubs=[{**HUB, "reported": {"mdev": {"door": 7}}}])
    client = await _ready(session, t)
    with pytest.raises(OrbitCommandError, match="unknown"):
        await client.async_close_door("HUB1")
    assert t.published == []


async def test_stop_during_a_press_in_flight_leaves_the_door_stopped(session):
    """Stop waits for the in-flight press's result, then decides; no reversal."""
    for at in (0.01, 0.06, 0.12, 0.2, 0.3):
        t = DoorSim("stopped", "closing", delay=0.05)
        client = await _ready(session, t)
        move = asyncio.create_task(client.async_close_door("HUB1"))
        await asyncio.sleep(at)
        await client.async_stop_door("HUB1")
        await move  # superseded quietly, not cancelled
        await asyncio.sleep(0.15)  # anything still in flight lands
        assert t.state in ("stopped", "closed", "open"), (at, t.state)
        assert len(_cmds(t)) <= 4  # the move's up-to-3, then at most stop's one


async def test_queued_move_does_not_press_after_stop(session):
    t = DoorSim("stopped", "closing", delay=0.05)
    client = await _ready(session, t)
    first = asyncio.create_task(client.async_close_door("HUB1"))
    second = asyncio.create_task(client.async_open_door("HUB1"))
    await asyncio.sleep(0.02)
    await client.async_stop_door("HUB1")
    presses = len(_cmds(t))
    await asyncio.gather(first, second)
    await asyncio.sleep(0.15)
    assert len(_cmds(t)) == presses
    assert t.state in ("stopped", "open", "closed")


async def test_end_of_travel_just_before_the_press(session):
    """Door reaches OPEN as "close" presses: the press closes it. One press."""
    t = DoorSim("opening", "opening", delay=0.05)
    client = await _ready(session, t)
    t.before_press = lambda: t.set("open")
    await client.async_close_door("HUB1")
    assert _cmds(t) == [0]
    assert t.state == "closing"


async def test_change_during_settle_is_seen_before_pressing(session, monkeypatch):
    """The wall button starts the door while we wait to press: don't press."""
    monkeypatch.setattr(const, "PRESS_SETTLE", 0.1)
    t = DoorSim("stopped", "closing")
    client = await _ready(session, t)
    asyncio.get_running_loop().call_later(0.03, t.set, "opening")
    await client.async_open_door("HUB1")
    assert _cmds(t) == []


async def test_press_timeout_forces_a_resync(session):
    t = DoorSim("stopped", "closing", responsive=False)
    client = await _ready(session, t)
    with pytest.raises(OrbitCommandError):
        await client.async_close_door("HUB1")
    t.published.clear()
    t.responsive = True
    t.set("opening")  # it was moving after all; the push is lost below
    client._devices["HUB1"].door_state = DoorState.STOPPED
    await client.async_open_door("HUB1")
    assert [tp for tp, _ in t.published] == [f"skylink/things/client/{ACC}/get"]


async def test_stop_is_noop_when_idle(session):
    t = FakeTransport()
    client = await _ready(session, t)
    await client.async_stop_door("HUB1")
    assert t.published == []


async def test_light_on_off(session):
    t = FakeTransport()
    client = await _ready(session, t)
    await client.async_set_light("HUB1", True)
    await client.async_set_light("HUB1", False)
    assert _cmds(t) == [3, 4]  # 4 = off confirmed on hardware


# ---- Reconnect ----------------------------------------------------------------


async def test_dropped_session_is_replaced(session):
    """A dead MQTT session is swapped for a fresh one on the next request."""
    first, second = FakeTransport(), FakeTransport()
    transports = iter([first, second])
    with aioresponses() as m:
        _login_ok(m)
        client = OrbitClient(
            "u", "pw", session=session, transport_factory=lambda: next(transports)
        )
        await client.async_get_devices()
    first.connected = False  # e.g. paho gave up after the broker refused auth
    await client.async_get_devices()
    assert second.published == [(f"skylink/things/client/{ACC}/get", {})]
    assert client.is_connected


async def test_refused_reconnect_surfaces_auth_error(session):
    """Credentials revoked while running -> OrbitAuthError (HA starts reauth)."""

    class RefusingTransport(FakeTransport):
        async def async_connect(self, **kwargs):
            raise OrbitAuthError("MQTT login refused: Not authorized")

    first = FakeTransport()
    transports = iter([first, RefusingTransport()])
    with aioresponses() as m:
        _login_ok(m)
        client = OrbitClient(
            "u", "pw", session=session, transport_factory=lambda: next(transports)
        )
        await client.async_get_devices()
    first.connected = False
    with pytest.raises(OrbitAuthError):
        await client.async_get_devices()


async def test_unknown_hub_push_resyncs_with_tracked_task(session):
    t = FakeTransport()
    client = await _ready(session, t)
    t.push({"hub_id": "NEW", "reported": {"mdev": {"door": 4}}})
    assert len(client._tasks) == 1
    await asyncio.gather(*client._tasks)
    assert t.published == [(f"skylink/things/client/{ACC}/get", {})]
    assert not client._tasks


def _two_sessions(session, second_hubs):
    first, second = FakeTransport(), FakeTransport(second_hubs)
    transports = iter([first, second])
    client = OrbitClient(
        "u", "pw", session=session, transport_factory=lambda: next(transports)
    )
    return client, first, second


async def test_command_after_drop_decides_on_fresh_state(session):
    """Door opened elsewhere during a drop: "open" must not press (it'd close)."""
    client, first, second = _two_sessions(
        session, [{**HUB, "reported": {"mdev": {"door": 1}}}]
    )
    with aioresponses() as m:
        _login_ok(m)
        await client.async_get_devices()
    assert client.devices["HUB1"].door_state is DoorState.CLOSED
    first.connected = False
    await client.async_open_door("HUB1")
    assert _cmds(second) == []  # resynced to OPEN -> nothing to do
    assert [t for t, _ in second.published] == [f"skylink/things/client/{ACC}/get"]


async def test_stop_after_drop_does_not_start_a_stopped_door(session):
    client, first, second = _two_sessions(
        session, [{**HUB, "reported": {"mdev": {"door": 2}}}]
    )
    with aioresponses() as m:
        _login_ok(m)
        await client.async_get_devices()
    first.push({"hub_id": "HUB1", "reported": {"mdev": {"door": 0}}})  # opening
    first.connected = False
    await client.async_stop_door("HUB1")
    assert _cmds(second) == []  # actually stopped already


async def test_background_resync_notifies(session):
    t = FakeTransport()
    client = await _ready(session, t)
    seen = []
    client.on_update = seen.append
    t.hubs = [{**HUB, "reported": {"mdev": {"door": 1}}}]
    client._handle_connect()  # what paho triggers after a background reconnect
    await asyncio.gather(*client._tasks)
    assert seen[-1].door_state is DoorState.OPEN  # resync result reached HA


async def test_disconnect_cancels_resync(session):
    t = FakeTransport(answer_get=False)
    client = await _ready(session, FakeTransport())
    client._transport = t
    t.connected = True
    client._spawn_refresh()
    (task,) = client._tasks
    await asyncio.sleep(0)
    await client.async_disconnect()
    await asyncio.sleep(0)
    assert task.cancelled()


async def test_press_right_after_background_reconnect_resyncs_first(session):
    """paho reconnected by itself; a press before the resync reply must wait."""
    t = FakeTransport()
    client = await _ready(session, t)  # door CLOSED
    t.hubs = [{**HUB, "reported": {"mdev": {"door": 1}}}]  # opened while offline
    client._handle_connect()  # paho's background reconnect callback
    await client.async_open_door("HUB1")
    assert _cmds(t) == []  # resynced to OPEN first; a press would close it
    await asyncio.gather(*client._tasks)


class _StubPaho:
    def __init__(self, connected):
        self.connected = connected

    def is_connected(self):
        return self.connected


@pytest.mark.parametrize("paho_connected", [False, True])
def test_queued_connect_callback_respects_paho_state(paho_connected):
    """A connect callback that runs after paho already dropped is ignored."""
    from orbitclient.transport import PahoMqttTransport

    transport = PahoMqttTransport()
    calls = []
    transport._client = _StubPaho(paho_connected)
    transport._on_connect = lambda: calls.append(1)
    transport._loop_connected()
    assert transport.is_connected is paho_connected
    assert calls == ([1] if paho_connected else [])


async def test_command_queued_behind_a_timeout_resyncs_first(session):
    """The open's result push is lost while the door really opens; a stop
    queued behind it must see the real (moving) door, not the stale cache."""
    t = DoorSim("closed", responsive=False)
    client = await _ready(session, t)
    opening = asyncio.create_task(client.async_open_door("HUB1"))
    await asyncio.sleep(0.05)
    t.state, t.last = "opening", "opening"  # it did open; the push was lost
    t.hubs = [{**HUB, "reported": {"mdev": {"door": 0}}}]
    t.responsive = True
    stop = asyncio.create_task(client.async_stop_door("HUB1"))
    with pytest.raises(OrbitCommandError):
        await opening
    await stop
    assert t.state == "stopped"


async def test_end_of_travel_push_is_not_taken_as_the_press_result(session):
    """OPEN arrives (end of travel) before the close press takes effect."""
    t = DoorSim("opening", "opening", delay=0.08)
    client = await _ready(session, t)
    asyncio.get_running_loop().call_later(0.03, t.set, "open")
    await client.async_close_door("HUB1")
    await asyncio.sleep(0.2)
    assert _cmds(t) == [0]
    assert t.state == "closing"


async def test_stop_during_settle_presses_nothing(session, monkeypatch):
    monkeypatch.setattr(const, "PRESS_SETTLE", 0.1)
    t = DoorSim("stopped", "closing", delay=0.02)
    client = await _ready(session, t)
    move = asyncio.create_task(client.async_close_door("HUB1"))
    await asyncio.sleep(0.03)  # the move is in its settle pause
    await client.async_stop_door("HUB1")
    await move
    await asyncio.sleep(0.15)
    assert _cmds(t) == []
    assert t.state == "stopped"


async def test_superseded_move_does_not_take_its_next_press(session):
    """Open requested while close's first press is in flight: close must not
    press again (that would stop the door the open wants moving)."""
    t = DoorSim("stopped", "closing", delay=0.05)
    client = await _ready(session, t)
    close = asyncio.create_task(client.async_close_door("HUB1"))
    await asyncio.sleep(0.03)  # past the settle pause, press in flight
    await client.async_open_door("HUB1")
    await close
    await asyncio.sleep(0.15)
    assert _cmds(t) == [0]
    assert t.state == "opening"


async def test_press_result_from_a_resync_wakes_the_wait(session):
    """A press result can arrive via a full device list, not only a push."""
    t = DoorSim("closed", responsive=False)
    client = await _ready(session, t)
    opening = asyncio.create_task(client.async_open_door("HUB1"))
    await asyncio.sleep(0.05)
    t.hubs = [{**HUB, "reported": {"mdev": {"door": 0}}}]
    await client.async_get_devices()  # the coordinator's periodic poll
    await opening  # woken by the list, no timeout
    assert client.devices["HUB1"].door_state is DoorState.OPENING


async def test_press_direction_of_a_stopped_door(session):
    """Drives which arrow the cover offers: a stopped door reverses."""
    t = DoorSim()
    client = await _ready(session, t)
    assert client.press_direction("HUB1") is None  # closed: not "stopped"
    t.set("opening")
    t.set("stopped")
    assert client.press_direction("HUB1") is DoorState.CLOSING
    t.set("closing")
    t.set("stopped")
    assert client.press_direction("HUB1") is DoorState.OPENING


async def test_press_direction_survives_a_resync_but_not_a_gap(session):
    t = DoorSim()
    client = await _ready(session, t)
    t.set("opening")
    t.set("stopped")
    await client.async_get_devices()  # coordinator poll: list has no direction
    assert client.press_direction("HUB1") is DoorState.CLOSING
    client._handle_connect()  # reconnect: pushes may have been missed
    assert client.press_direction("HUB1") is None
    await asyncio.gather(*client._tasks)


async def test_press_direction_is_only_for_a_stopped_door(session):
    t = DoorSim()
    client = await _ready(session, t)
    t.set("opening")
    assert client.press_direction("HUB1") is None
    t.set("closing")
    assert client.press_direction("HUB1") is None
    t.set("open")
    assert client.press_direction("HUB1") is None


async def test_toggle_is_one_press(session):
    for start, after in [
        ("stopped", "opening"),  # stopped on the way down: goes up
        ("closed", "opening"),
        ("open", "closing"),
        ("opening", "stopped"),
    ]:
        t = DoorSim(start, "closing" if start == "stopped" else start)
        client = await _ready(session, t)
        await client.async_toggle_door("HUB1")
        assert _cmds(t) == [0], start
        assert t.state == after, start


async def test_a_gap_re_renders_entities(session):
    """Forgetting the direction must reach Home Assistant (arrows change)."""
    t = DoorSim()
    client = await _ready(session, t)
    t.set("opening")
    t.set("stopped")
    seen = []
    client.on_update = seen.append
    client._mark_stale()
    assert seen and client.press_direction("HUB1") is None


async def test_cover_position_greys_the_arrow_a_press_cannot_serve(session):
    t = DoorSim()
    client = await _ready(session, t)
    assert client.cover_position("HUB1") == 0  # closed
    t.set("opening")
    assert client.cover_position("HUB1") is None
    t.set("stopped")  # next press closes: grey "open" (100)
    assert client.cover_position("HUB1") == 100
    t.set("closing")
    t.set("stopped")  # next press opens: grey "close" (0)
    assert client.cover_position("HUB1") == 0
    client._mark_stale()  # direction unknown: both arrows
    assert client.cover_position("HUB1") == 50
    t.set("open")
    assert client.cover_position("HUB1") == 100


async def test_toggle_waits_out_the_settle_after_a_stop(session, monkeypatch):
    """A double-tap (stop, then reverse) must not press right after the stop."""
    monkeypatch.setattr(const, "PRESS_SETTLE", 0.1)
    t = DoorSim("stopped", "closing")
    client = await _ready(session, t)
    loop = asyncio.get_running_loop()
    start = loop.time()
    await client.async_toggle_door("HUB1")
    assert loop.time() - start >= 0.1
    assert _cmds(t) == [0] and t.state == "opening"


async def test_toggle_queued_behind_a_move_takes_over(session):
    """A tap during a 3-press close supersedes it: the close stops pressing,
    the toggle presses once on the state the close's press left."""
    t = DoorSim("stopped", "closing", delay=0.05)
    client = await _ready(session, t)
    close = asyncio.create_task(client.async_close_door("HUB1"))
    await asyncio.sleep(0.03)  # the close's first press is in flight
    await client.async_toggle_door("HUB1")
    await close
    await asyncio.sleep(0.15)
    assert _cmds(t) == [0, 0]  # close's press (opening), toggle's (stop)
    assert t.state == "stopped"


async def test_a_newer_command_drops_a_queued_toggle(session):
    t = DoorSim("closed", delay=0.05)
    client = await _ready(session, t)
    first = asyncio.create_task(client.async_open_door("HUB1"))
    await asyncio.sleep(0.01)
    toggle = asyncio.create_task(client.async_toggle_door("HUB1"))
    await asyncio.sleep(0.01)
    await client.async_open_door("HUB1")  # newest: already opening, no press
    await asyncio.gather(first, toggle)
    await asyncio.sleep(0.15)
    assert _cmds(t) == [0] and t.state == "opening"


async def test_toggle_resyncs_a_stale_cache_first(session):
    t = DoorSim("closed")
    client = await _ready(session, t)
    t.state = "opening"  # moved unseen
    t.hubs = [{**HUB, "reported": {"mdev": {"door": 0}}}]
    client._mark_stale()
    await client.async_toggle_door("HUB1")
    assert t.state == "stopped"  # pressed on the real (moving) door


async def test_stop_during_toggle_settle_drops_the_toggle(session, monkeypatch):
    """A stop sent while a toggle waits out the settle: nothing presses."""
    monkeypatch.setattr(const, "PRESS_SETTLE", 0.2)
    t = DoorSim("stopped", "closing")
    client = await _ready(session, t)
    toggle = asyncio.create_task(client.async_toggle_door("HUB1"))
    await asyncio.sleep(0.05)
    await client.async_stop_door("HUB1")
    await toggle
    assert _cmds(t) == [] and t.state == "stopped"
