import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from ipaddress import IPv6Network
from queue import Empty, Queue
from typing import NamedTuple

from wgkex.common import logger
from wgkex.worker.netlink import (
    ParkerPeerIndex,
    ParkerWireGuardClient,
    PeerMutationError,
    WireGuardClient,
    link_handler,
    parker_link_handler,
    parker_peer_index,
)
from wgkex.worker.observability import PEER_OPS, QUEUE_DEPTH
from wgkex.worker.peer_state import PeerMutationCoordinator, peer_mutations
from wgkex.worker.rebalance import peer_add_tracker


class PeerOp(NamedTuple):
    """A queued peer operation.

    Attributes:
        domain: The domain without prefix, e.g. "welt" for interface wg-welt.
        public_key: The public key of the peer.
        remove: Remove the peer instead of adding it.
    """

    domain: str
    public_key: str
    remove: bool = False


class UniqueQueue(Queue):
    """A queue which drops duplicate items.

    For PeerOp items, adding and removing the same peer cancel each other out: the newest
    operation replaces a still queued one with the opposite action, as the queue is unordered.
    """

    def put(self, item, block=True, timeout=None):
        if isinstance(item, PeerOp):
            opposite = item._replace(remove=not item.remove)
            with self.mutex:
                if opposite in self.queue:
                    self.queue.discard(opposite)
                    self.queue.add(item)
                    return
        if item not in self.queue:
            Queue.put(self, item, block, timeout)

    def _init(self, maxsize):
        self.queue = set()

    def _put(self, item):
        self.queue.add(item)

    def _get(self):
        return self.queue.pop()


q = UniqueQueue()
QUEUE_DEPTH.set_function(lambda: q.qsize())

# Maximum number of queued operations processed at once
_MAX_BATCH = 256
# Seconds a WireGuard dump of the Parker peers is reused
_PEER_CACHE_MAX_AGE = 30.0


class ParkerPeerCache:
    """The Parker peers of wg-nodes, for the queue processor thread only.

    A WireGuard dump costs O(peers), and every node sends an update every few minutes. Thus the
    queue reuses one dump and applies its own changes to it. It dumps again after max_age, after
    an error, and after another thread (the stale peer cleanup) removed a peer.
    """

    def __init__(
        self,
        max_age: float = _PEER_CACHE_MAX_AGE,
        clock: Callable[[], float] = time.monotonic,
        wg_interface: str = "wg-nodes",
    ) -> None:
        self.max_age = max_age
        self.clock = clock
        self.wg_interface = wg_interface
        self._index: ParkerPeerIndex | None = None
        self._dumped_at = 0.0
        self._removals = 0

    def get(
        self, coordinator: PeerMutationCoordinator, prefix_length: int
    ) -> ParkerPeerIndex:
        removals = coordinator.removals
        if (
            self._index is None
            or removals != self._removals
            or self.clock() - self._dumped_at >= self.max_age
        ):
            # Read before the dump, so a removal during the dump causes another dump.
            self._removals = removals
            self._dumped_at = self.clock()
            self._index = parker_peer_index(self.wg_interface, prefix_length)
        return self._index

    def removed(self, public_key: str, removals: int) -> None:
        """Records an own removal, removals is the return value of coordinator.forget()."""
        if self._index is None:
            return
        self._index.remove_peer(public_key)
        if removals == self._removals + 1:
            self._removals = removals

    def invalidate(self) -> None:
        self._index = None


@dataclass
class ParkerOptions:
    """Settings for processing Parker queue items.

    Attributes:
        prefix_length: The prefix length of the node prefixes (Range6) assigned by the broker.
        initial_handshake_grace: Seconds a new peer is protected from stale peer cleanup.
        coordinator: Serializes queue updates and cleanup of the same peer or prefix.
        peer_cache: The current Parker peers.
    """

    prefix_length: int = 63
    initial_handshake_grace: float = 600
    coordinator: PeerMutationCoordinator = peer_mutations
    peer_cache: ParkerPeerCache = field(default_factory=ParkerPeerCache)


parker_options = ParkerOptions()


def watch_queue(
    parker: bool = False,
    *,
    parker_prefix_length: int | None = None,
    initial_handshake_grace: float | None = None,
    coordinator: PeerMutationCoordinator | None = None,
) -> threading.Thread:
    """Watches the queue for new messages."""
    if parker_prefix_length is not None:
        parker_options.prefix_length = parker_prefix_length
    if initial_handshake_grace is not None:
        parker_options.initial_handshake_grace = initial_handshake_grace
    if coordinator is not None:
        parker_options.coordinator = coordinator
    logger.debug("Starting queue watcher")
    thread = threading.Thread(
        target=pick_from_queue, name="peer-update-queue", daemon=True
    )
    thread.start()
    return thread


def parse_parker_item(
    item: str, prefix_length: int
) -> tuple[str, str, int | None, bool]:
    """Validates a Parker JSON queue item.

    Returns:
        The public key, the normalized Range6, the keepalive and whether to remove the peer.

    Raises:
        ValueError: If the item is malformed.
    """
    message = json.loads(item)
    if not isinstance(message, dict):
        raise ValueError("Parker queue item must be an object")  # noqa: TRY004
    public_key = message.get("PublicKey")
    if not isinstance(public_key, str) or not public_key:
        raise ValueError("Parker queue item has no valid PublicKey")
    try:
        range6 = IPv6Network(message.get("Range6"))
    except (TypeError, ValueError) as error:
        raise ValueError("Parker queue item has no valid Range6") from error
    if range6.prefixlen != prefix_length:
        raise ValueError(
            f"Parker queue item Range6 prefix length must be /{prefix_length}"
        )
    return (
        public_key,
        str(range6),
        message.get("Keepalive"),
        bool(message.get("Remove")),
    )


