"""Tests for msg_queue.py"""

import json
import threading
import time
import unittest
from unittest import mock

from wgkex.worker import msg_queue, netlink, observability
from wgkex.worker.msg_queue import PeerOp, UniqueQueue
from wgkex.worker.peer_state import PeerMutationCoordinator


class MutableClock:
    def __init__(self):
        self.now = 0

    def __call__(self):
        return self.now


def _peer_ops(op: str, result: str) -> float:
    value = observability.REGISTRY.get_sample_value(
        "wgkex_worker_peer_operations_total", {"op": op, "result": result}
    )
    return value or 0.0


class UniqueQueueTest(unittest.TestCase):
    def test_dedupe(self):
        q = UniqueQueue()
        q.put(PeerOp("d", "k"))
        q.put(PeerOp("d", "k"))
        q.put(("d", "other"))
        q.put(("d", "other"))
        self.assertEqual(q.qsize(), 2)

    def test_latest_operation_wins(self):
        q = UniqueQueue()
        q.put(PeerOp("d", "k"))
        q.put(PeerOp("d", "k", remove=True))
        self.assertEqual(q.qsize(), 1)
        self.assertEqual(q.get_nowait(), PeerOp("d", "k", remove=True))
        q.put(PeerOp("d", "k", remove=True))
        q.put(PeerOp("d", "k"))
        self.assertEqual(q.qsize(), 1)
        self.assertEqual(q.get_nowait(), PeerOp("d", "k"))


class ProcessItemTest(unittest.TestCase):
    @mock.patch.object(msg_queue, "link_handler")
    def test_add_and_remove(self, link_mock):
        tracker = msg_queue.peer_add_tracker
        msg_queue.process_item(PeerOp("dom", "KEY"))
        client = link_mock.call_args.args[0]
        self.assertFalse(client.remove)
        self.assertEqual(client.wg_interface, "wg-dom")
        self.assertIsNotNone(tracker.added_at("wg-dom", "KEY"))

        msg_queue.process_item(PeerOp("dom", "KEY", remove=True))
        client = link_mock.call_args.args[0]
        self.assertTrue(client.remove)
        self.assertIsNone(tracker.added_at("wg-dom", "KEY"))


class ProcessBatchTest(unittest.TestCase):
    def setUp(self):
        self.q = UniqueQueue()
        patcher = mock.patch.object(msg_queue, "q", self.q)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_queue_depth_metric(self):
        self.q.put(PeerOp("d", "k1"))
        self.q.put(PeerOp("d", "k2", remove=True))
        self.assertEqual(
            2, observability.REGISTRY.get_sample_value("wgkex_worker_queue_depth")
        )

    def test_empty_queue_times_out(self):
        self.assertEqual(0, msg_queue.process_batch(timeout=0.01))

    @mock.patch.object(msg_queue, "process_item")
    def test_batch_limit_and_errors(self, process_mock):
        process_mock.side_effect = [RuntimeError("boom")] + [None] * 10
        for i in range(5):
            self.q.put(PeerOp("d", f"k{i}"))
        errors_before = _peer_ops("add", "error")
        ok_before = _peer_ops("add", "ok")
        self.assertEqual(3, msg_queue.process_batch(max_items=3, timeout=0))
        self.assertEqual(2, msg_queue.process_batch(timeout=0))
        self.assertEqual(errors_before + 1, _peer_ops("add", "error"))
        self.assertEqual(ok_before + 4, _peer_ops("add", "ok"))
        self.assertEqual(5, process_mock.call_count)
        # task_done was called for every item, even the failed one
        self.q.join()

    @mock.patch.object(msg_queue, "link_handler")
    def test_throughput(self, link_mock):
        """Queued operations are processed without per-item polling delays."""
        count = 5000
        for i in range(count):
            self.q.put(PeerOp("dom", f"KEY{i}"))
            self.q.put(PeerOp("dom", f"KEY{i}"))  # duplicates are dropped
        self.assertEqual(count, self.q.qsize())
        start = time.monotonic()
        processed = 0
        while processed < count:
            processed += msg_queue.process_batch(timeout=0)
        elapsed = time.monotonic() - start
        self.assertEqual(count, link_mock.call_count)
        # The old implementation slept 1s per poll; this should take well under a second
        self.assertLess(elapsed, 5)

    def test_blocking_get_wakes_up(self):
        """A waiting processor picks up an item as soon as it is queued."""
        results = []
        with mock.patch.object(msg_queue, "process_item", results.append):
            thread = threading.Thread(target=lambda: msg_queue.process_batch(timeout=5))
            thread.start()
            time.sleep(0.05)
            self.q.put(PeerOp("d", "k"))
            thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual([PeerOp("d", "k")], results)


