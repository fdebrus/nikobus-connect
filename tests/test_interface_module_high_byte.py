"""A Modular Interface's inputs are sent from its 24-bit address.

Nikobus-HA #601 (2026-12-24), a 05-206 at ``5278``: the PC-Link's
record holds ``78 52 19``, inputs 2 to 6 were captured on the bus,
and two roller modules hold link records for ``19527A`` and ``19527D``.
"""

from __future__ import annotations

import pytest

from nikobus_connect.discovery.protocol import (
    convert_nikobus_address,
    derive_pc_logic_input_physicals,
)

from .test_phantom_rf_inventory import _make_coordinator, _make_discovery

INTERFACE_5278 = "2E6F8404000000370000007852190022000000845A1E"
# The same record with 00 as its third address byte: made up, to show
# what a record without the byte gives.
INTERFACE_5278_NO_HIGH_BYTE = "2E6F8404000000370000007852000022000000845A1E"

CAPTURED = {
    2: {"1792A6", "5792A6"},
    3: {"3792A6", "7792A6"},
    4: {"0F92A6", "4F92A6"},
    5: {"2F92A6", "6F92A6"},
    6: {"1F92A6", "5F92A6"},
}


def _bus_pair(physical: str) -> set[str]:
    converted = convert_nikobus_address(physical)
    first = int(converted[0], 16)
    return {converted, f"{(first + 4) & 0xF:X}{converted[1:]}"}


def _inputs(discovery, parent: str) -> dict[int, str]:
    return {
        device["pc_logic_slot_index"]: address
        for address, device in discovery.discovered_devices.items()
        if device.get("pc_logic_parent_address") == parent
    }


@pytest.mark.asyncio
async def test_the_inputs_use_the_third_address_byte_of_the_record(tmp_path) -> None:
    discovery = _make_discovery(_make_coordinator(), tmp_path)
    await discovery.parse_inventory_response(INTERFACE_5278)
    discovery._synthesize_pc_logic_inputs()

    inputs = _inputs(discovery, "5278")
    assert inputs == {
        1: "195279", 2: "19527A", 3: "19527B", 4: "19527C", 5: "19527D", 6: "19527E",
    }
    assert {slot: _bus_pair(inputs[slot]) for slot in CAPTURED} == CAPTURED


@pytest.mark.asyncio
async def test_a_record_without_the_byte_keeps_18(tmp_path) -> None:
    discovery = _make_discovery(_make_coordinator(), tmp_path)
    await discovery.parse_inventory_response(INTERFACE_5278_NO_HIGH_BYTE)
    discovery._synthesize_pc_logic_inputs()

    assert _inputs(discovery, "5278")[1] == "185279"


@pytest.mark.asyncio
async def test_inputs_stored_under_18_are_replaced(tmp_path) -> None:
    discovery = _make_discovery(_make_coordinator(), tmp_path)
    store = discovery._button_data["nikobus_button"]
    store["18527D"] = {
        "description": "Modular Interface Input",
        "pc_logic_parent_address": "5278",
        "pc_logic_parent_type": "interface_module",
        "pc_logic_slot_index": 5,
    }
    await discovery.parse_inventory_response(INTERFACE_5278)
    discovery._synthesize_pc_logic_inputs()

    assert "18527D" not in store


@pytest.mark.asyncio
async def test_a_second_answer_without_the_byte_does_not_unlearn_it(tmp_path) -> None:
    discovery = _make_discovery(_make_coordinator(), tmp_path)
    await discovery.parse_inventory_response(INTERFACE_5278)
    await discovery.parse_inventory_response(INTERFACE_5278_NO_HIGH_BYTE)
    discovery._synthesize_pc_logic_inputs()

    assert _inputs(discovery, "5278")[5] == "19527D"


def test_the_high_byte_must_be_one_byte() -> None:
    with pytest.raises(ValueError):
        derive_pc_logic_input_physicals(
            "5278", 6, module_type="interface_module", address_high_byte=0x100
        )


@pytest.mark.asyncio
async def test_a_host_is_told_which_inputs_moved(tmp_path) -> None:
    """Through the real merge, so the op-points are the stored ones."""
    from nikobus_connect.discovery.fileio import merge_discovered_buttons
    from nikobus_connect.discovery.mapping import KEY_MAPPING
    from nikobus_connect.discovery.store import moved_interface_inputs

    discovery = _make_discovery(_make_coordinator(), tmp_path)
    await discovery.parse_inventory_response(INTERFACE_5278)
    discovery._synthesize_pc_logic_inputs()
    merge_discovered_buttons(
        discovery._button_data, discovery.discovered_devices, KEY_MAPPING, convert_nikobus_address
    )

    moved = {m.new_physical: m for m in moved_interface_inputs(discovery._button_data["nikobus_button"])}
    assert sorted(moved) == ["195279", "19527A", "19527B", "19527C", "19527D", "19527E"]
    fifth = moved["19527D"]
    assert fifth.old_physical == "18527D"
    assert fifth.bus_addresses == {"2F9286": "2F92A6", "6F9286": "6F92A6"}


@pytest.mark.asyncio
async def test_an_input_that_did_not_move_is_not_listed(tmp_path) -> None:
    from nikobus_connect.discovery.fileio import merge_discovered_buttons
    from nikobus_connect.discovery.mapping import KEY_MAPPING
    from nikobus_connect.discovery.store import moved_interface_inputs

    discovery = _make_discovery(_make_coordinator(), tmp_path)
    await discovery.parse_inventory_response(INTERFACE_5278_NO_HIGH_BYTE)
    discovery._synthesize_pc_logic_inputs()
    merge_discovered_buttons(
        discovery._button_data, discovery.discovered_devices, KEY_MAPPING, convert_nikobus_address
    )

    assert moved_interface_inputs(discovery._button_data["nikobus_button"]) == []
