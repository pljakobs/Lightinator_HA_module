# Lightinator Log Service

Runs the published
[lightinator-log-service](https://github.com/pljakobs/lightinator-log-service)
container on Home Assistant OS / Supervised. The service collects controller
syslog output over UDP, detects crashes, decodes backtraces with the matching
toolchain, and serves a web UI plus the HTTP API consumed by the Lightinator
integration's log service entry.

## Setup

1. Start the add-on; it listens on the host network:
   - **HTTP UI / API**: port `4821`
   - **Syslog**: UDP port `5514`
2. Open the web UI from the add-on page (`http://<ha-host>:4821`).
3. Point the controllers' syslog at the Home Assistant host, UDP port 5514
   (the Lightinator integration's *Configure → network* page can set this).
4. Add the **Lightinator Log Service** entry in the Lightinator integration
   with the URL `http://<ha-host>:4821` (or accept the mDNS discovery) to get
   crash sensors, events, and decode notifications.

## Storage

All state lives in the add-on configuration directory
(`/addon_configs/<slug>_lightinator_log_service`, mounted as `/config` inside
the container): the SQLite database, retained per-controller logs, the ELF
cache used by the crash decoder, and the service settings
(`service.env`, `controllers.json`, `loki.json`). Back up this directory to
keep crash history across reinstalls.

## Networking notes

- **Host networking** is required so the UDP syslog datagrams and the mDNS
  advertisement (`_lightinator-log._tcp.local`) work on the LAN. Make sure
  ports 4821/tcp and 5514/udp are free on the host, or override them via the
  `LLS_HTTP_PORT` / `LLS_UDP_PORT` environment values in the add-on
  definition.
- **No ingress**: the service UI uses absolute `/api/v1/...` paths, which do
  not survive Supervisor's path-prefixed ingress proxy, so the add-on exposes
  a plain web UI link instead.

## Health / watchdog

The Supervisor watchdog polls `http://<host>:4821/api/v1/health` and restarts
the add-on if the service stops responding.