def process_parker_item(item: str, options: ParkerOptions | None = None) -> None:
    """Adds, moves or removes a Parker peer from a JSON queue item.

    Routes of prefixes previously assigned to the peer are removed after the new state is
    installed. Old route deletions which fail are retried by the stale peer cleanup. If the peer
    is already up to date, the WireGuard peer is not changed.
    """
    options = options or parker_options
    public_key, range6, keepalive, remove = parse_parker_item(
        item, options.prefix_length
    )
    coordinator = options.coordinator
    cache = options.peer_cache
    previous_ranges6 = cache.get(coordinator, options.prefix_length).prefixes(
        public_key
    )
    with coordinator.peer_lock(public_key, [range6, *previous_ranges6]):
        try:
            _apply_parker_item(options, public_key, range6, keepalive, remove)
        except Exception:
            cache.invalidate()
            raise


def _apply_parker_item(
    options: ParkerOptions,
    public_key: str,
    range6: str,
    keepalive: int | None,
    remove: bool,
) -> None:
    coordinator = options.coordinator
    cache = options.peer_cache
    # Again with the lock held: the stale peer cleanup can have removed the peer.
    index = cache.get(coordinator, options.prefix_length)
    client = ParkerWireGuardClient(
        public_key=public_key,
        range6=range6,
        keepalive=keepalive,
        remove=remove,
        previous_ranges6=index.prefixes(public_key),
    )
    if remove:
        logger.info(
            "Processing queue removal for key %s with range %s", public_key, range6
        )
        # The broker de-selected this worker for the node. Like the stale peer cleanup: keep
        # the route if another peer owns the prefix by now, and forget the peer so a later
        # re-add gets a fresh grace. Provisioning state is not refreshed for removals.
        result = parker_link_handler(
            client,
            preserve_parker_route=index.owned_by_other_peer(range6, public_key),
        )
        cache.removed(public_key, coordinator.forget(public_key))
        logger.debug(result)
        return
    current = index.peers.get(public_key)
    unchanged = (
        current is not None
        and current.allowed_ips == {range6}
        and keepalive in (None, current.keepalive)
    )
    if unchanged:
        logger.debug(
            "Queue update for key %s with range %s is unchanged", public_key, range6
        )
    else:
        logger.info(
            "Processing queue update for key %s with range %s", public_key, range6
        )
    coordinator.record_provisioned(public_key, options.initial_handshake_grace)
    try:
        result = parker_link_handler(client, update_peer=not unchanged)
    except PeerMutationError as error:
        if error.operation == "wireguard" and not error.operations:
            coordinator.forget(public_key)
        if error.operation.startswith("old_route:"):
            coordinator.record_pending_parker_route(
                error.operation.removeprefix("old_route:")
            )
        raise
    if keepalive is None and current is not None:
        keepalive = current.keepalive
    index.set_peer(public_key, range6, keepalive)
    logger.debug(result)


def process_item(item: PeerOp | str) -> None:
    """Adds or removes a peer."""
    if isinstance(item, str):
        process_parker_item(item)
        return
    client = WireGuardClient(
        public_key=item.public_key,
        domain=item.domain,
        remove=item.remove,
    )
    if item.remove:
        logger.info(
            f"Removing peer {client.public_key} on domain {item.domain} with lladdr {client.lladdr}"
        )
        peer_add_tracker.forget(client.wg_interface, client.public_key)
        logger.debug(link_handler(client))
        return
    logger.info(
        f"Processing queue for key {client.public_key} on domain {item.domain} with lladdr {client.lladdr}"
    )
    logger.debug(link_handler(client))
    peer_add_tracker.note_added(client.wg_interface, client.public_key)


def pick_from_queue() -> None:
    """Processes queued peer operations, forever."""
    logger.debug("Starting queue processor")
    while True:
        process_batch()


def process_batch(max_items: int = _MAX_BATCH, timeout: float | None = None) -> int:
    """Waits for queued peer operations and processes all of them (up to max_items).

    Arguments:
        max_items: Maximum number of operations to take from the queue at once.
        timeout: Seconds to wait for the first operation, None waits forever.

    Returns:
        The number of processed operations.
    """
    try:
        batch = [q.get(timeout=timeout)]
    except Empty:
        return 0
    while len(batch) < max_items:
        try:
            batch.append(q.get_nowait())
        except Empty:
            break
    start = time.monotonic()
    # Sorted by interface, so the cached netlink state of an interface is reused back to back
    for item in sorted(batch, key=_sort_key):
        remove = _is_removal(item)
        op = "remove" if remove else "add"
        try:
            process_item(item)
            PEER_OPS.labels(op, "ok").inc()
        except Exception as e:  # noqa: BLE001
            PEER_OPS.labels(op, "error").inc()
            # Don't crash the queue processor
            if remove:
                # Expected when the peer was already removed, e.g. by rebalancing
                logger.info("Could not remove %s, probably already gone: %s", item, e)
            else:
                logger.error("Failed to process %s: %s", item, e)
        finally:
            q.task_done()
    logger.debug(
        "Processed %d peer operations in %.1f ms, %d queued",
        len(batch),
        (time.monotonic() - start) * 1000,
        q.qsize(),
    )
    return len(batch)


def _is_removal(item: PeerOp | str) -> bool:
    if not isinstance(item, str):
        return bool(getattr(item, "remove", False))
    try:
        message = json.loads(item)
    except ValueError:
        return False
    return isinstance(message, dict) and bool(message.get("Remove"))


def _sort_key(item) -> tuple[str, str]:
    return (str(item[0]), str(item[1]))
