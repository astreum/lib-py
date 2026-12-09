import queue
import sys
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, "src")

from astreum.communication.models.message import Message, MessageTopic
from astreum.communication.models.route import Route
from astreum.communication.storage_request import handle as put_handle
from astreum.storage.workers.advertisements import (
    _index_sweep_step,
    _serve_one_index_request,
    _serve_one_put,
    _start_index_sweep,
)
from astreum.utils.config import NodeConfig
from tests.unit.communication.test_storage_index_request import (
    _peer,
    _silent_logger,
)

REQUESTER_KEY = b"\xff" * 32
RESPONDER_KEY = b"\x00" * 32
EXTRA_PEER_KEY = b"\x03" * 32  # distinct from the shared key so the route holds a different peer
SHARED = b"\x01" * 32

PROVIDER_NEAR_PAYLOAD = b"\x41" * 70
PROVIDER_FAR_PAYLOAD = b"\x02" * 70

# XOR distance from the requester key is the complement of the expr id, so
# the three near ids come back nearest first as 3, 2, 1.
NEAR_IDS_IN_DISTANCE_ORDER = [
    b"\xff" + n.to_bytes(31, "big") for n in (3, 2, 1)
]
FAR_ID = b"\x00" + (1).to_bytes(31, "big")

NOW = 1000.0
MAX_STEPS = 50


def _requester(responder_peer):
    route = Route(REQUESTER_KEY)
    route.add_peer(responder_peer.public_key_bytes, responder_peer)
    return SimpleNamespace(
        config=NodeConfig(storage_public_key_bytes=REQUESTER_KEY),
        peer_route=route,
        storage_public_key_bytes=REQUESTER_KEY,
        logger=_silent_logger(),
        outgoing_queue=queue.Queue(),
        storage_index={},
        storage_providers=[],
        peers={responder_peer.public_key_bytes: responder_peer},
        peers_lock=threading.RLock(),
        put_requests=[],
        put_requests_lock=threading.Lock(),
        put_round_mark=None,
        put_round_account=None,
        index_requested=False,
        index_sweep_peers=[],
        index_sweep_peer=None,
        index_sweep_after=b"\x00" * 32,
        index_sweep_waiting_since=None,
        index_sweep_attempts=0,
        index_sweep_next_at=0.0,
    )


def _responder(requester_peer):
    route = Route(RESPONDER_KEY)
    route.add_peer(requester_peer.public_key_bytes, requester_peer)
    route.add_peer(EXTRA_PEER_KEY)
    node = SimpleNamespace(
        config=NodeConfig(storage_public_key_bytes=RESPONDER_KEY),
        peer_route=route,
        storage_public_key_bytes=RESPONDER_KEY,
        logger=_silent_logger(),
        outgoing_queue=queue.Queue(),
        storage_index={
            expr_id: (0,) for expr_id in NEAR_IDS_IN_DISTANCE_ORDER
        },
        storage_providers=[PROVIDER_NEAR_PAYLOAD, PROVIDER_FAR_PAYLOAD],
        peers={requester_peer.public_key_bytes: requester_peer},
        peers_lock=threading.RLock(),
        index_requests=[],
        index_requests_lock=threading.Lock(),
        index_seek_cache={},
        index_generation=0,
    )
    node.storage_index[FAR_ID] = (1,)
    return node


def _deliver(sender, receiver, sender_peer):
    """Drain the sender queue and hand each datagram to the receiver."""
    while not sender.outgoing_queue.empty():
        payload, _address = sender.outgoing_queue.get_nowait()
        message = Message.from_bytes(payload[8:])
        message.decrypt(SHARED)
        assert message.topic == MessageTopic.STORAGE_REQUEST
        put_handle.handle_storage_request(
            receiver, sender_peer, SimpleNamespace(content=message.content)
        )


class TestIndexSeekFlow(unittest.TestCase):
    def test_sweep_returns_the_near_entries_in_distance_order(self):
        requester_peer = _peer(REQUESTER_KEY, 9001)
        responder_peer = _peer(RESPONDER_KEY, 9002)
        requester = _requester(responder_peer)
        responder = _responder(requester_peer)

        received = []

        def fake_handle_put(node, peer, request, storage_account=None):
            expr_id = request.entries[0][0]
            received.append(expr_id)
            node.storage_index[expr_id] = (0,)
            return True, None, []

        _start_index_sweep(requester, [RESPONDER_KEY])

        finished = False
        with patch(
            "astreum.communication.storage_request.handle.handle_put",
            side_effect=fake_handle_put,
        ), patch(
            "astreum.storage.admission.get_latest_storage_account",
            return_value=None,
        ):
            for _ in range(MAX_STEPS):
                _index_sweep_step(requester, NOW)
                _deliver(requester, responder, requester_peer)
                _serve_one_index_request(responder)
                _deliver(responder, requester, responder_peer)
                for _ in range(MAX_STEPS):
                    if not _serve_one_put(requester):
                        break
                if requester.index_sweep_peer is None:
                    finished = True
                    break

        self.assertTrue(finished, "the index sweep did not terminate")
        self.assertEqual(received, NEAR_IDS_IN_DISTANCE_ORDER)
        self.assertEqual(set(requester.storage_index), set(NEAR_IDS_IN_DISTANCE_ORDER))
        self.assertNotIn(FAR_ID, requester.storage_index)
        self.assertIsNone(requester.index_sweep_peer)


if __name__ == "__main__":
    unittest.main()
