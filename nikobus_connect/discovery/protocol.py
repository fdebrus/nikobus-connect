"""Lightweight helpers and routing for Nikobus discovery decoding."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..coordinator_protocol import CoordinatorProtocol
from .mapping import (
    CHANNEL_MAPPING,
    DEVICE_TYPE_KEY_MAPPING,
    KEY_MAPPING_MODULE,
    MOTION_DETECTOR_DEVICE_TYPE,
    MOTION_DETECTOR_KEY_ROLES,
    MOTION_DETECTOR_MODEL,
)

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class DecoderContext:
    """Shared context passed to all decoder functions."""

    coordinator: CoordinatorProtocol | None
    module_address: str | None
    module_channel_count: int | None


def reverse_hex(hex_str: str) -> str:
    """Reverse the bytes in a hex string and return as upper-case hex."""

    b = bytes.fromhex(hex_str)
    reversed_b = b[::-1]
    return reversed_b.hex().upper()


def normalize_payload(payload_hex: str) -> list[str] | None:
    """Normalize payload into a list of hex byte strings."""

    try:
        payload_bytes = bytes.fromhex(payload_hex)
    except ValueError:
        _LOGGER.error("Invalid payload hex: %s", payload_hex)
        return None

    return [f"{byte:02X}" for byte in payload_bytes]


def _is_all_ff(payload_hex: str, expected_length: int | None = None) -> bool:
    """Return True when the payload is entirely the filler value 0xFF."""

    normalized = payload_hex.upper()
    if expected_length is not None and len(normalized) != expected_length:
        return False
    return bool(normalized) and set(normalized) == {"F"}


def _is_garbage_chunk(payload_hex: str) -> bool:
    """Return True when a chunk looks like flash garbage rather than a real entry.

    Applied as a secondary filter after the all-0xFF empty-slot check.
    Catches chunks where:
      - One byte value dominates the chunk (>= 70% of bytes)
      - Filler bytes (0x00 + 0xFF combined) dominate the chunk (>= 70%)

    Real button link entries have varied bytes (the first 3 bytes encode a
    button address, followed by key/channel/mode/timer fields), so neither
    condition triggers on legitimate data observed in the wild. It does
    catch leftover flash patterns like ``F3F3F3F3F3F3F3F3``, ``0000000000FF0000``
    or ``FFFFDC0000FF`` that otherwise pass the mode/channel sanity checks
    and decode to phantom button addresses.
    """

    try:
        raw = bytes.fromhex(payload_hex or "")
    except ValueError:
        return False

    n = len(raw)
    if n < 4:
        return False

    counts: dict[int, int] = {}
    for byte in raw:
        counts[byte] = counts.get(byte, 0) + 1

    # Rule 1: one byte value covers >= 70% of the chunk
    max_count = max(counts.values())
    if max_count * 10 >= n * 7:
        return True

    # Rule 2: filler bytes (0x00 and 0xFF) cover >= 70% of the chunk
    filler = counts.get(0x00, 0) + counts.get(0xFF, 0)
    return filler * 10 >= n * 7


def _safe_int(hex_byte: str | None) -> int | None:
    """Safely convert a two-character hex byte to int."""

    if hex_byte is None:
        return None
    try:
        return int(hex_byte, 16)
    except (TypeError, ValueError):
        return None


def _format_channel(channel_number: int | None) -> str | None:
    """Return a consistent channel label for discovery logs."""

    if channel_number is None or channel_number <= 0:
        return None

    index = channel_number - 1
    return CHANNEL_MAPPING.get(index, f"Channel {channel_number}")


def classify_device_type(
    device_type_hex: str, device_types: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    """Return device metadata for the given device type."""

    normalized_type = (device_type_hex or "").strip().upper()
    return device_types.get(
        normalized_type,
        {"Category": "Unknown", "Name": "Unknown", "Model": "N/A", "Channels": 0},
    )


def convert_nikobus_address(address_string: str) -> str:
    """Convert a hex address string to a Nikobus address."""

    try:
        address = int(address_string, 16)
        if address < 0 or address > 0xFFFFFF:
            return f"[{address_string}]"
        nikobus_address = 0
        for i in range(21):
            nikobus_address = (nikobus_address << 1) | ((address >> i) & 1)
        nikobus_address <<= 1
        button = (address >> 21) & 0x07
        final_address = nikobus_address + button
        return f"{final_address:06X}"
    except ValueError:
        return f"[{address_string}]"


# NOTE: ``convert_nikobus_address`` is *not* a strict bijection. Its
# 3-bit button field (input bits 21..23) gets added (not OR'd) into
# the low 3 bits of the bit-reversed 21-bit result; when input bit 20
# is set and button bit 1 is set, the addition produces a carry that
# collapses two distinct inputs onto the same output. Building an
# exact inverse therefore requires search rather than a closed form.
# Synthesis paths that need to round-trip an observed bus address
# back to a "physical" should use the bus address directly as the
# storage key (see the remote-transmitter passthrough in
# ``merge_discovered_buttons``) rather than relying on an inverse
# transform.


# ---------------------------------------------------------------------------
# PC-Logic logical-input address derivation
# ---------------------------------------------------------------------------
#
# PC-Logic (05-201) exposes 6 logical inputs whose bus-event addresses are
# **algorithmic**, not stored — the firmware computes them from the PC-Logic
# module's own bus address and a slot index. Validated against two
# independent installs:
#
#   PC-Logic 0x940C → physicals 0x64A061..0x64A066
#       bus 1A (offset +0): 21814B / 11814B / 31814B / 09814B / 29814B / 19814B
#       bus 1B (offset +4): 61814B / 51814B / 71814B / 49814B / 69814B / 59814B
#
#   PC-Logic 0x8DC8 → physicals 0x646E41..0x646E46
#       bus 1A: 209D8B / 109D8B / 309D8B / 089D8B / 289D8B / 189D8B
#       bus 1B: 609D8B / 509D8B / 709D8B / 489D8B / 689D8B / 589D8B
#
# Both confirmed: 1A bus = convert_nikobus_address(physical), 1B bus =
# 1A with the first nibble incremented by 4 (PC_LOGIC_KEY_MAPPING).
#
# Formula:
#   input_physical = 0x600000 | ((pc_logic_addr >> 1) << 4) | slot
#
# Reading the layout:
#   bits 20-23: 0x6 — PC-Logic "module class" marker (empirical across
#                       the two known installs; may evolve)
#   bits 4-19:  pc_logic_addr >> 1 — the module's own bus address with
#                       bit 0 dropped (Nikobus module addresses are
#                       16-bit and conventionally even)
#   bits 0-3:   slot_index (1..N)
#
# Worked example, PC-Logic 0x940C:
#   (0x940C >> 1) << 4 = 0x4A060
#   | 0x600000 = 0x64A060
#   slot 1 → 0x64A061, ..., slot 6 → 0x64A066


#: Physical-address classes of buttons that exist only in programming:
#: nothing on a wall emits them, yet output modules hold links on them.
VIRTUAL_CLASS_PC_LOGIC = "pc_logic"
VIRTUAL_CLASS_BANK = "bank"


def virtual_button_class(physical: str) -> str | None:
    """The class of a button address no plate can own, or ``None``.

    Addresses come in two spellings that give the same bus frame: the
    vendor's, as a project file or the input formula above write it
    (``0x6xxxxx`` for a PC-Logic), and the library's canonical one,
    which every decoder produces from a link record (``0x38xxxx`` for
    the same addresses — ``convert_nikobus_address`` keeps 21 address
    bits plus the key bits, so it has no unique inverse). Both are
    accepted.

    * ``"pc_logic"`` — the PC-Logic's logic outputs. A logic function
      fires like a key: on a real install (Nikobus-HA, 2026-10)
      PC-Logic ``8DC8`` put ``#N002087`` / ``#N402087`` on the bus for
      L01's two events, and the switch module held the link as
      canonical ``384100`` key 0. Which PC-Logic owns an address, and
      its number, come from the module's own output table (see
      ``pc_logic_decoder.parse_logic_output_table``); the class alone
      does not say, since the PC-Link's central functions share it.
    * ``"bank"`` — ``0x3CF000``–``0x3CFFFF``, the Nikobus software's
      generic virtual input banks (its ``virt-02`` / ``virt-04`` /
      ``virt-64`` products): programs and scenes fire them. An install
      with a 64-key bank held 52 of them at ``3CF000``–``3CF03E``, with
      the audio bank right after at ``3CF040``.

    Anything else is a plate, known or not, and stays unmatched when no
    plate is found: inventing a wall button is worse than dropping a link.
    """
    try:
        value = int(physical, 16)
    except (TypeError, ValueError):
        return None
    if 0x380000 <= value <= 0x38FFFF or 0x600000 <= value <= 0x6FFFFF:
        return VIRTUAL_CLASS_PC_LOGIC
    if 0x3CF000 <= value <= 0x3CFFFF:
        return VIRTUAL_CLASS_BANK
    return None


def record_bus_address(physical: str, key_raw: Any) -> str | None:
    """The ``#N`` frame a link record listens for: button ``physical``, key ``key_raw``.

    The frame is what the module compares, so it is what a record is
    filed by when no entry owns the button's own address — a store
    written in the vendor's spelling, or a manual config that lists
    keys by their bus address only. ``384100`` key 0 is ``002087``,
    the same plate's key 2 (1D) ``402087``, and ``384102`` key 0 the
    next output's ``102087``; an 8-key button's first row, stored on
    the sibling address, comes out right too (``106219`` key 1 is
    ``A61182``, its 1A). ``None`` when the key index is unknown.
    """
    try:
        converted = convert_nikobus_address(physical)
        nibble = int(converted[0], 16)
        add = KEY_MAPPING_MODULE[8 if int(key_raw) >= 4 else 4][int(key_raw)]
    except (KeyError, TypeError, ValueError, IndexError):
        return None
    return f"{(nibble + int(add, 16)) & 0xF:X}{converted[1:]}"


def motion_detector_bus_addresses(physical: str) -> dict[str, str]:
    """The four frames a motion detector sends, by role.

    ``{"on": ..., "off": ..., "light": ..., "dark": ...}`` for the
    detector at ``physical`` (see ``MOTION_DETECTOR_KEY_ROLES``):
    ``0986BC`` gives ``8F5864`` / ``CF5864`` / ``EF5864`` / ``AF5864``.
    Works from the address alone, so a store written before the light
    pair was known still yields all four.
    """
    converted = convert_nikobus_address(physical)
    try:
        nibble = int(converted[0], 16)
    except (TypeError, ValueError, IndexError):
        return {}  # not a 6-hex-digit address: nothing a host can listen for
    layout = DEVICE_TYPE_KEY_MAPPING[MOTION_DETECTOR_DEVICE_TYPE]
    return {
        role: f"{(nibble + int(layout[key], 16)) & 0xF:X}{converted[1:]}"
        for key, role in MOTION_DETECTOR_KEY_ROLES.items()
    }


def is_motion_detector(entry: Any) -> bool:
    """Whether a button-store entry is a motion detector with Nikobus interface.

    By its stored device type (0.57.0 on), or by the model / type the
    PC-Link inventory gave it, for stores written before.
    """
    if not isinstance(entry, dict):
        return False
    if str(entry.get("device_type") or "").upper() == MOTION_DETECTOR_DEVICE_TYPE:
        return True
    if str(entry.get("model") or "").strip() == MOTION_DETECTOR_MODEL:
        return True
    return "motion detector" in str(entry.get("type") or "").lower()


#: The name 0.53.0 introduced it under, for virtual buttons.
virtual_record_bus_address = record_bus_address


def virtual_plate_address(physical: str) -> str:
    """The canonical spelling of a virtual button address.

    Clears the key bits of the bus frame and converts back: the identity
    for a canonical address (``384102`` stays ``384102``), and the
    canonical form of the vendor's (``684100`` becomes ``384100``).
    """
    base = int(convert_nikobus_address(physical), 16) & 0x3FFFFF
    return convert_nikobus_address(f"{base:06X}")


#: High address byte of a Modular Interface's inputs when the PC-Link's
#: record gave none: what unit ``0548`` sends from (issue #485).
INTERFACE_MODULE_DEFAULT_HIGH_BYTE = 0x18


def derive_pc_logic_input_physicals(
    pc_logic_address: str,
    channel_count: int = 6,
    module_type: str = "pc_logic",
    address_high_byte: int | None = None,
) -> list[str]:
    """Compute the physical addresses of an input module's inputs.

    Returns ``channel_count`` 6-char hex addresses, one per input slot
    (1-indexed). The two input-module families use DIFFERENT firmware
    schemes — both hardware-validated from wire captures:

    * ``pc_logic`` (05-201): ``0x600000 | (addr << 3) | slot``.
      Validated on three installs with an even address: ``940C →
      64A061..64A066`` (12 bus events, 2026-05-18), ``8DC8 →
      646E41..646E46``, and ``8806`` (issue #485 — its slot-2 pair
      ``13008B/53008B`` captured from a physical contact matches this
      scheme exactly); and on one with an odd address, ``8F71 →
      647B89..647B8E`` (Nikobus-HA #592, 2026-11-13: contacts on
      inputs 1 and 2 send ``24778B/64778B`` and ``14778B/54778B``).
      The address's lowest bit lands on bit 3, so an odd address has
      room for slots 1 to 7 only; the module has six inputs.
    * ``interface_module`` (05-206): the module's 24-bit address plus
      the slot. The PC-Link's record for the module holds a third
      address byte, ``address_high_byte``, above the two every module
      has (Nikobus-HA #601, 2026-12-24: unit ``5278``, record
      ``78 52 19``; inputs 2 to 6 send ``1792A6/5792A6``,
      ``3792A6/7792A6``, ``0F92A6/4F92A6``, ``2F92A6/6F92A6`` and
      ``1F92A6/5F92A6``, which is ``19527A`` to ``19527E``, and two roller modules hold link records for
      ``19527A`` and ``19527D``). Without the byte, ``0x18`` is used:
      unit ``0548`` of issue #485 sends ``24A806/64A806`` and
      ``14A806/54A806`` from slots 1 and 2, which is ``180549`` and
      ``18054A``. That unit's record was not seen, so that it holds
      ``18`` is unverified. Bit 16 of the address reaches the bus
      frame, so the byte is not a free choice.

    Any other ``module_type`` falls back to the pc_logic scheme (the
    pre-0.34.0 behaviour for both types).

    Raises ``ValueError`` if ``pc_logic_address`` is malformed.
    """

    try:
        addr = int(pc_logic_address, 16)
    except (TypeError, ValueError) as err:
        raise ValueError(
            f"PC-Logic address {pc_logic_address!r} is not a hex string"
        ) from err

    if not (0 <= addr <= 0xFFFF):
        raise ValueError(
            f"PC-Logic address 0x{addr:X} out of expected 16-bit range"
        )

    if not (1 <= channel_count <= 16):
        raise ValueError(
            f"channel_count {channel_count} out of plausible range 1..16"
        )

    if module_type == "interface_module":
        high = address_high_byte or INTERFACE_MODULE_DEFAULT_HIGH_BYTE
        if not (0 < high <= 0xFF):
            raise ValueError(f"address high byte {high!r} is not one byte")
        return [
            f"{((high << 16) + addr + slot) & 0xFFFFFF:06X}"
            for slot in range(1, channel_count + 1)
        ]

    base = 0x600000 | (addr << 3)
    return [f"{base | slot:06X}" for slot in range(1, channel_count + 1)]


def pc_logic_address_for_input(input_physical: str) -> str | None:
    """Inverse of ``derive_pc_logic_input_physicals``.

    Given a 6-hex input physical address, return the PC-Logic module
    address it belongs to (canonical 4-hex form) — or ``None`` if the
    address doesn't fit the PC-Logic input pattern.

    The slot is the lowest three bits and the module address the
    sixteen above them, so an odd module address is given back as it
    is (Nikobus-HA #592, module ``8F71``).
    """

    try:
        addr = int(input_physical, 16)
    except (TypeError, ValueError):
        return None
    if not (0 <= addr <= 0xFFFFFF):
        return None

    # Top 4 bits must be 0x6 — the PC-Logic input class marker.
    if (addr >> 20) & 0xF != 0x6:
        return None

    if addr & 0x07 == 0:
        return None

    return f"{(addr >> 3) & 0xFFFF:04X}"


def pc_logic_input_slot_index(input_physical: str) -> int | None:
    """Return the slot index (1..N) for a PC-Logic input physical, or None."""

    try:
        addr = int(input_physical, 16)
    except (TypeError, ValueError):
        return None
    if (addr >> 20) & 0xF != 0x6:
        return None
    # Bit 3 is the lowest bit of the module address, not part of the slot.
    slot = addr & 0x07
    return slot or None


def is_known_button_canonical(
    button_address: str | None,
    coordinator_get_button_channels: Callable[[str], int | None] | None,
) -> bool:
    """Return ``True`` when ``button_address`` belongs to a known button.

    A canonical button address decoded from a register chunk is
    "known" when it appears in the live button inventory directly,
    or when it's the +1 sibling of an 8-channel button — half the
    keys of an 8-ch button (raw indices 4-7) decode to ``inventory_addr + 1``
    rather than the inventory address itself, and ``_build_bus_to_op_index``
    aliases that case at merge time.

    Used by the per-module decoders as a phantom-rejection gate:
    chunks whose address bytes happen to land on routing/cell-prefix
    bytes (rather than a real button-link record's address bytes)
    decode to canonical addresses that match no inventory entry. Without
    this gate they reach the merge layer, get logged as ``unmatched``,
    and bloat the per-scan log without ever contributing a real entry.

    Returns ``True`` when the lookup is unavailable (no coordinator,
    no button channel API) — discovery should still produce records
    in test harnesses and bare-metal scenarios that don't supply a
    coordinator.
    """

    if not button_address or coordinator_get_button_channels is None:
        return True

    try:
        if coordinator_get_button_channels(button_address) is not None:
            return True
        # 8-ch +1 alias: inventory keys 4-7 decode to canonical+1.
        try:
            sibling = f"{(int(button_address, 16) - 1) & 0xFFFFFF:06X}"
        except (TypeError, ValueError):
            return True
        return coordinator_get_button_channels(sibling) == 8
    except Exception:  # pragma: no cover - defensive
        _LOGGER.debug(
            "is_known_button_canonical: coordinator lookup raised for %s",
            button_address,
            exc_info=True,
        )
        return True


# PC-Link calendar channels. The Nikobus software gives the PC-Link
# (05-200, "PC Calendar Module") 100 virtual channels, CH001 … CH100,
# each with an A and a B half, that calendar programs and scenes fire
# like buttons. Their bus addresses are E00320 + 4 × (n − 1), the B half
# at +2, and an output module's link record carries them bit-reversed
# like any button address. Read from a project file and confirmed on
# the PC-Link's own channel table (100 entries, three-byte bus form).
CALENDAR_CHANNEL_BASE = 0xE00320
CALENDAR_CHANNEL_COUNT = 100


def _reverse_24(value: int) -> int:
    out = 0
    for _ in range(24):
        out = (out << 1) | (value & 1)
        value >>= 1
    return out


def blocks_to_sections(
    first_block: int, last_block: int
) -> tuple[tuple[str, tuple[int, ...]], ...]:
    """Scan sections covering the 16-byte blocks ``first_block``..``last_block``.

    A block index is ``sub_byte << 8 | register`` (byte address ÷ 16),
    so a run of blocks that crosses a sub-byte boundary becomes one
    section per sub-byte: blocks ``0x1F0..0x205`` are ``("01",
    0xF0..0xFF)`` then ``("02", 0x00..0x05)``. Empty when the range is
    empty.
    """
    sections: list[tuple[str, tuple[int, ...]]] = []
    block = max(first_block, 0)
    while block <= last_block:
        sub = block >> 8
        end = min(last_block, (sub << 8) | 0xFF)
        sections.append((f"{sub:02X}", tuple(range(block & 0xFF, (end & 0xFF) + 1))))
        block = end + 1
    return tuple(sections)


def calendar_channel_from_link(raw_hex: str) -> tuple[str, str] | None:
    """``("CH001A", "E00320")`` when a link record's 3-byte button
    address is a PC-Link calendar channel, else ``None``.

    ``raw_hex`` is the record's address as stored (the bus form);
    the canonical address returned is the one the Nikobus software
    shows, unique per half — unlike ``get_button_address``, whose
    wall-button transform drops two bits and folds distinct channels
    together.
    """
    try:
        value = _reverse_24(int(raw_hex, 16) & 0xFFFFFF)
    except (TypeError, ValueError):
        return None
    offset = value - CALENDAR_CHANNEL_BASE
    if not 0 <= offset < 4 * CALENDAR_CHANNEL_COUNT:
        return None
    number, half = divmod(offset, 4)
    if half not in (0, 2):
        return None
    return f"CH{number + 1:03d}{'A' if half == 0 else 'B'}", f"{value:06X}"


def get_button_address(payload_hex: str) -> str | None:
    """Convert the 3-byte payload suffix into a button address."""

    try:
        bin_str = format(int(payload_hex, 16), "024b")
    except (TypeError, ValueError) as err:
        _LOGGER.error("Failed to convert button address to binary: %s", err)
        return None

    modified = bin_str[:4] + bin_str[4:6] + bin_str[8:]
    group1 = modified[:6]
    group2 = modified[6:14]
    group3 = modified[14:]
    new_bin = group3 + group2 + group1
    try:
        result_int = int(new_bin, 2)
    except ValueError as err:
        _LOGGER.error("Failed to convert binary to int: %s", err)
        return None
    return format(result_int, "06X")


def get_push_button_address(
    key_index: int | None,
    button_address: str | None,
    coordinator_get_button_channels: Callable[[str], int | None] | None,
    convert_func: Callable[[str], str] = convert_nikobus_address,
) -> tuple[str | None, str | None]:
    """Return the derived push button address when possible."""

    if key_index is None or button_address is None:
        return None, button_address

    num_channels = None
    if coordinator_get_button_channels:
        try:
            num_channels = coordinator_get_button_channels(button_address)
        except Exception:  # pragma: no cover - defensive
            _LOGGER.debug("get_button_channels failed for %s", button_address, exc_info=True)
            num_channels = None

    if num_channels is None or num_channels not in KEY_MAPPING_MODULE:
        return None, button_address

    mapping = KEY_MAPPING_MODULE[num_channels]
    if key_index not in mapping:
        return None, button_address

    push_button_address = convert_func(button_address)
    add_value = int(mapping[key_index], 16)
    try:
        original_nibble = int(push_button_address[0], 16)
    except (ValueError, IndexError):
        _LOGGER.debug("Failed to extract nibble from push_button_address: %s", push_button_address, exc_info=True)
        return None, button_address

    new_nibble_value = (original_nibble + add_value) & 0xF
    new_nibble_hex = f"{new_nibble_value:X}"
    final_push_button_address = new_nibble_hex + push_button_address[1:]

    return final_push_button_address, button_address


def decode_command_payload(
    payload_hex: str,
    module_type: str,
    coordinator: CoordinatorProtocol | None,
    *,
    module_address: str | None = None,
    reverse_before_decode: bool = False,
    raw_chunk_hex: str | None = None,
    module_channel_count: int | None = None,
) -> dict[str, Any] | None:
    """Decode a command payload using the module-specific decoder."""

    payload_hex = (payload_hex or "").strip().upper()
    raw_input = raw_chunk_hex or payload_hex

    if reverse_before_decode:
        payload_hex = reverse_hex(payload_hex)

    raw_bytes = normalize_payload(payload_hex)
    if raw_bytes is None:
        return None

    resolved_channel_count: int | None = module_channel_count
    if coordinator and module_address and resolved_channel_count is None:
        try:
            resolved_channel_count = coordinator.get_module_channel_count(module_address)
        except Exception as err:  # noqa: BLE001 - a host lookup must not abort the decode
            _LOGGER.debug(
                "Module channel lookup failed for module %s — %s", module_address, err
            )

    context = DecoderContext(
        coordinator=coordinator,
        module_address=module_address,
        module_channel_count=resolved_channel_count,
    )

    # Lazy per-type imports break a circular dependency (the decoder
    # modules import this module). Each branch imports a distinctly-named
    # module and binds it to the single ``decoder_module`` handle, so the
    # type checker sees one ``Any`` variable rather than redefinitions.
    decoder_module: Any = None
    if module_type == "switch_module":
        from . import switch_decoder
        decoder_module = switch_decoder
    elif module_type == "roller_module":
        from . import shutter_decoder
        decoder_module = shutter_decoder
    elif module_type == "dimmer_module":
        from . import dimmer_decoder
        decoder_module = dimmer_decoder
    elif module_type == "pc_logic":
        from . import pc_logic_decoder
        decoder_module = pc_logic_decoder
    elif module_type == "pc_link":
        from . import pc_link_decoder
        decoder_module = pc_link_decoder
    elif module_type == "audio_module":
        from . import audio_decoder
        decoder_module = audio_decoder

    decoder = getattr(decoder_module, "decode", None) if decoder_module else None
    if decoder is None:
        _LOGGER.error("Unknown module_type '%s' for payload %s", module_type, raw_input)
        return None

    try:
        result: dict[str, Any] | None = decoder(payload_hex, raw_bytes, context)
        return result
    except Exception:  # pragma: no cover - defensive
        _LOGGER.exception(
            "Decoder error for %s module %s — payload %s",
            module_type,
            module_address,
            payload_hex,
        )
        return None


__all__ = [
    "VIRTUAL_CLASS_BANK",
    "VIRTUAL_CLASS_PC_LOGIC",
    "DecoderContext",
    "_format_channel",
    "_is_all_ff",
    "_is_garbage_chunk",
    "_safe_int",
    "blocks_to_sections",
    "classify_device_type",
    "convert_nikobus_address",
    "decode_command_payload",
    "derive_pc_logic_input_physicals",
    "get_button_address",
    "get_push_button_address",
    "is_known_button_canonical",
    "is_motion_detector",
    "motion_detector_bus_addresses",
    "normalize_payload",
    "pc_logic_address_for_input",
    "pc_logic_input_slot_index",
    "record_bus_address",
    "reverse_hex",
    "virtual_button_class",
    "virtual_plate_address",
    "virtual_record_bus_address",
]
