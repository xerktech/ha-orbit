---
paths:
  - ".github/**"
  - "scripts/**"
  - "VERSION"
  - "hacs.json"
  - "custom_components/orbit_gdo/manifest.json"
---

# CI and release

- This repo is public, so it can't call the private `xerktech/pipelines` repo. `pr.yml` and
  `release.yml` follow pipelines' conventions written out by hand; keep them in step with
  pipelines' `docs/usage.md` rather than inventing new ones.
- The required check is `pr / gate` (the `gate` job's `name:`), the org's uniform check name;
  the ruleset "main: pr / gate required" requires it.
- Never rename that job, add a paths filter to `pr.yml`, or put an `if:` on the job: a required
  check that never reports blocks every PR.
- GitHub-hosted runners only. Fork PRs run this repo's workflows; never point a job at a
  self-hosted (k8x) runner.
- Release version = `VERSION` (MAJOR.MINOR) + the next patch from `v*` tags. The version is
  stamped into the release zip's `manifest.json`; the repo's `manifest.json` version is not read
  by anything. Bump `VERSION` in a PR for a minor or major release.
- The HACS validation step runs `ghcr.io/hacs/action` by digest. `uses: hacs/action@<sha>`
  pins nothing: its action.yml pulls the moving `:main` image.
- HACS installs the release asset `orbit_gdo.zip` (`hacs.json` `zip_release`). Renaming the
  asset or dropping `zip_release` breaks every existing install's updates.
- Release tags are permanent: a bad release is fixed by a new one, never by moving or deleting
  its tag (the ruleset "release tags are permanent" refuses both).
- `pr / gate` also runs `tests_ha/` on Python 3.14 in a separate uv env, after apt-installing
  mosquitto. It stays a step in the one job, not a second job (pipelines' consolidation rule).
- `broker-tls.yml` runs `scripts/check_broker_tls.py` daily: a handshake with the Orbit broker
  using the integration's own SSL context, plus an expiry check on `orbit_ca.pem`. The broker
  sends no intermediate, so a re-issue under a new one breaks MQTT until a release ships it.
- Never make that check part of `pr / gate`: it depends on a third-party host.
- GitHub disables scheduled workflows after 60 days without repo activity; re-enable
  `broker-tls` in the Actions tab if it shows as disabled.