class ParkerProcessBatchTest(unittest.TestCase):
    def setUp(self):
        self.q = UniqueQueue()
        patcher = mock.patch.object(msg_queue, "q", self.q)
        patcher.start()
        self.addCleanup(patcher.stop)
        dump = mock.patch.object(
            msg_queue, "parker_peer_index", side_effect=lambda *_: _index()
        )
        dump.start()
        self.addCleanup(dump.stop)

    @mock.patch.object(msg_queue, "parker_link_handler")
    def test_bad_item_does_not_stop_processing_or_break_accounting(self, link_handler):
        self.q.put("{malformed")
        self.q.put("[]")
        self.q.put(
            json.dumps(
                {
                    "PublicKey": "valid-key",
                    "Range6": "2001:db8::/63",
                    "Keepalive": 25,
                }
            )
        )

        self.assertEqual(3, msg_queue.process_batch(timeout=0))

        self.assertEqual(self.q.unfinished_tasks, 0)
        self.assertEqual(link_handler.call_count, 1)
        self.assertEqual(link_handler.call_args.args[0].public_key, "valid-key")

    @mock.patch.object(
        msg_queue, "link_handler", side_effect=[RuntimeError("netlink failed"), {}]
    )
    def test_netlink_failure_does_not_stop_following_item(self, link_handler):
        self.q.put(PeerOp("domain", "first-key"))
        self.q.put(PeerOp("domain", "second-key"))

        self.assertEqual(2, msg_queue.process_batch(timeout=0))

        self.assertEqual(self.q.unfinished_tasks, 0)
        self.assertEqual(link_handler.call_count, 2)
        self.assertEqual(link_handler.call_args.args[0].public_key, "second-key")

    @mock.patch.object(msg_queue, "parker_link_handler")
    def test_parker_removal_is_counted_as_remove(self, parker_link_handler):
        before = _peer_ops("remove", "ok")
        self.q.put(
            json.dumps({"PublicKey": "key", "Range6": "2001:db8::/63", "Remove": True})
        )
        self.assertEqual(1, msg_queue.process_batch(timeout=0))
        self.assertEqual(before + 1, _peer_ops("remove", "ok"))
        parker_link_handler.assert_called_once()


def _index(*peers):
    """Returns a ParkerPeerIndex of (public key, prefix, keepalive) tuples."""
    index = netlink.ParkerPeerIndex()
    for public_key, prefix, keepalive in peers:
        index.peers[public_key] = netlink.ParkerPeer(
            frozenset({prefix}), frozenset({prefix}), keepalive
        )
        index.owners.setdefault(prefix, set()).add(public_key)
    return index


def _update(public_key="key", range6="2001:db8::/63", **fields):
    return json.dumps({"PublicKey": public_key, "Range6": range6, **fields})


