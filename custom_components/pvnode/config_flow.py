"""Config flow for the pvnode integration."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_API_KEY
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .api import (
    PvnodeApiClient,
    PvnodeAuthError,
    PvnodeConnectionError,
    PvnodeError,
    PvnodePlanError,
)
from .const import (
    CONF_ENTRY_TYPE,
    CONF_SITE_ID,
    CONF_STRING_ID,
    CONF_STRING_INDEX,
    CONF_TIMEZONE,
    DEFAULT_BASE_URL,
    DOMAIN,
    ENTRY_TYPE_SURFACE,
)
from .surface import (
    is_surface_entry,
    loaded_site_data,
    string_id_of,
    surface_unique_id,
)

# Separates the site from the string in the surface picker's option values.
_SURFACE_SEPARATOR = "|"

_LOGGER = logging.getLogger(__name__)


class PvnodeConfigFlow(ConfigFlow, domain=DOMAIN):
    """Add a site (API key, then pick a site) or a roof surface of an existing site."""

    VERSION = 1

    def __init__(self) -> None:
        """Set up the transient state carried between steps."""
        self._api_key: str = ""
        self._sites: list[dict[str, Any]] = []
        # Surface picker option value -> (unique id, entry data, title).
        self._surfaces: dict[str, tuple[str, dict[str, Any], str]] = {}

    async def _async_fetch_sites(self) -> dict[str, str]:
        """Validate the key by listing the account's sites.

        `GET /v2/sites/` is open on every plan and is not counted against the forecast
        request quota, so this is free to call here.
        """
        client = PvnodeApiClient(
            async_get_clientsession(self.hass), self._api_key, DEFAULT_BASE_URL
        )
        try:
            self._sites = await client.async_list_sites()
        except PvnodeAuthError:
            return {"base": "invalid_auth"}
        except PvnodePlanError as err:
            _LOGGER.debug("pvnode plan rejected the sites call: %s", err)
            return {"base": "no_access"}
        except PvnodeConnectionError:
            return {"base": "cannot_connect"}
        except PvnodeError:
            return {"base": "unknown"}
        except Exception:
            _LOGGER.exception("Unexpected error while listing pvnode sites")
            return {"base": "unknown"}

        if not self._sites:
            return {"base": "no_sites"}
        return {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Offer a roof surface once a site is set up, otherwise go to the API key.

        A new user only ever sees the API key form: roof surfaces need a loaded site
        to read their strings from, so the choice only exists once there is one.
        """
        if self._loaded_site_entries():
            return self.async_show_menu(
                step_id="user", menu_options=["api_key", "surface"]
            )
        return await self.async_step_api_key(user_input)

    async def async_step_api_key(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the API key."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._api_key = user_input[CONF_API_KEY].strip()

            errors = await self._async_fetch_sites()
            if not errors:
                return await self.async_step_site()

        return self.async_show_form(
            step_id="api_key",
            data_schema=vol.Schema({vol.Required(CONF_API_KEY): str}),
            errors=errors,
        )

    async def async_step_site(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick one of the account's sites."""
        if user_input is not None:
            return await self._async_create(user_input[CONF_SITE_ID])

        if len(self._sites) == 1:
            return await self._async_create(self._sites[0]["id"])

        options = [
            SelectOptionDict(value=site["id"], label=site.get("name") or site["id"])
            for site in self._sites
        ]
        return self.async_show_form(
            step_id="site",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_SITE_ID): SelectSelector(
                        SelectSelectorConfig(
                            options=options, mode=SelectSelectorMode.DROPDOWN
                        )
                    )
                }
            ),
        )

    async def _async_create(self, site_id: str) -> ConfigFlowResult:
        """Create the entry for `site_id`."""
        await self.async_set_unique_id(site_id)
        self._abort_if_unique_id_configured()

        site = next((s for s in self._sites if s["id"] == site_id), {})
        title = site.get("name") or f"pvnode {site_id}"

        return self.async_create_entry(
            title=title,
            data={
                CONF_API_KEY: self._api_key,
                CONF_SITE_ID: site_id,
                # Timestamps are fetched in UTC, so the site's own zone is the only way
                # to resolve which `daily` entry is "today".
                CONF_TIMEZONE: site.get("timezone"),
            },
        )

    # -- roof surfaces -----------------------------------------------------

    def _loaded_site_entries(self) -> list[ConfigEntry]:
        """Site entries whose forecast is available to read strings from."""
        return [
            entry
            for entry in self._async_current_entries(include_ignore=False)
            if loaded_site_data(entry) is not None
        ]

    def _surface_choices(self) -> list[SelectOptionDict]:
        """Every string of every loaded site that has no surface entry yet."""
        configured = {
            entry.unique_id
            for entry in self._async_current_entries(include_ignore=False)
        }
        self._surfaces = {}
        options: list[SelectOptionDict] = []
        for site_entry in self._loaded_site_entries():
            data = loaded_site_data(site_entry)
            if data is None:
                continue
            site_id = site_entry.data[CONF_SITE_ID]
            for index in data.string_indexes:
                string_id = string_id_of(data.strings[index])
                key = string_id if string_id is not None else f"index{index}"
                unique_id = surface_unique_id(site_id, key)
                if unique_id in configured:
                    continue
                title = _surface_title(
                    site_entry.title, data.string_names.get(index), index
                )
                value = _SURFACE_SEPARATOR.join((site_id, key))
                self._surfaces[value] = (
                    unique_id,
                    {
                        CONF_ENTRY_TYPE: ENTRY_TYPE_SURFACE,
                        CONF_SITE_ID: site_id,
                        CONF_STRING_ID: string_id,
                        CONF_STRING_INDEX: index,
                    },
                    title,
                )
                options.append(SelectOptionDict(value=value, label=title))
        return options

    async def async_step_surface(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick one roof surface of a set-up site to get its own forecast entry."""
        if user_input is not None and user_input.get("surface") in self._surfaces:
            unique_id, data, title = self._surfaces[user_input["surface"]]
            await self.async_set_unique_id(unique_id)
            self._abort_if_unique_id_configured()
            return self.async_create_entry(title=title, data=data)

        options = self._surface_choices()
        if not options:
            return self.async_abort(reason="no_surfaces_available")

        return self.async_show_form(
            step_id="surface",
            data_schema=vol.Schema(
                {
                    vol.Required("surface"): SelectSelector(
                        SelectSelectorConfig(
                            options=options, mode=SelectSelectorMode.DROPDOWN
                        )
                    )
                }
            ),
        )

    # -- reauth / reconfigure ----------------------------------------------

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """Start reauth after the key was rejected."""
        if is_surface_entry(self._get_reauth_entry()):
            return self.async_abort(reason="not_supported")
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for a fresh API key and verify it against the same site."""
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()

        if user_input is not None:
            self._api_key = user_input[CONF_API_KEY].strip()

            errors = await self._async_fetch_sites()
            if not errors:
                site_id = entry.data[CONF_SITE_ID]
                if not any(site["id"] == site_id for site in self._sites):
                    errors["base"] = "site_not_found"
                else:
                    return self.async_update_reload_and_abort(
                        entry, data_updates={CONF_API_KEY: self._api_key}
                    )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_API_KEY): str}),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user swap the API key of an existing entry.

        The site itself is deliberately not offered. The entry's unique id *is* the
        site id, and repointing it would leave every entity, its history and the Energy
        dashboard link attached to an entry that now describes a different plant. A
        second site is a second entry.
        """
        errors: dict[str, str] = {}
        entry = self._get_reconfigure_entry()
        # Home Assistant offers "Reconfigure" on every entry of the integration. A
        # roof surface has no key of its own: it follows its site.
        if is_surface_entry(entry):
            return self.async_abort(reason="not_supported")
        site_id = entry.data[CONF_SITE_ID]

        if user_input is not None:
            self._api_key = user_input[CONF_API_KEY].strip()

            errors = await self._async_fetch_sites()
            if not errors:
                site = next((s for s in self._sites if s["id"] == site_id), None)
                if site is None:
                    errors["base"] = "site_not_found"
                else:
                    return self.async_update_reload_and_abort(
                        entry,
                        data_updates={
                            CONF_API_KEY: self._api_key,
                            CONF_TIMEZONE: site.get("timezone"),
                        },
                    )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_API_KEY, default=entry.data.get(CONF_API_KEY, "")
                    ): str,
                }
            ),
            errors=errors,
            description_placeholders={"site": entry.title},
        )


def _surface_title(
    site_title: str, placeholders: dict[str, str] | None, index: int
) -> str:
    """Entry title of a roof surface, matching the name of its device under the site.

    The Energy dashboard lists forecast entries by title alone, so the site has to be in
    it. The title is fixed at creation; renaming it in Home Assistant is always possible.
    """
    if not placeholders:
        return f"{site_title} · Array {index + 1}"
    title = (
        f"{site_title} · {placeholders['direction']} {placeholders['slope']}° · "
        f"{placeholders['power']} kWp"
    )
    if position := placeholders.get("position"):
        title += f" #{position}"
    return title
