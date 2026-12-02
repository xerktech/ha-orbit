---
paths:
  - "tests_ha/**"
  - "custom_components/orbit_gdo/**"
---

# Home Assistant test suite (`tests_ha/`)

- It runs in its own uv env on Python 3.14 (Home Assistant 2026.10 needs >=3.14.2), outside
  `pyproject.toml`: `requires-python` caps the project below 3.14, so a dependency group can't
  resolve. Bump Home Assistant by bumping the one pin in `tests_ha/requirements.txt`.
- Keep `tests/` and `tests_ha/` separate: `tests/conftest.py` imports `orbitclient` as a
  top-level package, which would make a second copy of the modules `tests_ha` patches.
- Home Assistant's pytest plugin blocks sockets and fails a test that leaves a thread running.
  The `socket_enabled` fixture re-allows 127.0.0.1 only; connect to `127.0.0.1`, never
  `localhost` (the broker cert has an IP SAN for it).
- A leftover `paho-mqtt-client-*` thread is how a missing disconnect shows up; assert on
  `paho_threads()` rather than relying on teardown.
- `PahoMqttTransport`'s and `OrbitClient`'s defaults are bound at import, so patching
  `const.MQTT_HOST`/`DEFAULT_TIMEOUT` does nothing: patch `client.build_default_transport`
  and wrap `OrbitClient` with `partial(...)`. `const.CA_BUNDLE` is read per call; patch it.
- Running as root, mosquitto drops to the `mosquitto` user and can't read pytest's tmp dir;
  the generated config sets `user` to the current user.
- `SSL_CERT_FILE` stands in for the system roots in the TLS tests (`create_default_context`
  reads it per call).
- On ubuntu-latest, the apt mosquitto runs under AppArmor profile `/etc/apparmor.d/mosquitto`
  (from the `apparmor` package, not mosquitto's), which can't read pytest's tmp dir ("Unable to
  open config file"); `pr.yml` unloads it after installing.
