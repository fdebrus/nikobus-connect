"""A module whose address has FF as its high byte is a module, not an empty slot.

Nikobus-HA #598 (2026-12-21): a compact dim controller at ``FFD9`` was
in the PC-Link's registry and dropped from the inventory as "deleted or
empty". The frames are the ones of that report: the record of a dimmer
that was found, the one that was dropped, and a slot that is empty.

A module's address is any sixteen-bit value. An empty slot holds FF in
every address byte.
"""

from __future__ import annotations

import pytest

from .test_phantom_rf_inventory import PHANTOM_FRAME, _make_coordinator, _make_discovery

#: ``$2E`` + responder + record + CRC, as logged: type ``32`` (05-008-02),
#: address bytes ``07 DD`` and ``D9 FF``, then two zero bytes and the slot's number.
DIMMER_DD07 = "2EE19F020000003200000007DD000004000000FE8CBE"
DIMMER_FFD9 = "2EE19F0200000032000000D9FF0000050000002ED951"
#: Type ``06`` (05-064), every address byte FF.
EMPTY_SLOT = "2EE19F0600000006000000FFFFFFFF0900000040AE8A"
#: A module record with nothing in it: both address bytes FF.
EMPTY_MODULE_SLOT = "2EE19F0200000032000000FFFFFFFF050000002ED951"


@pytest.mark.asyncio
async def test_a_module_at_an_address_with_ff_as_high_byte_is_inventoried(tmp_path) -> None:
    discovery = _make_discovery(_make_coordinator(), tmp_path)
    await discovery.parse_inventory_response(DIMMER_DD07)
    await discovery.parse_inventory_response(DIMMER_FFD9)
    found = discovery.discovered_devices
    assert sorted(found) == ["DD07", "FFD9"]
    assert {key: found["FFD9"][key] for key in ("category", "model", "channels")} == {
        key: found["DD07"][key] for key in ("category", "model", "channels")
    }
    assert (found["FFD9"]["model"], found["FFD9"]["channels"]) == ("05-008-02", 4)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "frame",
    [
        pytest.param(EMPTY_SLOT, id="an-empty-button-slot"),
        pytest.param(EMPTY_MODULE_SLOT, id="an-empty-module-slot"),
        pytest.param(PHANTOM_FRAME, id="the-near-all-ff-slot-of-0.5x"),
    ],
)
async def test_an_empty_slot_is_still_no_device(tmp_path, frame: str) -> None:
    discovery = _make_discovery(_make_coordinator(), tmp_path)
    await discovery.parse_inventory_response(frame)
    assert discovery.discovered_devices == {}
