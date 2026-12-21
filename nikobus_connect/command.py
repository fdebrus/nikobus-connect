"""Nikobus Command Handler."""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from .const import (
    COMMAND_ACK_WAIT_TIMEOUT,
    COMMAND_ANSWER_WAIT_TIMEOUT,
    COMMAND_ATTEMPT_TIMEOUT,
    COMMAND_EXECUTION_DELAY,
    COMMAND_POST_ACK_ANSWER_TIMEOUT,
    MAX_ATTEMPTS,
    SET_COALESCE_WINDOW,
    SET_READ_BEFORE_WRITE_S,
)
from .exceptions import NikobusError, NikobusSendError, NikobusTimeoutError
from .protocol import calculate_group_number, make_pc_link_command, reply_payload

_LOGGER = logging.getLogger(__name__)

# Function codes whose answer is returned as the raw reply payload
# (see ``query``) rather than the 6-byte output-state slice.
_RAW_REPLY_FUNCS: frozenset[str] = frozenset({"10", "11", "13", "1D", "22"})


class NikobusCommandHandler:
    """Handles command processing for Nikobus."""

    def __init__(
        self,
        connection: Any,
        listener: Any,
        module_states: dict[str, bytearray] | None = None,
    ) -> None:
        """Initialize the command handler.

        Args:
            connection: The NikobusConnect instance.
            listener: The NikobusEventListener instance.
            module_states: Optional shared state buffer for module outputs.
        """
        self._connection = connection
        self._listener = listener
        self._module_states: dict[str, bytearray] = module_states if module_states is not None else {}

        self._running: bool = False
        self._command_task: asyncio.Task[None] | None = None
        self._command_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
        # One request/response exchange on the bus at a time. The queue
        # serialises the commands that go through it, but the discovery
        # register scan writes on the connection directly; it takes this
        # lock per register so a queued poll can never go out while a
        # register read is waiting for its answer (and vice versa). Two
        # exchanges in flight on the same PC-Link garble each other's
        # replies: ACKs land in the wrong wait, data frames get merged
        # into one oversized frame that fails its CRC, and the scan
        # then sees the module's link table start one block late and
        # discards it as corrupt.
        self.bus_lock: asyncio.Lock = asyncio.Lock()
        # Every caller waiting on a module group's state, by ``ADDR_group``.
        self._pending_get_futures: dict[str, list[asyncio.Future[str]]] = {}
        # GET dedup: key -> the queued item that owns it. Only the owner
        # releases the key, so a stale item popped later cannot free a
        # key a newer request holds (which let a third caller queue a
        # duplicate exchange).
        self._queued_get_keys: dict[str, dict[str, Any]] = {}
        # Set-output requests waiting in the queue, by ``ADDR_group``: a
        # second request for the same group joins the pending item
        # instead of queueing a frame of its own (see ``set_output_state``).
        self._pending_set_groups: dict[str, dict[str, Any]] = {}
        # When each module group's state was last known (an answer, a
        # pushed frame, our own acknowledged write), on the monotonic
        # clock; and the channel writes of a group frame being sent now.
        self._group_known_at: dict[tuple[str, int], float] = {}
        #: A group whose state is older than this many seconds is read
        #: before it is written; ``None`` never reads first (a host whose
        #: interface does not answer state queries).
        self.read_before_write_s: float | None = SET_READ_BEFORE_WRITE_S
        # Groups the host declared steady (``set_steady_groups``) and the
        # age up to which their state is written without a read.
        self._steady_groups: dict[tuple[str, int], float] = {}
        self._writing_sets: dict[tuple[str, int], dict[int, int]] = {}

    async def start(self) -> None:
        """Start the command processing loop."""
        self._running = True
        self._command_task = asyncio.create_task(self._process_commands())

    async def stop(self) -> None:
        """Stop the command processing loop."""
        self._running = False
        for waiters in list(self._pending_get_futures.values()):
            for future in waiters:
                if not future.done():
                    future.cancel()
        self._pending_get_futures.clear()
        self._queued_get_keys.clear()
        if self._command_task:
            self._command_task.cancel()
            try:
                await self._command_task
            except asyncio.CancelledError:
                _LOGGER.info("Command processing task was cancelled")
            self._command_task = None
        # Nothing queued survives a stop: every waiter is released now
        # rather than at its own timeout, and a later start on a new
        # connection does not replay stale frames.
        discarded = self.drain_queue()
        self._pending_set_groups.clear()
        self._writing_sets.clear()
        if discarded:
            _LOGGER.debug("Command handler stopped: %d queued command(s) discarded", discarded)

    async def _process_commands(self) -> None:
        """Process commands from the queue."""
        _LOGGER.info("Nikobus command processing starting")
        while self._running:
            try:
                command_item = await self._command_queue.get()
                command = command_item["command"]
                address = command_item.get("address")
                future: asyncio.Future[str] | None = command_item.get("future")
                completion_handler: Callable[[], Awaitable[None]] | None = (
                    command_item.get("completion_handler")
                )

                # Bug-2 fix (0.5.20): if the caller's future was
                # cancelled before processing (e.g., its outer
                # deadline fired while we were blocked behind a
                # slow probe ahead in the queue), skip the wire
                # send entirely. ``get_output_state``'s except
                # handler has already cleared the dedup key, so a
                # retry that re-queued is now in the queue and
                # will be processed in due course.
                gid_skip = command[3:5] if len(command) >= 5 else ""
                get_key_skip = (
                    f"{address.upper()}_{'1' if gid_skip == '12' else '2'}"
                    if gid_skip in ("12", "17") and address
                    else None
                )
                # Cancelled or answered already (feedback fast path, a read
                # before a write): skipped unless another caller joined
                # this read and still waits on it — the exchange is then
                # made for them (their futures are answered from it).
                if future is not None and future.done() and (
                    get_key_skip is None
                    or all(
                        waiter.done()
                        for waiter in self._pending_get_futures.get(get_key_skip, [])
                    )
                ):
                    if get_key_skip is not None:
                        self._release_get_key(get_key_skip, command_item)
                    skipped_group = command_item.get("set_group")
                    if skipped_group is not None:
                        # A later request for this group must queue anew.
                        skipped_key = f"{skipped_group[0]}_{skipped_group[1]}"
                        if self._pending_set_groups.get(skipped_key) is command_item:
                            del self._pending_set_groups[skipped_key]
                    _LOGGER.debug(
                        "Skipping stale command %s — caller future %s",
                        command,
                        "cancelled" if future.cancelled() else "already answered",
                    )
                    self._command_queue.task_done()
                    continue

                set_group = command_item.get("set_group")
                gid = gid_skip
                try:
                    if set_group is not None:
                        # Let requests for the same group that are arriving
                        # right now join this one, then build the frame from
                        # the buffer and stop accepting joiners: anything
                        # later is a later change and gets its own frame.
                        # Inside the try: a stop() during this wait or the
                        # read below must release the caller's future too.
                        await asyncio.sleep(SET_COALESCE_WINDOW)
                        set_addr, group = set_group
                        if self._pending_set_groups.get(f"{set_addr}_{group}") is command_item:
                            del self._pending_set_groups[f"{set_addr}_{group}"]
                        # The buffer is shared with the host, which writes a
                        # module's answer into it whenever a state read
                        # completes. A read that landed while this request
                        # waited would have undone the channel writes it
                        # carries, so they are applied again now, right
                        # before the frame is taken from the buffer.
                        self._writing_sets[(set_addr, group)] = dict(command_item.get("channels", {}))
                        await self._refresh_stale_group(set_addr, group)
                        for channel, value in command_item.get("channels", {}).items():
                            self.set_bytearray_state(set_addr, channel, value)
                        command = self._build_set_group_command(set_addr, group)
                        command_item["command"] = command

                    _LOGGER.debug("Processing command %s with address %s", command, address)

                    gid = command[3:5] if len(command) >= 5 else ""
                    if gid in ("12", "17") and address:
                        self._release_get_key(
                            f"{address.upper()}_{'1' if gid == '12' else '2'}", command_item
                        )

                    if not address:
                        async with self.bus_lock:
                            await self._send_command(command)
                        if completion_handler and callable(completion_handler):
                            res = completion_handler()
                            if inspect.isawaitable(res):
                                await res
                    else:
                        async with self.bus_lock:
                            result = await self._send_command_get_answer(
                                command, address
                            )
                        if future and not future.done():
                            future.set_result(result)
                        if gid in ("12", "17"):
                            # Callers whose duplicate GET was folded
                            # into this exchange are answered too.
                            self.resolve_pending_get(
                                address, 1 if gid == "12" else 2, result
                            )
                        if completion_handler and callable(completion_handler):
                            res = completion_handler()
                            if inspect.isawaitable(res):
                                await res
                        if set_group is not None:
                            # The module now holds exactly the frame we sent.
                            self._group_known_at[set_group] = time.monotonic()
                        for handler in command_item.get("completion_handlers") or []:
                            if callable(handler):
                                res = handler()
                                if inspect.isawaitable(res):
                                    await res
                except asyncio.CancelledError:
                    # Stopped mid-exchange: the caller must not wait on.
                    if future and not future.done():
                        future.cancel()
                    raise
                except Exception as err:
                    _LOGGER.exception("Failed to process command %s", command)
                    if future and not future.done():
                        future.set_exception(err)
                    if gid in ("12", "17") and address:
                        self._fail_pending_gets(address, 1 if gid == "12" else 2, err)
                    for handler in command_item.get("failure_handlers") or []:
                        try:
                            res = handler(err)
                            if inspect.isawaitable(res):
                                await res
                        except Exception:
                            _LOGGER.exception("Failure handler raised for command %s", command)
                finally:
                    if set_group is not None:
                        self._writing_sets.pop(set_group, None)
                    self._command_queue.task_done()

                await asyncio.sleep(COMMAND_EXECUTION_DELAY)
            except Exception:
                _LOGGER.exception("Command processing loop failed")

    def set_bytearray_state(self, address: str, channel: int, value: int) -> None:
        """Update the internal state buffer for a module channel."""
        addr = address.upper()
        if addr not in self._module_states:
            self._module_states[addr] = bytearray(12)
        idx = channel - 1
        if 0 <= idx < 12:
            self._module_states[addr][idx] = value

    def group_state_age(self, address: str, group: int) -> float | None:
        """Seconds since the state of a module group was last known, or ``None``."""
        known = self._group_known_at.get((address.upper(), int(group)))
        return None if known is None else time.monotonic() - known

    def set_steady_groups(self, groups: Iterable[tuple[str, int]], max_age: float) -> None:
        """Declare the groups whose outputs only change when a key telegram is seen.

        Such a group is written without a read while its state is younger
        than ``max_age`` seconds (a host passes its own refresh cadence),
        instead of ``read_before_write_s``. The host keeps its side of
        the bargain with :meth:`invalidate_group_state` on every press
        that may have reached the group. Replaces the previous set.
        """
        self._steady_groups = {
            (str(address).upper(), int(group)): float(max_age) for address, group in groups
        }

    @property
    def steady_groups(self) -> frozenset[tuple[str, int]]:
        """The groups declared steady, for a host's diagnostics."""
        return frozenset(self._steady_groups)

    def invalidate_group_state(self, address: str | None = None, group: int | None = None) -> None:
        """Forget when a group's state was last known, so its next write reads first.

        For a host that saw something that may have changed outputs
        behind the buffer: a key press, by a person or its own. One
        group, both groups of ``address``, or every group when no
        address is given (a press that cannot be attributed).
        """
        if address is None:
            self._group_known_at.clear()
            return
        addr = address.upper()
        for known_group in (1, 2) if group is None else (int(group),):
            self._group_known_at.pop((addr, known_group), None)

    def apply_group_state(self, address: str, group: int, state_hex: str) -> bool:
        """Store a module group's reported state, keeping writes not yet made.

        The way for a host to put an answer or a pushed frame into the
        shared buffer: the six bytes are written, then the channel writes
        still waiting for their frame, or being sent right now, are laid
        on top again. A read made just before a write — the read this
        handler makes itself when a group's state is stale — therefore
        never shows the old value of a channel about to change. Returns
        ``False`` when ``state_hex`` is not six bytes.
        """
        try:
            image = bytes.fromhex((state_hex or "")[:12])
        except ValueError:
            return False
        if len(image) < 6:
            return False
        addr = address.upper()
        group = int(group)
        buf = self._module_states.get(addr)
        if buf is None:
            buf = bytearray(12)
            self._module_states[addr] = buf
        start = 0 if group == 1 else 6
        if start + 6 > len(buf):
            return False
        buf[start : start + 6] = image
        pending = self._pending_set_groups.get(f"{addr}_{group}")
        for writes in (
            pending.get("channels", {}) if isinstance(pending, dict) else {},
            self._writing_sets.get((addr, group), {}),
        ):
            for channel, value in writes.items():
                self.set_bytearray_state(addr, channel, value)
        self._group_known_at[(addr, group)] = time.monotonic()
        return True

    async def _refresh_stale_group(self, address: str, group: int) -> None:
        """Read a module group before writing it when its state is not recent.

        A group write carries all six outputs, taken from the buffer: an
        output switched at the wall since the last read would be switched
        back. Called by the queue worker, so the exchange is made here
        directly; a failed read leaves the buffer as it was and the
        write goes ahead.
        """
        limit = self.read_before_write_s
        if limit is None:
            return
        limit = self._steady_groups.get((address.upper(), int(group)), limit)
        age = self.group_state_age(address, group)
        if age is not None and age <= limit:
            return
        command = make_pc_link_command(0x12 if int(group) == 1 else 0x17, address)
        try:
            async with self.bus_lock:
                answer = await self._send_command_get_answer(command, address, attempts=1)
        except Exception as err:  # noqa: BLE001 - the write must not depend on the read
            _LOGGER.debug("Read before writing %s group %s failed: %s", address, group, err)
            return
        if self.apply_group_state(address, group, answer or ""):
            _LOGGER.debug(
                "Read %s group %s before writing it (state %s)",
                address,
                group,
                "unknown" if age is None else f"{age:.0f} s old",
            )
            self.resolve_pending_get(address, group, answer)

    def get_bytearray_group_state(self, address: str, group: int) -> bytearray:
        """Return a copy of the 6-byte state for a specific group."""
        addr = address.upper()
        state = self._module_states.get(addr, bytearray(12))
        start = 0 if group == 1 else 6
        return bytearray(state[start:start + 6])

    async def get_output_state(self, address: str, group: int) -> str:
        """Get the output state of a module.

        Waits ``COMMAND_ACK_WAIT_TIMEOUT`` for the response future
        (set by the queue processor when ``_send_command_get_answer``
        returns or raises). The command pipeline runs up to
        ``MAX_ATTEMPTS`` wire-level retries internally; callers that
        want a probe-style "is this module on the bus?" semantic
        should rely on that retry budget rather than wrapping this
        call in their own ``asyncio.wait_for`` — that pattern races
        the queue's dedup mechanism and is the root cause of the
        Nikobus-HA #319 IKIKN trace where real modules were being
        misclassified as absent.
        """
        _LOGGER.debug("Getting output state — address %s, group %s", address, group)
        command_code = 0x12 if int(group) == 1 else 0x17
        command = make_pc_link_command(command_code, address)
        loop = asyncio.get_running_loop()
        future: asyncio.Future[str] = loop.create_future()
        key = f"{address.upper()}_{group}"
        # Every caller waiting for this module group is listed here. A
        # second caller whose command the queue deduplicates (below) is
        # answered from the first caller's exchange, or by the feedback
        # fast path, like the first — it does not wait out the timeout.
        waiters = self._pending_get_futures.setdefault(key, [])
        waiters.append(future)
        # Dedup key used by ``queue_command`` — mirror the layout
        # ('_1' for group 1, '_2' for group 2). Tracked locally so
        # we can clear it on cancel and let the next call re-queue
        # without being suppressed.
        dedup_key = f"{address.upper()}_{'1' if int(group) == 1 else '2'}"
        try:
            await self.queue_command(command, address, future=future)
            return await asyncio.wait_for(future, timeout=COMMAND_ACK_WAIT_TIMEOUT)
        except (TimeoutError, asyncio.CancelledError):
            if not future.done():
                future.cancel()
            # Clear dedup so the next call for this address can
            # re-queue. Any stale command still in the queue gets
            # discarded by ``_process_commands`` on pop via the
            # ``future.cancelled()`` check.
            owner = self._queued_get_keys.get(dedup_key)
            if owner is not None and owner.get("future") is future:
                del self._queued_get_keys[dedup_key]
            raise
        finally:
            remaining = self._pending_get_futures.get(key)
            if remaining is not None:
                if future in remaining:
                    remaining.remove(future)
                if not remaining:
                    self._pending_get_futures.pop(key, None)

    def resolve_pending_get(self, address: str, group: int, state: str) -> None:
        """Resolve every pending get_output_state future for a module group.

        Called from a feedback callback (the fast path) and by the queue
        worker once the exchange has answered.
        """
        key = f"{address.upper()}_{group}"
        if state and len(state) >= 12:
            self._group_known_at[(address.upper(), int(group))] = time.monotonic()
        resolved = False
        for future in self._pending_get_futures.get(key, []):
            if not future.done():
                future.set_result(state)
                resolved = True
        if resolved:
            _LOGGER.debug(
                "Resolved pending GET(s) for %s group %s", address, group
            )

    def _fail_pending_gets(self, address: str, group: int, err: BaseException) -> None:
        """Fail every pending get_output_state future for a module group."""
        key = f"{address.upper()}_{group}"
        for future in self._pending_get_futures.get(key, []):
            if not future.done():
                future.set_exception(err)

    async def set_output_state(
        self,
        address: str,
        channel: int,
        value: int,
        completion_handler: Callable[[], Awaitable[None]] | None = None,
        failure_handler: Callable[[BaseException], Any] | None = None,
    ) -> asyncio.Future[str]:
        """Set a single channel state and queue the command.

        Returns a future that resolves with the module's answer once the
        frame has been acknowledged, or fails with the error after the
        last attempt; a caller may await it or ignore it. ``failure_handler``
        is called with that error instead, for a host that reports
        optimistically and only needs to hear when the write did not
        happen. Requests for the same module group that are still
        waiting share one frame, one future and each other's handlers.
        """
        _LOGGER.debug(
            "Setting output state - Address: %s, Channel: %d, Value: %d",
            address, channel, value
        )
        group = calculate_group_number(channel)
        addr = address.upper()

        # The buffer is updated now; the frame is built when the request
        # reaches the head of the queue, from the buffer as it stands
        # then. A request for the same group that is still waiting takes
        # this one aboard: six lights of one module switched together
        # become one frame, one acknowledgement, one relay click.
        self.set_bytearray_state(addr, channel, value)
        key = f"{addr}_{group}"
        pending = self._pending_set_groups.get(key)
        if pending is not None:
            pending["channels"][channel] = value
            if completion_handler is not None:
                pending["completion_handlers"].append(completion_handler)
            if failure_handler is not None:
                pending["failure_handlers"].append(failure_handler)
            _LOGGER.debug(
                "Set-output for %s channel %d joins the pending group %d write",
                addr, channel, group,
            )
            return self._derived_future(pending["future"])

        future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        # Nobody has to await the future; an ignored failure must not be
        # logged by asyncio as "exception was never retrieved".
        future.add_done_callback(
            lambda f: f.exception() if not f.cancelled() else None
        )
        item: dict[str, Any] = {
            "command": f"<set {addr} group {group}>",
            "address": addr,
            "future": future,
            "completion_handler": None,
            "completion_handlers": [completion_handler] if completion_handler else [],
            "failure_handlers": [failure_handler] if failure_handler else [],
            "set_group": (addr, group),
            # The writes this request carries, re-applied to the buffer
            # when the frame is built (see ``_process_commands``).
            "channels": {channel: value},
        }
        self._pending_set_groups[key] = item
        await self._command_queue.put(item)
        _LOGGER.debug("Set-output queued for module %s group %d (channel %d)", addr, group, channel)
        return self._derived_future(future)

    @staticmethod
    def _derived_future(shared: asyncio.Future[str]) -> asyncio.Future[str]:
        """A caller's own view of a shared set-output future.

        It follows the shared one (result, error or cancellation) but a
        caller cancelling it — ``asyncio.wait_for`` on a timeout does —
        leaves the shared future, the queued frame and the other callers
        untouched. Handing out the shared future itself let one caller's
        timeout cancel the item; the worker then skipped it while it was
        still registered as the group's pending write, and every later
        request for that group joined a frame that would never be sent.
        """
        own: asyncio.Future[str] = asyncio.get_running_loop().create_future()

        def _follow(source: asyncio.Future[str]) -> None:
            if own.done():
                return
            if source.cancelled():
                own.cancel()
            elif (err := source.exception()) is not None:
                own.set_exception(err)
            else:
                own.set_result(source.result())

        shared.add_done_callback(_follow)
        own.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
        return own

    def _build_set_group_command(self, address: str, group: int) -> str:
        """The ``0x15`` / ``0x16`` frame for a module group, from the buffer."""
        current_bytes = self.get_bytearray_group_state(address, group)
        cmd_code = 0x15 if group == 1 else 0x16
        return make_pc_link_command(cmd_code, address, current_bytes[:6] + bytearray([0xFF]))

    async def set_output_states(
        self,
        address: str,
        completion_handler: Callable[[], Awaitable[None]] | None = None,
        *,
        num_channels: int | None = None,
    ) -> None:
        """Write both output groups of a module (the whole-module write).

        ``num_channels`` is the module's real channel count; it decides
        whether the second group (channels 7-12, function ``0x16``) is
        written at all. Callers that know it — anyone holding a module
        inventory — should pass it: without it the only thing left to
        go on is the state buffer, and "every channel of group 2 is
        being turned off" then looks exactly like "this module has no
        group 2", because both are six zero bytes. That guess used to
        drop the ``0x16`` frame of a 12-channel module being switched
        fully off: the relays stayed on while the caller's own state
        said off, until the next poll put the entities back on
        (issue #148). The guess remains only as a fallback for callers
        that cannot supply the count.
        """
        _LOGGER.debug("Preparing to set output states for module %s", address)
        addr = address.upper()
        state = self._module_states.get(addr)
        if state is None:
            _LOGGER.warning("Cannot set output states — module %s not in state buffer", address)
            return

        if num_channels:
            has_second_group = num_channels > 6
        else:
            has_second_group = len(state) > 6 and any(b != 0 for b in state[6:12])
            if not has_second_group and len(state) > 6:
                _LOGGER.debug(
                    "Module %s: group 2 not written — channel count unknown and every "
                    "group-2 byte is zero, so the module is assumed to have six outputs. "
                    "Pass num_channels if it has twelve.",
                    addr,
                )
        channel_states = state[:6] + bytearray([0xFF])
        await self.queue_command(
            make_pc_link_command(0x15, address, channel_states),
            address,
            completion_handler=None if has_second_group else completion_handler,
        )

        if has_second_group:
            channel_states = state[6:12] + bytearray([0xFF])
            await self.queue_command(
                make_pc_link_command(0x16, address, channel_states),
                address,
                completion_handler=completion_handler,
            )

    async def queue_command(
        self,
        command: str,
        address: str | None = None,
        future: asyncio.Future[str] | None = None,
        completion_handler: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """Queue a command for processing."""
        _LOGGER.debug("Queueing command %s", command)

        command_item = {
            "command": command,
            "address": address,
            "future": future,
            "completion_handler": completion_handler,
        }
        gid = command[3:5] if len(command) >= 5 else ""
        if gid in ("12", "17") and address:
            dedup_key = f"{address.upper()}_{'1' if gid == '12' else '2'}"
            if dedup_key in self._queued_get_keys:
                _LOGGER.debug(
                    "Suppressing duplicate GET for %s (already queued)", dedup_key
                )
                return
            self._queued_get_keys[dedup_key] = command_item

        await self._command_queue.put(command_item)
        _LOGGER.debug("Command queued %s", command)

    def drain_queue(self, prefix: str | None = None) -> int:
        """Drain pending commands from the queue.

        Used by discovery to abort remaining register reads after early
        termination, and by :meth:`reset` after a reconnect. Any drained
        command carrying a caller future gets that future cancelled so
        the awaiter is released instead of hanging until its own
        timeout. Returns the number of discarded commands.

        ``prefix`` limits the drain to commands starting with it (e.g.
        ``"$1410C798"`` — one PC-Link's register reads), requeueing the
        rest in their original order; ``None`` drains everything. The
        filter exists so a mid-scan drain can't cancel unrelated user
        commands (a light toggle queued while discovery runs).
        """
        count = 0
        keep: list[dict[str, Any]] = []
        while not self._command_queue.empty():
            try:
                item = self._command_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if prefix is not None and not str(
                item.get("command") or ""
            ).startswith(prefix):
                keep.append(item)
                self._command_queue.task_done()
                continue
            future = item.get("future")
            if future is not None and not future.done():
                future.cancel()
            if (set_group := item.get("set_group")) is not None:
                # A later request for this group must queue anew, not
                # join an item that no longer exists.
                key = f"{set_group[0]}_{set_group[1]}"
                if self._pending_set_groups.get(key) is item:
                    del self._pending_set_groups[key]
            for key in [k for k, owner in self._queued_get_keys.items() if owner is item]:
                del self._queued_get_keys[key]
            self._command_queue.task_done()
            count += 1
        for item in keep:
            self._command_queue.put_nowait(item)
        return count

    def pending_count(self, prefix: str | None = None) -> int:
        """Number of queued commands, optionally only those starting with ``prefix``."""
        items = list(getattr(self._command_queue, "_queue", ()))
        if prefix is None:
            return len(items)
        return sum(1 for item in items if str(item.get("command") or "").startswith(prefix))

    def _release_get_key(self, key: str, item: dict[str, Any]) -> None:
        """Free a GET dedup key, but only for the item that owns it."""
        if self._queued_get_keys.get(key) is item:
            del self._queued_get_keys[key]

    def reset(self) -> None:
        """Clear per-connection state after a transport reconnect.

        Drains the queue (cancelling queued caller futures) and clears
        the GET-dedup key set — commands queued against the dead
        connection must not block their re-issue on the new one. The
        processing loop itself keeps running; only the backlog is
        dropped.
        """
        discarded = self.drain_queue()
        self._queued_get_keys.clear()
        self._pending_set_groups.clear()
        # Presses made while the line was down were not seen.
        self._group_known_at.clear()
        if discarded:
            _LOGGER.info(
                "Command handler reset: %d stale command(s) discarded", discarded
            )

    async def _send_command(self, command: str) -> None:
        """Send a command to the Nikobus system."""
        _LOGGER.debug("Sending command %s", command)
        try:
            await self._connection.send(command)
        except NikobusError:
            _LOGGER.exception("Failed to send command %s", command)
            raise

    async def _send_command_get_answer(
        self, command: str, address: str, attempts: int = MAX_ATTEMPTS
    ) -> str:
        """Send a command and wait for an answer from the Nikobus system.

        ``attempts`` bounds the wire-level retries (``MAX_ATTEMPTS`` by
        default); a best-effort exchange passes 1.
        """
        _LOGGER.debug(
            "Sending command %s to address %s, waiting for answer", command, address
        )
        wait_ack, wait_answer = self._prepare_ack_and_answer_signals(command, address)

        gid = command[3:5] if len(command) >= 5 else ""
        query_group = (1 if gid == "12" else 2) if gid in ("12", "17") else None
        state = await self._wait_for_ack_and_answer(
            command,
            wait_ack,
            wait_answer,
            raw=gid in _RAW_REPLY_FUNCS,
            attempts=attempts,
            query=(address.upper(), query_group) if query_group else None,
        )
        if state is None:
            raise NikobusTimeoutError(
                f"Failed to receive state for command '{command}' after {attempts} attempts."
            )
        return state

    async def query(
        self, func: int, address: str, args: bytes | None = None
    ) -> bytes:
        """Send a PC-Link query and return the reply's data bytes.

        Covers the maintenance functions (module status 0x11, EEPROM
        CRC 0x13, clock 0x1D/0x1E, block reads 0x10/0x22). The command
        goes through the normal queue and the ``$05xx`` ack / answer
        matching; the returned bytes are the reply frame's data with
        the CRCs stripped (empty for ack-only functions such as 0x1E).
        """
        command = make_pc_link_command(func, address, args)
        loop = asyncio.get_running_loop()
        future: asyncio.Future[str] = loop.create_future()
        await self.queue_command(command, address, future=future)
        reply_hex = await asyncio.wait_for(
            future, timeout=COMMAND_ACK_WAIT_TIMEOUT * MAX_ATTEMPTS + 5
        )
        return bytes.fromhex(reply_hex) if reply_hex else b""

    def _prepare_ack_and_answer_signals(
        self, command: str, address: str
    ) -> tuple[str, str]:
        """Prepare the acknowledgment and answer signals for a command.

        The ack is always ``$05`` + function code. The answer frame is
        keyed on the function code for the maintenance queries (their
        replies are ``$18``/``$1C``/``$2E``/``$1E`` frames echoing the
        module address, some behind a leading ``FF``) and on the frame
        length prefix for the legacy get/set commands.
        """
        command_prefix = command[:3]
        command_part = command[3:5]
        ack_signal = f"$05{command_part}"
        address = address.upper()
        addr_le = f"{address[2:]}{address[:2]}"

        func_answer_prefix = {
            "11": "$18",      # module status: addr echo first
            "13": "$18FF",    # EEPROM CRC: FF then addr
            "1D": "$1CFF",    # clock: FF then addr
            "10": "$2E",      # 16-byte block read: addr echo first
            "22": "$1E",      # 8-byte block read: addr echo first
        }
        prefix_mapping = {
            "$1E": "$0EFF",
            "$05": "$1C",
            "$10": "$1C",
        }
        answer_prefix = func_answer_prefix.get(command_part) or prefix_mapping.get(
            command_prefix, "$1C"
        )
        answer_signal = f"{answer_prefix}{addr_le}"

        _LOGGER.debug(
            "Prepared signals: ACK=%s, ANSWER=%s, COMMAND=%s, ADDRESS=%s",
            ack_signal, answer_signal, command, address,
        )
        return ack_signal, answer_signal

    async def _wait_for_ack_and_answer(
        self,
        command: str,
        wait_ack: str,
        wait_answer: str,
        raw: bool = False,
        attempts: int = MAX_ATTEMPTS,
        query: tuple[str, int] | None = None,
    ) -> str | None:
        """Wait for an acknowledgment and answer with retries.

        ``raw`` returns the answer frame's full data payload (hex)
        instead of the 6-byte output-state slice. ``query`` names the
        module group a state read is for; it is re-announced to the
        listener before every attempt, so a Feedback Module query for
        the other group seen between two attempts does not make the
        next attempt discard its own answer.
        """
        self._listener._awaiting_response = True
        self._listener._awaited_answer = wait_answer
        try:
            for attempt in range(1, attempts + 1):
                if query is not None:
                    self._listener.set_pending_query_group(*query)
                while not self._listener.response_queue.empty():
                    try:
                        self._listener.response_queue.get_nowait()
                        self._listener.response_queue.task_done()
                    except asyncio.QueueEmpty:
                        break
                try:
                    await self._connection.send(command)
                    _LOGGER.debug(
                        "Attempt %d/%d waiting for ACK %s, answer %s",
                        attempt, attempts, wait_ack, wait_answer,
                    )
                    state = await self._wait_for_ack_and_answer_state(
                        wait_ack, wait_answer, raw=raw
                    )
                    if state is not None:
                        _LOGGER.debug("Received valid state from device")
                        return state
                except (NikobusSendError, NikobusTimeoutError) as err:
                    _LOGGER.warning("Attempt %d failed: %s", attempt, err, exc_info=True)
                    if attempt == attempts:
                        raise
                except Exception as err:
                    _LOGGER.exception("Unhandled exception on attempt %d", attempt)
                    if attempt == attempts:
                        raise NikobusError(f"Unhandled exception: {err}") from err
            raise NikobusTimeoutError(
                f"Failed to receive ACK and state for command '{command}' after {attempts} attempts."
            )
        finally:
            self._listener._awaiting_response = False
            self._listener._awaited_answer = None
            self._listener._awaited_query = None

    def _pushed_for_other_group(self, wait_ack: str, wait_answer: str) -> bool:
        """Whether a ``$1C`` frame seen now belongs to the module's other group.

        A ``$1C`` answer names the module but not the group. The listener
        notes the group of every state query it sees on the bus, the
        Feedback Module's own ones included, so when the module's last
        query was for the other group, a frame arriving before our ack
        is that query's answer, not ours.
        """
        last = getattr(self._listener, "_last_query_group", None)
        if not isinstance(last, dict) or len(wait_answer) < 7:
            return False
        ours = 1 if wait_ack.endswith("12") else 2
        addr = (wait_answer[5:7] + wait_answer[3:5]).upper()
        other = last.get(addr)
        return other is not None and int(other) != ours

    async def _wait_for_ack_and_answer_state(
        self, wait_ack: str, wait_answer: str, raw: bool = False, use_held: bool = True
    ) -> str | None:
        """Wait for both acknowledgment and answer signals, then extract the state.

        ``use_held`` allows a state frame that arrived before our ack to
        stand in for a missing answer (see ``held_early_answer``). It is
        on for every read, the single-attempt read before a write
        included: on a gateway that sends the answer before the ack that
        held frame is the only answer there is.
        """
        ack_received = False
        answer_received = False
        state: str | None = None
        # A state answer ($1C) that arrives *before* the interface has
        # acknowledged our query was not triggered by it: a Feedback
        # Module polls the same modules on its own and the answer to
        # its query (possibly for the other output group) would be
        # filed as ours. Hold such a frame instead of taking it; it is
        # used only when nothing fresher follows the ack, so a gateway
        # that orders ack and answer differently still works.
        held_early_answer: str | None = None
        answer_is_output_state = (
            wait_answer.startswith("$1C") and not wait_answer.startswith("$1CFF") and not raw
        )
        loop = asyncio.get_running_loop()
        end_time = loop.time() + COMMAND_ATTEMPT_TIMEOUT

        while loop.time() < end_time:
            try:
                remaining = end_time - loop.time()
                per_msg_timeout = (
                    COMMAND_POST_ACK_ANSWER_TIMEOUT if ack_received
                    else COMMAND_ANSWER_WAIT_TIMEOUT
                )
                message = await asyncio.wait_for(
                    self._listener.response_queue.get(),
                    timeout=min(per_msg_timeout, remaining),
                )
                self._listener.response_queue.task_done()
                _LOGGER.debug("Message received %s", message)
                if wait_ack in message:
                    _LOGGER.debug("ACK received")
                    ack_received = True
                if wait_answer in message:
                    if answer_is_output_state and not ack_received:
                        if self._pushed_for_other_group(wait_ack, wait_answer):
                            _LOGGER.debug(
                                "State answer before our ack is the other group's "
                                "(feedback module query) — discarded: %s",
                                message,
                            )
                            continue
                        _LOGGER.debug(
                            "State answer before our ack held, not taken (pushed by a "
                            "feedback module?): %s",
                            message,
                        )
                        held_early_answer = message
                        continue
                    if wait_answer.startswith("$0EFF"):
                        _LOGGER.debug("Answer received (set-command ack)")
                        state = ""
                        answer_received = True
                    elif raw:
                        _LOGGER.debug("Answer received (raw query reply)")
                        state = reply_payload(message).hex().upper()
                        answer_received = True
                    elif len(message) >= len(wait_answer) + 2 + 12:
                        _LOGGER.debug("Answer received")
                        state = self._parse_state_from_message(message, wait_answer)
                        answer_received = True
                    else:
                        _LOGGER.debug(
                            "Ignoring short get-response — len %d, need >= %d, message %s",
                            len(message), len(wait_answer) + 2 + 12, message,
                        )
                if ack_received and answer_received:
                    return state
            except TimeoutError:
                if ack_received and held_early_answer is not None and use_held:
                    _LOGGER.debug("No answer after the ack — using the held early answer")
                    return self._parse_state_from_message(held_early_answer, wait_answer) or None
                _LOGGER.debug("Timeout while waiting for ACK/answer")
                break
            except Exception as err:
                _LOGGER.exception("Failed while waiting for messages")
                raise NikobusError(f"Error while waiting for messages: {err}") from err

        if ack_received and held_early_answer is not None and use_held:
            return self._parse_state_from_message(held_early_answer, wait_answer) or None
        return None

    def _parse_state_from_message(self, message: str, answer_signal: str) -> str:
        """Parse and return the state from a received message."""
        idx = message.find(answer_signal)
        if idx == -1:
            _LOGGER.warning("Answer signal %s not found in message %s", answer_signal, message)
            return ""
        state_index = idx + len(answer_signal) + 2
        state = message[state_index:state_index + 12]
        if len(state) < 12:
            _LOGGER.warning(
                "State data truncated (%d/12 chars) in message %s", len(state), message
            )
            return ""
        return state
