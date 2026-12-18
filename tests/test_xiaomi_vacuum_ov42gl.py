import json
from datetime import time
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.xiaomi_miot.core.converters import MiotActionConv
from custom_components.xiaomi_miot.core.device_customizes import DEVICE_CUSTOMIZES
from custom_components.xiaomi_miot.vacuum import MiotOv42glVacuumEntity

MODEL = "xiaomi.vacuum.ov42gl"

EXCLUDED_SERVICE_IIDS = {10, 15, 17, 20, 22}  # vacuum_map, voice_management, ai_small_pictures, custom, self_check


def model_device(make_device, load_miot_spec):
    return make_device(
        load_miot_spec("xiaomi.vacuum.ov42gl.json"),
        model=MODEL,
        customizes=None,  # exercise the real built-in DEVICE_CUSTOMIZES entry, not a stub
    )


def pack_value(start_hour, start_minute, end_hour, end_minute):
    return (start_hour << 24) | (start_minute << 16) | (end_hour << 8) | end_minute


def test_noisy_internal_properties_are_excluded(make_device, load_miot_spec):
    device = model_device(make_device, load_miot_spec)
    mapped_props = {
        c.prop.name
        for c in device.converters
        if getattr(c, "prop", None) is not None
    }
    # The vacuum entity handles order_clean; base station activity has its own converter.
    for excluded in [
        "common_params", "vacuum_route", "room_information",
        "fault_ids", "vacuum_frameware_version", "map_complete_dialog",
    ]:
        assert excluded not in mapped_props


def test_button_actions_cover_parameterless_actions_only(make_device, load_miot_spec):
    device = model_device(make_device, load_miot_spec)
    buttons = [c for c in device.converters if isinstance(c, MiotActionConv) and c.domain == "button"]
    names = {c.action.name for c in buttons}

    for expected in [
        "start_sweep", "pause_sweeping", "continue_sweep", "start_eject",
        "identify", "start_charge", "reset_filter_life", "reset_mop_life",
    ]:
        assert expected in names

    # Actions that require an `in` parameter can't work as a bare button
    # (see xiaomi_miot_tools_project README: this used to silently misfire).
    for needs_params in ["start_zone_sweep", "start_vacuum_room_sweep", "close_abnormal_card", "remote_control"]:
        assert needs_params not in names

    # `button_actions` is a flat name list matched against every service (it isn't
    # filtered by `exclude_miot_services`), so this only holds because none of the
    # names above happen to collide with an action in those utility services -
    # asserted explicitly so a future edit can't reintroduce one by accident.
    assert not any(c.action.service.iid in EXCLUDED_SERVICE_IIDS for c in buttons)


def test_no_disturb_switch_and_binary_sensors_present(make_device, load_miot_spec):
    device = model_device(make_device, load_miot_spec)
    by_domain = {}
    for c in device.converters:
        prop = getattr(c, "prop", None)
        if prop is not None:
            by_domain.setdefault(c.domain, set()).add(prop.name)

    assert "no_disturb" in by_domain.get("switch", set())
    assert "current_no_disturb" in by_domain.get("binary_sensor", set())
    assert "statistical_clean_area" in by_domain.get("sensor", set())
    assert "last_clean_time" in by_domain.get("sensor", set())


def test_last_clean_time_is_customized_as_timestamp(make_device, load_miot_spec):
    # Per-property overrides are looked up as "{model}:{prop.name}" (see
    # BasicEntity.customize_keys in core/hass_entity.py) -- matches the pattern
    # already used for xiaomi.vacuum.b108gl:cleaning_area.
    assert DEVICE_CUSTOMIZES[f"{MODEL}:last_clean_time"] == {"device_class": "timestamp"}

    device = model_device(make_device, load_miot_spec)
    prop = device.spec.get_services("vacuum")[0].get_property("last_clean_time")
    assert prop is not None


@pytest.fixture
def vacuum(make_device, load_miot_spec):
    device = model_device(make_device, load_miot_spec)

    def add_entities(entities, **kwargs):
        for entity in entities:
            entity.async_write_ha_state = Mock()

    device.entry.adders.update(dict.fromkeys(("time", "switch", "select"), add_entities))
    entity = MiotOv42glVacuumEntity({"device": device, "name": "Vacuum"}, device.spec.get_service("vacuum"))
    entity._async_read_raw_property = AsyncMock()
    entity.async_set_miot_property = AsyncMock(return_value=Mock(is_success=True))
    return entity


async def test_dnd_schedule_decode_matches_confirmed_hardware_samples(vacuum):
    # Confirmed Xiaomi Home samples for enable_time_period (siid 11, piid 2).
    for raw, start, end in [
        (352323328, time(21, 0), time(7, 0)),
        (352651014, time(21, 5), time(7, 6)),
    ]:
        vacuum._async_read_raw_property.return_value = raw
        await vacuum._async_setup_dnd_entities()
        vacuum._async_read_raw_property.assert_awaited_with(11, 2)
        assert vacuum._subs["dnd_start"].native_value == start
        assert vacuum._subs["dnd_end"].native_value == end


