"""Sensor and button entities for a Lightinator Log Service entry.

Entities are created per controller IP as the log service learns about
controllers; a coordinator listener adds entities for IPs that appear
after setup.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.button import ButtonEntity
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .log_service import (
    LogServiceCoordinator,
    _ATTR_CRASH_LIMIT,
    async_notify_crash_decode,
    compact_crash,
    controller_device_info,
    service_device_info,
)


def _iter_new_controller_entities(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: LogServiceCoordinator,
    known_ips: set[str],
    factories: tuple[type, ...],
) -> list[Any]:
    """Build per-controller entities for IPs not seen before."""
    entities: list[Any] = []
    for ip in sorted(coordinator.tracked_ips - known_ips):
        known_ips.add(ip)
        entities.extend(
            factory(hass, entry, coordinator, ip) for factory in factories
        )
    return entities


def _setup_dynamic_controllers(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: LogServiceCoordinator,
    async_add_entities: AddEntitiesCallback,
    factories: tuple[type, ...],
) -> list[Any]:
    """Create entities for current IPs and subscribe for future ones."""
    known_ips: set[str] = set()
    initial = _iter_new_controller_entities(
        hass, entry, coordinator, known_ips, factories
    )

    @callback
    def _check_new_controllers() -> None:
        new = _iter_new_controller_entities(
            hass, entry, coordinator, known_ips, factories
        )
        if new:
            async_add_entities(new)

    entry.async_on_unload(coordinator.async_add_listener(_check_new_controllers))
    return initial


async def async_setup_log_sensors(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: LogServiceCoordinator,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up log service sensors (service-level and per-controller)."""
    entities: list[SensorEntity] = [
        LogServiceStatusSensor(entry, coordinator),
        LogServiceControllerCountSensor(entry, coordinator),
        LogServiceTotalCrashesSensor(entry, coordinator),
    ]
    entities += _setup_dynamic_controllers(
        hass,
        entry,
        coordinator,
        async_add_entities,
        (ControllerCrashesSensor, ControllerLastCrashSensor),
    )
    async_add_entities(entities)


