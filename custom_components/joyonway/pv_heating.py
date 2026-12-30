"""Optional PV heating control with a separate user thermostat state."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.components.number import NumberDeviceClass, NumberEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.const import UnitOfTemperature, UnitOfTime
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import EntityCategory

from .entity import JoyonwayCoordinatorEntity, device_info

if TYPE_CHECKING:
    from .coordinator import JoyonwayConfigEntry, JoyonwayCoordinator


OPT_PV_ENABLED = "pv_heating_enabled"
OPT_PV_SETPOINT = "pv_heating_setpoint"
OPT_PV_USER_SETPOINT = "pv_user_setpoint"
OPT_PV_USER_ENABLED = "pv_user_heater_enabled"
OPT_PV_OWNER = "pv_heating_owned"
OPT_PV_ACTIVE = "pv_heating_active"
OPT_PV_ON_DELAY = "pv_heating_on_delay"
OPT_PV_OFF_DELAY = "pv_heating_off_delay"
DEFAULT_PV_DELAY = 60


class PVHeatingController:
    """Arbitrate heater and setpoint writes between the user and PV control."""

    def __init__(self, coordinator: JoyonwayCoordinator) -> None:
        self.coordinator = coordinator
        options = coordinator.entry.options
        self.enabled = bool(options.get(OPT_PV_ENABLED, False))
        self.released = bool(options.get(OPT_PV_ACTIVE, False))
        self.release_requested = self.released
        self._release_timer: asyncio.TimerHandle | None = None
        self.on_delay = int(options.get(OPT_PV_ON_DELAY, DEFAULT_PV_DELAY))
        self.off_delay = int(options.get(OPT_PV_OFF_DELAY, DEFAULT_PV_DELAY))
        self.active = False
        self._restore_pv_on_startup = self.released
        self.restoring_user_target = False
        self.setpoint = options.get(OPT_PV_SETPOINT)
        self.user_setpoint = options.get(OPT_PV_USER_SETPOINT)
        self.user_enabled = options.get(OPT_PV_USER_ENABLED)
        self._pv_owned_before_restart = options.get(OPT_PV_OWNER)
        self._startup_heater_check_pending = True
        self._last_heater_enabled: bool | None = None
        self._last_setpoint: int | None = None
        self._pv_heater_on_expected = False
        self._waiting_for_heater_off = False

    def _notify(self) -> None:
        self.coordinator.async_update_listeners()

    def shutdown(self) -> None:
        """Discard a pending release change when the entry unloads."""
        if self._release_timer is not None:
            self._release_timer.cancel()
            self._release_timer = None

    def _save(self, **changes: Any) -> None:
        options = {**self.coordinator.entry.options, **changes}
        self.coordinator.hass.config_entries.async_update_entry(
            self.coordinator.entry, options=options
        )

    def _heater_mode_allows_control(self) -> bool:
        mode = self.coordinator.heater_mode
        return mode is None or mode == "manual"

    def _can_take_over(self, *, force: bool = False) -> bool:
        data = self.coordinator.data
        if not self.enabled or not self.released or not self.coordinator.is_connected:
            return False
        if data is None or not self._heater_mode_allows_control():
            return False
        if (
            not force
            and
            not self.active
            and self.coordinator.adapter.is_heater_enabled(data) is not False
        ):
            return False
        if self.user_enabled is None:
            self.user_enabled = self.coordinator.adapter.is_heater_enabled(data)
        return self.user_enabled is False

    def set_enabled(self, enabled: bool) -> None:
        was_enabled = self.enabled
        was_active = self.active
        self.enabled = enabled
        self._save(**{OPT_PV_ENABLED: enabled})
        self._reconcile()
        if (
            was_enabled
            and not enabled
            and not was_active
            and self.user_enabled is False
            and self.coordinator.adapter.is_heater_enabled(self.coordinator.data)
            is True
        ):
            # After a restart PV ownership is lost, but the spa may still be armed.
            self._submit_heater(False)
        self._notify()

    def request_release(self, released: bool) -> None:
        if released == self.release_requested:
            return
        self.release_requested = released
        if self._release_timer is not None:
            self._release_timer.cancel()
            self._release_timer = None
        delay = self.on_delay if released else self.off_delay
        if delay:
            self._release_timer = asyncio.get_running_loop().call_later(
                delay, self.set_release, released
            )
        else:
            self.set_release(released)
        self._notify()

    def set_release(self, released: bool) -> None:
        self._release_timer = None
        self.released = released
        self.release_requested = released
        self._save(**{OPT_PV_ACTIVE: released})
        self._reconcile()
        self._notify()

    def set_delay(self, *, on: bool, value: float) -> None:
        seconds = round(value)
        if not 0 <= seconds <= 600:
            raise HomeAssistantError("PV heating delay must be between 0 and 600 seconds")
        if on:
            self.on_delay = seconds
            self._save(**{OPT_PV_ON_DELAY: seconds})
        else:
            self.off_delay = seconds
            self._save(**{OPT_PV_OFF_DELAY: seconds})
        self._notify()

    def set_setpoint(self, value: float) -> None:
        target = round(value)
        adapter = self.coordinator.adapter
        if not adapter.temp_min_c <= target <= adapter.temp_max_c:
            raise HomeAssistantError("PV heating setpoint is outside the spa range")
        self.setpoint = target
        self._save(**{OPT_PV_SETPOINT: target})
        if self.active:
            self._submit_setpoint(target, pv=True)
        self._notify()

    def set_user_setpoint(self, value: int) -> None:
        self.user_setpoint = value
        self._save(**{OPT_PV_USER_SETPOINT: value})
        self._notify()

    def user_turn_on(self) -> None:
        """Give a user HEAT request priority over PV ownership."""
        self.user_enabled = True
        self.released = False
        self.release_requested = False
        self._save(
            **{
                OPT_PV_USER_ENABLED: True,
                OPT_PV_OWNER: False,
                OPT_PV_ACTIVE: False,
            }
        )
        if self.active:
            self.active = False
            self._pv_heater_on_expected = False
            self._restore_user_setpoint()
        self._notify()

    def user_turn_off(self) -> bool:
        """Return true if PV immediately takes over the heater command."""
        self.user_enabled = False
        self._save(**{OPT_PV_USER_ENABLED: False})
        self._reconcile()
        self._notify()
        return self.active

    def on_broadcast(self) -> None:
        """Recheck eligibility after a controller state change or reconnect."""
        data = self.coordinator.data
        if data is None:
            return
        heater_enabled = self.coordinator.adapter.is_heater_enabled(data)
        setpoint = data.get("setpoint")
        previous_heater = self._last_heater_enabled
        previous_setpoint = self._last_setpoint

        if (
            setpoint is not None
            and previous_setpoint is not None
            and setpoint != previous_setpoint
        ):
            if self.active and setpoint != self.setpoint:
                self.active = False
                self._pv_heater_on_expected = False
                self.restoring_user_target = False
                self.user_setpoint = setpoint
                self.user_enabled = True
                self._save(
                    **{
                        OPT_PV_USER_SETPOINT: setpoint,
                        OPT_PV_USER_ENABLED: True,
                        OPT_PV_OWNER: False,
                        OPT_PV_ACTIVE: False,
                    }
                )
                self._notify()
            elif not self.active and not self.restoring_user_target:
                self.user_setpoint = setpoint
                self._save(**{OPT_PV_USER_SETPOINT: setpoint})

        if self._startup_heater_check_pending and heater_enabled is not None:
            self._startup_heater_check_pending = False
            restore_pv = (
                self._restore_pv_on_startup
                and self.enabled
                and self.setpoint is not None
                and self.user_enabled is not True
            )
            self._restore_pv_on_startup = False
            if restore_pv:
                self.active = False
                self._pv_heater_on_expected = True
                self._reconcile(force=True)
            elif self.released and (not self.enabled or self.setpoint is None):
                self.released = False
                self.release_requested = False
                self._save(**{OPT_PV_ACTIVE: False})
            elif self.user_enabled is True:
                self.released = False
                self.release_requested = False
                self._save(**{OPT_PV_ACTIVE: False, OPT_PV_OWNER: False})
                if self.user_setpoint is not None and setpoint != self.user_setpoint:
                    self.restoring_user_target = True
                    self._submit_setpoint(self.user_setpoint, pv=False)
            elif self.user_enabled is False and heater_enabled:
                self._submit_heater(False)
            elif self.user_enabled is None and heater_enabled:
                self.user_enabled = True
                self.user_setpoint = setpoint
                self._save(
                    **{
                        OPT_PV_USER_ENABLED: True,
                        OPT_PV_USER_SETPOINT: setpoint,
                    }
                )
            if (
                not restore_pv
                and not self.active
                and (not heater_enabled or self.user_enabled is True)
                and self._pv_owned_before_restart is not False
            ):
                self._pv_owned_before_restart = False
                self._save(**{OPT_PV_OWNER: False})
        elif previous_heater is not None and heater_enabled != previous_heater:
            if heater_enabled:
                if not self._pv_heater_on_expected:
                    self.user_enabled = True
                    self._save(
                        **{
                            OPT_PV_USER_ENABLED: True,
                            OPT_PV_OWNER: False,
                            OPT_PV_ACTIVE: False,
                        }
                    )
                    if self.active:
                        self.active = False
                        self._restore_user_setpoint()
                    self._notify()
                self._pv_heater_on_expected = False
            else:
                self._pv_heater_on_expected = False
                if self._pv_owned_before_restart is not False:
                    self._pv_owned_before_restart = False
                    self._save(**{OPT_PV_OWNER: False, OPT_PV_ACTIVE: False})
                if self.user_enabled is True:
                    self.user_enabled = False
                    self._save(**{OPT_PV_USER_ENABLED: False})
                    self._notify()
                    if self.enabled:
                        self.released = True
                        self.release_requested = True
                        self._save(**{OPT_PV_ACTIVE: True})
                if self.active:
                    self.active = False
                    self._save(**{OPT_PV_OWNER: False, OPT_PV_ACTIVE: False})
                    self._notify()

        self._last_heater_enabled = heater_enabled
        self._last_setpoint = setpoint
        if self.enabled and self.released:
            retry_takeover = self._waiting_for_heater_off and not heater_enabled
            self._reconcile(force=retry_takeover)
        if (
            self.restoring_user_target
            and self.coordinator.data is not None
            and self.coordinator.data.get("setpoint") == self.user_setpoint
        ):
            self.restoring_user_target = False
            self._notify()

    def _reconcile(self, *, force: bool = False) -> None:
        was_active = self.active
        should_control = self._can_take_over(force=force)
        if should_control and not self.active:
            data = self.coordinator.data
            if data is None or data.get("setpoint") is None:
                return
            if self.user_setpoint is None:
                self.user_setpoint = int(data["setpoint"])
                self._save(**{OPT_PV_USER_SETPOINT: self.user_setpoint})
            self.active = True
            # The setpoint update can itself arm the heater before the
            # separate heater intent is built and sent.
            self._pv_heater_on_expected = True
            self._save(**{OPT_PV_OWNER: True, OPT_PV_ACTIVE: True})
            self._waiting_for_heater_off = False
            self.restoring_user_target = False
            target = self.setpoint
            if target is None:
                target = int(data["setpoint"])
                self.setpoint = target
                self._save(**{OPT_PV_SETPOINT: target})
            self._submit_setpoint(target, pv=True)
            self._submit_heater(True)
        elif not should_control and self.active:
            self.active = False
            self._pv_heater_on_expected = False
            self._save(**{OPT_PV_OWNER: False, OPT_PV_ACTIVE: False})
            # Revoking PV surplus permission only ends PV ownership. Do not
            # change the user's thermostat or target as a side effect.
        elif not should_control and self.enabled and self.released:
            self._waiting_for_heater_off = True
        if self.active != was_active:
            self._notify()

    def _restore_user_setpoint(self) -> None:
        if self.user_setpoint is not None:
            self.restoring_user_target = True
            self._submit_setpoint(self.user_setpoint, pv=False)

    def _on_pv_failure(self) -> None:
        """Revoke permission after a failed command and restore user settings."""
        if not self.active:
            return
        self.released = False
        self.release_requested = False
        self.active = False
        self._save(**{OPT_PV_OWNER: False, OPT_PV_ACTIVE: False})
        self._pv_heater_on_expected = False
        self._submit_heater(False)
        self._restore_user_setpoint()
        self._notify()

    def _submit_setpoint(self, target: int, *, pv: bool) -> None:
        coordinator = self.coordinator

        def build(overrides: dict, data: dict | None) -> bytes | None:
            if self.active != pv or not coordinator.is_connected:
                return None
            if data is not None and data.get("setpoint") == overrides["setpoint"]:
                return None
            return coordinator.adapter.build_temp_command(overrides["setpoint"])

        coordinator.intent_queue.submit(
            group="setpoint",
            overrides={"setpoint": target},
            build_fn=build,
            on_failure=self._on_pv_failure if pv else None,
        )

    def _submit_heater(self, on: bool) -> None:
        coordinator = self.coordinator

        def build(overrides: dict, data: dict | None) -> bytes | None:
            if self.active != on or not coordinator.is_connected:
                return None
            if on and not self._can_take_over():
                return None
            if coordinator.adapter.is_heater_enabled(data) == on:
                return None
            if on:
                self._pv_heater_on_expected = True
            return coordinator.adapter.build_heater_command(on=on)

        coordinator.intent_queue.submit(
            group="heater",
            overrides={"heater_enabled": on},
            build_fn=build,
            on_failure=self._on_pv_failure if on else None,
        )


class PVHeatingEnabledSwitch(JoyonwayCoordinatorEntity, SwitchEntity):
    """Master enable for PV heating."""

    _attr_has_entity_name = True
    _attr_translation_key = "pv_heating_enabled"
    _attr_icon = "mdi:solar-power"

    def __init__(
        self, coordinator: JoyonwayCoordinator, entry: JoyonwayConfigEntry
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_pv_heating_enabled"
        self._attr_device_info = device_info(entry)

    @property
    def is_on(self) -> bool:
        return self.coordinator.pv_heating.enabled

    async def async_turn_on(self, **kwargs: Any) -> None:
        self.coordinator.pv_heating.set_enabled(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        self.coordinator.pv_heating.set_enabled(False)


class PVHeatingReleaseSwitch(JoyonwayCoordinatorEntity, SwitchEntity):
    """External process grants or revokes PV surplus permission."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "pv_heating_release"
    _attr_icon = "mdi:transmission-tower"

    def __init__(
        self, coordinator: JoyonwayCoordinator, entry: JoyonwayConfigEntry
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_pv_heating_release"
        self._attr_device_info = device_info(entry)

    @property
    def is_on(self) -> bool:
        return self.coordinator.pv_heating.reluçNm¢G§²ÚîÆ­yØ‰½½°€ô…±Í”°µ½‘”èÍÑÈ€ô€‰µ…¹Õ…°ˆ¤€´ø9½¹”è(€€€€€€€Í•±˜¹…‘…ÁÑ•È€ô@ÈÕàÕ‘…ÁÑ•È ¤(€€€€€€€Í•±˜¹‘…Ñ„€ôì‰¡•…Ñ•É}•¹…‰±•ˆè¡•…Ñ•É}•¹…‰±•°€‰Í•ÑÁ½¥¹Ðˆè€ÌÉô(€€€€€€€Í•±˜¹¡•…Ñ•É}µ½‘”€ôµ½‘”(€€€€€€€Í•±˜¹¥Í}½¹¹•Ñ•€ôQÉÕ”(€€€€€€€Í•±˜¹•¹ÑÉä€ôM¥µÁ±•9…µ•ÍÁ…” (€€€€€€€€€€€•¹ÑÉå}¥ô‰•¹ÑÉå|Äˆ°½ÁÑ¥½¹Ìõíô°‘…Ñ„õí=9}!=MPè€‰ÍÁ„¹±½…°‰ô(€€€€€€€€¤(€€€€€€€Í•±˜¹¡…ÍÌ€ôM¥µÁ±•9…µ•ÍÁ…” (€€€€€€€€€€€½¹™¥}•¹ÑÉ¥•ÌõM¥µÁ±•9…µ•ÍÁ…”¡…Íå¹}ÕÁ‘…Ñ•}•¹ÑÉäõÍ•±˜¹}ÕÁ‘…Ñ•}•¹ÑÉä¤(€€€€€€€€¤(€€€€€€€Í•±˜¹¥¹Ñ•¹Ñ}ÅÕ•Õ”€ô…­•%¹Ñ•¹ÑEÕ•Õ” ¤(€€€€€€€Í•±˜¹±¥ÍÑ•¹•É}ÕÁ‘…Ñ•Ì€ô€À((€€€‘•˜}ÕÁ‘…Ñ•}•¹ÑÉä¡Í•±˜°•¹ÑÉä°€¨°½ÁÑ¥½¹Ì¤€´ø9½¹”è(€€€€€€€•¹ÑÉä¹½ÁÑ¥½¹Ì€ô½ÁÑ¥½¹Ì((€€€‘•˜…Íå¹}ÕÁ‘…Ñ•}±¥ÍÑ•¹•ÉÌ¡Í•±˜¤€´ø9½¹”è(€€€€€€€Í•±˜¹±¥ÍÑ•¹•É}ÕÁ‘…Ñ•Ì€¬ô€Ä(()ÁåÑ•ÍÐ¹µ…É¬¹Á…É…µ•ÑÉ¥é” ‰¡•…Ñ•É}•¹…‰±•ˆ°m…±Í”°QÉÕ•t¤)‘•˜Ñ•ÍÑ}ÁÙ}¹•Ù•É}Í•¹‘Í}½¹}ÍÑ…ÉÑÕÀ¡¡•…Ñ•É}•¹…‰±•è‰½½°¤€´ø9½¹”è(€€€½½É‘¥¹…Ñ½È€ô…­•½½É‘¥¹…Ñ½È¡¡•…Ñ•É}•¹…‰±•õ¡•…Ñ•É}•¹…‰±•¤(€€€½½É‘¥¹…Ñ½È¹•¹ÑÉä¹½ÁÑ¥½¹Ì€ôì‰ÁÙ}¡•…Ñ¥¹}•¹…‰±•ˆèQÉÕ•ô(€€€ÁØ€ôAY!•…Ñ¥¹½¹ÑÉ½±±•È¡½½É‘¥¹…Ñ½È¤((€€€…ÍÍ•ÉÐÁØ¹•¹…‰±•¥ÌQÉÕ”(€€€…ÍÍ•ÉÐÁØ¹É•±•…Í•¥Ì…±Í”(€€€…ÍÍ•ÉÐÁØ¹…Ñ¥Ù”¥Ì…±Í”(€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Ì€ôômt(()ÁåÑ•ÍÐ¹µ…É¬¹Á…É…µ•ÑÉ¥é” (€€€€ ‰ÕÍ•É}•¹…‰±•ˆ°€‰¡•…Ñ•É}•¹…‰±•ˆ°€‰•áÁ•Ñ}½™˜ˆ¤°(€€€l(€€€€€€€€¡…±Í”°QÉÕ”°QÉÕ”¤°(€€€€€€€€¡…±Í”°…±Í”°…±Í”¤°(€€€€€€€€¡QÉÕ”°QÉÕ”°…±Í”¤°(€€€€€€€€¡9½¹”°QÉÕ”°…±Í”¤°(€€€t°(¤)‘•˜Ñ•ÍÑ}™¥ÉÍÑ}‰É½…‘…ÍÑ}‘¥Í…ÉµÍ}½ÉÁ¡…¹•‘}ÁÙ}¡•…Ñ•È (€€€ÕÍ•É}•¹…‰±•è‰½½°ð9½¹”°¡•…Ñ•É}•¹…‰±•è‰½½°°•áÁ•Ñ}½™˜è‰½½°(¤€´ø9½¹”è(€€€½½É‘¥¹…Ñ½È€ô…­•½½É‘¥¹…Ñ½È¡¡•…Ñ•É}•¹…‰±•õ¡•…Ñ•É}•¹…‰±•¤(€€€½½É‘¥¹…Ñ½È¹•¹ÑÉä¹½ÁÑ¥½¹Ì€ôì(€€€€€€€€‰ÁÙ}¡•…Ñ¥¹}•¹…‰±•ˆèQÉÕ”°(€€€€€€€€‰ÁÙ}ÕÍ•É}¡•…Ñ•É}•¹…‰±•ˆèÕÍ•É}•¹…‰±•°(€€€ô(€€€ÁØ€ôAY!•…Ñ¥¹½¹ÑÉ½±±•È¡½½É‘¥¹…Ñ½È¤(€€€…ÍÍ•ÉÐÁØ¹É•±•…Í•¥Ì…±Í”(€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Ì€ôômt((€€€ÁØ¹½¹}‰É½…‘…ÍÐ ¤(€€€ÁØ¹½¹}‰É½…‘…ÍÐ ¤((€€€…ÍÍ•ÉÐ±•¸¡½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Ì¤€ôô¥¹Ð¡•áÁ•Ñ}½™˜¤(€€€¥˜•áÁ•Ñ}½™˜è(€€€€€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘ÍlÁulÉt (€€€€€€€€€€€ì‰¡•…Ñ•É}•¹…‰±•ˆè…±Í•ô°½½É‘¥¹…Ñ½È¹‘…Ñ„(€€€€€€€€¤€ôô½½É‘¥¹…Ñ½È¹…‘…ÁÑ•È¹‰Õ¥±‘}¡•…Ñ•É}½µµ…¹¡½¸õ…±Í”¤(()‘•˜Ñ•ÍÑ}É•ÍÑ…ÉÑ}ÁÉ•Í•ÉÙ•Í}Í…Ù•‘}ÕÍ•É}½™™}•Ù•¹}Ý¥Ñ¡½ÕÑ}ÁÙ}½Ý¹•ÉÍ¡¥À ¤€´ø9½¹”è(€€€½½É‘¥¹…Ñ½È€ô…­•½½É‘¥¹…Ñ½È¡¡•…Ñ•É}•¹…‰±•õQÉÕ”¤(€€€½½É‘¥¹…Ñ½È¹•¹ÑÉä¹½ÁÑ¥½¹Ì€ôì(€€€€€€€€‰ÁÙ}¡•…Ñ¥¹}•¹…‰±•ˆèQÉÕ”°(€€€€€€€€‰ÁÙ}ÕÍ•É}¡•…Ñ•É}•¹…‰±•ˆè…±Í”°(€€€€€€€€‰ÁÙ}¡•…Ñ¥¹}½Ý¹•ˆè…±Í”°(€€€ô(€€€ÁØ€ôAY!•…Ñ¥¹½¹ÑÉ½±±•È¡½½É‘¥¹…Ñ½È¤((€€€ÁØ¹½¹}‰É½…‘…ÍÐ ¤((€€€…ÍÍ•ÉÐÁØ¹É•±•…Í•¥Ì…±Í”(€€€…ÍÍ•ÉÐÁØ¹ÕÍ•É}•¹…‰±•¥Ì…±Í”(€€€…ÍÍ•ÉÐm½µµ…¹‘lÁt™½È½µµ…¹¥¸½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Ít€ôôl(€€€€€€€€‰¡•…Ñ•Èˆ(€€€t(()‘•˜Ñ•ÍÑ}É•ÍÑ…ÉÑ}­••ÁÍ}ÁÙ}½Ý¹•ÉÍ¡¥Á}Õ¹Ñ¥±}¡•…Ñ•É}¥Í}½™˜ ¤€´ø9½¹”è(€€€½½É‘¥¹…Ñ½È€ô…­•½½É‘¥¹…Ñ½È¡¡•…Ñ•É}•¹…‰±•õQÉÕ”¤(€€€½½É‘¥¹…Ñ½È¹•¹ÑÉä¹½ÁÑ¥½¹Ì€ôì(€€€€€€€€‰ÁÙ}¡•…Ñ¥¹}•¹…‰±•ˆèQÉÕ”°(€€€€€€€€‰ÁÙ}ÕÍ•É}¡•…Ñ•É}•¹…‰±•ˆè…±Í”°(€€€€€€€€‰ÁÙ}¡•…Ñ¥¹}½Ý¹•ˆèQÉÕ”°(€€€ô(€€€ÁØ€ôAY!•…Ñ¥¹½¹ÑÉ½±±•È¡½½É‘¥¹…Ñ½È¤((€€€ÁØ¹½¹}‰É½…‘…ÍÐ ¤(€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹•¹ÑÉä¹½ÁÑ¥½¹Íl‰ÁÙ}¡•…Ñ¥¹}½Ý¹•‰t¥ÌQÉÕ”(€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Íl´ÅulÁt€ôô€‰¡•…Ñ•Èˆ((€€€½½É‘¥¹…Ñ½È¹‘…Ñ…l‰¡•…Ñ•É}•¹…‰±•‰t€ô…±Í”(€€€ÁØ¹½¹}‰É½…‘…ÍÐ ¤(€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹•¹ÑÉä¹½ÁÑ¥½¹Íl‰ÁÙ}¡•…Ñ¥¹}½Ý¹•‰t¥Ì…±Í”(()‘•˜Ñ•ÍÑ}É•ÍÑ…ÉÑ}É•ÍÑ½É•Í}Í…Ù•‘}…Ñ¥Ù•}ÁÙ}¡•…Ñ¥¹œ ¤€´ø9½¹”è(€€€½½É‘¥¹…Ñ½È€ô…­•½½É‘¥¹…Ñ½È¡¡•…Ñ•É}•¹…‰±•õ…±Í”¤(€€€½½É‘¥¹…Ñ½È¹•¹ÑÉä¹½ÁÑ¥½¹Ì€ôì(€€€€€€€€‰ÁÙ}¡•…Ñ¥¹}•¹…‰±•ˆèQÉÕ”°(€€€€€€€€‰ÁÙ}¡•…Ñ¥¹}…Ñ¥Ù”ˆèQÉÕ”°(€€€€€€€€‰ÁÙ}¡•…Ñ¥¹}Í•ÑÁ½¥¹Ðˆè€Ìà°(€€€€€€€€‰ÁÙ}ÕÍ•É}¡•…Ñ•É}•¹…‰±•ˆè…±Í”°(€€€ô(€€€ÁØ€ôAY!•…Ñ¥¹½¹ÑÉ½±±•È¡½½É‘¥¹…Ñ½È¤((€€€…ÍÍ•ÉÐÁØ¹…Ñ¥Ù”¥Ì…±Í”(€€€…ÍÍ•ÉÐÁØ¹É•±•…Í•¥ÌQÉÕ”(€€€ÁØ¹½¹}‰É½…‘…ÍÐ ¤((€€€…ÍÍ•ÉÐÁØ¹…Ñ¥Ù”¥ÌQÉÕ”(€€€…ÍÍ•ÉÐm½µµ…¹‘lÁt™½È½µµ…¹¥¸½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Ít€ôôl(€€€€€€€€‰Í•ÑÁ½¥¹Ðˆ°(€€€€€€€€‰¡•…Ñ•Èˆ°(€€€t(€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘ÍlÁulÅt€ôôì‰Í•ÑÁ½¥¹Ðˆè€Ìáô(€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘ÍlÅulÅt€ôôì‰¡•…Ñ•É}•¹…‰±•ˆèQÉÕ•ô(€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹•¹ÑÉä¹½ÁÑ¥½¹Íl‰ÁÙ}¡•…Ñ¥¹}…Ñ¥Ù”‰t¥ÌQÉÕ”(()‘•˜Ñ•ÍÑ}É•ÍÑ…ÉÑ}‘½•Í}¹½Ñ}É•ÍÑ½É•}Í…Ù•‘}ÁÙ}Ý¡•¹}™•…ÑÕÉ•}Ý…Í}‘¥Í…‰±• ¤€´ø9½¹”è(€€€½½É‘¥¹…Ñ½È€ô…­•½½É‘¥¹…Ñ½È¡¡•…Ñ•É}•¹…‰±•õ…±Í”¤(€€€½½É‘¥¹…Ñ½È¹•¹ÑÉä¹½ÁÑ¥½¹Ì€ôì(€€€€€€€€‰ÁÙ}¡•…Ñ¥¹}•¹…‰±•ˆè…±Í”°(€€€€€€€€‰ÁÙ}¡•…Ñ¥¹}…Ñ¥Ù”ˆèQÉÕ”°(€€€€€€€€‰ÁÙ}¡•…Ñ¥¹}Í•ÑÁ½¥¹Ðˆè€Ìà°(€€€€€€€€‰ÁÙ}ÕÍ•É}¡•…Ñ•É}•¹…‰±•ˆè…±Í”°(€€€ô(€€€ÁØ€ôAY!•…Ñ¥¹½¹ÑÉ½±±•È¡½½É‘¥¹…Ñ½È¤((€€€ÁØ¹½¹}‰É½…‘…ÍÐ ¤((€€€…ÍÍ•ÉÐÁØ¹…Ñ¥Ù”¥Ì…±Í”(€€€…ÍÍ•ÉÐÁØ¹É•±•…Í•¥Ì…±Í”(€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹•¹ÑÉä¹½ÁÑ¥½¹Íl‰ÁÙ}¡•…Ñ¥¹}…Ñ¥Ù”‰t¥Ì…±Í”(€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Ì€ôômt(()‘•˜Ñ•ÍÑ}É•ÍÑ…ÉÑ}¥Ù•Í}Í…Ù•‘}ÕÍ•É}Ñ¡•Éµ½ÍÑ…Ñ}ÁÉ¥½É¥Ñå}½Ù•É}Í…Ù•‘}ÁØ ¤€´ø9½¹”è(€€€½½É‘¥¹…Ñ½È€ô…­•½½É‘¥¹…Ñ½È¡¡•…Ñ•É}•¹…‰±•õQÉÕ”¤(€€€½½É‘¥¹…Ñ½È¹•¹ÑÉä¹½ÁÑ¥½¹Ì€ôì(€€€€€€€€‰ÁÙ}¡•…Ñ¥¹}•¹…‰±•ˆèQÉÕ”°(€€€€€€€€‰ÁÙ}¡•…Ñ¥¹}…Ñ¥Ù”ˆèQÉÕ”°(€€€€€€€€‰ÁÙ}¡•…Ñ¥¹}Í•ÑÁ½¥¹Ðˆè€Ìà°(€€€€€€€€‰ÁÙ}ÕÍ•É}¡•…Ñ•É}•¹…‰±•ˆèQÉÕ”°(€€€€€€€€‰ÁÙ}ÕÍ•É}Í•ÑÁ½¥¹Ðˆè€ÌÔ°(€€€ô(€€€ÁØ€ôAY!•…Ñ¥¹½¹ÑÉ½±±•È¡½½É‘¥¹…Ñ½È¤((€€€ÁØ¹½¹}‰É½…‘…ÍÐ ¤((€€€…ÍÍ•ÉÐÁØ¹…Ñ¥Ù”¥Ì…±Í”(€€€…ÍÍ•ÉÐÁØ¹É•±•…Í•¥Ì…±Í”(€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹•¹ÑÉä¹½ÁÑ¥½¹Íl‰ÁÙ}¡•…Ñ¥¹}…Ñ¥Ù”‰t¥Ì…±Í”(€€€…ÍÍ•ÉÐm½µµ…¹‘lÁt™½È½µµ…¹¥¸½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Ít€ôôl(€€€€€€€€‰Í•ÑÁ½¥¹Ðˆ(€€€t(()‘•˜Ñ•ÍÑ}‘¥ÍÁ±…å}Í•ÑÁ½¥¹Ñ}Ñ…­•Í}ÁÉ¥½É¥Ñå}½Ù•É}ÁØ ¤€´ø9½¹”è(€€€½½É‘¥¹…Ñ½È€ô…­•½½É‘¥¹…Ñ½È ¤(€€€ÁØ€ôAY!•…Ñ¥¹½¹ÑÉ½±±•È¡½½É‘¥¹…Ñ½È¤(€€€ÁØ¹Í•Ñ}Í•ÑÁ½¥¹Ð Ìà¤(€€€ÁØ¹Í•Ñ}•¹…‰±•¡QÉÕ”¤(€€€ÁØ¹Í•Ñ}É•±•…Í”¡QÉÕ”¤(€€€ÁØ¹½¹}‰É½…‘…ÍÐ ¤((€€€½½É‘¥¹…Ñ½È¹‘…Ñ…l‰Í•ÑÁ½¥¹Ð‰t€ô€Ìà(€€€ÁØ¹½¹}‰É½…‘…ÍÐ ¤(€€€…ÍÍ•ÉÐÁØ¹…Ñ¥Ù”(€€€…ÍÍ•ÉÐÁØ¹ÕÍ•É}Í•ÑÁ½¥¹Ð€ôô€ÌÈ((€€€½½É‘¥¹…Ñ½È¹‘…Ñ…l‰Í•ÑÁ½¥¹Ð‰t€ô€ÌÔ(€€€ÁØ¹½¹}‰É½…‘…ÍÐ ¤(€€€…ÍÍ•ÉÐ¹½ÐÁØ¹…Ñ¥Ù”(€€€…ÍÍ•ÉÐÁØ¹ÕÍ•É}•¹…‰±•¥ÌQÉÕ”(€€€…ÍÍ•ÉÐÁØ¹ÕÍ•É}Í•ÑÁ½¥¹Ð€ôô€ÌÔ(€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹•¹ÑÉä¹½ÁÑ¥½¹Íl‰ÁÙ}¡•…Ñ¥¹}½Ý¹•‰t¥Ì…±Í”(()‘•˜Ñ•ÍÑ}‘¥ÍÁ±…å}¡•…Ñ•É}½¹}¥Í}¹½Ñ}µ¥ÍÑ…­•¹}™½É}ÁÙ}½¹™¥Éµ…Ñ¥½¸ ¤€´ø9½¹”è(€€€½½É‘¥¹…Ñ½È€ô…­•½½É‘¥¹…Ñ½È ¤(€€€ÁØ€ôAY!•…Ñ¥¹½¹ÑÉ½±±•È¡½½É‘¥¹…Ñ½È¤(€€€ÁØ¹Í•Ñ}•¹…‰±•¡QÉÕ”¤(€€€ÁØ¹Í•Ñ}É•±•…Í”¡QÉÕ”¤(€€€ÁØ¹½¹}‰É½…‘…ÍÐ ¤((€€€½½É‘¥¹…Ñ½È¹‘…Ñ…l‰¡•…Ñ•É}•¹…‰±•‰t€ôQÉÕ”(€€€ÁØ¹½¹}‰É½…‘…ÍÐ ¤(€€€…ÍÍ•ÉÐÁØ¹…Ñ¥Ù”(€€€…ÍÍ•ÉÐÁØ¹ÕÍ•É}•¹…‰±•¥Ì…±Í”(€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹•¹ÑÉä¹½ÁÑ¥½¹Íl‰ÁÙ}¡•…Ñ¥¹}½Ý¹•‰t¥ÌQÉÕ”(()‘•˜Ñ•ÍÑ}ÁÙ}¡•…Ñ•É}½¹™¥Éµ…Ñ¥½¹}­••ÁÍ}ÁÙ}½Ý¹•ÉÍ¡¥À ¤€´ø9½¹”è(€€€½½É‘¥¹…Ñ½È€ô…­•½½É‘¥¹…Ñ½È ¤(€€€ÁØ€ôAY!•…Ñ¥¹½¹ÑÉ½±±•È¡½½É‘¥¹…Ñ½È¤(€€€ÁØ¹Í•Ñ}•¹…‰±•¡QÉÕ”¤(€€€ÁØ¹Í•Ñ}É•±•…Í”¡QÉÕ”¤(€€€ÁØ¹½¹}‰É½…‘…ÍÐ ¤(€€€ÁÙ}½µµ…¹€ô½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Íl´Åt(€€€…ÍÍ•ÉÐÁÙ}½µµ…¹‘lÉt¡ì‰¡•…Ñ•É}•¹…‰±•ˆèQÉÕ•ô°½½É‘¥¹…Ñ½È¹‘…Ñ„¤¥Ì¹½Ð9½¹”((€€€½½É‘¥¹…Ñ½È¹‘…Ñ…l‰¡•…Ñ•É}•¹…‰±•‰t€ôQÉÕ”(€€€ÁØ¹½¹}‰É½…‘…ÍÐ ¤(€€€…ÍÍ•ÉÐÁØ¹…Ñ¥Ù”(€€€…ÍÍ•ÉÐÁØ¹ÕÍ•É}•¹…‰±•¥Ì…±Í”(€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹•¹ÑÉä¹½ÁÑ¥½¹Íl‰ÁÙ}¡•…Ñ¥¹}½Ý¹•‰t¥ÌQÉÕ”(()‘•˜Ñ•ÍÑ}¡•…Ñ•É}…Éµ•‘}‰å}ÁÙ}Í•ÑÁ½¥¹Ñ}­••ÁÍ}ÁÙ}½Ý¹•ÉÍ¡¥À ¤€´ø9½¹”è(€€€½½É‘¥¹…Ñ½È€ô…­•½½É‘¥¹…Ñ½È ¤(€€€ÁØ€ôAY!•…Ñ¥¹½¹ÑÉ½±±•È¡½½É‘¥¹…Ñ½È¤(€€€ÁØ¹Í•Ñ}Í•ÑÁ½¥¹Ð Ìà¤(€€€ÁØ¹Í•Ñ}•¹…‰±•¡QÉÕ”¤(€€€ÁØ¹Í•Ñ}É•±•…Í”¡QÉÕ”¤(€€€ÁØ¹½¹}‰É½…‘…ÍÐ ¤(€€€…ÍÍ•ÉÐÁØ¹…Ñ¥Ù”((€€€€ŒQ¡”ÍÁ„µ…ä…É´Ñ¡”¡•…Ñ•È…Ì„Í¥‘”•™™•Ð½˜…•ÁÑ¥¹œÑ¡”AXÑ…É•Ð°(€€€€Œ‰•™½É”Ñ¡”¥¹Ñ•É…Ñ¥½¸ÌÍ•Á…É…Ñ”¡•…Ñ•Èµ½¸¥¹Ñ•¹Ð¥ÌÍ•¹Ð¸(€€€½½É‘¥¹…Ñ½È¹‘…Ñ…l‰Í•ÑÁ½¥¹Ð‰t€ô€Ìà(€€€½½É‘¥¹…Ñ½È¹‘…Ñ…l‰¡•…Ñ•É}•¹…‰±•‰t€ôQÉÕ”(€€€ÁØ¹½¹}‰É½…‘…ÍÐ ¤((€€€…ÍÍ•ÉÐÁØ¹…Ñ¥Ù”(€€€…ÍÍ•ÉÐÁØ¹ÕÍ•É}•¹…‰±•¥Ì…±Í”(€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹•¹ÑÉä¹½ÁÑ¥½¹Íl‰ÁÙ}¡•…Ñ¥¹}½Ý¹•‰t¥ÌQÉÕ”(()‘•˜Ñ•ÍÑ}‘¥ÍÁ±…å}¡•…Ñ•É}½™™}…±±½ÝÍ}ÁÙ}Ñ½}Ñ…­•}½Ù•É}……¥¸ ¤€´ø9½¹”è(€€€½½É‘¥¹…Ñ½È€ô…­•½½É‘¥¹…Ñ½È¡¡•…Ñ•É}•¹…‰±•õQÉÕ”¤(€€€½½É‘¥¹…Ñ½È¹•¹ÑÉä¹½ÁÑ¥½¹Ì€ôì(€€€€€€€€‰ÁÙ}ÕÍ•É}¡•…Ñ•É}•¹…‰±•ˆèQÉÕ”°(€€€€€€€€‰ÁÙ}ÕÍ•É}Í•ÑÁ½¥¹Ðˆè€ÌÔ°(€€€€€€€€‰ÁÙ}¡•…Ñ¥¹}Í•ÑÁ½¥¹Ðˆè€Ìà°(€€€ô(€€€ÁØ€ôAY!•…Ñ¥¹½¹ÑÉ½±±•È¡½½É‘¥¹…Ñ½È¤(€€€ÁØ¹Í•Ñ}•¹…‰±•¡QÉÕ”¤(€€€ÁØ¹Í•Ñ}É•±•…Í”¡QÉÕ”¤(€€€ÁØ¹½¹}‰É½…‘…ÍÐ ¤(€€€…ÍÍ•ÉÐ¹½ÐÁØ¹…Ñ¥Ù”((€€€½½É‘¥¹…Ñ½È¹‘…Ñ…l‰¡•…Ñ•É}•¹…‰±•‰t€ô…±Í”(€€€ÁØ¹½¹}‰É½…‘…ÍÐ ¤(€€€…ÍÍ•ÉÐÁØ¹ÕÍ•É}•¹…‰±•¥Ì…±Í”(€€€…ÍÍ•ÉÐÁØ¹…Ñ¥Ù”(€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹•¹ÑÉä¹½ÁÑ¥½¹Íl‰ÁÙ}¡•…Ñ¥¹}½Ý¹•‰t¥ÌQÉÕ”(()‘•˜Ñ•ÍÑ}‘¥ÍÁ±…å}½™™}‘ÕÉ¥¹}ÁÙ}É•ÅÕ•ÍÑÍ}¡•…Ñ•É}……¥¸ ¤€´ø9½¹”è(€€€½½É‘¥¹…Ñ½È€ô…­•½½É‘¥¹…Ñ½È ¤(€€€ÁØ€ôAY!•…Ñ¥¹½¹ÑÉ½±±•È¡½½É‘¥¹…Ñ½È¤(€€€ÁØ¹Í•Ñ}•¹…‰±•¡QÉÕ”¤(€€€ÁØ¹Í•Ñ}‘•±…ä¡½¸õQÉÕ”°Ù…±Õ”ôÀ¤(€€€ÁØ¹Í•Ñ}Í•ÑÁ½¥¹Ð Ìà¤(€€€ÁØ¹Í•Ñ}É•±•…Í”¡QÉÕ”¤(€€€ÁØ¹½¹}‰É½…‘…ÍÐ ¤(€€€ÁÙ}½µµ…¹€ô½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Íl´Åt(€€€ÁÙ}½µµ…¹‘lÉt¡ì‰¡•…Ñ•É}•¹…‰±•ˆèQÉÕ•ô°½½É‘¥¹…Ñ½È¹‘…Ñ„¤(€€€½½É‘¥¹…Ñ½È¹‘…Ñ…l‰¡•…Ñ•É}•¹…‰±•‰t€ôQÉÕ”(€€€ÁØ¹½¹}‰É½…‘…ÍÐ ¤((€€€½½É‘¥¹…Ñ½È¹‘…Ñ…l‰¡•…Ñ•É}•¹…‰±•‰t€ô…±Í”(€€€ÁØ¹½¹}‰É½…‘…ÍÐ ¤((€€€…ÍÍ•ÉÐÁØ¹…Ñ¥Ù”(€€€…ÍÍ•ÉÐÁØ¹ÕÍ•É}•¹…‰±•¥Ì…±Í”(€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Íl´ÅulÁt€ôô€‰¡•…Ñ•Èˆ(€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Íl´ÅulÉt (€€€€€€€ì‰¡•…Ñ•É}•¹…‰±•ˆèQÉÕ•ô°½½É‘¥¹…Ñ½È¹‘…Ñ„(€€€€¤€ôô½½É‘¥¹…Ñ½È¹…‘…ÁÑ•È¹‰Õ¥±‘}¡•…Ñ•É}½µµ…¹¡½¸õQÉÕ”¤(()ÁåÑ•ÍÐ¹µ…É¬¹Á…É…µ•ÑÉ¥é” ‰ÕÍ•É}•¹…‰±•ˆ°m…±Í”°QÉÕ”°9½¹•t¤)‘•˜Ñ•ÍÑ}‘¥Í…‰±¥¹}ÁÙ}…™Ñ•É}É•ÍÑ…ÉÑ}É•ÍÁ•ÑÍ}ÕÍ•É}Ñ¡•Éµ½ÍÑ…Ð (€€€ÕÍ•É}•¹…‰±•è‰½½°ð9½¹”°(¤€´ø9½¹”è(€€€½½É‘¥¹…Ñ½È€ô…­•½½É‘¥¹…Ñ½È¡¡•…Ñ•É}•¹…‰±•õQÉÕ”¤(€€€½½É‘¥¹…Ñ½È¹•¹ÑÉä¹½ÁÑ¥½¹Ì€ôì(€€€€€€€€‰ÁÙ}¡•…Ñ¥¹}•¹…‰±•ˆèQÉÕ”°(€€€€€€€€‰ÁÙ}ÕÍ•É}¡•…Ñ•É}•¹…‰±•ˆèÕÍ•É}•¹…‰±•°(€€€ô(€€€ÁØ€ôAY!•…Ñ¥¹½¹ÑÉ½±±•È¡½½É‘¥¹…Ñ½È¤(€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Ì€ôômt((€€€ÁØ¹Í•Ñ}•¹…‰±•¡…±Í”¤((€€€¥˜ÕÍ•É}•¹…‰±•¥Ì…±Í”è(€€€€€€€…ÍÍ•ÉÐm½µµ…¹‘lÁt™½È½µµ…¹¥¸½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Ít€ôôl(€€€€€€€€€€€€‰¡•…Ñ•Èˆ(€€€€€€€t(€€€€€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘ÍlÁulÉt (€€€€€€€€€€€ì‰¡•…Ñ•É}•¹…‰±•ˆè…±Í•ô°½½É‘¥¹…Ñ½È¹‘…Ñ„(€€€€€€€€¤€ôô½½É‘¥¹…Ñ½È¹…‘…ÁÑ•È¹‰Õ¥±‘}¡•…Ñ•É}½µµ…¹¡½¸õ…±Í”¤(€€€•±Í”è(€€€€€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Ì€ôômt(()ÁåÑ•ÍÐ¹µ…É¬¹…Íå¹¥¼)…Íå¹Œ‘•˜Ñ•ÍÑ}ÁÙ}É•±•…Í•}‘•±…åÍ}…¹‘}…¹•±Í}Á•¹‘¥¹}¡…¹” ¤€´ø9½¹”è(€€€½½É‘¥¹…Ñ½È€ô…­•½½É‘¥¹…Ñ½È ¤(€€€ÁØ€ôAY!•…Ñ¥¹½¹ÑÉ½±±•È¡½½É‘¥¹…Ñ½È¤(€€€…ÍÍ•ÉÐ€¡ÁØ¹½¹}‘•±…ä°ÁØ¹½™™}‘•±…ä¤€ôô€ ØÀ°€ØÀ¤(€€€ÁØ¹Í•Ñ}•¹…‰±•¡QÉÕ”¤(€€€ÁØ¹Í•Ñ}‘•±…ä¡½¸õQÉÕ”°Ù…±Õ”ôÄ¤(€€€ÁØ¹Í•Ñ}‘•±…ä¡½¸õ…±Í”°Ù…±Õ”ôÄ¤((€€€ÁØ¹É•ÅÕ•ÍÑ}É•±•…Í”¡QÉÕ”¤(€€€…ÍÍ•ÉÐÁØ¹É•±•…Í•}É•ÅÕ•ÍÑ•¥ÌQÉÕ”(€€€…ÍÍ•ÉÐÁØ¹É•±•…Í•¥Ì…±Í”(€€€…ÍÍ•ÉÐ¹½ÐÁØ¹…Ñ¥Ù”(€€€ÁØ¹É•ÅÕ•ÍÑ}É•±•…Í”¡…±Í”¤(€€€…Ý…¥Ð…Íå¹¥¼¹Í±••À À¤(€€€…ÍÍ•ÉÐÁØ¹É•±•…Í•¥Ì…±Í”(€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Ì€ôômt((€€€ÁØ¹É•ÅÕ•ÍÑ}É•±•…Í”¡QÉÕ”¤(€€€…Ý…¥Ð…Íå¹¥¼¹Í±••À Ä¸ÀÔ¤(€€€…ÍÍ•ÉÐÁØ¹É•±•…Í•¥ÌQÉÕ”(€€€…ÍÍ•ÉÐÁØ¹…Ñ¥Ù”(€€€ÁØ¹É•ÅÕ•ÍÑ}É•±•…Í”¡…±Í”¤(€€€…ÍÍ•ÉÐÁØ¹É•±•…Í•¥ÌQÉÕ”(€€€…Ý…¥Ð…Íå¹¥¼¹Í±••À Ä¸ÀÔ¤(€€€…ÍÍ•ÉÐÁØ¹É•±•…Í•¥Ì…±Í”(€€€…ÍÍ•ÉÐ¹½ÐÁØ¹…Ñ¥Ù”(()‘•˜Ñ•ÍÑ}ÁÙ}É•ÅÕ¥É•Í}…±±}½¹‘¥Ñ¥½¹Í}…¹‘}­••ÁÍ}ÕÍ•É}Ñ…É•Ð ¤€´ø9½¹”è(€€€½½É‘¥¹…Ñ½È€ô…­•½½É‘¥¹…Ñ½È ¤(€€€ÁØ€ôAY!•…Ñ¥¹½¹ÑÉ½±±•È¡½½É‘¥¹…Ñ½È¤(€€€ÁØ¹Í•Ñ}Í•ÑÁ½¥¹Ð Ìà¤(€€€ÁØ¹Í•Ñ}É•±•…Í”¡QÉÕ”¤(€€€…ÍÍ•ÉÐ¹½ÐÁØ¹…Ñ¥Ù”(€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Ì€ôômt((€€€ÁØ¹Í•Ñ}•¹…‰±•¡QÉÕ”¤(€€€…ÍÍ•ÉÐÁØ¹…Ñ¥Ù”(€€€…ÍÍ•ÉÐÁØ¹ÕÍ•É}•¹…‰±•¥Ì…±Í”(€€€…ÍÍ•ÉÐÁØ¹ÕÍ•É}Í•ÑÁ½¥¹Ð€ôô€ÌÈ(€€€…ÍÍ•ÉÐm½µµ…¹‘lÁt™½È½µµ…¹¥¸½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Ít€ôôl(€€€€€€€€‰Í•ÑÁ½¥¹Ðˆ°(€€€€€€€€‰¡•…Ñ•Èˆ°(€€€t(€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘ÍlÁulÉt (€€€€€€€ì‰Í•ÑÁ½¥¹Ðˆè€Ìáô°½½É‘¥¹…Ñ½È¹‘…Ñ„(€€€€¤€ôô½½É‘¥¹…Ñ½È¹…‘…ÁÑ•È¹‰Õ¥±‘}Ñ•µÁ}½µµ…¹ Ìà¤(€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘ÍlÅulÉt (€€€€€€€ì‰¡•…Ñ•É}•¹…‰±•ˆèQÉÕ•ô°½½É‘¥¹…Ñ½È¹‘…Ñ„(€€€€¤€ôô½½É‘¥¹…Ñ½È¹…‘…ÁÑ•È¹‰Õ¥±‘}¡•…Ñ•É}½µµ…¹¡½¸õQÉÕ”¤((€€€ÁØ¹Í•Ñ}ÕÍ•É}Í•ÑÁ½¥¹Ð ÌÐ¤(€€€…ÍÍ•ÉÐÁØ¹ÕÍ•É}Í•ÑÁ½¥¹Ð€ôô€ÌÐ(€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹•¹ÑÉä¹½ÁÑ¥½¹Íl‰ÁÙ}ÕÍ•É}Í•ÑÁ½¥¹Ð‰t€ôô€ÌÐ(€€€½µµ…¹‘Í}‰•™½É•}É•±•…Í”€ô±•¸¡½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Ì¤(€€€ÁØ¹Í•Ñ}É•±•…Í”¡…±Í”¤(€€€…ÍÍ•ÉÐ¹½ÐÁØ¹…Ñ¥Ù”(€€€…ÍÍ•ÉÐÁØ¹ÕÍ•É}•¹…‰±•¥Ì…±Í”(€€€…ÍÍ•ÉÐÁØ¹ÕÍ•É}Í•ÑÁ½¥¹Ð€ôô€ÌÐ(€€€…ÍÍ•ÉÐ±•¸¡½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Ì¤€ôô½µµ…¹‘Í}‰•™½É•}É•±•…Í”(()‘•˜Ñ•ÍÑ}É•Ù½­¥¹}ÁÙ}É•±•…Í•}‘½•Í}¹½Ñ}¡…¹•}ÕÍ•É}Ñ¡•Éµ½ÍÑ…Ñ}½É}Í•ÑÁ½¥¹Ð ¤€´ø9½¹”è(€€€½½É‘¥¹…Ñ½È€ô…­•½½É‘¥¹…Ñ½È ¤(€€€ÁØ€ôAY!•…Ñ¥¹½¹ÑÉ½±±•È¡½½É‘¥¹…Ñ½È¤(€€€ÁØ¹Í•Ñ}Í•ÑÁ½¥¹Ð Ìà¤(€€€ÁØ¹Í•Ñ}•¹…‰±•¡QÉÕ”¤(€€€ÁØ¹Í•Ñ}É•±•…Í”¡QÉÕ”¤(€€€…ÍÍ•ÉÐÁØ¹…Ñ¥Ù”((€€€½µµ…¹‘Í}‰•™½É•}É•±•…Í”€ô±•¸¡½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Ì¤(€€€ÁØ¹Í•Ñ}É•±•…Í”¡…±Í”¤((€€€…ÍÍ•ÉÐÁØ¹…Ñ¥Ù”¥Ì…±Í”(€€€…ÍÍ•ÉÐÁØ¹ÕÍ•É}•¹…‰±•¥Ì…±Í”(€€€…ÍÍ•ÉÐÁØ¹ÕÍ•É}Í•ÑÁ½¥¹Ð€ôô€ÌÈ(€€€…ÍÍ•ÉÐ±•¸¡½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Ì¤€ôô½µµ…¹‘Í}‰•™½É•}É•±•…Í”(()ÁåÑ•ÍÐ¹µ…É¬¹Á…É…µ•ÑÉ¥é” (€€€€ ‰¡•…Ñ•É}•¹…‰±•ˆ°€‰µ½‘”ˆ°€‰½¹¹•Ñ•ˆ¤°(€€€l¡QÉÕ”°€‰µ…¹Õ…°ˆ°QÉÕ”¤°€¡…±Í”°€‰…ÕÑ¼ˆ°QÉÕ”¤°€¡…±Í”°€‰µ…¹Õ…°ˆ°…±Í”¥t°(¤)‘•˜Ñ•ÍÑ}ÁÙ}‘½•Í}¹½Ñ}Ñ…­•}½Ù•É}ÕÍ•É}½É}Õ¹…Ù…¥±…‰±•}ÍÁ„ (€€€¡•…Ñ•É}•¹…‰±•è‰½½°°µ½‘”èÍÑÈ°½¹¹•Ñ•è‰½½°(¤€´ø9½¹”è(€€€½½É‘¥¹…Ñ½È€ô…­•½½É‘¥¹…Ñ½È¡¡•…Ñ•É}•¹…‰±•õ¡•…Ñ•É}•¹…‰±•°µ½‘”õµ½‘”¤(€€€½½É‘¥¹…Ñ½È¹¥Í}½¹¹•Ñ•€ô½¹¹•Ñ•(€€€ÁØ€ôAY!•…Ñ¥¹½¹ÑÉ½±±•È¡½½É‘¥¹…Ñ½È¤(€€€ÁØ¹Í•Ñ}Í•ÑÁ½¥¹Ð Ìà¤(€€€ÁØ¹Í•Ñ}•¹…‰±•¡QÉÕ”¤(€€€ÁØ¹Í•Ñ}É•±•…Í”¡QÉÕ”¤((€€€…ÍÍ•ÉÐ¹½ÐÁØ¹…Ñ¥Ù”(€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Ì€ôômt(()‘•˜Ñ•ÍÑ}ÁÙ}Ý…¥ÑÍ}™½É}Á¡åÍ¥…±}¡•…Ñ•É}½™™}•Ù•¹}Ý¥Ñ¡}Í…Ù•‘}ÕÍ•É}½™˜ ¤€´ø9½¹”è(€€€½½É‘¥¹…Ñ½È€ô…­•½½É‘¥¹…Ñ½È¡¡•…Ñ•É}•¹…‰±•õQÉÕ”¤(€€€½½É‘¥¹…Ñ½È¹•¹ÑÉä¹½ÁÑ¥½¹Ì€ôì(€€€€€€€€‰ÁÙ}ÕÍ•É}¡•…Ñ•É}•¹…‰±•ˆè…±Í”°(€€€€€€€€‰ÁÙ}¡•…Ñ¥¹}Í•ÑÁ½¥¹Ðˆè€Ìà°(€€€ô(€€€ÁØ€ôAY!•…Ñ¥¹½¹ÑÉ½±±•È¡½½É‘¥¹…Ñ½È¤(€€€ÁØ¹Í•Ñ}•¹…‰±•¡QÉÕ”¤(€€€ÁØ¹Í•Ñ}É•±•…Í”¡QÉÕ”¤(€€€…ÍÍ•ÉÐ¹½ÐÁØ¹…Ñ¥Ù”((€€€½½É‘¥¹…Ñ½È¹‘…Ñ…l‰¡•…Ñ•É}•¹…‰±•‰t€ô…±Í”(€€€ÁØ¹½¹}‰É½…‘…ÍÐ ¤(€€€…ÍÍ•ÉÐÁØ¹…Ñ¥Ù”(()‘•˜Ñ•ÍÑ}ÕÍ•É}¡•…Ñ}É•ÅÕ•ÍÑ}…¹•±Í}Á•¹‘¥¹}ÁÙ}ÝÉ¥Ñ” ¤€´ø9½¹”è(€€€½½É‘¥¹…Ñ½È€ô…­•½½É‘¥¹…Ñ½È ¤(€€€ÁØ€ôAY!•…Ñ¥¹½¹ÑÉ½±±•È¡½½É‘¥¹…Ñ½È¤(€€€ÁØ¹Í•Ñ}Í•ÑÁ½¥¹Ð Ìà¤(€€€ÁØ¹Í•Ñ}•¹…‰±•¡QÉÕ”¤(€€€ÁØ¹Í•Ñ}É•±•…Í”¡QÉÕ”¤(€€€Á•¹‘¥¹}ÁÙ}¡•…Ñ•È€ô½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Íl´Åt((€€€ÁØ¹ÕÍ•É}ÑÕÉ¹}½¸ ¤(€€€…ÍÍ•ÉÐÁØ¹…Ñ¥Ù”¥Ì…±Í”(€€€…ÍÍ•ÉÐÁØ¹ÕÍ•É}•¹…‰±•¥ÌQÉÕ”(€€€…ÍÍ•ÉÐÁ•¹‘¥¹}ÁÙ}¡•…Ñ•ÉlÉt¡ì‰¡•…Ñ•É}•¹…‰±•ˆèQÉÕ•ô°½½É‘¥¹…Ñ½È¹‘…Ñ„¤¥Ì9½¹”(€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Íl´ÅulÁt€ôô€‰Í•ÑÁ½¥¹Ðˆ(()‘•˜Ñ•ÍÑ}ÁÙ}…¹}Ñ…­•}½Ù•É}…™Ñ•É}½¹¹•Ñ¥½¹}É•ÑÕÉ¹Ì ¤€´ø9½¹”è(€€€½½É‘¥¹…Ñ½È€ô…­•½½É‘¥¹…Ñ½È ¤(€€€½½É‘¥¹…Ñ½È¹¥Í}½¹¹•Ñ•€ô…±Í”(€€€ÁØ€ôAY!•…Ñ¥¹½¹ÑÉ½±±•È¡½½É‘¥¹…Ñ½È¤(€€€ÁØ¹Í•Ñ}Í•ÑÁ½¥¹Ð Ìà¤(€€€ÁØ¹Í•Ñ}•¹…‰±•¡QÉÕ”¤(€€€ÁØ¹Í•Ñ}É•±•…Í”¡QÉÕ”¤(€€€ÁØ¹Í•Ñ}Í•ÑÁ½¥¹Ð Ìà¤(€€€…ÍÍ•ÉÐ¹½ÐÁØ¹…Ñ¥Ù”((€€€½½É‘¥¹…Ñ½È¹¥Í}½¹¹•Ñ•€ôQÉÕ”(€€€ÁØ¹½¹}‰É½…‘…ÍÐ ¤(€€€…ÍÍ•ÉÐÁØ¹…Ñ¥Ù”(()‘•˜Ñ•ÍÑ}ÁÙ}É•±¥¹ÅÕ¥Í¡•Í}½¹ÑÉ½±}Ý¡•¹}µ…¹Õ…±}µ½‘•}¥Í}É•µ½Ù• ¤€´ø9½¹”è(€€€½½É‘¥¹…Ñ½È€ô…­•½½É‘¥¹…Ñ½È ¤(€€€ÁØ€ôAY!•…Ñ¥¹½¹ÑÉ½±±•È¡½½É‘¥¹…Ñ½È¤(€€€ÁØ¹Í•Ñ}•¹…‰±•¡QÉÕ”¤(€€€ÁØ¹Í•Ñ}É•±•…Í”¡QÉÕ”¤(€€€…ÍÍ•ÉÐÁØ¹…Ñ¥Ù”((€€€½½É‘¥¹…Ñ½È¹¡•…Ñ•É}µ½‘”€ô€‰…ÕÑ¼ˆ(€€€ÁØ¹½¹}‰É½…‘…ÍÐ ¤(€€€…ÍÍ•ÉÐ¹½ÐÁØ¹…Ñ¥Ù”(€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Íl´ÉulÁt€ôô€‰¡•…Ñ•Èˆ(€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Íl´ÅulÁt€ôô€‰Í•ÑÁ½¥¹Ðˆ(()‘•˜Ñ•ÍÑ}™…¥±•‘}ÁÙ}½µµ…¹‘}É•±•…Í•Í}½¹ÑÉ½° ¤€´ø9½¹”è(€€€½½É‘¥¹…Ñ½È€ô…­•½½É‘¥¹…Ñ½È ¤(€€€ÁØ€ôAY!•…Ñ¥¹½¹ÑÉ½±±•È¡½½É‘¥¹…Ñ½È¤(€€€ÁØ¹Í•Ñ}Í•ÑÁ½¥¹Ð Ìà¤(€€€ÁØ¹Í•Ñ}•¹…‰±•¡QÉÕ”¤(€€€ÁØ¹Í•Ñ}É•±•…Í”¡QÉÕ”¤(€€€™…¥±ÕÉ”€ô½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Íl´ÅulÍt(€€€…ÍÍ•ÉÐ™…¥±ÕÉ”¥Ì¹½Ð9½¹”((€€€™…¥±ÕÉ” ¤(€€€…ÍÍ•ÉÐÁØ¹…Ñ¥Ù”¥Ì…±Í”(€€€…ÍÍ•ÉÐÁØ¹É•±•…Í•¥Ì…±Í”(€€€…ÍÍ•ÉÐm½µµ…¹‘lÁt™½È½µµ…¹¥¸½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Íl´Èéut€ôôl(€€€€€€€€‰¡•…Ñ•Èˆ°(€€€€€€€€‰Í•ÑÁ½¥¹Ðˆ°(€€€t(()ÁåÑ•ÍÐ¹µ…É¬¹…Íå¹¥¼)…Íå¹Œ‘•˜Ñ•ÍÑ}ÁÙ}Ñ…É•Ñ}™½±±½ÝÍ}ÕÉÉ•¹Ñ}Ñ•µÁ•É…ÑÕÉ•}Ý¡¥±•}ÕÍ•É}Ñ¡•Éµ½ÍÑ…Ñ}¥Í}½™˜ ¤€´ø9½¹”è(€€€½½É‘¥¹…Ñ½È€ô…­•½½É‘¥¹…Ñ½È ¤(€€€ÁØ€ôAY!•…Ñ¥¹½¹ÑÉ½±±•È¡½½É‘¥¹…Ñ½È¤(€€€½½É‘¥¹…Ñ½È¹ÁÙ}¡•…Ñ¥¹œ€ôÁØ(€€€±¥µ…Ñ”€ôMÁ…±¥µ…Ñ”¡½½É‘¥¹…Ñ½È°½½É‘¥¹…Ñ½È¹•¹ÑÉä¤(€€€±¥µ…Ñ”¹}…Éµ}Á•¹‘¥¹}¡Ù…}Ñ¥µ•½ÕÐ€ô±…µ‰‘„è9½¹”(€€€±¥µ…Ñ”¹…Íå¹}ÝÉ¥Ñ•}¡…}ÍÑ…Ñ”€ô±…µ‰‘„è9½¹”((€€€ÁØ¹Í•Ñ}Í•ÑÁ½¥¹Ð Ìà¤(€€€ÁØ¹Í•Ñ}•¹…‰±•¡QÉÕ”¤(€€€ÁØ¹Í•Ñ}É•±•…Í”¡QÉÕ”¤(€€€½½É‘¥¹…Ñ½È¹‘…Ñ„€ôì(€€€€€€€€‰¡•…Ñ•É}•¹…‰±•ˆèQÉÕ”°(€€€€€€€€‰Í•ÑÁ½¥¹Ðˆè€Ìà°(€€€€€€€€‰ÕÉÉ•¹Ñ}Ñ•µÁ•É…ÑÕÉ”ˆè€Èä°(€€€€€€€€‰ÍÑ…ÑÕÌˆè€‰¡•…Ñ¥¹œˆ°(€€€ô((€€€…ÍÍ•ÉÐ±¥µ…Ñ”¹¡Ù…}µ½‘”€ôô!Y5½‘”¹=(€€€…ÍÍ•ÉÐ±¥µ…Ñ”¹Ñ…É•Ñ}Ñ•µÁ•É…ÑÕÉ”€ôô€Èä(€€€½½É‘¥¹…Ñ½È¹‘…Ñ…l‰ÕÉÉ•¹Ñ}Ñ•µÁ•É…ÑÕÉ”‰t€ô€ÌÀ(€€€…ÍÍ•ÉÐ±¥µ…Ñ”¹Ñ…É•Ñ}Ñ•µÁ•É…ÑÕÉ”€ôô€ÌÀ(€€€…Ý…¥Ð±¥µ…Ñ”¹…Íå¹}Í•Ñ}Ñ•µÁ•É…ÑÕÉ”¡Ñ•µÁ•É…ÑÕÉ”ôÌÐ¤(€€€…ÍÍ•ÉÐ±¥µ…Ñ”¹Ñ…É•Ñ}Ñ•µÁ•É…ÑÕÉ”€ôô€ÌÐ(€€€…ÍÍ•ÉÐÁØ¹ÕÍ•É}Í•ÑÁ½¥¹Ð€ôô€ÌÐ(€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Íl´ÅulÁt€ôô€‰¡•…Ñ•Èˆ((€€€½½É‘¥¹…Ñ½È¹‘…Ñ…l‰ÕÉÉ•¹Ñ}Ñ•µÁ•É…ÑÕÉ”‰t€ô€ÌÄ(€€€…ÍÍ•ÉÐ±¥µ…Ñ”¹Ñ…É•Ñ}Ñ•µÁ•É…ÑÕÉ”€ôô€ÌÄ(€€€…Ý…¥Ð±¥µ…Ñ”¹…Íå¹}Í•Ñ}¡Ù…}µ½‘”¡!Y5½‘”¹!P¤(€€€…ÍÍ•ÉÐÁØ¹…Ñ¥Ù”¥Ì…±Í”(€€€…ÍÍ•ÉÐÁØ¹ÕÍ•É}•¹…‰±•¥ÌQÉÕ”(€€€…ÍÍ•ÉÐ±¥µ…Ñ”¹Ñ…É•Ñ}Ñ•µÁ•É…ÑÕÉ”€ôô€ÌÐ(€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Íl´ÉulÁt€ôô€‰Í•ÑÁ½¥¹Ðˆ(€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Íl´ÅulÁt€ôô€‰¡•…Ñ•Èˆ(()ÁåÑ•ÍÐ¹µ…É¬¹…Íå¹¥¼)…Íå¹Œ‘•˜Ñ•ÍÑ}ÕÍ•É}¡•…Ñ•É}ÍÝ¥Ñ¡}…¹}Ñ…­•}ÁÉ¥½É¥Ñå}½Ù•É}ÁØ ¤€´ø9½¹”è(€€€½½É‘¥¹…Ñ½È€ô…­•½½É‘¥¹…Ñ½È ¤(€€€ÁØ€ôAY!•…Ñ¥¹½¹ÑÉ½±±•È¡½½É‘¥¹…Ñ½È¤(€€€½½É‘¥¹…Ñ½È¹ÁÙ}¡•…Ñ¥¹œ€ôÁØ(€€€ÁØ¹Í•Ñ}•¹…‰±•¡QÉÕ”¤(€€€ÁØ¹Í•Ñ}É•±•…Í”¡QÉÕ”¤(€€€½½É‘¥¹…Ñ½È¹‘…Ñ„€ôì‰¡•…Ñ•É}•¹…‰±•ˆèQÉÕ”°€‰Í•ÑÁ½¥¹Ðˆè€Ìáô((€€€¡•…Ñ•È€ôMÁ…!•…Ñ•ÉMÝ¥Ñ ¡½½É‘¥¹…Ñ½È°½½É‘¥¹…Ñ½È¹•¹ÑÉä¤(€€€¡•…Ñ•È¹}…Éµ}Á•¹‘¥¹}Ñ¥µ•½ÕÐ€ô±…µ‰‘„è9½¹”(€€€¡•…Ñ•È¹…Íå¹}ÝÉ¥Ñ•}¡…}ÍÑ…Ñ”€ô±…µ‰‘„è9½¹”(€€€…ÍÍ•ÉÐ¡•…Ñ•È¹¥Í}½¸¥Ì…±Í”((€€€…Ý…¥Ð¡•…Ñ•È¹…Íå¹}ÑÕÉ¹}½¸ ¤(€€€…ÍÍ•ÉÐÁØ¹…Ñ¥Ù”¥Ì…±Í”(€€€…ÍÍ•ÉÐÁØ¹ÕÍ•É}•¹…‰±•¥ÌQÉÕ”(€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Íl´ÅulÁt€ôô€‰¡•…Ñ•Èˆ(()ÁåÑ•ÍÐ¹µ…É¬¹…Íå¹¥¼)…Íå¹Œ‘•˜Ñ•ÍÑ}ÁÙ}Ý…¥ÑÍ}Õ¹Ñ¥±}ÕÍ•É}½™™}½µµ…¹‘}¥Í}½¹™¥Éµ• ¤€´ø9½¹”è(€€€½½É‘¥¹…Ñ½È€ô…­•½½É‘¥¹…Ñ½È¡¡•…Ñ•É}•¹…‰±•õQÉÕ”¤(€€€ÁØ€ôAY!•…Ñ¥¹½¹ÑÉ½±±•È¡½½É‘¥¹…Ñ½È¤(€€€½½É‘¥¹…Ñ½È¹ÁÙ}¡•…Ñ¥¹œ€ôÁØ(€€€±¥µ…Ñ”€ôMÁ…±¥µ…Ñ”¡½½É‘¥¹…Ñ½È°½½É‘¥¹…Ñ½È¹•¹ÑÉä¤(€€€±¥µ…Ñ”¹}…Éµ}Á•¹‘¥¹}¡Ù…}Ñ¥µ•½ÕÐ€ô±…µ‰‘„è9½¹”(€€€±¥µ…Ñ”¹…Íå¹}ÝÉ¥Ñ•}¡…}ÍÑ…Ñ”€ô±…µ‰‘„è9½¹”((€€€ÁØ¹Í•Ñ}•¹…‰±•¡QÉÕ”¤(€€€ÁØ¹Í•Ñ}‘•±…ä¡½¸õQÉÕ”°Ù…±Õ”ôÀ¤(€€€ÁØ¹Í•Ñ}Í•ÑÁ½¥¹Ð Ìà¤(€€€ÁØ¹Í•Ñ}É•±•…Í”¡QÉÕ”¤(€€€…ÍÍ•ÉÐ¹½ÐÁØ¹…Ñ¥Ù”(€€€…Ý…¥Ð±¥µ…Ñ”¹…Íå¹}Í•Ñ}¡Ù…}µ½‘”¡!Y5½‘”¹=¤(€€€…ÍÍ•ÉÐ¹½ÐÁØ¹…Ñ¥Ù”(€€€…ÍÍ•ÉÐ½½É‘¥¹…Ñ½È¹¥¹Ñ•¹Ñ}ÅÕ•Õ”¹½µµ…¹‘Íl´ÅulÁt€ôô€‰¡•…Ñ•Èˆ((€€€½½É‘¥¹…Ñ½È¹‘…Ñ…l‰¡•…Ñ•É}•¹…‰±•‰t€ô…±Í”(€€€ÁØ¹½¹}‰É½…‘…ÍÐ ¤(€€€…ÍÍ•ÉÐÁØ¹…Ñ¥Ù”(