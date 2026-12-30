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
            # PV armed the physical heater, so disarm it when PV control ends.
            # Keep the user's thermostat mode and target untouched.
            if self.user_enabled is False:
                self._submit_heater(False)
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

    ×®ø¶‰žËkºwµçF7–æ5÷WFFUöVçG'“×6VÆbå÷WFFUöVçG'’¢¢6VÆbæ–çFVçE÷VWVRÒf¶T–çFVçEVWVR‚¢6VÆbæÆ—7FVæW%÷WFFW2Ò  ¢FVb÷WFFUöVçG'’‡6VÆbÂVçG'’Â¢Â÷F–öç2’ÓâæöæS ¢VçG'’æ÷F–öç2Ò÷F–öç0 ¢FVb7–æ5÷WFFUöÆ—7FVæW'2‡6VÆb’ÓâæöæS ¢6VÆbæÆ—7FVæW%÷WFFW2³Ò  ¤—FW7BæÖ&²ç&ÖWG&—¦R‚&†VFW%öVæ&ÆVB"Â´fÇ6RÂG'VUÒ¦FVbFW7E÷eöæWfW%÷6VæG5ööå÷7F'GW††VFW%öVæ&ÆVC¢&ööÂ’ÓâæöæS ¢6ö÷&F–æF÷"Òf¶T6ö÷&F–æF÷"††VFW%öVæ&ÆVCÖ†VFW%öVæ&ÆVB¢6ö÷&F–æF÷"æVçG'’æ÷F–öç2Ò²'eö†VF–æuöVæ&ÆVB#¢G'VWÐ¢bÒd†VF–æt6öçG&öÆÆW"†6ö÷&F–æF÷" ¢76W'BbæVæ&ÆVB—2G'VP¢76W'Bbç&VÆV6VB—2fÇ6P¢76W'Bbæ7F—fR—2fÇ6P¢76W'B6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG2ÓÒµÐ  ¤—FW7BæÖ&²ç&ÖWG&—¦R€¢‚'W6W%öVæ&ÆVB"Â&†VFW%öVæ&ÆVB"Â&W‡V7Eööfb"’À¢°¢„fÇ6RÂG'VRÂG'VR’À¢„fÇ6RÂfÇ6RÂfÇ6R’À¢…G'VRÂG'VRÂfÇ6R’À¢„æöæRÂG'VRÂfÇ6R’À¢ÒÀ¢¦FVbFW7Eöf—'7Eö'&öF67EöF—6&×5ö÷'†æVE÷eö†VFW"€¢W6W%öVæ&ÆVC¢&ööÂÂæöæRÂ†VFW%öVæ&ÆVC¢&ööÂÂW‡V7Eööfc¢&ööÀ¢’ÓâæöæS ¢6ö÷&F–æF÷"Òf¶T6ö÷&F–æF÷"††VFW%öVæ&ÆVCÖ†VFW%öVæ&ÆVB¢6ö÷&F–æF÷"æVçG'’æ÷F–öç2Ò°¢'eö†VF–æuöVæ&ÆVB#¢G'VRÀ¢'e÷W6W%ö†VFW%öVæ&ÆVB#¢W6W%öVæ&ÆVBÀ¢Ð¢bÒd†VF–æt6öçG&öÆÆW"†6ö÷&F–æF÷"¢76W'Bbç&VÆV6VB—2fÇ6P¢76W'B6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG2ÓÒµÐ ¢bæöåö'&öF67B‚¢bæöåö'&öF67B‚ ¢76W'BÆVâ†6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG2’ÓÒ–çB†W‡V7Eööfb¢–bW‡V7Eööfc ¢76W'B6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG5³Õ³%Ò€¢²&†VFW%öVæ&ÆVB#¢fÇ6WÒÂ6ö÷&F–æF÷"æFF¢’ÓÒ6ö÷&F–æF÷"æFFW"æ'V–ÆEö†VFW%ö6öÖÖæB†öãÔfÇ6R  ¦FVbFW7E÷&W7F'E÷&W6W'fW5÷6fVE÷W6W%ööfeöWfVå÷v—F†÷WE÷eö÷væW'6†—‚’ÓâæöæS ¢6ö÷&F–æF÷"Òf¶T6ö÷&F–æF÷"††VFW%öVæ&ÆVCÕG'VR¢6ö÷&F–æF÷"æVçG'’æ÷F–öç2Ò°¢'eö†VF–æuöVæ&ÆVB#¢G'VRÀ¢'e÷W6W%ö†VFW%öVæ&ÆVB#¢fÇ6RÀ¢'eö†VF–æuö÷væVB#¢fÇ6RÀ¢Ð¢bÒd†VF–æt6öçG&öÆÆW"†6ö÷&F–æF÷" ¢bæöåö'&öF67B‚ ¢76W'Bbç&VÆV6VB—2fÇ6P¢76W'BbçW6W%öVæ&ÆVB—2fÇ6P¢76W'B¶6öÖÖæE³Òf÷"6öÖÖæB–â6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG5ÒÓÒ°¢&†VFW" ¢Ð  ¦FVbFW7E÷&W7F'Eö¶VW5÷eö÷væW'6†—÷VçF–Åö†VFW%ö—5ööfb‚’ÓâæöæS ¢6ö÷&F–æF÷"Òf¶T6ö÷&F–æF÷"††VFW%öVæ&ÆVCÕG'VR¢6ö÷&F–æF÷"æVçG'’æ÷F–öç2Ò°¢'eö†VF–æuöVæ&ÆVB#¢G'VRÀ¢'e÷W6W%ö†VFW%öVæ&ÆVB#¢fÇ6RÀ¢'eö†VF–æuö÷væVB#¢G'VRÀ¢Ð¢bÒd†VF–æt6öçG&öÆÆW"†6ö÷&F–æF÷" ¢bæöåö'&öF67B‚¢76W'B6ö÷&F–æF÷"æVçG'’æ÷F–öç5²'eö†VF–æuö÷væVB%Ò—2G'VP¢76W'B6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG5²ÓÕ³ÒÓÒ&†VFW"  ¢6ö÷&F–æF÷"æFF²&†VFW%öVæ&ÆVB%ÒÒfÇ6P¢bæöåö'&öF67B‚¢76W'B6ö÷&F–æF÷"æVçG'’æ÷F–öç5²'eö†VF–æuö÷væVB%Ò—2fÇ6P  ¦FVbFW7E÷&W7F'E÷&W7F÷&W5÷6fVEö7F—fU÷eö†VF–ær‚’ÓâæöæS ¢6ö÷&F–æF÷"Òf¶T6ö÷&F–æF÷"††VFW%öVæ&ÆVCÔfÇ6R¢6ö÷&F–æF÷"æVçG'’æ÷F–öç2Ò°¢'eö†VF–æuöVæ&ÆVB#¢G'VRÀ¢'eö†VF–æuö7F—fR#¢G'VRÀ¢'eö†VF–æu÷6WGö–çB#¢3‚À¢'e÷W6W%ö†VFW%öVæ&ÆVB#¢fÇ6RÀ¢Ð¢bÒd†VF–æt6öçG&öÆÆW"†6ö÷&F–æF÷" ¢76W'Bbæ7F—fR—2fÇ6P¢76W'Bbç&VÆV6VB—2G'VP¢bæöåö'&öF67B‚ ¢76W'Bbæ7F—fR—2G'VP¢76W'B¶6öÖÖæE³Òf÷"6öÖÖæB–â6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG5ÒÓÒ°¢'6WGö–çB"À¢&†VFW""À¢Ð¢76W'B6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG5³Õ³ÒÓÒ²'6WGö–çB#¢3‡Ð¢76W'B6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG5³Õ³ÒÓÒ²&†VFW%öVæ&ÆVB#¢G'VWÐ¢76W'B6ö÷&F–æF÷"æVçG'’æ÷F–öç5²'eö†VF–æuö7F—fR%Ò—2G'VP  ¦FVbFW7E÷&W7F'EöFöW5öæ÷E÷&W7F÷&U÷6fVE÷e÷v†VåöfVGW&U÷v5öF—6&ÆVB‚’ÓâæöæS ¢6ö÷&F–æF÷"Òf¶T6ö÷&F–æF÷"††VFW%öVæ&ÆVCÔfÇ6R¢6ö÷&F–æF÷"æVçG'’æ÷F–öç2Ò°¢'eö†VF–æuöVæ&ÆVB#¢fÇ6RÀ¢'eö†VF–æuö7F—fR#¢G'VRÀ¢'eö†VF–æu÷6WGö–çB#¢3‚À¢'e÷W6W%ö†VFW%öVæ&ÆVB#¢fÇ6RÀ¢Ð¢bÒd†VF–æt6öçG&öÆÆW"†6ö÷&F–æF÷" ¢bæöåö'&öF67B‚ ¢76W'Bbæ7F—fR—2fÇ6P¢76W'Bbç&VÆV6VB—2fÇ6P¢76W'B6ö÷&F–æF÷"æVçG'’æ÷F–öç5²'eö†VF–æuö7F—fR%Ò—2fÇ6P¢76W'B6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG2ÓÒµÐ  ¦FVbFW7E÷&W7F'Eöv—fW5÷6fVE÷W6W%÷F†W&Ö÷7FE÷&–÷&—G•ö÷fW%÷6fVE÷b‚’ÓâæöæS ¢6ö÷&F–æF÷"Òf¶T6ö÷&F–æF÷"††VFW%öVæ&ÆVCÕG'VR¢6ö÷&F–æF÷"æVçG'’æ÷F–öç2Ò°¢'eö†VF–æuöVæ&ÆVB#¢G'VRÀ¢'eö†VF–æuö7F—fR#¢G'VRÀ¢'eö†VF–æu÷6WGö–çB#¢3‚À¢'e÷W6W%ö†VFW%öVæ&ÆVB#¢G'VRÀ¢'e÷W6W%÷6WGö–çB#¢3RÀ¢Ð¢bÒd†VF–æt6öçG&öÆÆW"†6ö÷&F–æF÷" ¢bæöåö'&öF67B‚ ¢76W'Bbæ7F—fR—2fÇ6P¢76W'Bbç&VÆV6VB—2fÇ6P¢76W'B6ö÷&F–æF÷"æVçG'’æ÷F–öç5²'eö†VF–æuö7F—fR%Ò—2fÇ6P¢76W'B¶6öÖÖæE³Òf÷"6öÖÖæB–â6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG5ÒÓÒ°¢'6WGö–çB ¢Ð  ¦FVbFW7EöF—7Æ•÷6WGö–çE÷F¶W5÷&–÷&—G•ö÷fW%÷b‚’ÓâæöæS ¢6ö÷&F–æF÷"Òf¶T6ö÷&F–æF÷"‚¢bÒd†VF–æt6öçG&öÆÆW"†6ö÷&F–æF÷"¢bç6WE÷6WGö–çBƒ3‚¢bç6WEöVæ&ÆVB…G'VR¢bç6WE÷&VÆV6R…G'VR¢bæöåö'&öF67B‚ ¢6ö÷&F–æF÷"æFF²'6WGö–çB%ÒÒ3€¢bæöåö'&öF67B‚¢76W'Bbæ7F—fP¢76W'BbçW6W%÷6WGö–çBÓÒ3  ¢6ö÷&F–æF÷"æFF²'6WGö–çB%ÒÒ3P¢bæöåö'&öF67B‚¢76W'Bæ÷Bbæ7F—fP¢76W'BbçW6W%öVæ&ÆVB—2G'VP¢76W'BbçW6W%÷6WGö–çBÓÒ3P¢76W'B6ö÷&F–æF÷"æVçG'’æ÷F–öç5²'eö†VF–æuö÷væVB%Ò—2fÇ6P  ¦FVbFW7EöF—7Æ•ö†VFW%ööåö—5öæ÷EöÖ—7F¶Våöf÷%÷eö6öæf—&ÖF–öâ‚’ÓâæöæS ¢6ö÷&F–æF÷"Òf¶T6ö÷&F–æF÷"‚¢bÒd†VF–æt6öçG&öÆÆW"†6ö÷&F–æF÷"¢bç6WEöVæ&ÆVB…G'VR¢bç6WE÷&VÆV6R…G'VR¢bæöåö'&öF67B‚ ¢6ö÷&F–æF÷"æFF²&†VFW%öVæ&ÆVB%ÒÒG'VP¢bæöåö'&öF67B‚¢76W'Bbæ7F—fP¢76W'BbçW6W%öVæ&ÆVB—2fÇ6P¢76W'B6ö÷&F–æF÷"æVçG'’æ÷F–öç5²'eö†VF–æuö÷væVB%Ò—2G'VP  ¦FVbFW7E÷eö†VFW%ö6öæf—&ÖF–öåö¶VW5÷eö÷væW'6†—‚’ÓâæöæS ¢6ö÷&F–æF÷"Òf¶T6ö÷&F–æF÷"‚¢bÒd†VF–æt6öçG&öÆÆW"†6ö÷&F–æF÷"¢bç6WEöVæ&ÆVB…G'VR¢bç6WE÷&VÆV6R…G'VR¢bæöåö'&öF67B‚¢eö6öÖÖæBÒ6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG5²ÓÐ¢76W'Beö6öÖÖæE³%Ò‡²&†VFW%öVæ&ÆVB#¢G'VWÒÂ6ö÷&F–æF÷"æFF’—2æ÷BæöæP ¢6ö÷&F–æF÷"æFF²&†VFW%öVæ&ÆVB%ÒÒG'VP¢bæöåö'&öF67B‚¢76W'Bbæ7F—fP¢76W'BbçW6W%öVæ&ÆVB—2fÇ6P¢76W'B6ö÷&F–æF÷"æVçG'’æ÷F–öç5²'eö†VF–æuö÷væVB%Ò—2G'VP  ¦FVbFW7Eö†VFW%ö&ÖVEö'•÷e÷6WGö–çEö¶VW5÷eö÷væW'6†—‚’ÓâæöæS ¢6ö÷&F–æF÷"Òf¶T6ö÷&F–æF÷"‚¢bÒd†VF–æt6öçG&öÆÆW"†6ö÷&F–æF÷"¢bç6WE÷6WGö–çBƒ3‚¢bç6WEöVæ&ÆVB…G'VR¢bç6WE÷&VÆV6R…G'VR¢bæöåö'&öF67B‚¢76W'Bbæ7F—fP ¢2F†R7Ö’&ÒF†R†VFW"26–FRVffV7Böb66WF–ærF†RbF&vWBÀ¢2&Vf÷&RF†R–çFVw&F–öâw26W&FR†VFW"Ööâ–çFVçB—26VçBà¢6ö÷&F–æF÷"æFF²'6WGö–çB%ÒÒ3€¢6ö÷&F–æF÷"æFF²&†VFW%öVæ&ÆVB%ÒÒG'VP¢bæöåö'&öF67B‚ ¢76W'Bbæ7F—fP¢76W'BbçW6W%öVæ&ÆVB—2fÇ6P¢76W'B6ö÷&F–æF÷"æVçG'’æ÷F–öç5²'eö†VF–æuö÷væVB%Ò—2G'VP  ¦FVbFW7EöF—7Æ•ö†VFW%ööfeöÆÆ÷w5÷e÷Fõ÷F¶Uö÷fW%öv–â‚’ÓâæöæS ¢6ö÷&F–æF÷"Òf¶T6ö÷&F–æF÷"††VFW%öVæ&ÆVCÕG'VR¢6ö÷&F–æF÷"æVçG'’æ÷F–öç2Ò°¢'e÷W6W%ö†VFW%öVæ&ÆVB#¢G'VRÀ¢'e÷W6W%÷6WGö–çB#¢3RÀ¢'eö†VF–æu÷6WGö–çB#¢3‚À¢Ð¢bÒd†VF–æt6öçG&öÆÆW"†6ö÷&F–æF÷"¢bç6WEöVæ&ÆVB…G'VR¢bç6WE÷&VÆV6R…G'VR¢bæöåö'&öF67B‚¢76W'Bæ÷Bbæ7F—fP ¢6ö÷&F–æF÷"æFF²&†VFW%öVæ&ÆVB%ÒÒfÇ6P¢bæöåö'&öF67B‚¢76W'BbçW6W%öVæ&ÆVB—2fÇ6P¢76W'Bbæ7F—fP¢76W'B6ö÷&F–æF÷"æVçG'’æ÷F–öç5²'eö†VF–æuö÷væVB%Ò—2G'VP  ¦FVbFW7EöF—7Æ•ööfeöGW&–æu÷e÷&WVW7G5ö†VFW%öv–â‚’ÓâæöæS ¢6ö÷&F–æF÷"Òf¶T6ö÷&F–æF÷"‚¢bÒd†VF–æt6öçG&öÆÆW"†6ö÷&F–æF÷"¢bç6WEöVæ&ÆVB…G'VR¢bç6WEöFVÆ’†öãÕG'VRÂfÇVSÓ¢bç6WE÷6WGö–çBƒ3‚¢bç6WE÷&VÆV6R…G'VR¢bæöåö'&öF67B‚¢eö6öÖÖæBÒ6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG5²ÓÐ¢eö6öÖÖæE³%Ò‡²&†VFW%öVæ&ÆVB#¢G'VWÒÂ6ö÷&F–æF÷"æFF¢6ö÷&F–æF÷"æFF²&†VFW%öVæ&ÆVB%ÒÒG'VP¢bæöåö'&öF67B‚ ¢6ö÷&F–æF÷"æFF²&†VFW%öVæ&ÆVB%ÒÒfÇ6P¢bæöåö'&öF67B‚ ¢76W'Bbæ7F—fP¢76W'BbçW6W%öVæ&ÆVB—2fÇ6P¢76W'B6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG5²ÓÕ³ÒÓÒ&†VFW" ¢76W'B6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG5²ÓÕ³%Ò€¢²&†VFW%öVæ&ÆVB#¢G'VWÒÂ6ö÷&F–æF÷"æFF¢’ÓÒ6ö÷&F–æF÷"æFFW"æ'V–ÆEö†VFW%ö6öÖÖæB†öãÕG'VR  ¤—FW7BæÖ&²ç&ÖWG&—¦R‚'W6W%öVæ&ÆVB"Â´fÇ6RÂG'VRÂæöæUÒ¦FVbFW7EöF—6&Æ–æu÷eögFW%÷&W7F'E÷&W7V7G5÷W6W%÷F†W&Ö÷7FB€¢W6W%öVæ&ÆVC¢&ööÂÂæöæRÀ¢’ÓâæöæS ¢6ö÷&F–æF÷"Òf¶T6ö÷&F–æF÷"††VFW%öVæ&ÆVCÕG'VR¢6ö÷&F–æF÷"æVçG'’æ÷F–öç2Ò°¢'eö†VF–æuöVæ&ÆVB#¢G'VRÀ¢'e÷W6W%ö†VFW%öVæ&ÆVB#¢W6W%öVæ&ÆVBÀ¢Ð¢bÒd†VF–æt6öçG&öÆÆW"†6ö÷&F–æF÷"¢76W'B6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG2ÓÒµÐ ¢bç6WEöVæ&ÆVB„fÇ6R ¢–bW6W%öVæ&ÆVB—2fÇ6S ¢76W'B¶6öÖÖæE³Òf÷"6öÖÖæB–â6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG5ÒÓÒ°¢&†VFW" ¢Ð¢76W'B6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG5³Õ³%Ò€¢²&†VFW%öVæ&ÆVB#¢fÇ6WÒÂ6ö÷&F–æF÷"æFF¢’ÓÒ6ö÷&F–æF÷"æFFW"æ'V–ÆEö†VFW%ö6öÖÖæB†öãÔfÇ6R¢VÇ6S ¢76W'B6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG2ÓÒµÐ  ¤—FW7BæÖ&²æ7–æ6–ð¦7–æ2FVbFW7E÷e÷&VÆV6UöFVÆ—5öæEö6æ6VÇ5÷VæF–æuö6†ævR‚’ÓâæöæS ¢6ö÷&F–æF÷"Òf¶T6ö÷&F–æF÷"‚¢bÒd†VF–æt6öçG&öÆÆW"†6ö÷&F–æF÷"¢76W'B‡bæöåöFVÆ’ÂbæöfeöFVÆ’’ÓÒƒcÂc¢bç6WEöVæ&ÆVB…G'VR¢bç6WEöFVÆ’†öãÕG'VRÂfÇVSÓ¢bç6WEöFVÆ’†öãÔfÇ6RÂfÇVSÓ ¢bç&WVW7E÷&VÆV6R…G'VR¢76W'Bbç&VÆV6U÷&WVW7FVB—2G'VP¢76W'Bbç&VÆV6VB—2fÇ6P¢76W'Bæ÷Bbæ7F—fP¢bç&WVW7E÷&VÆV6R„fÇ6R¢v—B7–æ6–òç6ÆVWƒ¢76W'Bbç&VÆV6VB—2fÇ6P¢76W'B6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG2ÓÒµÐ ¢bç&WVW7E÷&VÆV6R…G'VR¢v—B7–æ6–òç6ÆVWƒãR¢76W'Bbç&VÆV6VB—2G'VP¢76W'Bbæ7F—fP¢bç&WVW7E÷&VÆV6R„fÇ6R¢76W'Bbç&VÆV6VB—2G'VP¢v—B7–æ6–òç6ÆVWƒãR¢76W'Bbç&VÆV6VB—2fÇ6P¢76W'Bæ÷Bbæ7F—fP  ¦FVbFW7E÷e÷&WV—&W5öÆÅö6öæF—F–öç5öæEö¶VW5÷W6W%÷F&vWB‚’ÓâæöæS ¢6ö÷&F–æF÷"Òf¶T6ö÷&F–æF÷"‚¢bÒd†VF–æt6öçG&öÆÆW"†6ö÷&F–æF÷"¢bç6WE÷6WGö–çBƒ3‚¢bç6WE÷&VÆV6R…G'VR¢76W'Bæ÷Bbæ7F—fP¢76W'B6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG2ÓÒµÐ ¢bç6WEöVæ&ÆVB…G'VR¢76W'Bbæ7F—fP¢76W'BbçW6W%öVæ&ÆVB—2fÇ6P¢76W'BbçW6W%÷6WGö–çBÓÒ3 ¢76W'B¶6öÖÖæE³Òf÷"6öÖÖæB–â6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG5ÒÓÒ°¢'6WGö–çB"À¢&†VFW""À¢Ð¢76W'B6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG5³Õ³%Ò€¢²'6WGö–çB#¢3‡ÒÂ6ö÷&F–æF÷"æFF¢’ÓÒ6ö÷&F–æF÷"æFFW"æ'V–ÆE÷FV×ö6öÖÖæBƒ3‚¢76W'B6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG5³Õ³%Ò€¢²&†VFW%öVæ&ÆVB#¢G'VWÒÂ6ö÷&F–æF÷"æFF¢’ÓÒ6ö÷&F–æF÷"æFFW"æ'V–ÆEö†VFW%ö6öÖÖæB†öãÕG'VR ¢bç6WE÷W6W%÷6WGö–çBƒ3B¢76W'BbçW6W%÷6WGö–çBÓÒ3@¢76W'B6ö÷&F–æF÷"æVçG'’æ÷F–öç5²'e÷W6W%÷6WGö–çB%ÒÓÒ3@¢6öÖÖæG5ö&Vf÷&U÷&VÆV6RÒÆVâ†6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG2¢bç6WE÷&VÆV6R„fÇ6R¢76W'Bæ÷Bbæ7F—fP¢76W'BbçW6W%öVæ&ÆVB—2fÇ6P¢76W'BbçW6W%÷6WGö–çBÓÒ3@¢76W'BÆVâ†6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG2’ÓÒ6öÖÖæG5ö&Vf÷&U÷&VÆV6R²¢76W'B6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG5²ÓÕ³ÒÓÒ&†VFW" ¢76W'B6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG5²ÓÕ³ÒÓÒ²&†VFW%öVæ&ÆVB#¢fÇ6WÐ  ¦FVbFW7E÷&Wfö¶–æu÷e÷&VÆV6UöF—6&×5ö†VFW%÷v—F†÷WEö6†æv–æu÷W6W%÷F†W&Ö÷7FB‚’ÓâæöæS ¢6ö÷&F–æF÷"Òf¶T6ö÷&F–æF÷"‚¢bÒd†VF–æt6öçG&öÆÆW"†6ö÷&F–æF÷"¢bç6WE÷6WGö–çBƒ3‚¢bç6WEöVæ&ÆVB…G'VR¢bç6WE÷&VÆV6R…G'VR¢76W'Bbæ7F—fP ¢6öÖÖæG5ö&Vf÷&U÷&VÆV6RÒÆVâ†6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG2¢bç6WE÷&VÆV6R„fÇ6R ¢76W'Bbæ7F—fR—2fÇ6P¢76W'BbçW6W%öVæ&ÆVB—2fÇ6P¢76W'BbçW6W%÷6WGö–çBÓÒ3 ¢76W'BÆVâ†6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG2’ÓÒ6öÖÖæG5ö&Vf÷&U÷&VÆV6R²¢76W'B6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG5²ÓÕ³ÒÓÒ&†VFW" ¢76W'B6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG5²ÓÕ³%Ò€¢²&†VFW%öVæ&ÆVB#¢fÇ6WÒÂ²&†VFW%öVæ&ÆVB#¢G'VRÂ'6WGö–çB#¢3‡Ð¢’ÓÒ6ö÷&F–æF÷"æFFW"æ'V–ÆEö†VFW%ö6öÖÖæB†öãÔfÇ6R  ¤—FW7BæÖ&²ç&ÖWG&—¦R€¢‚&†VFW%öVæ&ÆVB"Â&ÖöFR"Â&6öææV7FVB"’À¢²…G'VRÂ&ÖçVÂ"ÂG'VR’Â„fÇ6RÂ&WFò"ÂG'VR’Â„fÇ6RÂ&ÖçVÂ"ÂfÇ6R•ÒÀ¢¦FVbFW7E÷eöFöW5öæ÷E÷F¶Uö÷fW%÷W6W%ö÷%÷Væf–Æ&ÆU÷7€¢†VFW%öVæ&ÆVC¢&ööÂÂÖöFS¢7G"Â6öææV7FVC¢&ööÀ¢’ÓâæöæS ¢6ö÷&F–æF÷"Òf¶T6ö÷&F–æF÷"††VFW%öVæ&ÆVCÖ†VFW%öVæ&ÆVBÂÖöFSÖÖöFR¢6ö÷&F–æF÷"æ—5ö6öææV7FVBÒ6öææV7FV@¢bÒd†VF–æt6öçG&öÆÆW"†6ö÷&F–æF÷"¢bç6WE÷6WGö–çBƒ3‚¢bç6WEöVæ&ÆVB…G'VR¢bç6WE÷&VÆV6R…G'VR ¢76W'Bæ÷Bbæ7F—fP¢76W'B6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG2ÓÒµÐ  ¦FVbFW7E÷e÷v—G5öf÷%÷‡—6–6Åö†VFW%ööfeöWfVå÷v—F…÷6fVE÷W6W%ööfb‚’ÓâæöæS ¢6ö÷&F–æF÷"Òf¶T6ö÷&F–æF÷"††VFW%öVæ&ÆVCÕG'VR¢6ö÷&F–æF÷"æVçG'’æ÷F–öç2Ò°¢'e÷W6W%ö†VFW%öVæ&ÆVB#¢fÇ6RÀ¢'eö†VF–æu÷6WGö–çB#¢3‚À¢Ð¢bÒd†VF–æt6öçG&öÆÆW"†6ö÷&F–æF÷"¢bç6WEöVæ&ÆVB…G'VR¢bç6WE÷&VÆV6R…G'VR¢76W'Bæ÷Bbæ7F—fP ¢6ö÷&F–æF÷"æFF²&†VFW%öVæ&ÆVB%ÒÒfÇ6P¢bæöåö'&öF67B‚¢76W'Bbæ7F—fP  ¦FVbFW7E÷W6W%ö†VE÷&WVW7Eö6æ6VÇ5÷VæF–æu÷e÷w&—FR‚’ÓâæöæS ¢6ö÷&F–æF÷"Òf¶T6ö÷&F–æF÷"‚¢bÒd†VF–æt6öçG&öÆÆW"†6ö÷&F–æF÷"¢bç6WE÷6WGö–çBƒ3‚¢bç6WEöVæ&ÆVB…G'VR¢bç6WE÷&VÆV6R…G'VR¢VæF–æu÷eö†VFW"Ò6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG5²ÓÐ ¢bçW6W%÷GW&åööâ‚¢76W'Bbæ7F—fR—2fÇ6P¢76W'BbçW6W%öVæ&ÆVB—2G'VP¢76W'BVæF–æu÷eö†VFW%³%Ò‡²&†VFW%öVæ&ÆVB#¢G'VWÒÂ6ö÷&F–æF÷"æFF’—2æöæP¢76W'B6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG5²ÓÕ³ÒÓÒ'6WGö–çB   ¦FVbFW7E÷eö6å÷F¶Uö÷fW%ögFW%ö6öææV7F–öå÷&WGW&ç2‚’ÓâæöæS ¢6ö÷&F–æF÷"Òf¶T6ö÷&F–æF÷"‚¢6ö÷&F–æF÷"æ—5ö6öææV7FVBÒfÇ6P¢bÒd†VF–æt6öçG&öÆÆW"†6ö÷&F–æF÷"¢bç6WE÷6WGö–çBƒ3‚¢bç6WEöVæ&ÆVB…G'VR¢bç6WE÷&VÆV6R…G'VR¢bç6WE÷6WGö–çBƒ3‚¢76W'Bæ÷Bbæ7F—fP ¢6ö÷&F–æF÷"æ—5ö6öææV7FVBÒG'VP¢bæöåö'&öF67B‚¢76W'Bbæ7F—fP  ¦FVbFW7E÷e÷&VÆ–çV—6†W5ö6öçG&öÅ÷v†VåöÖçVÅöÖöFUö—5÷&VÖ÷fVB‚’ÓâæöæS ¢6ö÷&F–æF÷"Òf¶T6ö÷&F–æF÷"‚¢bÒd†VF–æt6öçG&öÆÆW"†6ö÷&F–æF÷"¢bç6WEöVæ&ÆVB…G'VR¢bç6WE÷&VÆV6R…G'VR¢76W'Bbæ7F—fP ¢6ö÷&F–æF÷"æ†VFW%öÖöFRÒ&WFò ¢bæöåö'&öF67B‚¢76W'Bæ÷Bbæ7F—fP¢76W'B6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG5²ÓÕ³ÒÓÒ&†VFW" ¢76W'B6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG5²ÓÕ³ÒÓÒ²&†VFW%öVæ&ÆVB#¢fÇ6WÐ  ¦FVbFW7Eöf–ÆVE÷eö6öÖÖæE÷&VÆV6W5ö6öçG&öÂ‚’ÓâæöæS ¢6ö÷&F–æF÷"Òf¶T6ö÷&F–æF÷"‚¢bÒd†VF–æt6öçG&öÆÆW"†6ö÷&F–æF÷"¢bç6WE÷6WGö–çBƒ3‚¢bç6WEöVæ&ÆVB…G'VR¢bç6WE÷&VÆV6R…G'VR¢f–ÇW&RÒ6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG5²ÓÕ³5Ð¢76W'Bf–ÇW&R—2æ÷BæöæP ¢f–ÇW&R‚¢76W'Bbæ7F—fR—2fÇ6P¢76W'Bbç&VÆV6VB—2fÇ6P¢76W'B¶6öÖÖæE³Òf÷"6öÖÖæB–â6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG5²Ó#¥ÕÒÓÒ°¢&†VFW""À¢'6WGö–çB"À¢Ð  ¤—FW7BæÖ&²æ7–æ6–ð¦7–æ2FVbFW7E÷e÷F&vWEöföÆÆ÷w5ö7W'&VçE÷FV×W&GW&U÷v†–ÆU÷W6W%÷F†W&Ö÷7FEö—5ööfb‚’ÓâæöæS ¢6ö÷&F–æF÷"Òf¶T6ö÷&F–æF÷"‚¢bÒd†VF–æt6öçG&öÆÆW"†6ö÷&F–æF÷"¢6ö÷&F–æF÷"çeö†VF–ærÒ`¢6Æ–ÖFRÒ76Æ–ÖFR†6ö÷&F–æF÷"Â6ö÷&F–æF÷"æVçG'’¢6Æ–ÖFRåö&Õ÷VæF–æuö‡f5÷F–ÖV÷WBÒÆÖ&F¢æöæP¢6Æ–ÖFRæ7–æ5÷w&—FUö†÷7FFRÒÆÖ&F¢æöæP ¢bç6WE÷6WGö–çBƒ3‚¢bç6WEöVæ&ÆVB…G'VR¢bç6WE÷&VÆV6R…G'VR¢6ö÷&F–æF÷"æFFÒ°¢&†VFW%öVæ&ÆVB#¢G'VRÀ¢'6WGö–çB#¢3‚À¢&7W'&VçE÷FV×W&GW&R#¢#’À¢'7FGW2#¢&†VF–ær"À¢Ð ¢76W'B6Æ–ÖFRæ‡f5öÖöFRÓÒ…d4ÖöFRäôd`¢76W'B6Æ–ÖFRçF&vWE÷FV×W&GW&RÓÒ#¢6ö÷&F–æF÷"æFF²&7W'&VçE÷FV×W&GW&R%ÒÒ3 ¢76W'B6Æ–ÖFRçF&vWE÷FV×W&GW&RÓÒ3 ¢v—B6Æ–ÖFRæ7–æ5÷6WE÷FV×W&GW&R‡FV×W&GW&SÓ3B¢76W'B6Æ–ÖFRçF&vWE÷FV×W&GW&RÓÒ3@¢76W'BbçW6W%÷6WGö–çBÓÒ3@¢76W'B6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG5²ÓÕ³ÒÓÒ&†VFW"  ¢6ö÷&F–æF÷"æFF²&7W'&VçE÷FV×W&GW&R%ÒÒ3¢76W'B6Æ–ÖFRçF&vWE÷FV×W&GW&RÓÒ3¢v—B6Æ–ÖFRæ7–æ5÷6WEö‡f5öÖöFR„…d4ÖöFRä„TB¢76W'Bbæ7F—fR—2fÇ6P¢76W'BbçW6W%öVæ&ÆVB—2G'VP¢76W'B6Æ–ÖFRçF&vWE÷FV×W&GW&RÓÒ3@¢76W'B6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG5²Ó%Õ³ÒÓÒ'6WGö–çB ¢76W'B6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG5²ÓÕ³ÒÓÒ&†VFW"   ¤—FW7BæÖ&²æ7–æ6–ð¦7–æ2FVbFW7E÷W6W%ö†VFW%÷7v—F6…ö6å÷F¶U÷&–÷&—G•ö÷fW%÷b‚’ÓâæöæS ¢6ö÷&F–æF÷"Òf¶T6ö÷&F–æF÷"‚¢bÒd†VF–æt6öçG&öÆÆW"†6ö÷&F–æF÷"¢6ö÷&F–æF÷"çeö†VF–ærÒ`¢bç6WEöVæ&ÆVB…G'VR¢bç6WE÷&VÆV6R…G'VR¢6ö÷&F–æF÷"æFFÒ²&†VFW%öVæ&ÆVB#¢G'VRÂ'6WGö–çB#¢3‡Ð ¢†VFW"Ò7†VFW%7v—F6‚†6ö÷&F–æF÷"Â6ö÷&F–æF÷"æVçG'’¢†VFW"åö&Õ÷VæF–æu÷F–ÖV÷WBÒÆÖ&F¢æöæP¢†VFW"æ7–æ5÷w&—FUö†÷7FFRÒÆÖ&F¢æöæP¢76W'B†VFW"æ—5ööâ—2fÇ6P ¢v—B†VFW"æ7–æ5÷GW&åööâ‚¢76W'Bbæ7F—fR—2fÇ6P¢76W'BbçW6W%öVæ&ÆVB—2G'VP¢76W'B6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG5²ÓÕ³ÒÓÒ&†VFW"   ¤—FW7BæÖ&²æ7–æ6–ð¦7–æ2FVbFW7E÷e÷v—G5÷VçF–Å÷W6W%ööfeö6öÖÖæEö—5ö6öæf—&ÖVB‚’ÓâæöæS ¢6ö÷&F–æF÷"Òf¶T6ö÷&F–æF÷"††VFW%öVæ&ÆVCÕG'VR¢bÒd†VF–æt6öçG&öÆÆW"†6ö÷&F–æF÷"¢6ö÷&F–æF÷"çeö†VF–ærÒ`¢6Æ–ÖFRÒ76Æ–ÖFR†6ö÷&F–æF÷"Â6ö÷&F–æF÷"æVçG'’¢6Æ–ÖFRåö&Õ÷VæF–æuö‡f5÷F–ÖV÷WBÒÆÖ&F¢æöæP¢6Æ–ÖFRæ7–æ5÷w&—FUö†÷7FFRÒÆÖ&F¢æöæP ¢bç6WEöVæ&ÆVB…G'VR¢bç6WEöFVÆ’†öãÕG'VRÂfÇVSÓ¢bç6WE÷6WGö–çBƒ3‚¢bç6WE÷&VÆV6R…G'VR¢76W'Bæ÷Bbæ7F—fP¢v—B6Æ–ÖFRæ7–æ5÷6WEö‡f5öÖöFR„…d4ÖöFRäôdb¢76W'Bæ÷Bbæ7F—fP¢76W'B6ö÷&F–æF÷"æ–çFVçE÷VWVRæ6öÖÖæG5²ÓÕ³ÒÓÒ&†VFW"  ¢6ö÷&F–æF÷"æFF²&†VFW%öVæ&ÆVB%ÒÒfÇ6P¢bæöåö'&öF67B‚¢76W'Bbæ7F—fP