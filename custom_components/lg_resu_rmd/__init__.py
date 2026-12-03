"""LG RESU Prime local diagnostics from the RMD's web pages (read-only)."""

from __future__ import annotations

import aiohttp

from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import (
    async_create_clientsession,
    async_get_clientsession,
)

from .coordinator import RmdConfigEntry, RmdCoordinator
from .rmd import RmdClient

PLATFORMS = [Platform.BINARY_SENSOR, Platform.SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: RmdConfigEntry) -> bool:
    """Set up one pack."""
    client = create_client(hass, entry.data)
    if client.has_credentials:
        entry.async_on_unload(client.session.close)
    coordinator = RmdCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


def create_client(hass: HomeAssistant, data) -> RmdClient:
    """A client for the pack; with credentials, on its own cookie session.

    The RMD's session cookie is set for a bare IP address, which aiohttp only
    keeps with ``CookieJar(unsafe=True)``; a session per pack also keeps each
    pack's cookie separate. The caller closes that session.
    """
    password = data.get(CONF_PASSWORD)
    if not password:
        return RmdClient(async_get_clientsession(hass), data[CONF_HOST])
    session = async_create_clientsession(
        hass, auto_cleanup=False, cookie_jar=aiohttp.CookieJar(unsafe=True)
    )
    return RmdClient(
        session, data[CONF_HOST], username=data.get(CONF_USERNAME), password=password
    )


async def async_unload_entry(hass: HomeAssistant, entry: RmdConfigEntry) -> bool:
    """Unload one pack."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_options_updated(hass: HomeAssistant, entry: RmdConfigEntry) -> None:
    """Reload so a new poll interval takes effect."""
    await hass.config_entries.async_reload(entry.entry_id)
