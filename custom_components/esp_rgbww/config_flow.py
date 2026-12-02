"""Config flow for Lightinator (ESP RGBWW)."""

from __future__ import annotations

import logging
from typing import Any

import aiohttp
import voluptuous as vol
from homeassistant.components import zeroconf
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    CONF_CHIP_ID,
    CONF_DEVICE_NAME,
    CONF_ENTRY_TYPE,
    CONF_LOG_SERVICE_URL,
    DEFAULT_LOG_SERVICE_URL,
    DEFAULT_PORT,
    DOMAIN,
    ENTRY_TYPE_LOG_SERVICE,
    LOG_SERVICE_MDNS_TYPE,
)
from .log_service import LogServiceApi, is_log_service_entry
from .options_flow import LightinatorOptionsFlow
from .rpc import RpcAuthenticationError, websocket_request

_LOGGER = logging.getLogger(__name__)


async def _fetch_device_name(
    session: aiohttp.ClientSession,
    host: str,
    port: int,
    password: str,
) -> str:
    """Read the configured hostname from GET /config."""
    auth = aiohttp.BasicAuth("", password) if password else None
    url = f"http://{host}:{port}/config"
    try:
        async with session.get(
            url, auth=auth, timeout=aiohttp.ClientTimeout(total=6)
        ) as resp:
            resp.raise_for_status()
            config = await resp.json()
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        _LOGGER.debug("Unable to read Lightinator hostname from /config: %s", err)
        return ""

    general = config.get("general", {}) if isinstance(config, dict) else {}
    device_name = general.get("device_name", "") if isinstance(general, dict) else ""
    return device_name.strip() if isinstance(device_name, str) else ""


class LightinatorConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Lightinator."""

    VERSION = 1

    @staticmethod
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        if is_log_service_entry(config_entry):
            return LogServiceOptionsFlow(config_entry)
        return LightinatorOptionsFlow(config_entry)

    def __init__(self) -> None:
        self._host: str = ""
        self._port: int = DEFAULT_PORT
        self._name: str = ""
        self._chip_id: str = ""
        self._log_service_url: str = ""

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose between adding a controller or a log service.

        ``discover_cluster`` initialises this flow with controller data
        directly, so such input is forwarded to the controller step.
        """
        if user_input is not None and CONF_HOST in user_input:
            return await self.async_step_controller(user_input)

        return self.async_show_menu(
            step_id="user",
            menu_options=["controller", "log_service"],
        )

    async def async_step_controller(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle manual IP / hostname entry."""
        errors: dict[str, str] = {}

        if user_input is not None:
            host = user_input[CONF_HOST]
            port = user_input.get(CONF_PORT, DEFAULT_PORT)
            password = user_input.get(CONF_PASSWORD, "")
            fallback_name = str(user_input.get(CONF_DEVICE_NAME, "")).strip()
            session = async_get_clientsession(self.hass)

            try:
                info = await websocket_request(
                    session, host, port, password, "info", {"sparse": "false"}
                )
            except RpcAuthenticationError:
                errors["base"] = "invalid_auth"
            except (aiohttp.ClientError, TimeoutError):
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error during device validation")
                errors["base"] = "unknown"
            else:
                chip_id = str(
                    info.get("device", {}).get("deviceid")
                    or info.get("deviceid", host)
                )
                await self.async_set_unique_id(chip_id)
                self._abort_if_unique_id_configured()

                configured_name = await _fetch_device_name(
                    session, host, port, password
                )
                device_name = configured_name or fallback_name or host
                return self.async_create_entry(
                    title=device_name,
                    data={
                        CONF_HOST: host,
                        CONF_PORT: port,
                        CONF_PASSWORD: password,
                        CONF_CHIP_ID: chip_id,
                        CONF_DEVICE_NAME: device_name,
                    },
                )

        return self.async_show_form(
            step_id="controller",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST): str,
                    vol.Optional(CONF_PORT, default=DEFAULT_PORT): int,
                    vol.Optional(CONF_PASSWORD, default=""): str,
                }
            ),
            errors=errors,
        )

    async def _async_validate_log_service(self, url: str) -> str:
        """Check the log service health endpoint; return the normalised URL."""
        url = url.strip().rstrip("/")
        if not url.startswith(("http://", "https://")):
            url = f"http://{url}"
        api = LogServiceApi(async_get_clientsession(self.hass), url)
        health = await api.get_health()
        if not isinstance(health, dict) or "status" not in health:
            raise ValueError("Unexpected health response")
        return url

    async def async_step_log_service(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle manual log service URL entry."""
        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                url = await self._async_validate_log_service(
                    user_input[CONF_LOG_SERVICE_URL]
                )
            except (aiohttp.ClientError, TimeoutError, ValueError):
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error validating log service")
                errors["base"] = "unknown"
            else:
                await self.async_set_unique_id(f"log_service::{url}")
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title="Lightinator Log Service",
                    data={
                        CONF_ENTRY_TYPE: ENTRY_TYPE_LOG_SERVICE,
                        CONF_LOG_SERVICE_URL: url,
                    },
                )

        return self.async_show_form(
            step_id="log_service",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_LOG_SERVICE_URL, default=DEFAULT_LOG_SERVICE_URL
                    ): str,
                }
            ),
            errors=errors,
        )

    async def async_step_zeroconf(
        self, discovery_info: zeroconf.ZeroconfServiceInfo
    ) -> ConfigFlowResult:
        """Handle a device or log service discovered via mDNS."""
        if discovery_info.type == LOG_SERVICE_MDNS_TYPE:
            return await self._async_step_zeroconf_log_service(discovery_info)

        self._host = discovery_info.host
        self._port = discovery_info.port or DEFAULT_PORT
        self._name = (
            discovery_info.properties.get("fn")
            or discovery_info.name.split(".")[0]
        )

        chip_id = discovery_info.properties.get("id", "")
        if chip_id:
            await self.async_set_unique_id(chip_id)
            self._abort_if_unique_id_configured(
                updates={CONF_HOST: self._host, CONF_PORT: self._port}
            )
            self._chip_id = chip_id

        self.context["title_placeholders"] = {
            "name": self._name,
            "host": self._host,
        }
        return await self.async_step_zeroconf_confirm()

    async def _async_step_zeroconf_log_service(
        self, discovery_info: zeroconf.ZeroconfServiceInfo
    ) -> ConfigFlowResult:
        """Handle a log service discovered via mDNS."""
        host = discovery_info.host
        if ":" in host:  # IPv6 literal
            host = f"[{host}]"
        port = discovery_info.port or 4821
        url = f"http://{host}:{port}"

        hostname = (discovery_info.hostname or "").rstrip(".")
        await self.async_set_unique_id(
            f"log_service::{hostname or discovery_info.host}"
        )
        self._abort_if_unique_id_configured(
            updates={CONF_LOG_SERVICE_URL: url}
        )

        self._log_service_url = url
        self.context["title_placeholders"] = {
            "name": "Lightinator Log Service",
            "host": discovery_info.host,
        }
        return await self.async_step_log_service_confirm()

    async def async_step_log_service_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm a discovered log service."""
        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                url = await self._async_validate_log_service(
                    self._log_service_url
                )
            except (aiohttp.ClientError, TimeoutError, ValueError):
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error validating log service")
                errors["base"] = "unknown"
            else:
                return self.async_create_entry(
                    title="Lightinator Log Service",
                    data={
                        CONF_ENTRY_TYPE: ENTRY_TYPE_LOG_SERVICE,
                        CONF_LOG_SERVICE_URL: url,
                    },
                )

        return self.async_show_form(
            step_id="log_service_confirm",
            description_placeholders={"url": self._log_service_url},
            errors=errors,
        )

    async def async_step_zeroconf_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm a discovered controller and optionally accept its password."""
        errors: dict[str, str] = {}

        if user_input is not None:
            password = user_input.get(CONF_PASSWORD, "")
            session = async_get_clientsession(self.hass)
            try:
                info = await websocket_request(
                    session,
                    self._host,
                    self._port,
                    password,
                    "info",
                    {"sparse": "false"},
                )
            except RpcAuthenticationError:
                errors["base"] = "invalid_auth"
            except (aiohttp.ClientError, TimeoutError):
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error during device validation")
                errors["base"] = "unknown"
            else:
                chip_id = str(
                    info.get("device", {}).get("deviceid")
                    or info.get("deviceid", self._host)
                )
                if not self._chip_id:
                    await self.async_set_unique_id(chip_id)
                    self._abort_if_unique_id_configured()

                configured_name = await _fetch_device_name(
                    session, self._host, self._port, password
                )
                device_name = configured_name or self._name or self._host
                return self.async_create_entry(
                    title=device_name,
                    data={
                        CONF_HOST: self._host,
                        CONF_PORT: self._port,
                        CONF_PASSWORD: password,
                        CONF_CHIP_ID: chip_id,
                        CONF_DEVICE_NAME: device_name,
                    },
                )

        return self.async_show_form(
            step_id="zeroconf_confirm",
            data_schema=vol.Schema({vol.Optional(CONF_PASSWORD, default=""): str}),
            description_placeholders={"name": self._name, "host": self._host},
            errors=errors,
        )


class LogServiceOptionsFlow(OptionsFlow):
    """Options flow for a log service entry: change the service URL."""

    def __init__(self, config_entry: ConfigEntry) -> None:
        self._entry = config_entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self.async_step_log_service(user_input)

    async def async_step_log_service(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Validate a new URL, store it, and reload the entry."""
        errors: dict[str, str] = {}

        if user_input is not None:
            url = user_input[CONF_LOG_SERVICE_URL].strip().rstrip("/")
            if not url.startswith(("http://", "https://")):
                url = f"http://{url}"
            api = LogServiceApi(async_get_clientsession(self.hass), url)
            try:
                health = await api.get_health()
                if not isinstance(health, dict) or "status" not in health:
                    raise ValueError("Unexpected health response")
            except (aiohttp.ClientError, TimeoutError, ValueError):
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error validating log service")
                errors["base"] = "unknown"
            else:
                if url != self._entry.data.get(CONF_LOG_SERVICE_URL):
                    self.hass.config_entries.async_update_entry(
                        self._entry,
                        data={**self._entry.data, CONF_LOG_SERVICE_URL: url},
                    )
                    self.hass.config_entries.async_schedule_reload(
                        self._entry.entry_id
                    )
                return self.async_create_entry(
                    title="", data=dict(self._entry.options)
                )

        return self.async_show_form(
            step_id="log_service",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_LOG_SERVICE_URL,
                        default=self._entry.data.get(
                            CONF_LOG_SERVICE_URL, DEFAULT_LOG_SERVICE_URL
                        ),
                    ): str,
                }
            ),
            errors=errors,
        )
