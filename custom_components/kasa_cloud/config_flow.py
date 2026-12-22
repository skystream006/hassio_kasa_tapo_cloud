"""Config flow for the TP-Link Kasa and Tapo Cloud integration."""
from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .cloud_api import (
    ACCOUNT_TYPE_KASA,
    ACCOUNT_TYPE_TAPO,
    KasaCloudAuthError,
    KasaCloudClient,
    KasaCloudError,
)
from .const import CONF_ACCOUNT_TYPE, DOMAIN

_LOGGER = logging.getLogger(__name__)

STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): str,
        vol.Required(CONF_PASSWORD): str,
    }
)

STEP_REAUTH_DATA_SCHEMA = vol.Schema({vol.Required(CONF_PASSWORD): str})

ACCOUNT_TITLES = {ACCOUNT_TYPE_KASA: "Kasa Cloud", ACCOUNT_TYPE_TAPO: "Tapo Cloud"}


def _unique_id(account_type: str, username: str) -> str:
    """Kasa keeps the bare username so entries from earlier versions still match."""
    username = username.strip().lower()
    if account_type == ACCOUNT_TYPE_KASA:
        return username
    return f"{account_type}:{username}"


class KasaCloudConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for TP-Link Kasa and Tapo Cloud."""

    VERSION = 1

    async def _async_check_credentials(
        self,
        username: str,
        password: str,
        account_type: str,
        *,
        verify_device: bool = True,
    ) -> str | None:
        """Return an error key, or ``None`` when the credentials work.

        Upstream reported every failure as "cannot_connect", so a typo'd
        password looked like a network problem and every retry was another
        real login attempt against TP-Link.
        """
        client = KasaCloudClient(
            username,
            password,
            async_get_clientsession(self.hass),
            account_type=account_type,
        )
        try:
            devices = [device for device in await client.get_devices() if device.device_id]
            if not devices:
                return "no_devices_found"
            if account_type == ACCOUNT_TYPE_TAPO and verify_device:
                for device in devices:
                    try:
                        await device.update(include_emeter=False)
                    except KasaCloudAuthError:
                        raise
                    except KasaCloudError:
                        continue
                    return None
                return "tapo_unreachable"
        except KasaCloudAuthError:
            return "invalid_auth"
        except KasaCloudError:
            return "cannot_connect"
        except Exception:  # noqa: BLE001 - unexpected, but must not leak a traceback
            _LOGGER.exception("Unexpected error validating TP-Link cloud credentials")
            return "unknown"
        return None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose which TP-Link app's sign-in to use."""
        return self.async_show_menu(
            step_id="user", menu_options=[ACCOUNT_TYPE_KASA, ACCOUNT_TYPE_TAPO]
        )

    async def async_step_kasa(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Sign in as the Kasa app."""
        return await self._async_step_credentials(ACCOUNT_TYPE_KASA, user_input)

    async def async_step_tapo(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Sign in as the Tapo app."""
        return await self._async_step_credentials(ACCOUNT_TYPE_TAPO, user_input)

    async def _async_step_credentials(
        self, account_type: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            username = user_input[CONF_USERNAME]
            # Deliberately outside the error handling below: the AbortFlow this
            # raises must propagate, not be reported as a connection error.
            await self.async_set_unique_id(_unique_id(account_type, username))
            self._abort_if_unique_id_configured()

            error = await self._async_check_credentials(
                username, user_input[CONF_PASSWORD], account_type
            )
            if error is None:
                return self.async_create_entry(
                    title=f"{ACCOUNT_TITLES[account_type]} ({username})",
                    data={**user_input, CONF_ACCOUNT_TYPE: account_type},
                )
            errors["base"] = error

        return self.async_show_form(
            step_id=account_type,
            data_schema=STEP_USER_DATA_SCHEMA,
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Handle re-authentication after the cloud rejects our credentials."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Prompt for a new password."""
        errors: dict[str, str] = {}
        # Not `assert`: assertions are stripped under `python -O`.
        entry = self._get_reauth_entry()
        if entry is None:
            return self.async_abort(reason="reauth_failed")

        if user_input is not None:
            error = await self._async_check_credentials(
                entry.data[CONF_USERNAME],
                user_input[CONF_PASSWORD],
                entry.data.get(CONF_ACCOUNT_TYPE, ACCOUNT_TYPE_KASA),
                verify_device=False,
            )
            if error is None:
                return self.async_update_reload_and_abort(
                    entry,
                    data={**entry.data, CONF_PASSWORD: user_input[CONF_PASSWORD]},
                )
            errors["base"] = error

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=STEP_REAUTH_DATA_SCHEMA,
            description_placeholders={"username": entry.data[CONF_USERNAME]},
            errors=errors,
        )