class ParkerProcessItemTest(unittest.TestCase):
    def setUp(self):
        self.dumps = []
        self.index = _index()

        def dump(wg_interface, prefix_length):
            self.dumps.append((wg_interface, prefix_length))
            return self.index

        patcher = mock.patch.object(msg_queue, "parker_peer_index", side_effect=dump)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.clock = MutableClock()
        self.coordinator = PeerMutationCoordinator(clock=self.clock)
        self.options = self._options(self.coordinator)

    def _options(self, coordinator):
        return msg_queue.ParkerOptions(
            prefix_length=63,
            initial_handshake_grace=600,
            coordinator=coordinator,
            peer_cache=msg_queue.ParkerPeerCache(max_age=30, clock=self.clock),
        )

    @mock.patch.object(msg_queue, "parker_link_handler")
    def test_accepted_updates_refresh_provisioning_state(self, link_handler):
        msg_queue.process_parker_item(_update(Keepalive=25), self.options)
        self.assertTrue(self.coordinator.recently_provisioned("key", 600))
        link_handler.assert_called_once()
        self.assertEqual(link_handler.call_args.args[0].keepalive, 25)
        self.assertEqual(link_handler.call_args.kwargs, {"update_peer": True})

    @mock.patch.object(msg_queue, "parker_link_handler")
    def test_unchanged_peer_is_not_updated_and_dump_is_reused(self, link_handler):
        self.index = _index(("key", "2001:db8::/63", 25))
        for keepalive in (None, 25):
            msg_queue.process_parker_item(_update(Keepalive=keepalive), self.options)
            self.assertEqual(link_handler.call_args.kwargs, {"update_peer": False})
        self.assertTrue(self.coordinator.recently_provisioned("key", 600))
        # Own updates are applied to the dump.
        msg_queue.process_parker_item(_update("new"), self.options)
        msg_queue.process_parker_item(_update("new"), self.options)
        self.assertEqual(link_handler.call_args.kwargs, {"update_peer": False})
        self.assertEqual(len(self.dumps), 1)

        # A changed keepalive or prefix updates the peer.
        msg_queue.process_parker_item(_update(Keepalive=10), self.options)
        self.assertEqual(link_handler.call_args.kwargs, {"update_peer": True})
        msg_queue.process_parker_item(_update(range6="2001:db8:2::/63"), self.options)
        self.assertEqual(link_handler.call_args.kwargs, {"update_peer": True})
        self.assertEqual(
            link_handler.call_args.args[0].previous_ranges6, ("2001:db8::/63",)
        )

        # The dump expires.
        self.clock.now += 30
        msg_queue.process_parker_item(_update(), self.options)
        self.assertEqual(len(self.dumps), 2)

    @mock.patch.object(msg_queue, "parker_link_handler")
    def test_peer_removed_by_cleanup_is_added_again(self, link_handler):
        self.index = _index(("key", "2001:db8::/63", None))
        msg_queue.process_parker_item(_update(), self.options)
        self.assertEqual(link_handler.call_args.kwargs, {"update_peer": False})

        # The stale peer cleanup removes the peer.
        self.index = _index()
        self.coordinator.forget("key")
        msg_queue.process_parker_item(_update(), self.options)
        self.assertEqual(link_handler.call_args.kwargs, {"update_peer": True})
        self.assertEqual(len(self.dumps), 2)

    @mock.patch.object(msg_queue, "parker_link_handler")
    def test_failed_update_drops_dump(self, link_handler):
        self.index = _index(("key", "2001:db8::/63", None))
        link_handler.side_effect = RuntimeError("netlink failed")
        with self.assertRaises(RuntimeError):
            msg_queue.process_parker_item(_update(), self.options)
        link_handler.side_effect = None
        msg_queue.process_parker_item(_update(), self.options)
        self.assertEqual(len(self.dumps), 2)

    @mock.patch.object(msg_queue, "parker_link_handler")
    def test_parker_update_carries_and_locks_previous_prefixes(self, link_handler):
        self.index = _index(("key", "2001:db8:1::/63", None))
        coordinator = mock.MagicMock()
        coordinator.removals = 0
        coordinator.peer_lock.return_value.__enter__.return_value = None

        msg_queue.process_parker_item(
            _update(range6="2001:db8:2::/63"), self._options(coordinator)
        )

        client = link_handler.call_args.args[0]
        self.assertEqual(client.previous_ranges6, ("2001:db8:1::/63",))
        coordinator.peer_lock.assert_called_once_with(
            "key", ["2001:db8:2::/63", "2001:db8:1::/63"]
        )

    @mock.patch.object(msg_queue, "parker_link_handler")
    def test_parker_remove_message_removes_peer_and_forgets(self, parker_link_handler):
        self.index = _index(("key", "2001:db8::/63", None))
        item = _update(Remove=True)

        msg_queue.process_parker_item(item, self.options)

        client = parker_link_handler.call_args.args[0]
        self.assertTrue(client.remove)
        parker_link_handler.assert_called_once_with(client, preserve_parker_route=False)
        self.assertFalse(self.coordinator.recently_provisioned("key", 600))
        # The own removal does not cause another dump.
        msg_queue.process_parker_item(_update(), self.options)
        self.assertEqual(parker_link_handler.call_args.kwargs, {"update_peer": True})
        self.assertEqual(len(self.dumps), 1)

        # A prefix that has moved to another peer must be preserved.
        self.index.set_peer("other", "2001:db8::/63", None)
        msg_queue.process_parker_item(item, self.options)
        self.assertEqual(
            parker_link_handler.call_args.kwargs, {"preserve_parker_route": True}
        )

    @mock.patch.object(msg_queue, "parker_link_handler")
    def test_malformed_queue_items_are_rejected(self, link_handler):
        for item in (
            "[]",
            '{"PublicKey":"","Range6":"2001:db8::/63"}',
            '{"PublicKey":"key","Range6":"invalid"}',
            '{"PublicKey":"key","Range6":"2001:db8::/64"}',
        ):
            with self.subTest(item=item), self.assertRaises(ValueError):
                msg_queue.process_parker_item(
                    item, self._options(PeerMutationCoordinator())
                )
        link_handler.assert_not_called()

    @mock.patch.object(msg_queue, "parker_link_handler")
    def test_failed_old_route_is_queued_for_cleanup(self, link_handler):
        client = netlink.ParkerWireGuardClient("key", "2001:db8:2::/63", False)
        link_handler.side_effect = netlink.PeerMutationError(
            "old_route:2001:db8:1::/63",
            client,
            {
                "wireguard": netlink.OperationOutcome("updated"),
                "route": netlink.OperationOutcome("updated"),
            },
            RuntimeError("route failed"),
        )
        coordinator = PeerMutationCoordinator()

        with self.assertRaises(netlink.PeerMutationError):
            msg_queue.process_parker_item(
                json.dumps({"PublicKey": "key", "Range6": "2001:db8:2::/63"}),
                self._options(coordinator),
            )

        self.assertEqual(coordinator.pending_parker_routes(), ("2001:db8:1::/63",))

    def test_concurrent_update_defers_cleanup_for_same_peer(self):
        coordinator = PeerMutationCoordinator(clock=MutableClock())
        update_entered = threading.Event()
        release_update = threading.Event()
        cleanup_results = []
        stale = netlink.StaleWireGuardPeer("key", "2001:db8::/63", "stale_handshake")

        def update_peer(*_, **__):
            update_entered.set()
            release_update.wait(timeout=1)
            return {}

        with (
            mock.patch.object(
                msg_queue, "parker_link_handler", side_effect=update_peer
            ),
            mock.patch.object(netlink, "find_stale_parker_peers", return_value=[stale]),
            mock.patch.object(netlink, "parker_link_handler") as delete_peer,
        ):
            update_thread = threading.Thread(
                target=msg_queue.process_parker_item,
                args=(
                    json.dumps({"PublicKey": "key", "Range6": "2001:db8::/63"}),
                    self._options(coordinator),
                ),
            )
            update_thread.start()
            self.assertTrue(update_entered.wait(timeout=1))

            cleanup_thread = threading.Thread(
                target=lambda: cleanup_results.extend(
                    netlink.wg_flush_stale_peers(
                        True,
                        initial_handshake_grace=600,
                        coordinator=coordinator,
                    )
                )
            )
            cleanup_thread.start()
            time.sleep(0.05)
            delete_peer.assert_not_called()
            release_update.set()
            update_thread.join(timeout=1)
            cleanup_thread.join(timeout=1)

        self.assertEqual(cleanup_results[0].status, "deferred")
        delete_peer.assert_not_called()


if __name__ == "__main__":
    unittest.main()
