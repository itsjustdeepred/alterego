"""Config flow for the Alterego integration."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import voluptuous as vol

from .api import AlteregoAPI, AlteregoAPIError, AlteregoAuthenticationError
from .const import (
    CONF_LOCAL_PASSWORD,
    CONF_LOCAL_URL,
    CONF_LOCAL_USERNAME,
    CONF_STATION_ID,
    CONF_STATION_NAME,
    DOMAIN,
    RESOURCE_ZONES,
)

_LOGGER = logging.getLogger(__name__)

STEP_USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): str,
        vol.Required(CONF_PASSWORD): str,
    }
)


async def _async_check_local(
    hass, url: str, username: str, password: str
) -> tuple[list[str], dict[str, str]]:
    """Stations a local bridge exposes, or the error to show."""
    api = AlteregoAPI(async_get_clientsession(hass), username, password, url)
    try:
        stations = await api.get_stations()
    except AlteregoAuthenticationError:
        return [], {"base": "invalid_auth_local"}
    except AlteregoAPIError as err:
        _LOGGER.debug("Bridge %s not reachable: %s", url, err)
        return [], {"base": "cannot_connect_local"}
    except Exception:
        _LOGGER.exception("Unexpected error while contacting the bridge")
        return [], {"base": "unknown"}
    ids = [s["statid"] for s in stations if isinstance(s, dict) and s.get("statid")]
    return ids, ({} if ids else {"base": "cannot_connect_local"})


LOCAL_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_LOCAL_URL): str,
        vol.Optional(CONF_LOCAL_USERNAME): str,
        vol.Optional(CONF_LOCAL_PASSWORD): str,
    }
)


def _local_input(user_input: Mapping[str, Any]) -> tuple[str, str, str]:
    """Bridge URL, username and password as typed in a form."""
    return (
        _normalize_url(user_input.get(CONF_LOCAL_URL) or ""),
        (user_input.get(CONF_LOCAL_USERNAME) or "").strip(),
        user_input.get(CONF_LOCAL_PASSWORD) or "",
    )


def _normalize_url(url: str) -> str:
    url = url.strip().rstrip("/")
    if url and "://" not in url:
        url = f"http://{url}"
    return url


def _station_name(user_input: Mapping[str, Any], station_id: str) -> str | None:
    """Custom name, or None when empty or equal to the station id."""
    name = (user_input.get(CONF_STATION_NAME) or "").strip()
    return name if name and name != station_id else None


class AlteregoConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up an Alterego station."""

    VERSION = 1

    def __init__(self) -> None:
        self._username = ""
        self._password = ""
        self._station_id = ""
        self._stations: list[str] = []
        self._local_url = ""
        self._local_username = ""
        self._local_password = ""

    async def _async_check(
        self, username: str, password: str, station_id: str | None = None
    ) -> tuple[AlteregoAPI | None, dict[str, str]]:
        """Log in and optionally check the station is readable; return errors."""
        api = AlteregoAPI(async_get_clientsession(self.hass), username, password)
        try:
            await api.authenticate()
        except AlteregoAuthenticationError:
            return None, {"base": "invalid_auth"}
        except AlteregoAPIError:
            return None, {"base": "cannot_connect"}
        except Exception:
            _LOGGER.exception("Unexpected error while authenticating")
            return None, {"base": "unknown"}

        if station_id is not None:
            try:
                await api.get_resource(station_id, RESOURCE_ZONES)
            except AlteregoAPIError as err:
                _LOGGER.debug("Station %s not accessible: %s", station_id, err)
                return None, {"base": "invalid_station"}
        return api, {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Cloud account or local bridge."""
        return self.async_show_menu(step_id="user", menu_options=["cloud", "local"])

    async def async_step_local(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the URL of a local bridge and its credentials."""
        errors: dict[str, str] = {}
        if user_input is not None:
            url, username, password = _local_input(user_input)
            stations, errors = await _async_check_local(
                self.hass, url, username, password
            )
            if not errors:
                self._local_url = url
                self._local_username = username
                self._local_password = password
                return await self._async_select_station(stations[0])

        return self.async_show_form(
            step_id="local",
            data_schema=self.add_suggested_values_to_schema(
                LOCAL_SCHEMA,
                {
                    CONF_LOCAL_URL: (user_input or {}).get(CONF_LOCAL_URL, "http://"),
                    CONF_LOCAL_USERNAME: (user_input or {}).get(CONF_LOCAL_USERNAME),
                },
            ),
            errors=errors,
        )

    async def async_step_cloud(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the account credentials."""
        errors: dict[str, str] = {}
        if user_input is not None:
            api, errors = await self._async_check(
                user_input[CONF_USERNAME], user_input[CONF_PASSWORD]
            )
            if api is not None:
                self._username = user_input[CONF_USERNAME]
                self._password = user_input[CONF_PASSWORD]
                try:
                    stations = await api.get_stations()
                except AlteregoAPIError as err:
                    _LOGGER.warning(
                        "Could not list stations, asking for the id: %s", err
                    )
                    stations = []
                self._stations = [s["statid"] for s in stations if s.get("statid")]
                if self._stations:
                    return await self.async_step_station_select()
                return await self.async_step_station()

        return self.async_show_form(
            step_id="cloud",
            data_schema=self.add_suggested_values_to_schema(
                STEP_USER_SCHEMA, {CONF_USERNAME: self._username}
            ),
            errors=errors,
        )

    async def async_step_station(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the station id when the account cannot list its stations."""
        errors: dict[str, str] = {}
        if user_input is not None:
            station_id = user_input[CONF_STATION_ID].strip().upper()
            _, errors = await self._async_check(
                self._username, self._password, station_id
            )
            if not errors:
                return await self._async_select_station(station_id)

        return self.async_show_form(
            step_id="station",
            data_schema=vol.Schema(
                {vol.Required(CONF_STATION_ID, default=self._station_id): str}
            ),
            errors=errors,
        )

    async def async_step_station_select(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick one of the stations of the account."""
        if user_input is not None:
            return await self._async_select_station(user_input[CONF_STATION_ID])

        return self.async_show_form(
            step_id="station_select",
            data_schema=vol.Schema(
                {vol.Required(CONF_STATION_ID): vol.In(self._stations)}
            ),
            description_placeholders={"count": str(len(self._stations))},
        )

    async def _async_select_station(self, station_id: str) -> ConfigFlowResult:
        self._station_id = station_id
        await self.async_set_unique_id(station_id)
        self._abort_if_unique_id_configured()
        return await self.async_step_station_name()

    async def async_step_station_name(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Optionally give the station a friendlier name."""
        if user_input is not None:
            name = _station_name(user_input, self._station_id)
            return self.async_create_entry(
                title=name or self._station_id,
                data={
                    CONF_USERNAME: self._username,
                    CONF_PASSWORD: self._password,
                    CONF_STATION_ID: self._station_id,
                    CONF_STATION_NAME: name,
                    CONF_LOCAL_URL: self._local_url or None,
                    CONF_LOCAL_USERNAME: self._local_username or None,
                    CONF_LOCAL_PASSWORD: self._local_password or None,
                },
            )

        return self.async_show_form(
            step_id="station_name",
            data_schema=vol.Schema({vol.Optional(CONF_STATION_NAME, default=""): str}),
            description_placeholders={"station_id": self._station_id},
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start re-authentication after the API rejected the credentials."""
        if entry_data.get(CONF_LOCAL_URL):
            return await self.async_step_reauth_local()
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_local(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the bridge credentials again."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            username = (user_input.get(CONF_LOCAL_USERNAME) or "").strip()
            password = user_input.get(CONF_LOCAL_PASSWORD) or ""
            _, errors = await _async_check_local(
                self.hass, entry.data[CONF_LOCAL_URL], username, password
            )
            if not errors:
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={
                        CONF_LOCAL_USERNAME: username or None,
                        CONF_LOCAL_PASSWORD: password or None,
                    },
                )

        return self.async_show_form(
            step_id="reauth_local",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(
                    {
                        vol.Required(CONF_LOCAL_USERNAME): str,
                        vol.Required(CONF_LOCAL_PASSWORD): str,
                    }
                ),
                {CONF_LOCAL_USERNAME: entry.data.get(CONF_LOCAL_USERNAME) or ""},
            ),
            errors=errors,
            description_placeholders={"url": entry.data[CONF_LOCAL_URL]},
        )

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for new credentials."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            _, errors = await self._async_check(
                user_input[CONF_USERNAME],
                user_input[CONF_PASSWORD],
                entry.data[CONF_STATION_ID],
            )
            if not errors:
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={
                        CONF_USERNAME: user_input[CONF_USERNAME],
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                    },
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=self.add_suggested_values_to_schema(
                STEP_USER_SCHEMA, {CONF_USERNAME: entry.data[CONF_USERNAME]}
            ),
            errors=errors,
            description_placeholders={"station_id": entry.data[CONF_STATION_ID]},
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change credentials and name of an existing station."""
        entry = self._get_reconfigure_entry()
        if entry.data.get(CONF_LOCAL_URL):
            # The bridge address and credentials live in the options.
            return self.async_abort(reason="reconfigure_local")
        station_id = entry.data[CONF_STATION_ID]
        errors: dict[str, str] = {}
        if user_input is not None:
            _, errors = await self._async_check(
                user_input[CONF_USERNAME], user_input[CONF_PASSWORD], station_id
            )
            if not errors:
                name = _station_name(user_input, station_id)
                return self.async_update_reload_and_abort(
                    entry,
                    title=name or station_id,
                    data_updates={
                        CONF_USERNAME: user_input[CONF_USERNAME],
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                        CONF_STATION_NAME: name,
                    },
                )

        schema = STEP_USER_SCHEMA.extend({vol.Optional(CONF_STATION_NAME): str})
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                schema,
                {
                    CONF_USERNAME: entry.data[CONF_USERNAME],
                    CONF_STATION_NAME: entry.data.get(CONF_STATION_NAME) or "",
                },
            ),
            errors=errors,
            description_placeholders={"station_id": station_id},
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> AlteregoOptionsFlow:
        return AlteregoOptionsFlow()


class AlteregoOptionsFlow(OptionsFlow):
    """Rename the station, switch between cloud and local bridge."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self.config_entry
        station_id = entry.data[CONF_STATION_ID]
        errors: dict[str, str] = {}
        if user_input is not None:
            name = _station_name(user_input, station_id)
            url, username, password = _local_input(user_input)
            if url and not password:
                # Left empty: keep the stored password (it is never shown).
                password = entry.data.get(CONF_LOCAL_PASSWORD) or ""
            if url:
                stations, errors = await _async_check_local(
                    self.hass, url, username, password
                )
                if not errors and station_id not in stations:
                    errors = {"base": "invalid_station"}
            elif not entry.data.get(CONF_USERNAME):
                # Set up without an account: there is no cloud to fall back to.
                errors = {"base": "local_required"}
            if not errors:
                self.hass.config_entries.async_update_entry(
                    entry,
                    title=name or station_id,
                    data={
                        **entry.data,
                        CONF_STATION_NAME: name,
                        CONF_LOCAL_URL: url or None,
                        CONF_LOCAL_USERNAME: (username or None) if url else None,
                        CONF_LOCAL_PASSWORD: (password or None) if url else None,
                    },
                )
                # Reload so the device name and the connection are picked up.
                self.hass.config_entries.async_schedule_reload(entry.entry_id)
                return self.async_create_entry(data={})

        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(
                    {
                        vol.Optional(CONF_STATION_NAME): str,
                        vol.Optional(CONF_LOCAL_URL): str,
                        vol.Optional(CONF_LOCAL_USERNAME): str,
                        vol.Optional(CONF_LOCAL_PASSWORD): str,
                    }
                ),
                {
                    CONF_STATION_NAME: entry.data.get(CONF_STATION_NAME) or "",
                    CONF_LOCAL_URL: entry.data.get(CONF_LOCAL_URL) or "",
                    CONF_LOCAL_USERNAME: entry.data.get(CONF_LOCAL_USERNAME) or "",
                },
            ),
            errors=errors,
            description_placeholders={"station_id": station_id},
        )
