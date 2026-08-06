"""The acceptance test's extractor, tested.

``tools/entity_diff.py`` is what keeps the simulator honest about the firmware,
so its own reading of a validated ESPHome config has to be right. The cases
below are the ones that have already been wrong once each:

* an entity ESPHome marked ``internal`` was counted as if it reached the API,
  which reported a divergence whose only "fix" would have been adding entities
  to the simulator that the real device never puts on the wire;
* nested platforms (``bl0940``, ``ld2410``) carry their entities as sub-mappings
  rather than as list items, and reading only the top level reported a clean
  match against a simulator with four sensors the firmware never registers.

The fixtures are shaped like real ``esphome config`` output: ESPHome stamps
``disabled_by_default`` onto every entity, and stamps ``name`` (from the ``id``)
plus ``internal: true`` onto the ones declared without a name.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tools"))

from entity_diff import _named_entities  # noqa: E402


def test_named_entity_is_collected():
    entry = {"platform": "gpio", "name": "Tank Full", "disabled_by_default": False}
    assert _named_entities(entry) == ["tank_full"]


def test_internal_entity_is_not_an_entity():
    """An entity with no `name:` never crosses the API, so it is not one here."""
    entry = {
        "platform": "gpio",
        "id": "limit_open",
        "name": "limit_open",
        "internal": True,
        "disabled_by_default": False,
    }
    assert _named_entities(entry) == []


def test_nested_platform_entities_are_collected():
    """One `- platform: bl0940` registers four sensors, not zero."""
    entry = {
        "platform": "bl0940",
        "voltage": {"name": "Meter A Voltage", "disabled_by_default": False},
        "current": {"name": "Meter A Current", "disabled_by_default": False},
        "power": {"name": "Meter A Power", "disabled_by_default": False},
        "energy": {"name": "Meter A Energy", "disabled_by_default": False},
    }
    assert sorted(_named_entities(entry)) == [
        "meter_a_current",
        "meter_a_energy",
        "meter_a_power",
        "meter_a_voltage",
    ]


def test_internal_nested_entity_is_skipped_but_its_siblings_are_not():
    entry = {
        "platform": "ld2410",
        "has_target": {"name": "mmWave Presence", "disabled_by_default": False},
        "has_moving_target": {
            "name": "hidden_one",
            "internal": True,
            "disabled_by_default": False,
        },
    }
    assert _named_entities(entry) == ["mmwave_presence"]


def test_a_mapping_that_merely_has_a_name_is_not_an_entity():
    """`disabled_by_default` is the marker ESPHome stamps on real entities."""
    entry = {
        "platform": "template",
        "name": "Barrier State",
        "disabled_by_default": False,
        "on_value": [{"then": [{"script.execute": {"id": "publish_barrier_state"}}]}],
        "some_option": {"name": "not an entity"},
    }
    assert _named_entities(entry) == ["barrier_state"]
