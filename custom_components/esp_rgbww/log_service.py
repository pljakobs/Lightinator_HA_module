"""Lightinator Log Service support: crash visibility for controllers.

A dedicated config entry (entry_type == "log_service") polls the log
service's HTTP API and exposes:

- service-level diagnostic sensors (status, tracked controllers, crashes),
- per-controller crash sensors whose attributes carry the recent crash list,
- a per-controller button that publishes the latest decoded backtrace as a
  markdown persistent notification,
- ``esp_rgbww_crash`` events on the HA bus for newly observed crashes.

Crash entities attach to the existing controller device when the log
service's ``deviceId`` matches a configured chip id (or the IP matches the
configured host), so crashes show up on the same device page as the light.
"""

from __future__ import annotations

import logging
import re
from datetime import timedelta
from typing import Any
from urllib.parse import quote

import aiohttp
from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)

from .const import (
    CONF_CHIP_ID,
    CONF_ENTRY_TYPE,
    CONF_LOG_SERVICE_URL,
    DOMAIN,
    ENTRY_TYPE_CONTROLLER,
    ENTRY_TYPE_LOG_SERVICE,
    EVENT_CRASH,
    LOG_SERVICE_CRASH_LIMIT,
    LOG_SERVICE_UPDATE_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)

# ANSI colour escape sequences embedded in decoder output
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

# Keep persistent notifications well below HA's recorder/state limits
_MAX_NOTIFICATION_CHARS = 8000

# Number of crashes exposed as a sensor attribute per controller
_ATTR_CRASH_LIMIT = 10


def is_log_service_entry(entry: ConfigEntry) -> bool:
    """Return True when a config entry represents a log service."""
    return (
        entry.data.get(CONF_ENTRY_TYPE, ENTRY_TYPE_CONTROLLER)
        == ENTRY_TYPE_LOG_SERVICE
    )


def strip_ansi(text: str) -> str:
    """Remove ANSI colour codes from decoder output."""
    return _ANSI_RE.sub("", text or "")


class LogServiceApi:
    """Thin async client for the Lightinator Log Service HTTP API."""

    def __init__(self, session: aiohttp.ClientSession, base_url: str) -> None:
        self._session = session
        self.base_url = base_url.rstrip("/")

    async def _get_json(self, path: str) -> Any:
        async with self._session.get(
            f"{self.base_url}{path}",
            timeout=aiohttp.ClientTimeout(total=10),
        ) as response:
            response.raise_for_status()
            return await response.json()

    async def get_health(self) -> dict[str, Any]:
        return await self._get_json("/api/v1/health")

    async def get_controllers(self) -> dict[str, Any]:
        return await self._get_json("/api/v1/controllers")

    async def get_crashes(
        self, limit: int = LOG_SERVICE_CRASH_LIMIT, ip: str | None = None
    ) -> dict[str, Any]:
        path = f"/api/v1/crashes?limit={int(limit)}"
        if ip:
            path += f"&ip={quote(ip)}"
        return await self._get_json(path)

    async def get_crash_decode(self, log_id: int) -> dict[str, Any]:
        """Return the decoded backtrace for a crash log entry."""
        return await self._get_json(f"/api/v1/logs/{int(log_id)}/crash-decode")


class LogServiceCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Poll health, controller inventory, and recent crashes."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        session: aiohttp.ClientSession,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name="Lightinator Log Service",
            update_interval=timedelta(seconds=LOG_SERVICE_UPDATE_INTERVAL),
        )
        self.config_entry = entry
        self.api = LogServiceApi(session, entry.data[CONF_LOG_SERVICE_URL])
        # None until the first successful refresh; prevents an event storm
        # for pre-existing crashes on startup.
        self._known_crash_ids: set[int] | None = None

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            health = await self.api.get_health()
            controllers = await self.api.get_controllers()
            crashes = await self.api.get_crashes()
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise UpdateFailed(f"Cannot fetch log service data: {err}") from err

        if not isinstance(health, dict) or not isinstance(crashes, dict):
            raise UpdateFailed("Log service returned an invalid response")

        controller_items = (
            controllers.get("items") if isinstance(controllers, dict) else None
        )
        crash_items = crashes.get("items")
        if not isinstance(controller_items, list):
            controller_items = []
        if not isinstance(crash_items, list):
            raise UpdateFailed("Log service returned an invalid crash list")

        crashes_by_ip: dict[str, list[dict[str, Any]]] = {}
        for crash in crash_items:
            if not isinstance(crash, dict):
                continue
            ip = str(crash.get("ip") or "")
            if not ip:
                continue
            crashes_by_ip.setdefault(ip, []).append(crash)

        data = {
            "health": health,
            "controllers": [
                item for item in controller_items if isinstance(item, dict)
            ],
            "crashes": crash_items,
            "crashes_by_ip": crashes_by_ip,
            "total_crashes": crashes.get("total"),
        }

        self._fire_new_crash_events(crash_items)
        return data

    def _fire_new_crash_events(self, crash_items: list[dict[str, Any]]) -> None:
        """Fire esp_rgbww_crash for crashes not seen in a previous poll."""
        current_ids = {
            int(crash["id"])
            for crash in crash_items
            if isinstance(crash, dict) and isinstance(crash.get("id"), int)
        }
        previous = self._known_crash_ids
        self._known_crash_ids = current_ids
        if previous is None:
            return

        for crash in sorted(
            (
                crash
                for crash in crash_items
                if isinstance(crash, dict)
                and isinstance(crash.get("id"), int)
                and crash["id"] not in previous
            ),
            key=lambda crash: crash["id"],
        ):
            self.hass.bus.async_fire(
                EVENT_CRASH,
                {
                    "crash_id": crash["id"],
                    "ip": crash.get("ip"),
                    "received_at": crash.get("receivedAt"),
                    "summary": crash.get("summary") or crash.get("message"),
                    "fingerprint": crash.get("fingerprint"),
                    "issue_url": crash.get("issueUrl"),
                    "soc": crash.get("soc"),
                    "git_version": crash.get("gitVersion"),
                    "pending": crash.get("pending"),
                    "service_url": self.api.base_url,
                },
            )

    @property
    def tracked_ips(self) -> set[str]:
        """IPs known either from the controller inventory or from crashes."""
        data = self.data or {}
        ips = {
            str(item.get("ip"))
            for item in data.get("controllers", [])
            if item.get("ip")
        }
        ips.update(data.get("crashes_by_ip", {}))
        return ips

    def controller_info(self, ip: str) -> dict[str, Any]:
        """Return the log service's inventory record for an IP."""
        for item in (self.data or {}).get("controllers", []):
            if str(item.get("ip")) == ip:
                return item
        return {}

    def crashes_for(self, ip: str) -> list[dict[str, Any]]:
        return (self.data or {}).get("crashes_by_ip", {}).get(ip, [])

    def latest_crash_for(self, ip: str) -> dict[str, Any] | None:
        crashes = self.crashes_for(ip)
        return crashes[0] if crashes else None


def get_log_service_coordinators(
    hass: HomeAssistant,
) -> list[LogServiceCoordinator]:
    """Return every loaded log service coordinator."""
    return [
        coordinator
        for coordinator in hass.data.get(DOMAIN, {}).values()
        if isinstance(coordinator, LogServiceCoordinator)
    ]


def service_device_info(entry: ConfigEntry, api: LogServiceApi) -> DeviceInfo:
    """Device representing the log service itself."""
    return DeviceInfo(
        identifiers={(DOMAIN, f"log_service_{entry.entry_id}")},
        name="Lightinator Log Service",
        manufacturer="Lightinator",
        model="Log Service",
        configuration_url=api.base_url,
    )


def controller_device_info(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: LogServiceCoordinator,
    ip: str,
) -> DeviceInfo:
    """Attach crash entities to the matching controller device if possible.

    Matches by the log service's deviceId (== chip id) first and by the
    configured host/IP second; otherwise a standalone device is created
    beneath the log service device.
    """
    info = coordinator.controller_info(ip)
    device_id = str(info.get("deviceId") or "")

    for other in hass.config_entries.async_entries(DOMAIN):
        if is_log_service_entry(other):
            continue
        chip_id = other.data.get(CONF_CHIP_ID)
        if not chip_id:
            continue
        if (device_id and str(chip_id) == device_id) or other.data.get(
            "host"
        ) == ip:
            return DeviceInfo(identifiers={(DOMAIN, chip_id)})

    name = info.get("name") or info.get("hostname") or ip
    return DeviceInfo(
        identifiers={(DOMAIN, f"log_controller_{device_id or ip}")},
        name=f"Lightinator {name}",
        manufacturer="ESP RGBWW Firmware",
        model="RGBWW Controller (log service)",
        configuration_url=f"http://{ip}",
        via_device=(DOMAIN, f"log_service_{entry.entry_id}"),
    )


