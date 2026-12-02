"""Home Assistant + real MQTT test rig.

Runs the integration inside Home Assistant (pytest-homeassistant-custom-component)
with the real ``PahoMqttTransport`` talking TLS to a local mosquitto that has a
password file. A second paho client plays the Orbit cloud: it answers ``/get``
with a hub list and records ``/desire`` commands. Only the REST login is mocked.

Needs the ``mosquitto`` and ``mosquitto_passwd`` binaries on PATH.
"""

from __future__ import annotations

import datetime as dt
import getpass
import ipaddress
import json
import shutil
import subprocess
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import IO
from unittest.mock import patch

import paho.mqtt.client as mqtt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from pytest_socket import _true_socket

from custom_components.orbit_gdo.const import DOMAIN
from custom_components.orbit_gdo.orbitclient import const
from custom_components.orbit_gdo.orbitclient.transport import PahoMqttTransport

HOST = "127.0.0.1"
EMAIL = "owner@example.com"
PASSWORD = "s3cret-pass"
ACC = "8000000001"
CLOUD_USER, CLOUD_PASSWORD = "cloud", "cloud-pass"
HUB = {
    "hub_id": "HUBSECRET1",
    "hub_name": "Single Door",
    "type": "GDO",
    "online": True,
    "timezone_id": "America/New_York",
    # Diagnostics dump ``reported`` verbatim, so identifiers a hub puts in it
    # must be redacted by key too.
    "reported": {
        "acc_no": "8000000001",
        "hub_id": "HUBSECRET1",
        "mdev": {
            "door": 4,
            "rssi": -60,
            "ssid": "MyHomeWifi",
            "autoclose_en": 0,
            "firstdoor": {"door": 4, "GS": 1},
            "fw": {"type": "1", "ver": "WF2012021040204"},
        },
    },
}


# ---- Certificates -------------------------------------------------------------


@dataclass
class Ca:
    key: ec.EllipticCurvePrivateKey
    cert: x509.Certificate

    def pem(self) -> bytes:
        return self.cert.public_bytes(serialization.Encoding.PEM)


def _name(cn: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def make_ca(cn: str) -> Ca:
    key = ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(_name(cn))
        .issuer_name(_name(cn))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False
        )
        .sign(key, hashes.SHA256())
    )
    return Ca(key, cert)


def make_server_cert(ca: Ca, directory: Path, *, san: x509.GeneralName) -> Path:
    """Write ``server.crt``/``server.key`` signed by ``ca``; return the directory."""
    key = ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(_name("orbit-test-broker"))
        .issuer_name(ca.cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([san]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage([x509.ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca.key.public_key()),
            critical=False,
        )
        .sign(ca.key, hashes.SHA256())
    )
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "server.crt").write_bytes(
        cert.public_bytes(serialization.Encoding.PEM)
    )
    (directory / "server.key").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return directory


IP_SAN = x509.IPAddress(ipaddress.ip_address(HOST))


# ---- Broker -------------------------------------------------------------------


def _free_port() -> int:
    # pytest-socket (enabled by Home Assistant's plugin) blocks socket creation.
    with _true_socket() as sock:
        sock.bind((HOST, 0))
        return sock.getsockname()[1]


def _port_open(port: int) -> bool:
    with _true_socket() as sock:
        sock.settimeout(0.2)
        return sock.connect_ex((HOST, port)) == 0


@dataclass
class Broker:
    port: int
    process: subprocess.Popen
    log: IO[str]

    def stop(self) -> None:
        self.process.terminate()
        self.process.wait(timeout=10)
        self.log.close()


def start_broker(cert_dir: Path, workdir: Path) -> Broker:
    """Start mosquitto: TLS only, password file, no anonymous access."""
    for tool in ("mosquitto", "mosquitto_passwd"):
        if shutil.which(tool) is None:
            pytest.fail(f"{tool} is not installed (apt install mosquitto)")
    workdir.mkdir(parents=True, exist_ok=True)
    passwd = workdir / "passwd"
    passwd.touch(mode=0o600)
    for user, password in ((ACC, PASSWORD), (CLOUD_USER, CLOUD_PASSWORD)):
        subprocess.run(
            ["mosquitto_passwd", "-b", str(passwd), user, password], check=True
        )
    port = _free_port()
    conf = workdir / "mosquitto.conf"
    conf.write_text(
        f"listener {port} {HOST}\n"
        # Run as whoever runs the tests (a root mosquitto drops to a user
        # that cannot read pytest's private tmp dir).
        f"user {getpass.getuser()}\n"
        "allow_anonymous false\n"
        f"password_file {passwd}\n"
        f"certfile {cert_dir / 'server.crt'}\n"
        f"keyfile {cert_dir / 'server.key'}\n"
        "persistence false\n"
        "log_dest stderr\n"
    )
    log = (workdir / "mosquitto.log").open("w")
    process = subprocess.Popen(
        ["mosquitto", "-c", str(conf)], stdout=log, stderr=subprocess.STDOUT
    )
    # Ready once mosquitto says it bound the port itself: an open port alone
    # could be another process that took it after _free_port released it.
    bound = f"listen socket on port {port}"
    deadline = time.monotonic() + 10
    while not (bound in (workdir / "mosquitto.log").read_text() and _port_open(port)):
        if process.poll() is not None or time.monotonic() > deadline:
            process.kill()
            process.wait()
            log.close()
            pytest.fail(
                "mosquitto did not start:\n" + (workdir / "mosquitto.log").read_text()
            )
        time.sleep(0.05)
    return Broker(port, process, log)


