"""Energy charged/discharged, integrated from pack power."""

from __future__ import annotations

from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
)

from custom_components.lg_resu_rmd.const import DEFAULT_SCAN_INTERVAL
from custom_components.lg_resu_rmd.rmd import pack_power, parse_bms_data
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant

from .conftest import HOST, mock_pack, page

CHARGED = "sensor.lg_resu16h_1_energy_charged"
DISCHARGED = "sensor.lg_resu16h_1_energy_discharged"


def _kwh(hass: HomeAssistant, entity_id: str) -> float:
    return float(hass.states.get(entity_id).state)


async def _poll(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, n: int = 1
) -> None:
    for _ in range(n):
        freezer.tick(DEFAULT_SCAN_INTERVAL)
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)


async def test_energy_integrates_and_skips_outages(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    setup_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    power = pack_power(
        parse_bms_data(page("pack91", "getbmsdata").decode("utf-8", "replace"))
    )
    assert power is not None and power != 0
    rising, flat = (CHARGED, DISCHARGED) if power > 0 else (DISCHARGED, CHARGED)
    per_poll = abs(power) * DEFAULT_SCAN_INTERVAL / 3_600_000

    start = _kwh(hass, rising)
    # The first poll after setup starts the chain; the next 4 each add one interval.
    await _poll(hass, freezer, 5)
    assert abs(_kwh(hass, rising) - start - 4 * per_poll) < 0.0002
    assert _kwh(hass, flat) == 0

    # Unreachable for an hour (retries included), then back.
    before = _kwh(hass, rising)
    aioclient_mock.clear_requests()
    for name in ("getbmsdata", "showapinfo"):
        aioclient_mock.get(f"http://{HOST}/{name}", exc=TimeoutError())
    with patch("custom_components.lg_resu_rmd.coordinator.RETRY_DELAY", 0):
        await _poll(hass, freezer, 12)
    assert hass.states.get(rising).state == STATE_UNAVAILABLE

    aioclient_mock.clear_requests()
    mock_pack(aioclient_mock, HOST, "pack91")
    await _poll(hass, freezer)
    assert abs(_kwh(hass, rising) - before) < 1e-9  # the outage credits nothing
    await _poll(hass, freezer)
    assert abs(_kwh(hass, rising) - before - per_poll) < 0.0002
