"""Run: .venv/bin/python -m pytest .claude"""
import pytest
from simulate import CAR, PUMP, SCENARIOS, parse_settings, simulate


@pytest.mark.parametrize("name", SCENARIOS)
def test_same_input_same_result(name):
    assert repr(simulate(SCENARIOS[name], 60, {})) == repr(simulate(SCENARIOS[name], 60, {}))


def test_energy_adds_up():
    """Solar + grid + battery = house + appliances + export + what went into the battery (at most its size)."""
    sc = SCENARIOS["steady_sun"]
    out = simulate(sc, 60, {})
    minutes = range(int(sc.hours * 60))
    solar = sum(sc.solar(m) for m in minutes) / 60000
    house = sum(sc.load(m) for m in minutes) / 60000
    charged = solar + out["grid_kwh"] + out["battery_kwh"] - house - out["appliance_kwh"] - out["export_kwh"]
    assert 0 <= charged <= 10


def test_known_bugs_stay_fixed():
    assert simulate(SCENARIOS["car_arrives_late"], 60, {})["switches"] > 0
    assert simulate(SCENARIOS["blind_excess"], 60, {})["blind_raises"] == 0
    assert simulate(SCENARIOS["blind_assist"], 60, {})["switches"] == 1
    assert simulate(SCENARIOS["cheap_night"], 60, {})["battery_kwh"] < 1.5
    assert simulate(SCENARIOS["blind_assist_floor"], 60, {})["battery_kwh"] < 1.0
    assert simulate(SCENARIOS["patchy_import"], 60, {})["shortest_run_min"] < 35


def test_a_setting_changes_the_result():
    sc = SCENARIOS["kettle"]
    assert simulate(sc, 60, {"pump": {"switch_interval": 3600}}) != simulate(sc, 60, {})


def test_settings_are_parsed_and_checked():
    assert parse_settings(["pump.switch_interval=300", "car.on_only=True"]) == {
        "pump": {"switch_interval": 300}, "car": {"on_only": True}}
    for wrong in ("boiler.priority=1", "pump.switch_intervall=300", "pump.priority"):
        with pytest.raises(SystemExit):
            parse_settings([wrong])
    assert CAR["priority"] < PUMP["priority"]
