"""Coordinator: per pack per poll, one /getbmsdata request then one /showapinfo."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    CONF_LINKED_ENTITY,
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    RETRY_DELAY,
    auto_detect,
    linked_entity,
)
from .matcher import SocLinkLearner, soc_candidates
from .rmd import RmdAuthError, RmdClient, RmdError, RmdInfo, RmdWifi, to_float

_LOGGER = logging.getLogger(__name__)

type RmdConfigEntry = ConfigEntry[RmdCoordinator]


class RmdCoordinator(DataUpdateCoordinator[dict[str, str]]):
    """Polls one RMD; data is the /getbmsdata page as {name: value}.

    The Wi-Fi link from /showapinfo is kept in `wifi`, None when that read
    failed; it never fails the update.
    """

    config_entry: RmdConfigEntry
    info: RmdInfo
    wifi: RmdWifi | None = None

    def __init__(
        self, hass: HomeAssistant, entry: RmdConfigEntry, client: RmdClient
    ) -> None:
        interval = int(entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL))
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {client.host}",
            update_interval=timedelta(seconds=interval),
        )
        self.client = client
        self._learner: SocLinkLearner | None = None

    async def _async_setup(self) -> None:
        try:
            self.info = await self.client.async_get_info()
        except RmdAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except RmdError as err:
            raise UpdateFailed(f"Could not read pack info: {err}") from err

    async def _async_update_data(self) -> dict[str, str]:
        data = await self._async_get_bms_data()
        try:
            self.wifi = await self.client.async_get_wifi()
        except RmdError as err:
            _LOGGER.debug("%s: Wi-Fi info not read: %s", self.name, err)
            self.wifi = None
        self._learn_link(data)
        return data

    def _learn_link(self, data: dict[str, str]) -> None:
        """While no inverter is linked, learn it from SoC over time."""
        entry = self.config_entry
        if not auto_detect(entry) or linked_entity(entry):
            self._learner = None
            return
        if (soc := to_float(data.get("SOC"))) is None:
            return
        if self._learner is None:
            interval = (self.update_interval or timedelta(minutes=5)).total_seconds()
            # Compare against this pack's SoC within one poll either side.
            self._learner = SocLinkLearner(max_skew_s=max(90.0, interval))
        found = self._learner.observe(dt_util.utcnow(), soc, soc_candidates(self.hass))
        if found:
            _LOGGER.info(
                "%s: linked to %s (state of charge tracks it)", entry.title, found
            )
            self._learner = None
            # Saving the option reloads the entry, which applies the device link.
            self.hass.config_entries.async_update_entry(
                entry, options={**entry.options, CONF_LINKED_ENTITY: found}
            )

    async def _async_get_bms_data(self) -> dict[str, str]:
        # Timeouts, garbled replies and pages cut short all happen over the
        # RMD's Wi-Fi; one retry, then the entities go unavailable.
        # A login problem is not retried: repeated logins would keep the RMD
        # locked out. Home Assistant asks the user to re-authenticate instead.
        try:
            return await self.client.async_get_bms_data()
        except RmdAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except RmdError as err:
            _LOGGER.debug(
                "%s failed, retrying in %s s: %s", self.name, RETRY_DELAY, err
            )
        await asyncio.sleep(RETRY_DELAY)
        try:
            return await self.client.async_get_bms_data()
        except RmdAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except RmdError as err:
            raise UpdateFailed(str(err)) from err