@pytest.fixture(scope="session")
def pki(tmp_path_factory) -> tuple[Ca, Path]:
    """The test "Orbit" CA and a broker certificate it issued for 127.0.0.1."""
    ca = make_ca("Orbit Test CA")
    root = tmp_path_factory.mktemp("pki")
    (root / "ca.pem").write_bytes(ca.pem())
    return ca, make_server_cert(ca, root / "broker", san=IP_SAN)


@pytest.fixture(scope="session")
def broker(pki, tmp_path_factory) -> Iterator[Broker]:
    _ca, cert_dir = pki
    running = start_broker(cert_dir, tmp_path_factory.mktemp("mosquitto"))
    yield running
    running.stop()


@pytest.fixture(autouse=True)
def _enable_sockets(socket_enabled):
    """Allow real sockets; Home Assistant's plugin still limits them to 127.0.0.1."""


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Let Home Assistant load custom_components/orbit_gdo."""


# ---- Pointing the integration at the local broker ------------------------------


@pytest.fixture
def orbit_ca_bundle(pki, tmp_path) -> Path:
    """The bundled CA file, swapped for the test CA (as the real one supplies
    the chain the Orbit broker fails to send)."""
    ca, _ = pki
    bundle = tmp_path / "orbit_ca.pem"
    bundle.write_bytes(ca.pem())
    return bundle


@pytest.fixture
def local_cloud(broker, orbit_ca_bundle, aioclient_mock) -> Iterator[None]:
    """Route the integration's MQTT to the local broker and mock the REST login."""
    aioclient_mock.post(
        const.API_URL,
        params={"cmd": const.CMD_LOGIN},
        text=json.dumps({"result": 0, "acc_no": ACC, "alias_name": "Owner"}),
    )
    with (
        patch.object(const, "CA_BUNDLE", orbit_ca_bundle),
        patch(
            "custom_components.orbit_gdo.orbitclient.client.build_default_transport",
            lambda: PahoMqttTransport(host=HOST, port=broker.port),
        ),
    ):
        yield


# ---- The fake Orbit cloud --------------------------------------------------------


class FakeCloud:
    """A paho client on the broker that behaves like the Orbit cloud."""

    def __init__(self, broker: Broker, ca_file: Path) -> None:
        self.hubs = [json.loads(json.dumps(HUB))]
        self.answer_get = True
        self.commands: list[dict] = []
        self._command_seen = threading.Condition()
        self._subscribed = threading.Event()
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="orbit-cloud")
        client.username_pw_set(CLOUD_USER, CLOUD_PASSWORD)
        client.tls_set(ca_certs=str(ca_file))
        client.on_connect = self._on_connect
        client.on_subscribe = lambda *_args: self._subscribed.set()
        client.on_message = self._on_message
        self._client = client
        client.connect(HOST, broker.port)
        client.loop_start()
        if not self._subscribed.wait(10):
            self.stop()
            raise RuntimeError("fake cloud could not subscribe")

    def _on_connect(self, client, _userdata, _flags, reason_code, _props=None):
        assert not reason_code.is_failure, reason_code
        client.subscribe(
            [
                ("skylink/things/client/+/get", 1),
                ("skylink/things/client/+/desire", 1),
            ]
        )

    def _on_message(self, client, _userdata, msg) -> None:
        acc = msg.topic.split("/")[3]
        if msg.topic.endswith("/get"):
            if self.answer_get:
                client.publish(
                    f"skylink/things/client/{acc}/get/result",
                    json.dumps({"data": self.hubs}),
                    qos=1,
                )
            return
        with self._command_seen:
            self.commands.append(json.loads(msg.payload))
            self._command_seen.notify_all()

    def push(self, reported: dict) -> None:
        """A state push from the hub, as the cloud relays it."""
        self.hubs[0]["reported"]["mdev"].update(reported.get("mdev", {}))
        self._client.publish(
            f"skylink/things/client/{ACC}/update/result",
            json.dumps({"data": {"hub_id": HUB["hub_id"], "reported": reported}}),
            qos=1,
        )

    def wait_for_commands(self, count: int, timeout: float = 10) -> list[dict]:
        with self._command_seen:
            self._command_seen.wait_for(lambda: len(self.commands) >= count, timeout)
        return list(self.commands)

    def stop(self) -> None:
        self._client.disconnect()
        self._client.loop_stop()


@pytest.fixture
def cloud(broker, pki, local_cloud) -> Iterator[FakeCloud]:
    ca, cert_dir = pki
    fake = FakeCloud(broker, cert_dir.parent / "ca.pem")
    yield fake
    fake.stop()


@pytest.fixture
def mock_entry():
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    return MockConfigEntry(
        domain=DOMAIN,
        title=EMAIL,
        unique_id=ACC,
        data={"email": EMAIL, "password": PASSWORD},
    )


def paho_threads() -> list[threading.Thread]:
    """paho's network-loop threads still running (the fake cloud's excluded)."""
    return [
        t
        for t in threading.enumerate()
        if t.name.startswith("paho-mqtt-client-")
        and t.name != "paho-mqtt-client-orbit-cloud"
    ]
