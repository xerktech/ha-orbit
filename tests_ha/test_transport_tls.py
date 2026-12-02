"""PahoMqttTransport's TLS: which certificates it trusts, against a real broker."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from cryptography import x509

from custom_components.orbit_gdo.orbitclient import OrbitCannotConnect, const
from custom_components.orbit_gdo.orbitclient.transport import PahoMqttTransport

from .conftest import (
    ACC,
    HOST,
    IP_SAN,
    PASSWORD,
    make_ca,
    make_server_cert,
    start_broker,
)


@pytest.fixture
def broker_with(tmp_path):
    """Start a broker serving a certificate from the given CA and name."""
    started = []

    def _start(ca, san=IP_SAN):
        n = len(started)
        cert_dir = make_server_cert(ca, tmp_path / f"cert{n}", san=san)
        started.append(start_broker(cert_dir, tmp_path / f"broker{n}"))
        return started[-1]

    yield _start
    for broker in started:
        broker.stop()


async def _connect(broker) -> PahoMqttTransport:
    transport = PahoMqttTransport(host=HOST, port=broker.port)
    await transport.async_connect(
        username=ACC,
        password=PASSWORD,
        topics=[f"skylink/things/client/{ACC}/get/result"],
        on_message=lambda *_: None,
        on_connect=lambda: None,
    )
    return transport


async def test_trusts_the_bundled_chain(broker_with, orbit_ca_bundle, pki) -> None:
    """The Orbit broker omits its intermediate; only the bundle completes it."""
    ca, _ = pki
    broker = broker_with(ca)
    with patch.object(const, "CA_BUNDLE", orbit_ca_bundle):
        transport = await _connect(broker)
    assert transport.is_connected
    await transport.async_disconnect()


async def test_still_trusts_the_system_roots(
    broker_with, orbit_ca_bundle, tmp_path, monkeypatch
) -> None:
    """A broker re-issued under another (public) CA must keep working."""
    public = make_ca("Some Public Root")
    roots = tmp_path / "system-roots.pem"
    roots.write_bytes(public.pem())
    monkeypatch.setenv("SSL_CERT_FILE", str(roots))
    broker = broker_with(public)
    with patch.object(const, "CA_BUNDLE", orbit_ca_bundle):
        transport = await _connect(broker)
    assert transport.is_connected
    await transport.async_disconnect()


async def test_refuses_an_untrusted_certificate(broker_with, orbit_ca_bundle) -> None:
    broker = broker_with(make_ca("Impostor CA"))
    with (
        patch.object(const, "CA_BUNDLE", orbit_ca_bundle),
        pytest.raises(OrbitCannotConnect, match="certificate verify failed"),
    ):
        await _connect(broker)


async def test_refuses_a_certificate_for_another_host(
    broker_with, orbit_ca_bundle, pki
) -> None:
    ca, _ = pki
    broker = broker_with(ca, x509.DNSName("not-iot.example"))
    with (
        patch.object(const, "CA_BUNDLE", orbit_ca_bundle),
        pytest.raises(OrbitCannotConnect, match="IP address mismatch|hostname"),
    ):
        await _connect(broker)
