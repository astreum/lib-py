"""The block head verifier runs the validator account's verifier."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[4]
for path in (ROOT, ROOT / "src"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from astreum.consensus.block.verify.head import verify_block_head  # noqa: E402
from astreum.consensus.transaction import auth as auth_module  # noqa: E402
from astreum.expression import ZERO32, bytes_  # noqa: E402

ADDRESS = b"\x44" * 32
ALGO = b"\xaa" * 32
ALGO_BLOCK = b"\xbb" * 32
AUTH_KEY = b"\xcc" * 32


def _node():
    return SimpleNamespace(
        config=SimpleNamespace(chain_id=0, max_auth_cost=1000),
        logger=SimpleNamespace(debug=mock.Mock()),
    )


def _account():
    return SimpleNamespace(
        auth_algo=ALGO,
        auth_algo_block=ALGO_BLOCK,
        auth_key=AUTH_KEY,
    )


def _block(*, account=_account()):
    previous = SimpleNamespace(
        timestamp=100,
        height=1,
        validation_difficulty=0,
        accounts=SimpleNamespace(get_account=lambda address, node: account),
    )
    return SimpleNamespace(
        expr_id=b"\x00" * 32,
        previous_block_hash=b"\x11" * 32,
        previous_block=previous,
        chain_id=0,
        timestamp=101,
        height=2,
        body_hash=b"\x22" * 32,
        signature=b"\x33" * 3,
        validator_address=ADDRESS,
        validation_difficulty=2,
    )


class TestVerifyBlockHeadVerifier(unittest.TestCase):
    def test_rejects_a_keyless_validator_account(self):
        node = _node()
        block = _block(
            account=SimpleNamespace(
                auth_algo=ZERO32,
                auth_algo_block=None,
                auth_key=None,
            )
        )
        self.assertFalse(verify_block_head(node, block))

    def test_runs_the_account_verifier_over_the_body_hash(self):
        node = _node()
        block = _block()

        with mock.patch.object(
            auth_module, "load_verifier", return_value=object()
        ) as load, mock.patch.object(
            auth_module, "run_verifier", return_value=bytes_(b"\x01")
        ) as run, mock.patch("astreum.machine.main.Machine") as machine_cls:
            self.assertTrue(verify_block_head(node, block))

        load.assert_called_once_with(node, block.previous_block, ALGO, ALGO_BLOCK)
        machine, verifier, body_hash, proof, key = run.call_args.args
        self.assertIs(machine, machine_cls.return_value)
        self.assertEqual(body_hash, block.body_hash)
        self.assertEqual(proof, block.signature)
        self.assertEqual(key, AUTH_KEY)
        self.assertIs(verifier, load.return_value)

    def test_accepts_a_proof_that_is_not_sixty_four_bytes(self):
        node = _node()
        block = _block()
        block.signature = b"\x33" * 3

        with mock.patch.object(auth_module, "load_verifier", return_value=object()), \
             mock.patch.object(auth_module, "run_verifier", return_value=bytes_(b"\x01")), \
             mock.patch("astreum.machine.main.Machine"):
            self.assertTrue(verify_block_head(node, block))

    def test_rejects_a_verifier_result_that_is_not_one(self):
        node = _node()

        with mock.patch.object(auth_module, "load_verifier", return_value=object()), \
             mock.patch.object(auth_module, "run_verifier", return_value=bytes_(b"\x00")), \
             mock.patch("astreum.machine.main.Machine"):
            self.assertFalse(verify_block_head(node, _block()))

    def test_rejects_a_missing_validator_account(self):
        node = _node()

        with mock.patch.object(auth_module, "run_verifier") as run:
            self.assertFalse(verify_block_head(node, _block(account=None)))

        run.assert_not_called()

    def test_rejects_a_missing_verifier(self):
        node = _node()

        with mock.patch.object(auth_module, "load_verifier", return_value=None), \
             mock.patch.object(auth_module, "run_verifier") as run:
            self.assertFalse(verify_block_head(node, _block()))

        run.assert_not_called()

    def test_rejects_a_verifier_that_raises(self):
        node = _node()

        with mock.patch.object(auth_module, "load_verifier", return_value=object()), \
             mock.patch.object(auth_module, "run_verifier", side_effect=ValueError), \
             mock.patch("astreum.machine.main.Machine"):
            self.assertFalse(verify_block_head(node, _block()))


if __name__ == "__main__":
    unittest.main()
