"""Check that the integration's TLS setup still verifies the Orbit MQTT broker.

The broker sends only its leaf certificate, so the integration ships the
intermediate in ``orbit_ca.pem``. If Skylink re-issues the leaf under another
intermediate, or a bundled certificate expires, MQTT breaks for every user until
a release ships a new bundle. This script catches that early; the scheduled
``broker-tls`` workflow runs it daily.

It fails (exit 1) when:
  - the bundle cannot be loaded,
  - the broker is unreachable, or a TLS handshake using the integration's own
    SSL context does not verify, or
  - a bundled certificate expires within ``--days`` days.
It only warns when the broker's leaf is that close to expiry: renewing it is
Skylink's job, and the handshake check catches a renewal we can't verify.

Run: ``uv run python scripts/check_broker_tls.py [--days 45]``
"""

from __future__ import annotations

import argparse
import socket
import ssl
import sys
import time
from pathlib import Path

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "custom_components" / "orbit_gdo")
)

from orbitclient import const  # noqa: E402
from orbitclient.transport import _build_ssl_context  # noqa: E402


def _days_left(cert: dict) -> float:
    return (ssl.cert_time_to_seconds(cert["notAfter"]) - time.time()) / 86400


def _name(cert: dict) -> str:
    return next(
        (v for rdn in cert.get("subject", ()) for k, v in rdn if k == "commonName"),
        "?",
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--days", type=int, default=45, help="expiry warning window")
    args = parser.parse_args()
    failed = False

    # The bundle alone, so get_ca_certs() lists exactly what we ship.
    bundle_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    try:
        bundle_ctx.load_verify_locations(cafile=str(const.CA_BUNDLE))
    except (OSError, ssl.SSLError) as err:
        print(f"::error::cannot load {const.CA_BUNDLE}: {err}")
        return 1
    for cert in bundle_ctx.get_ca_certs():
        left = _days_left(cert)
        print(f"bundle: {_name(cert)} expires {cert['notAfter']} ({left:.0f} days)")
        if left < args.days:
            print(f"::error::bundled {_name(cert)} expires in {left:.0f} days")
            failed = True

    try:
        with (
            socket.create_connection(
                (const.MQTT_HOST, const.MQTT_PORT), timeout=15
            ) as sock,
            _build_ssl_context().wrap_socket(
                sock, server_hostname=const.MQTT_HOST
            ) as tls,
        ):
            leaf = tls.getpeercert()
    except (OSError, ssl.SSLError) as err:
        # SSLCertVerificationError is an OSError too; its text names the cause.
        print(
            f"::error::handshake with {const.MQTT_HOST}:{const.MQTT_PORT} failed: {err}"
        )
        return 1

    left = _days_left(leaf)
    print(f"leaf: {_name(leaf)} expires {leaf['notAfter']} ({left:.0f} days)")
    print(
        f"leaf issuer: {dict(rdn[0] for rdn in leaf['issuer']).get('commonName', '?')}"
    )
    if left < args.days:
        # A re-issue is coming; it may move to an intermediate we don't ship.
        print(
            f"::warning::broker leaf expires in {left:.0f} days; re-check after renewal"
        )

    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