async def test_dnd_schedule_write_preserves_the_other_half(vacuum):
    vacuum._async_read_raw_property.return_value = pack_value(21, 5, 7, 6)
    await vacuum._async_setup_dnd_entities()
    await vacuum._subs["dnd_start"].async_set_value(time(22, 30))
    vacuum.async_set_miot_property.assert_awaited_with(11, 2, pack_value(22, 30, 7, 6))

    await vacuum._subs["dnd_end"].async_set_value(time(6, 15))
    vacuum.async_set_miot_property.assert_awaited_with(11, 2, pack_value(22, 30, 6, 15))


async def test_dnd_schedule_write_defaults_missing_sibling_to_midnight(vacuum):
    vacuum._async_read_raw_property.return_value = None
    await vacuum._async_setup_dnd_entities()
    await vacuum._subs["dnd_start"].async_set_value(time(22, 30))
    vacuum.async_set_miot_property.assert_awaited_once_with(11, 2, pack_value(22, 30, 0, 0))


def test_fault_conv_translates_confirmed_codes(make_device, load_miot_spec):
    device = model_device(make_device, load_miot_spec)
    payload = device.decode({"siid": 2, "piid": 3, "value": 320004})
    assert payload["sensor.fault"] == "Wheel Error (turn the robot upside down and clean the wheels)"

    payload = device.decode({"siid": 2, "piid": 3, "value": 0})
    assert payload["sensor.fault"] == "No Fault"

    payload = device.decode({"siid": 2, "piid": 3, "value": 210009})
    assert payload["sensor.fault"] == (
        "Couldn't Return to Charging Station (make sure the dock is powered on and its surroundings are clear)"
    )


def test_fault_conv_falls_back_for_unmapped_codes(make_device, load_miot_spec):
    device = model_device(make_device, load_miot_spec)
    payload = device.decode({"siid": 2, "piid": 3, "value": 999999})
    assert payload["sensor.fault"] == "Unknown fault (code 999999)"


def test_base_station_activity_conv_decodes_mode_and_progress(make_device, load_miot_spec):
    device = model_device(make_device, load_miot_spec)
    raw = json.dumps({"mode": 2, "progress": 69})
    payload = device.decode({"siid": 2, "piid": 18, "value": raw})
    assert payload["sensor.base_station_activity"] == "Dust Emptying (69%)"


# order_clean (siid 2, piid 19) sample matching the one documented in
# xiaomi_miot_tools_project/README.md, captured from the real Xiaomi Home
# app: Mon+Wed+Fri at 09:46, vacuum-only.
CONFIRMED_ORDER_CLEAN_SAMPLE = {
    "id": [1785851231],
    "on": [1],
    "week": [170],  # 128 (flag) + 32 (Mon) + 8 (Wed) + 2 (Fri)
    "time": [2350],  # 9 * 256 + 46 -> 09:46
    "clean_conf": [{"mode": 1, "mop": 1}],
}


async def setup_schedule(vacuum, data=CONFIRMED_ORDER_CLEAN_SAMPLE):
    vacuum._async_read_raw_property.return_value = json.dumps(data)
    await vacuum._async_setup_schedule_entities()
    vacuum._async_read_raw_property.assert_awaited_once_with(2, 19)
    return vacuum._subs


def written_schedule(vacuum):
    vacuum.async_set_miot_property.assert_awaited_once()
    siid, piid, raw = vacuum.async_set_miot_property.await_args.args
    assert (siid, piid) == (2, 19)
    return json.loads(raw)


async def test_schedule_decode_matches_confirmed_hardware_sample(vacuum):
    subs = await setup_schedule(vacuum)
    assert subs["schedule_enabled"].is_on is True
    assert subs["schedule_time"].native_value == time(9, 46)
    assert subs["schedule_mode"].current_option == "Sweep"
    assert subs["schedule_day_monday"].is_on is True
    assert subs["schedule_day_wednesday"].is_on is True
    assert subs["schedule_day_friday"].is_on is True
    assert subs["schedule_day_sunday"].is_on is False
    assert subs["schedule_day_tuesday"].is_on is False


async def test_schedule_mode_options_available_for_select_entity(vacuum):
    subs = await setup_schedule(vacuum)
    assert subs["schedule_mode"].options == ["Sweep", "Mop", "Sweep Mop", "Sweep Before Mopping"]


async def test_schedule_day_toggle_preserves_the_rest_of_the_schedule(vacuum):
    subs = await setup_schedule(vacuum)
    await subs["schedule_day_tuesday"].async_turn_on()
    assert written_schedule(vacuum) == {**CONFIRMED_ORDER_CLEAN_SAMPLE, "week": [170 | 16]}


async def test_schedule_turning_off_the_last_day_clears_the_week_bitmask(vacuum):
    data = {**CONFIRMED_ORDER_CLEAN_SAMPLE, "week": [128 | 32]}
    subs = await setup_schedule(vacuum, data)
    await subs["schedule_day_monday"].async_turn_off()
    assert written_schedule(vacuum) == {**data, "week": [0]}


async def test_schedule_mode_write_preserves_unknown_mop_field(vacuum):
    subs = await setup_schedule(vacuum)
    await subs["schedule_mode"].async_select_option("Sweep Mop")
    assert written_schedule(vacuum) == {
        **CONFIRMED_ORDER_CLEAN_SAMPLE, "clean_conf": [{"mode": 3, "mop": 1}],
    }
