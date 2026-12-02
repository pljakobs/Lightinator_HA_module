# Lightinator Log Service add-on

Runs the published
[lightinator-log-service](https://github.com/pljakobs/lightinator-log-service)
container directly on Home Assistant OS / Supervised, so no external Docker
host is needed. The service collects controller syslog output over UDP,
detects crashes, decodes backtraces with the matching toolchain, and serves a
web UI plus the HTTP API consumed by the Lightinator Home Assistant
integration's log service entry.

## Installation

1. **Settings → Add-ons → Add-on Store → ⋮ → Repositories**, add
   `https://github.com/pljakobs/Lightinator_HA_module`.
2. Install **Lightinator Log Service** and start it.
3. Open the web UI from the add-on page (`http://<ha-host>:4821`).
4. Point the controllers' syslog at the Home Assistant host, UDP port 5514
   (the Lightinator integration's *Configure → network* page can set this).
5. Add the **Lightinator Log Service** entry in the Lightinator integration
   with the URL `http://<ha-host>:4821` (or accept the mDNS discovery) to get
   crash sensors, events, and decode notifications.

## Design notes / constraints

- **Host networking** is enabled so the UDP syslog port (5514) and mDNS
  advertisement work on the LAN; the HTTP UI/API is therefore reachable on
  the host at port 4821 (configure ports via the `LLS_*` environment if they
  collide).
- **No ingress**: the service UI uses absolute `/api/v1/...` paths, which do
  not survive Supervisor's path-prefixed ingress proxy. Until the upstream UI
  becomes prefix-aware, the add-on exposes a plain `webui` link instead.
- **Persistence**: the add-on config directory (`/addon_configs/…`) is mapped
  to `/config` inside the container and holds the SQLite database, retained
  logs, the ELF cache used by the crash decoder, and service settings.
- **Image/version**: the add-on pulls `ghcr.io/pljakobs/lightinator-log-service`
  with the tag given in `config.yaml`'s `version` field (`prod` = the prod
  branch build; multi-arch amd64/arm64). Pin a released `v*` tag there for
  reproducible installs and meaningful update notifications.
- The watchdog polls `/api/v1/health` and restarts the add-on if the service
  stops responding.

> Not yet verified on a live HAOS instance: webui link behaviour, watchdog,
> mDNS advertisement from the add-on container, and the `addon_config`
> mapping paths.
