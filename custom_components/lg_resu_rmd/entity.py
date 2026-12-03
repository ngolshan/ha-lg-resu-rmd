"""Base entity: one device per pack."""

from __future__ import annotations

from homeassistant.const import MAJOR_VERSION, MINOR_VERSION
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER, linked_entity
from .coordinator import RmdCoordinator

# HA 2026.9 added DeviceInfo `via_device_id` (a device registry id) and
# deprecated `via_device` (an identifier tuple), which goes in 2027.8.
_HAS_VIA_DEVICE_ID = (MAJOR_VERSION, MINOR_VERSION) >= (2026, 9)


def _via_device(coordinator: RmdCoordinator) -> dict:
    """DeviceInfo keys nesting the pack under its linked inverter's device."""
    entity_id = linked_entity(coordinator.config_entry)
    if not entity_id:
        return {}
    hass = coordinator.hass
    ent = er.async_get(hass).async_get(entity_id)
    if ent is None or ent.device_id is None:
        return {}
    device = dr.async_get(hass).async_get(ent.device_id)
    if device is None:
        return {}
    if _HAS_VIA_DEVICE_ID:
        return {"via_device_id": device.id}
    if not device.identifiers:
        return {}
    return {"via_device": next(iter(device.identifiers))}


class RmdEntity(CoordinatorEntity[RmdCoordinator]):
    """An entity fed by the pack's coordinator."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: RmdCoordinator, key: str) -> None:
        super().__init__(coordinator)
        info = coordinator.info
        self._attr_unique_id = f"{info.serial}_{key}"
        versions = [
            f"BMS {info.bms_version}" if info.bms_version else None,
            f"RMD {info.rmd_version}" if info.rmd_version else None,
            f"DC-DC {info.dcdc_fw_version}" if info.dcdc_fw_version else None,
        ]
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, info.serial)},
            name=coordinator.config_entry.title,
            manufacturer=MANUFACTURER,
            model=info.battery_name,
            model_id=info.part_number,
            serial_number=info.serial,
            sw_version=", ".join(v for v in versions if v) or None,
            hw_version=info.bms_hw_version,
            configuration_url=f"http://{coordinator.client.host}/",
            **_via_device(coordinator),
        )