def compact_crash(crash: dict[str, Any], base_url: str) -> dict[str, Any]:
    """Reduce a crash record to attribute-friendly fields."""
    return {
        "id": crash.get("id"),
        "received_at": crash.get("receivedAt"),
        "boot": crash.get("boot"),
        "summary": crash.get("summary") or crash.get("message"),
        "fingerprint": crash.get("fingerprint"),
        "issue_url": crash.get("issueUrl"),
        "soc": crash.get("soc"),
        "git_version": crash.get("gitVersion"),
        "pending": crash.get("pending"),
        "decode_url": f"{base_url}/api/v1/logs/{crash.get('id')}/crash-decode",
    }


async def async_notify_crash_decode(
    hass: HomeAssistant,
    coordinator: LogServiceCoordinator,
    crash: dict[str, Any],
) -> None:
    """Publish a crash's decoded backtrace as a persistent notification."""
    crash_id = crash.get("id")
    try:
        decode = await coordinator.api.get_crash_decode(int(crash_id))
    except aiohttp.ClientResponseError as err:
        if err.status == 404:
            raise HomeAssistantError(
                f"No decoded backtrace available yet for crash {crash_id}"
            ) from err
        raise HomeAssistantError(
            f"Log service error fetching crash {crash_id}: {err}"
        ) from err
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        raise HomeAssistantError(
            f"Cannot reach log service for crash {crash_id}: {err}"
        ) from err

    text = strip_ansi(str(decode.get("crashDecode") or "")).strip()
    if not text:
        raise HomeAssistantError(
            f"Crash {crash_id} has no decoded backtrace yet"
        )
    if len(text) > _MAX_NOTIFICATION_CHARS:
        text = text[:_MAX_NOTIFICATION_CHARS] + "\n… (truncated)"

    header_bits = [
        f"**Controller:** {crash.get('ip') or 'unknown'}",
        f"**Received:** {crash.get('receivedAt') or 'unknown'}",
    ]
    if decode.get("gitVersion"):
        header_bits.append(f"**Firmware:** {decode['gitVersion']}")
    if decode.get("soc"):
        header_bits.append(f"**SoC:** {decode['soc']}")
    if crash.get("issueUrl"):
        header_bits.append(f"[GitHub issue]({crash['issueUrl']})")
    header_bits.append(f"[Open log service]({coordinator.api.base_url})")

    message = "  \n".join(header_bits) + f"\n```text\n{text}\n```"
    persistent_notification.async_create(
        hass,
        message,
        title=f"Lightinator crash #{crash_id}",
        notification_id=f"{DOMAIN}_crash_{crash_id}",
    )


async def async_show_crash_decode(
    hass: HomeAssistant,
    crash_id: int | None = None,
    ip: str | None = None,
) -> None:
    """Service backend: notify with the decode of a crash.

    Without arguments the most recent crash is used; ``ip`` restricts the
    lookup to one controller, ``crash_id`` selects an exact crash.
    """
    coordinators = get_log_service_coordinators(hass)
    if not coordinators:
        raise HomeAssistantError("No Lightinator Log Service is configured")

    for coordinator in coordinators:
        crashes = (coordinator.data or {}).get("crashes", [])
        if ip:
            crashes = [c for c in crashes if str(c.get("ip")) == ip]
        if crash_id is not None:
            crashes = [c for c in crashes if c.get("id") == crash_id]
            if not crashes:
                # Crash may be older than the polled window; try directly.
                crashes = [{"id": crash_id, "ip": ip}]
        if crashes:
            await async_notify_crash_decode(hass, coordinator, crashes[0])
            return

    raise HomeAssistantError("No matching crash found on any log service")
