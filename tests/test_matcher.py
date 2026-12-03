"""Linking a pack to its inverter by state of charge, for any inverter brand."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.lg_resu_rmd.const import DOMAIN
from custom_components.lg_resu_rmd.matcher import (
    Candidate,
    SocLinkLearner,
    soc_candidates,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er

T0 = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


def _soc(hass: HomeAssistant, entity_id: str, value: float, **attrs) -> None:
    hass.states.async_set(entity_id, str(value), {"unit_of_measurement": "%", **attrs})


async def test_candidates_filter_noise(hass: HomeAssistant) -> None:
    ent_reg, dev_reg = er.async_get(hass), dr.async_get(hass)
    other = MockConfigEntry(domain="some_inverter")
    other.add_to_hass(hass)
    resu = MockConfigEntry(domain=DOMAIN)
    resu.add_to_hass(hass)

    _soc(hass, "sensor.inverter_battery_soc", 50.1, device_class="battery")
    _soc(hass, "sensor.fronius_state_of_charge", 49.0)  # plain %, SoC by name
    _soc(hass, "sensor.living_room_humidity", 50.0, device_class="humidity")  # not SoC
    _soc(hass, "sensor.door_sensor_battery", 100, device_class="battery")

    # Another pack's own SoC sensor must never be a candidate.
    ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        "x_soc",
        config_entry=resu,
        suggested_object_id="resu_other_soc",
    )
    _soc(hass, "sensor.resu_other_soc", 50.0, device_class="battery")

    # A phone (device with a tracker) must be excluded.
    phone = dev_reg.async_get_or_create(
        config_entry_id=other.entry_id, identifiers={("x", "phone")}
    )
    ent_reg.async_get_or_create(
        "sensor", "mobile", "b", device_id=phone.id, suggested_object_id="phone_battery"
    )
    ent_reg.async_get_or_create("device_tracker", "mobile", "t", device_id=phone.id)
    _soc(hass, "sensor.phone_battery", 50.0, device_class="battery")

    assert set(soc_candidates(hass)) == {
        "sensor.inverter_battery_soc",
        "sensor.fronius_state_of_charge",
        "sensor.door_sensor_battery",
    }


def _run(learner, own, cands, steps=240, poll_s=30):
    """Feed `steps` polls; own(t) and cands(t)->{eid:(value, report_time)}."""
    for i in range(steps):
        now = T0 + timedelta(seconds=i * poll_s)
        found = learner.observe(
            now,
            own(i * poll_s),
            {e: Candidate(e, v, r) for e, (v, r) in cands(i * poll_s, now).items()},
        )
        if found:
            return found, i
    return None, steps


def test_learner_finds_match_despite_slow_inverter_and_close_sibling() -> None:
    # Charging 0.02 %/s (fast). True inverter reports every 300 s, ~20 s late.
    # Sibling starts 0.04 % away and drifts apart slowly.
    own = lambda t: 12.25 + 0.02 * t / 60 * 60 / 60  # noqa: E731

    def cands(t, now):
        last = (t // 300) * 300
        return {
            "sensor.true_inverter": (
                round(own(max(last - 20, 0)), 2),
                T0 + timedelta(seconds=last),
            ),
            "sensor.sibling": (round(own(t) - 0.04 - 0.002 * t / 30, 2), now),
        }

    found, step = _run(SocLinkLearner(), own, cands, steps=600)
    assert found == "sensor.true_inverter", step


def test_learner_handles_whole_percent_inverter() -> None:
    own = lambda t: 20 + t / 600  # noqa: E731

    def cands(t, now):
        return {
            "sensor.int_soc": (float(round(own(t))), now),
            "sensor.far": (float(round(own(t))) + 3, now),
        }

    found, _ = _run(SocLinkLearner(), own, cands, steps=400)
    assert found == "sensor.int_soc"


def test_learner_never_guesses_between_identical_trackers() -> None:
    own = lambda t: 30 + t / 300  # noqa: E731

    def cands(t, now):
        return {
            "sensor.a": (round(own(t), 2), now),
            "sensor.b": (round(own(t), 2), now),
        }

    found, _ = _run(SocLinkLearner(), own, cands, steps=400)
    assert found is None


def test_learner_waits_for_soc_movement() -> None:
    own = lambda t: 50.0  # noqa: E731

    def cands(t, now):
        return {"sensor.only": (50.0, now)}

    found, _ = _run(SocLinkLearner(), own, cands, steps=400)
    assert found is None


async def test_learned_link_nests_pack_under_inverter(
    hass: HomeAssistant, setup_entry: MockConfigEntry
) -> None:
    """A learned link is saved as an option and applied as the device's via_device."""
    from unittest.mock import patch

    from custom_components.lg_resu_rmd.const import CONF_LINKED_ENTITY

    inverter_entry = MockConfigEntry(domain="some_inverter")
    inverter_entry.add_to_hass(hass)
    dev_reg = dr.async_get(hass)
    inverter = dev_reg.async_get_or_create(
        config_entry_id=inverter_entry.entry_id, identifiers={("some_inverter", "inv1")}
    )
    er.async_get(hass).async_get_or_create(
        "sensor",
        "some_inverter",
        "soc",
        device_id=inverter.id,
        suggested_object_id="inv1_soc",
    )

    coordinator = setup_entry.runtime_data
    with patch.object(SocLinkLearner, "observe", return_value="sensor.inv1_soc"):
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert setup_entry.options[CONF_LINKED_ENTITY] == "sensor.inv1_soc"
    pack = next(
        d for d in dr.async_entries_for_config_entry(dev_reg, setup_entry.entry_id)
    )
    assert pack.via_device_id == inverter.id


async def test_no_learning_when_turned_off(hass: HomeAssistant, mock_rmd) -> None:
    from unittest.mock import patch

    from custom_components.lg_resu_rmd.const import CONF_AUTO_DETECT
    from homeassistant.const import CONF_HOST

    from .conftest import HOST, SERIAL

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=SERIAL,
        data={CONF_HOST: HOST},
        options={CONF_AUTO_DETECT: False},
    )
    entry.add_to_hass(hass)
    with patch.object(SocLinkLearner, "observe") as observe:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    observe.assert_not_called()
