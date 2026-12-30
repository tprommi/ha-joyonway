"""Estimated spa power from active components and configurable watt values."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import UnitOfPower

from .const import (
    OPT_POWER_HEATING,
    OPT_POWER_LIGHT,
    OPT_POWER_OZONE,
    OPT_POWER_PUMP_HIGH,
    OPT_POWER_PUMP_LOW,
)
from .entity import JoyonwayCoordinatorEntity, device_info

if TYPE_CHECKING:
    from .coordinator import JoyonwayConfigEntry, JoyonwayCoordinator


POWER_SETTINGS: tuple[tuple[str, str, int], ...] = (
    (OPT_POWER_PUMP_LOW, "pump_low", 370),
    (OPT_POWER_PUMP_HIGH, "pump_high", 2100),
    (OPT_POWER_HEATING, "heating", 2780),
    (OPT_POWER_OZONE, "ozone", 20),
    (OPT_POWER_LIGHT, "light", 5),
)

POWER_DEFAULTS: dict[str, int] = {
    option_key: default for option_key, _, default in POWER_SETTINGS
}


class CalculatedPowerSensor(JoyonwayCoordinatorEntity, SensorEntity):
    """Estimated active power based on spa states and configurable values."""

    _attr_has_entity_name = True
    _attr_translation_key = "calculated_power"
    _attr_icon = "mdi:flash"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_suggested_display_precision = 0

    def __init__(
        self, coordinator: JoyonwayCoordinator, entry: JoyonwayConfigEntry
    ) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_calculated_power"
        self._attr_device_info = device_info(entry)

    @property
    def native_value(self) -> int | None:
        data = self.coordinator.data
        if data is None:
            return None

        options = self._entry.options
        watts = {key: options.get(key, default) for key, _, default in POWER_SETTING]t×­­¢G§²ÚîÆ­yÖ&ÆVB#¢°¢&ÖW76vR#¢$6ææ÷B6†ævR…d2ÖöFRv†–ÆRÖçVÂ†VF–ær—2F—6&ÆVBâVæ&ÆRF†RtÖçVÂ†VF–ærr7v—F6‚–âF†R6öæf–wW&F–öâ6V7F–öâf—'7Bâ ¢Ğ¢Ğ§Ğ