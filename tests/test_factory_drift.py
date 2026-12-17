"""Guard: the hand-built coordinators in the tests must carry every attribute __init__ defines.

The coordinator tests bypass PvExcessCoordinator.__init__ and set attributes by hand, so a new
attribute added to __init__ silently breaks every test that reaches code reading it (43
failures from one new dict). This test fails first, naming the missing attribute.
"""
from __future__ import annotations

import ast
import inspect
import textwrap


from custom_components.pv_excess_control.coordinator import PvExcessCoordinator


def _init_attributes() -> set[str]:
    tree = ast.parse(textwrap.dedent(inspect.getsource(PvExcessCoordinator.__init__)))
    names: set[str] = set()
    for node in ast.walk(tree):
        targets = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            targets = [node.target]
        for t in targets:
            if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self":
                names.add(t.attr)
    return names


def _missing(coord: PvExcessCoordinator) -> set[str]:
    return {name for name in _init_attributes() if not hasattr(coord, name)}


def test_init_attribute_scan_finds_the_known_ones():
    attrs = _init_attributes()
    assert {"appliance_min_daily_runtime", "appliance_min_battery_soc_start", "_enabled"} <= attrs


def test_conftest_factory_covers_every_init_attribute(coordinator_factory):
    missing = _missing(coordinator_factory())
    assert not missing, f"tests/conftest.py coordinator_factory lacks: {sorted(missing)}"


def test_test_init_factory_covers_every_init_attribute():
    from tests.test_init import _make_coordinator

    missing = _missing(_make_coordinator())
    assert not missing, f"tests/test_init.py _make_coordinator lacks: {sorted(missing)}"
