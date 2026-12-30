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
        self._ignore_pv_setpoint_echo = False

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
        pv_setpoint_echo = (
            self._ignore_pv_setpoint_echo and setpoint == self.setpoint
        )
        if pv_setpoint_echo or (
            self._ignore_pv_setpoint_echo
            and previous_setpoint is not None
            and setpoint != previous_setpoint
        ):
            self._ignore_pv_setpoint_echo = False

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
            elif not self.active and not self.restoring_user_target and not pv_setpoint_echo:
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
            self._ignore_pv_setpoint_echo = True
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
    """External process grants or revokes PV surplus permis}µÛkh‘éì¶»§q«^t      (True, True, False),
        (None, True, False),
    ],
)
def test_first_broadcast_disarms_orphaned_pv_heater(
    user_enabled: bool | None, heater_enabled: bool, expect_off: bool
) -> None:
    coordinator = FakeCoordinator(heater_enabled=heater_enabled)
    coordinator.entry.options = {
        "pv_heating_enabled": True,
        "pv_user_heater_enabled": user_enabled,
    }
    pv = PVHeatingController(coordinator)
    assert pv.released is False
    assert coordinator.intent_queue.commands == []

    pv.on_broadcast()
    pv.on_broadcast()

    assert len(coordinator.intent_queue.commands) == int(expect_off)
    if expect_off:
        assert coordinator.intent_queue.commands[0][2](
            {"heater_enabled": False}, coordinator.data
        ) == coordinator.adapter.build_heater_command(on=False)


def test_restart_preserves_saved_user_off_even_without_pv_ownership() -> None:
    coordinator = FakeCoordinator(heater_enabled=True)
    coordinator.entry.options = {
        "pv_heating_enabled": True,
        "pv_user_heater_enabled": False,
        "pv_heating_owned": False,
    }
    pv = PVHeatingController(coordinator)

    pv.on_broadcast()

    assert pv.released is False
    assert pv.user_enabled is False
    assert [command[0] for command in coordinator.intent_queue.commands] == [
        "heater"
    ]


def test_restart_keeps_pv_ownership_until_heater_is_off() -> None:
    coordinator = FakeCoordinator(heater_enabled=True)
    coordinator.entry.options = {
        "pv_heating_enabled": True,
        "pv_user_heater_enabled": False,
        "pv_heating_owned": True,
    }
    pv = PVHeatingController(coordinator)

    pv.on_broadcast()
    assert coordinator.entry.options["pv_heating_owned"] is True
    assert coordinator.intent_queue.commands[-1][0] == "heater"

    coordinator.data["heater_enabled"] = False
    pv.on_broadcast()
    assert coordinator.entry.options["pv_heating_owned"] is False


def test_restart_restores_saved_active_pv_heating() -> None:
    coordinator = FakeCoordinator(heater_enabled=False)
    coordinator.entry.options = {
        "pv_heating_enabled": True,
        "pv_heating_active": True,
        "pv_heating_setpoint": 38,
        "pv_user_heater_enabled": False,
    }
    pv = PVHeatingController(coordinator)

    assert pv.active is False
    assert pv.released is True
    pv.on_broadcast()

    assert pv.active is True
    assert [command[0] for command in coordinator.intent_queue.commands] == [
        "setpoint",
        "heater",
    ]
    assert coordinator.intent_queue.commands[0][1] == {"setpoint": 38}
    assert coordinator.intent_queue.commands[1][1] == {"heater_enabled": True}
    assert coordinator.entry.options["pv_heating_active"] is True


def test_restart_does_not_restore_saved_pv_when_feature_was_disabled() -> None:
    coordinator = FakeCoordinator(heater_enabled=False)
    coordinator.entry.options = {
        "pv_heating_enabled": False,
        "pv_heating_active": True,
        "pv_heating_setpoint": 38,
        "pv_user_heater_enabled": False,
    }
    pv = PVHeatingController(coordinator)

    pv.on_broadcast()

    assert pv.active is False
    assert pv.released is False
    assert coordinator.entry.options["pv_heating_active"] is False
    assert coordinator.intent_queue.commands == []


def test_restart_gives_saved_user_thermostat_priority_over_saved_pv() -> None:
    coordinator = FakeCoordinator(heater_enabled=True)
    coordinator.entry.options = {
        "pv_heating_enabled": True,
        "pv_heating_active": True,
        "pv_heating_setpoint": 38,
        "pv_user_heater_enabled": True,
        "pv_user_setpoint": 35,
    }
    pv = PVHeatingController(coordinator)

    pv.on_broadcast()

    assert pv.active is False
    assert pv.released is False
    assert coordinator.entry.options["pv_heating_active"] is False
    assert [command[0] for command in coordinator.intent_queue.commands] == [
        "setpoint"
    ]


def test_display_setpoint_takes_priority_over_pv() -> None:
    coordinator = FakeCoordinator()
    pv = PVHeatingController(coordinator)
    pv.set_setpoint(38)
    pv.set_enabled(True)
    pv.set_release(True)
    pv.on_broadcast()

    coordinator.data["setpoint"] = 38
    pv.on_broadcast()
    assert pv.active
    assert pv.user_setpoint == 32

    coordinator.data["setpoint"] = 35
    pv.on_broadcast()
    assert not pv.active
    assert pv.user_enabled is True
    assert pv.user_setpoint == 35
    assert coordinator.entry.options["pv_heating_owned"] is False


def test_display_heater_on_is_not_mistaken_for_pv_confirmation() -> None:
    coordinator = FakeCoordinator()
    pv = PVHeatingController(coordinator)
    pv.set_enabled(True)
    pv.set_release(True)
    pv.on_broadcast()

    coordinator.data["heater_enabled"] = True
    pv.on_broadcast()
    assert pv.active
    assert pv.user_enabled is False
    assert coordinator.entry.options["pv_heating_owned"] is True


def test_pv_heater_confirmation_keeps_pv_ownership() -> None:
    coordinator = FakeCoordinator()
    pv = PVHeatingController(coordinator)
    pv.set_enabled(True)
    pv.set_release(True)
    pv.on_broadcast()
    pv_command = coordinator.intent_queue.commands[-1]
    assert pv_command[2]({"heater_enabled": True}, coordinator.data) is not None

    coordinator.data["heater_enabled"] = True
    pv.on_broadcast()
    assert pv.active
    assert pv.user_enabled is False
    assert coordinator.entry.options["pv_heating_owned"] is True


def test_heater_armed_by_pv_setpoint_keeps_pv_ownership() -> None:
    coordinator = FakeCoordinator()
    pv = PVHeatingController(coordinator)
    pv.set_setpoint(38)
    pv.set_enabled(True)
    pv.set_release(True)
    pv.on_broadcast()
    assert pv.active

    # The spa may arm the heater as a side effect of accepting the PV target,
    # before the integration's separate heater-on intent is sent.
    coordinator.data["setpoint"] = 38
    coordinator.data["heater_enabled"] = True
    pv.on_broadcast()

    assert pv.active
    assert pv.user_enabled is False
    assert coordinator.entry.options["pv_heating_owned"] is True


def test_display_heater_off_allows_pv_to_take_over_again() -> None:
    coordinator = FakeCoordinator(heater_enabled=True)
    coordinator.entry.options = {
        "pv_user_heater_enabled": True,
        "pv_user_setpoint": 35,
        "pv_heating_setpoint": 38,
    }
    pv = PVHeatingController(coordinator)
    pv.set_enabled(True)
    pv.set_release(True)
    pv.on_broadcast()
    assert not pv.active

    coordinator.data["heater_enabled"] = False
    pv.on_broadcast()
    assert pv.user_enabled is False
    assert pv.active
    assert coordinator.entry.options["pv_heating_owned"] is True


def test_display_off_during_pv_requests_heater_again() -> None:
    coordinator = FakeCoordinator()
    pv = PVHeatingController(coordinator)
    pv.set_enabled(True)
    pv.set_delay(on=True, value=0)
    pv.set_setpoint(38)
    pv.set_release(True)
    pv.on_broadcast()
    pv_command = coordinator.intent_queue.commands[-1]
    pv_command[2]({"heater_enabled": True}, coordinator.data)
    coordinator.data["heater_enabled"] = True
    pv.on_broadcast()

    coordinator.data["heater_enabled"] = False
    pv.on_broadcast()

    assert pv.active
    assert pv.user_enabled is False
    assert coordinator.intent_queue.commands[-1][0] == "heater"
    assert coordinator.intent_queue.commands[-1][2](
        {"heater_enabled": True}, coordinator.data
    ) == coordinator.adapter.build_heater_command(on=True)


@pytest.mark.parametrize("user_enabled", [False, True, None])
def test_disabling_pv_after_restart_respects_user_thermostat(
    user_enabled: bool | None,
) -> None:
    coordinator = FakeCoordinator(heater_enabled=True)
    coordinator.entry.options = {
        "pv_heating_enabled": True,
        "pv_user_heater_enabled": user_enabled,
    }
    pv = PVHeatingController(coordinator)
    assert coordinator.intent_queue.commands == []

    pv.set_enabled(False)

    if user_enabled is False:
        assert [command[0] for command in coordinator.intent_queue.commands] == [
            "heater"
        ]
        assert coordinator.intent_queue.commands[0][2](
            {"heater_enabled": False}, coordinator.data
        ) == coordinator.adapter.build_heater_command(on=False)
    else:
        assert coordinator.intent_queue.commands == []


@pytest.mark.asyncio
async def test_pv_release_delays_and_cancels_pending_change() -> None:
    coordinator = FakeCoordinator()
    pv = PVHeatingController(coordinator)
    assert (pv.on_delay, pv.off_delay) == (60, 60)
    pv.set_enabled(True)
    pv.set_delay(on=True, value=1)
    pv.set_delay(on=False, value=1)

    pv.request_release(True)
    assert pv.release_requested is True
    assert pv.released is False
    assert not pv.active
    pv.request_release(False)
    await asyncio.sleep(0)
    assert pv.released is False
    assert coordinator.intent_queue.commands == []

    pv.request_release(True)
    await asyncio.sleep(1.05)
    assert pv.released is True
    assert pv.active
    pv.request_release(False)
    assert pv.released is True
    await asyncio.sleep(1.05)
    assert pv.released is False
    assert not pv.active


def test_pv_requires_all_conditions_and_keeps_user_target() -> None:
    coordinator = FakeCoordinator()
    pv = PVHeatingController(coordinator)
    pv.set_setpoint(38)
    pv.set_release(True)
    assert not pv.active
    assert coordinator.intent_queue.commands == []

    pv.set_enabled(True)
    assert pv.active
    assert pv.user_enabled is False
    assert pv.user_setpoint == 32
    assert [command[0] for command in coordinator.intent_queue.commands] == [
        "setpoint",
        "heater",
    ]
    assert coordinator.intent_queue.commands[0][2](
        {"setpoint": 38}, coordinator.data
    ) == coordinator.adapter.build_temp_command(38)
    assert coordinator.intent_queue.commands[1][2](
        {"heater_enabled": True}, coordinator.data
    ) == coordinator.adapter.build_heater_command(on=True)

    pv.set_user_setpoint(34)
    assert pv.user_setpoint == 34
    assert coordinator.entry.options["pv_user_setpoint"] == 34
    commands_before_release = len(coordinator.intent_queue.commands)
    pv.set_release(False)
    assert not pv.active
    assert pv.user_enabled is False
    assert pv.user_setpoint == 34
    assert len(coordinator.intent_queue.commands) == commands_before_release + 1
    assert coordinator.intent_queue.commands[-1][0] == "heater"
    assert coordinator.intent_queue.commands[-1][1] == {"heater_enabled": False}


def test_revoking_pv_release_disarms_heater_without_changing_user_thermostat() -> None:
    coordinator = FakeCoordinator()
    pv = PVHeatingController(coordinator)
    pv.set_setpoint(38)
    pv.set_enabled(True)
    pv.set_release(True)
    assert pv.active

    commands_before_release = len(coordinator.intent_queue.commands)
    pv.set_release(False)

    assert pv.active is False
    assert pv.user_enabled is False
    assert pv.user_setpoint == 32
    assert len(coordinator.intent_queue.commands) == commands_before_release + 1
    assert coordinator.intent_queue.commands[-1][0] == "heater"
    assert coordinator.intent_queue.commands[-1][2](
        {"heater_enabled": False}, {"heater_enabled": True, "setpoint": 38}
    ) == coordinator.adapter.build_heater_command(on=False)


def test_pv_target_never_replaces_user_thermostat_target_after_release() -> None:
    coordinator = FakeCoordinator()
    pv = PVHeatingController(coordinator)
    coordinator.pv_heating = pv
    climate = SpaClimate(coordinator, coordinator.entry)
    pv.set_setpoint(40)
    pv.set_enabled(True)
    pv.set_release(True)
    assert climate.target_temperature == 32

    pv.on_broadcast()
    pv.set_release(False)
    assert climate.target_temperature == 32

    # A delayed acknowledgement of the PV write must not become the user's target.
    coordinator.data["setpoint"] = 40
    pv.on_broadcast()
    assert pv.user_setpoint == 32
    assert climate.target_temperature == 32

    # A subsequent change on the pool display is a user change.
    coordinator.data["setpoint"] = 35
    pv.on_broadcast()
    assert pv.user_setpoint == 35
    assert climate.target_temperature == 35


@pytest.mark.parametrize(
    ("heater_enabled", "mode", "connected"),
    [(True, "manual", True), (False, "auto", True), (False, "manual", False)],
)
def test_pv_does_not_take_over_user_or_unavailable_spa(
    heater_enabled: bool, mode: str, connected: bool
) -> None:
    coordinator = FakeCoordinator(heater_enabled=heater_enabled, mode=mode)
    coordinator.is_connected = connected
    pv = PVHeatingController(coordinator)
    pv.set_setpoint(38)
    pv.set_enabled(True)
    pv.set_release(True)

    assert not pv.active
    assert coordinator.intent_queue.commands == []


def test_pv_waits_for_physical_heater_off_even_with_saved_user_off() -> None:
    coordinator = FakeCoordinator(heater_enabled=True)
    coordinator.entry.options = {
        "pv_user_heater_enabled": False,
        "pv_heating_setpoint": 38,
    }
    pv = PVHeatingController(coordinator)
    pv.set_enabled(True)
    pv.set_release(True)
    assert not pv.active

    coordinator.data["heater_enabled"] = False
    pv.on_broadcast()
    assert pv.active


def test_user_heat_request_cancels_pending_pv_write() -> None:
    coordinator = FakeCoordinator()
    pv = PVHeatingController(coordinator)
    pv.set_setpoint(38)
    pv.set_enabled(True)
    pv.set_release(True)
    pending_pv_heater = coordinator.intent_queue.commands[-1]

    pv.user_turn_on()
    assert pv.active is False
    assert pv.user_enabled is True
    assert pending_pv_heater[2]({"heater_enabled": True}, coordinator.data) is None
    assert coordinator.intent_queue.commands[-1][0] == "setpoint"


def test_pv_can_take_over_after_connection_returns() -> None:
    coordinator = FakeCoordinator()
    coordinator.is_connected = False
    pv = PVHeatingController(coordinator)
    pv.set_setpoint(38)
    pv.set_enabled(True)
    pv.set_release(True)
    pv.set_setpoint(38)
    assert not pv.active

    coordinator.is_connected = True
    pv.on_broadcast()
    assert pv.active


def test_pv_relinquishes_control_when_manual_mode_is_removed() -> None:
    coordinator = FakeCoordinator()
    pv = PVHeatingController(coordinator)
    pv.set_enabled(True)
    pv.set_release(True)
    assert pv.active

    coordinator.heater_mode = "auto"
    pv.on_broadcast()
    assert not pv.active
    assert coordinator.intent_queue.commands[-1][0] == "heater"
    assert coordinator.intent_queue.commands[-1][1] == {"heater_enabled": False}


def test_failed_pv_command_releases_control() -> None:
    coordinator = FakeCoordinator()
    pv = PVHeatingController(coordinator)
    pv.set_setpoint(38)
    pv.set_enabled(True)
    pv.set_release(True)
    failure = coordinator.intent_queue.commands[-1][3]
    assert failure is not None

    failure()
    assert pv.active is False
    assert pv.released is False
    assert [command[0] for command in coordinator.intent_queue.commands[-2:]] == [
        "heater",
        "setpoint",
    ]


@pytest.mark.asyncio
async def test_pv_target_follows_current_temperature_while_user_thermostat_is_off() -> None:
    coordinator = FakeCoordinator()
    pv = PVHeatingController(coordinator)
    coordinator.pv_heating = pv
    climate = SpaClimate(coordinator, coordinator.entry)
    climate._arm_pending_hvac_timeout = lambda: None
    climate.async_write_ha_state = lambda: None

    pv.set_setpoint(38)
    pv.set_enabled(True)
    pv.set_release(True)
    coordinator.data = {
        "heater_enabled": True,
        "setpoint": 38,
        "current_temperature": 29,
        "status": "heating",
    }

    assert climate.hvac_mode == HVACMode.OFF
    assert climate.target_temperature == 29
    coordinator.data["current_temperature"] = 30
    assert climate.target_temperature == 30
    await climate.async_set_temperature(temperature=34)
    assert climate.target_temperature == 34
    assert pv.user_setpoint == 34
    assert coordinator.intent_queue.commands[-1][0] == "heater"

    coordinator.data["current_temperature"] = 31
    assert climate.target_temperature == 31
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    assert pv.active is False
    assert pv.user_enabled is True
    assert climate.target_temperature == 34
    assert coordinator.intent_queue.commands[-2][0] == "setpoint"
    assert coordinator.intent_queue.commands[-1][0] == "heater"


@pytest.mark.asyncio
async def test_user_heater_switch_can_take_priority_over_pv() -> None:
    coordinator = FakeCoordinator()
    pv = PVHeatingController(coordinator)
    coordinator.pv_heating = pv
    pv.set_enabled(True)
    pv.set_release(True)
    coordinator.data = {"heater_enabled": True, "setpoint": 38}

    heater = SpaHeaterSwitch(coordinator, coordinator.entry)
    heater._arm_pending_timeout = lambda: None
    heater.async_write_ha_state = lambda: None
    assert heater.is_on is False

    await heater.async_turn_on()
    assert pv.active is False
    assert pv.user_enabled is True
    assert coordinator.intent_queue.commands[-1][0] == "heater"


@pytest.mark.asyncio
async def test_pv_waits_until_user_off_command_is_confirmed() -> None:
    coordinator = FakeCoordinator(heater_enabled=True)
    pv = PVHeatingController(coordinator)
    coordinator.pv_heating = pv
    climate = SpaClimate(coordinator, coordinator.entry)
    climate._arm_pending_hvac_timeout = lambda: None
    climate.async_write_ha_state = lambda: None

    pv.set_enabled(True)
    pv.set_delay(on=True, value=0)
    pv.set_setpoint(38)
    pv.set_release(True)
    assert not pv.active
    await climate.async_set_hvac_mode(HVACMode.OFF)
    assert not pv.active
    assert coordinator.intent_queue.commands[-1][0] == "heater"

    coordinator.data["heater_enabled"] = False
    pv.on_broadcast()
    assert pv.active