async def async_setup_log_buttons(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: LogServiceCoordinator,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the per-controller crash decode buttons."""
    async_add_entities(
        _setup_dynamic_controllers(
            hass,
            entry,
            coordinator,
            async_add_entities,
            (ControllerCrashDecodeButton,),
        )
    )


class _ServiceEntity(CoordinatorEntity[LogServiceCoordinator]):
    """Base for entities attached to the log service device."""

    _attr_has_entity_name = True

    def __init__(
        self, entry: ConfigEntry, coordinator: LogServiceCoordinator
    ) -> None:
        super().__init__(coordinator)
        self._attr_device_info = service_device_info(entry, coordinator.api)


class LogServiceStatusSensor(_ServiceEntity, SensorEntity):
    """Health status reported by the log service."""

    _attr_name = "Service status"
    _attr_icon = "mdi:server-check"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self, entry: ConfigEntry, coordinator: LogServiceCoordinator
    ) -> None:
        super().__init__(entry, coordinator)
        self._attr_unique_id = f"{entry.entry_id}_log_service_status"

    @property
    def native_value(self) -> str:
        return str(
            (self.coordinator.data or {})
            .get("health", {})
            .get("status", "unknown")
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        health = (self.coordinator.data or {}).get("health", {})
        return {
            "version": health.get("version"),
            "service_url": self.coordinator.api.base_url,
        }


class LogServiceControllerCountSensor(_ServiceEntity, SensorEntity):
    """Number of controllers the log service tracks."""

    _attr_name = "Tracked controllers"
    _attr_icon = "mdi:lightbulb-group"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self, entry: ConfigEntry, coordinator: LogServiceCoordinator
    ) -> None:
        super().__init__(entry, coordinator)
        self._attr_unique_id = f"{entry.entry_id}_log_service_controllers"

    @property
    def native_value(self) -> int:
        return len((self.coordinator.data or {}).get("controllers", []))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "controllers": [
                {
                    "ip": item.get("ip"),
                    "name": item.get("name") or item.get("hostname"),
                    "device_id": item.get("deviceId"),
                    "reachable": item.get("reachable"),
                    "firmware": item.get("gitVersion"),
                }
                for item in (self.coordinator.data or {}).get("controllers", [])
            ]
        }


class LogServiceTotalCrashesSensor(_ServiceEntity, SensorEntity):
    """Total crashes recorded by the log service."""

    _attr_name = "Crashes recorded"
    _attr_icon = "mdi:alert-circle-outline"

    def __init__(
        self, entry: ConfigEntry, coordinator: LogServiceCoordinator
    ) -> None:
        super().__init__(entry, coordinator)
        self._attr_unique_id = f"{entry.entry_id}_log_service_total_crashes"

    @property
    def native_value(self) -> int | None:
        data = self.coordinator.data or {}
        total = data.get("total_crashes")
        if isinstance(total, int):
            return total
        return len(data.get("crashes", []))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        base = self.coordinator.api.base_url
        return {
            "recent_crashes": [
                compact_crash(crash, base)
                for crash in (self.coordinator.data or {}).get("crashes", [])[
                    :_ATTR_CRASH_LIMIT
                ]
            ],
            "service_url": base,
        }


class _ControllerEntity(CoordinatorEntity[LogServiceCoordinator]):
    """Base for per-controller crash entities."""

    _attr_has_entity_name = True

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: LogServiceCoordinator,
        ip: str,
    ) -> None:
        super().__init__(coordinator)
        self._ip = ip
        self._attr_device_info = controller_device_info(
            hass, entry, coordinator, ip
        )


class ControllerCrashesSensor(_ControllerEntity, SensorEntity):
    """Recent crash count for one controller, with the crash list attached."""

    _attr_name = "Crashes"
    _attr_icon = "mdi:bug-outline"

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: LogServiceCoordinator,
        ip: str,
    ) -> None:
        super().__init__(hass, entry, coordinator, ip)
        self._attr_unique_id = f"{entry.entry_id}_crashes_{ip}"

    @property
    def native_value(self) -> int:
        return len(self.coordinator.crashes_for(self._ip))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        base = self.coordinator.api.base_url
        return {
            "ip": self._ip,
            "crashes": [
                compact_crash(crash, base)
                for crash in self.coordinator.crashes_for(self._ip)[
                    :_ATTR_CRASH_LIMIT
                ]
            ],
            "service_url": base,
        }


class ControllerLastCrashSensor(_ControllerEntity, SensorEntity):
    """Timestamp of the most recent crash of one controller."""

    _attr_name = "Last crash"
    _attr_icon = "mdi:clock-alert-outline"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: LogServiceCoordinator,
        ip: str,
    ) -> None:
        super().__init__(hass, entry, coordinator, ip)
        self._attr_unique_id = f"{entry.entry_id}_last_crash_{ip}"

    @property
    def native_value(self):
        crash = self.coordinator.latest_crash_for(self._ip)
        if not crash:
            return None
        return dt_util.parse_datetime(str(crash.get("receivedAt") or ""))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        crash = self.coordinator.latest_crash_for(self._ip)
        if not crash:
            return {"ip": self._ip}
        return {
            "ip": self._ip,
            **compact_crash(crash, self.coordinator.api.base_url),
        }


class ControllerCrashDecodeButton(_ControllerEntity, ButtonEntity):
    """Publish the controller's latest decoded backtrace as a notification."""

    _attr_name = "Show last crash decode"
    _attr_icon = "mdi:text-long"

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: LogServiceCoordinator,
        ip: str,
    ) -> None:
        super().__init__(hass, entry, coordinator, ip)
        self._attr_unique_id = f"{entry.entry_id}_crash_decode_{ip}"

    async def async_press(self) -> None:
        crash = self.coordinator.latest_crash_for(self._ip)
        if not crash:
            raise HomeAssistantError(
                f"No crash recorded for controller {self._ip}"
            )
        await async_notify_crash_decode(self.hass, self.coordinator, crash)
