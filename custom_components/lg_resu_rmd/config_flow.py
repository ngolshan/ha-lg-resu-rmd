"""Config and options flows: one entry per pack, set up by IP."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
)

from .const import (
    CONF_AUTO_DETECT,
    CONF_LINKED_ENTITY,
    CONF_SCAN_INTERVAL,
    DEFAULT_NAME,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_USERNAME,
    DOMAIN,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
    auto_detect,
    linked_entity,
)
from .matcher import rank_candidates
from .rmd import RmdAuthError, RmdConnectionError, RmdInfo, RmdResponseError, to_float


class RmdConfigFlow(ConfigFlow, domain=DOMAIN):
    """Add a pack by its RMD's IP address."""

    VERSION = 1

    def __init__(self) -> None:
        self._pending: dict[str, Any] = {}

    async def _async_probe(
        self, data: Mapping[str, Any]
    ) -> tuple[RmdInfo | None, dict[str, str]]:
        from . import create_client

        client = create_client(self.hass, data)
        try:
            info = await client.async_get_info()
            await client.async_get_bms_data()
        except RmdAuthError:
            return None, {
                "base": "invalid_auth" if client.has_credentials else "auth_required"
            }
        except RmdConnectionError:
            return None, {"base": "cannot_connect"}
        except RmdResponseError:
            return None, {"base": "invalid_response"}
        finally:
            if client.has_credentials:
                await client.session.close()
        return info, {}

    async def _async_create(
        self, info: RmdInfo, data: dict[str, Any], title: str
    ) -> ConfigFlowResult:
        await self.async_set_unique_id(info.serial)
        self._abort_if_unique_id_configured(updates=data)
        return self.async_create_entry(title=title, data=data)

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            info, errors = await self._async_probe({CONF_HOST: host})
            if errors.get("base") == "auth_required":
                # Newer RMD firmware: ask for the web UI login next.
                self._pending = {
                    CONF_HOST: host,
                    CONF_NAME: user_input[CONF_NAME].strip(),
                }
                return await self.async_step_credentials()
            if info is not None:
                return await self._async_create(
                    info, {CONF_HOST: host}, user_input[CONF_NAME].strip()
                )
        schema = vol.Schema(
            {
                vol.Required(CONF_HOST): str,
                vol.Required(CONF_NAME, default=DEFAULT_NAME): str,
            }
        )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            errors=errors,
        )

    async def async_step_credentials(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The RMD's firmware requires a login (seen on RMD 4.3.0)."""
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {
                CONF_HOST: self._pending[CONF_HOST],
                CONF_USERNAME: user_input[CONF_USERNAME].strip(),
                CONF_PASSWORD: user_input[CONF_PASSWORD],
            }
            info, errors = await self._async_probe(data)
            if info is not None:
                return await self._async_create(info, data, self._pending[CONF_NAME])
        return self.async_show_form(
            step_id="credentials",
            data_schema=_credentials_schema(user_input),
            description_placeholders={"host": self._pending[CONF_HOST]},
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """The RMD asks for a login, or rejected the saved one."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            updates = {
                CONF_USERNAME: user_input[CONF_USERNAME].strip(),
                CONF_PASSWORD: user_input[CONF_PASSWORD],
            }
            info, errors = await self._async_probe({**entry.data, **updates})
            if info is not None:
                await self.async_set_unique_id(info.serial)
                self._abort_if_unique_id_mismatch(reason="wrong_pack")
                return self.async_update_reload_and_abort(entry, data_updates=updates)
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=_credentials_schema(user_input or entry.data),
            description_placeholders={"name": entry.title},
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the IP address of an existing pack."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            info, errors = await self._async_probe({**entry.data, CONF_HOST: host})
            if info is not None:
                await self.async_set_unique_id(info.serial)
                self._abort_if_unique_id_mismatch(reason="wrong_pack")
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_HOST: host}
                )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {vol.Required(CONF_HOST, default=entry.data[CONF_HOST]): str}
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return RmdOptionsFlow()


def _credentials_schema(suggested: Mapping[str, Any] | None) -> vol.Schema:
    username = (suggested or {}).get(CONF_USERNAME) or DEFAULT_USERNAME
    return vol.Schema(
        {
            vol.Required(CONF_USERNAME, default=username): str,
            vol.Required(CONF_PASSWORD): str,
        }
    )


class RmdOptionsFlow(OptionsFlow):
    """Poll interval and the inverter link."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self.config_entry
        current = linked_entity(entry)
        if user_input is not None:
            return self.async_create_entry(
                data={
                    CONF_SCAN_INTERVAL: int(user_input[CONF_SCAN_INTERVAL]),
                    CONF_LINKED_ENTITY: user_input.get(CONF_LINKED_ENTITY) or "",
                    CONF_AUTO_DETECT: user_input[CONF_AUTO_DETECT],
                }
            )

        # Offer battery-SoC sensors, nearest to this pack's SoC first.
        soc = None
        coordinator = getattr(entry, "runtime_data", None)
        if coordinator is not None and coordinator.data:
            soc = to_float(coordinator.data.get("SOC"))
        ranked = [
            eid
            for _, eid in rank_candidates(self.hass, soc if soc is not None else 0.0)
        ]
        if soc is None:
            ranked.sort()
        if current and current not in ranked:
            ranked.insert(0, current)

        schema = vol.Schema(
            {
                vol.Required(CONF_SCAN_INTERVAL): NumberSelector(
                    NumberSelectorConfig(
                        min=MIN_SCAN_INTERVAL,
                        max=MAX_SCAN_INTERVAL,
                        step=1,
                        unit_of_measurement="s",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Optional(CONF_LINKED_ENTITY): EntitySelector(
                    EntitySelectorConfig(domain="sensor", include_entities=ranked)
                ),
                vol.Required(CONF_AUTO_DETECT, default=auto_detect(entry)): bool,
            }
        )
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                schema,
                {
                    CONF_SCAN_INTERVAL: entry.options.get(
                        CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
                    ),
                    CONF_LINKED_ENTITY: current,
                },
            ),
        )
