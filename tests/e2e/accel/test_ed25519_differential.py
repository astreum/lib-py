"""End-to-end differential on the shipped Ed25519 verifier artifact.

Runs the reference tree-walk evaluator (``auth.run_verifier`` on a machine
with ``auto_compilation=False``) and the compiled path (``auth.run_verifier``
on a machine with ``auto_compilation=True``) with the same ABI values and
compares the chain observables: the top result, run status, ``meter.eval``
and ``meter.storage``. The valid signature must yield ``0x01`` on both
paths; a corrupted proof must yield ``0x00`` on both paths.

This test is pure computation: no node and no network. It also records the
wall time of both paths for the Phase B decision.

The test is slow (both reference evaluator runs dominate, roughly 4-5
minutes on a development machine). Run it explicitly with:

    ASTREUM_SLOW_TESTS=1 ./venv/bin/python -m unittest \
        tests.e2e.accel.test_ed25519_differential -v

The fast artifact-compile tripwire lives in
``tests.unit.accel.test_api.test_shipped_artifact_compiles``.
"""

from __future__ import annotations

import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

ROOT = Path(__file__).resolve().parents[3]
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from astreum.accel import api, compile_verifier  # noqa: E402
from astreum.consensus.transaction.auth import run_verifier  # noqa: E402
from astreum.consensus.verification.ed25519 import ED25519_VERIFIER  # noqa: E402
from astreum.expression import get_expr_builtin_tag  # noqa: E402
from astreum.machine.main import Machine  # noqa: E402

METER_LIMIT = 1 << 40


def _observables(runner, *, auto):
    """Run one callback on a fresh auth machine and capture observables."""
    machine = Machine(
        node=None,
        mode="auth",
        meter_limit=METER_LIMIT,
        auto_compilation=auto,
    )
    error = None
    top = None
    try:
        top = runner(machine)
    except RuntimeError as exc:
        error = str(exc)
    return {
        "top": top,
        "error": error,
        "eval": machine.meter.eval,
        "storage": machine.meter.storage,
    }


class Ed25519DifferentialTests(unittest.TestCase):
    def setUp(self):
        api._COMPILED.clear()
        api._NONCONFORMING.clear()

    def _run_pair(self, body_hash, proof, auth_key):
        start = time.perf_counter()
        reference = _observables(
            lambda machine: run_verifier(
                machine, ED25519_VERIFIER, body_hash, proof, auth_key
            ),
            auto=False,
        )
        reference_time = time.perf_counter() - start
        # The compiled route must not fall back to the reference evaluator.
        start = time.perf_counter()
        with mock.patch(
            "astreum.machine.main.evaluation",
            side_effect=AssertionError("compiled path fell back"),
        ):
            compiled = _observables(
                lambda machine: run_verifier(
                    machine, ED25519_VERIFIER, body_hash, proof, auth_key
                ),
                auto=True,
            )
        compiled_time = time.perf_counter() - start
        self.assertIsNone(reference["error"])
        self.assertIsNone(compiled["error"])
        self.assertEqual(reference["eval"], compiled["eval"])
        self.assertEqual(reference["storage"], compiled["storage"])
        self.assertEqual(
            reference["top"].hash(), compiled["top"].hash()
        )
        return reference, compiled, reference_time, compiled_time

    @unittest.skipUnless(
        os.environ.get("ASTREUM_SLOW_TESTS"),
        "slow e2e test; set ASTREUM_SLOW_TESTS=1 to run",
    )
    def test_shipped_artifact_matches_reference_on_valid_and_corrupted(self):
        # The artifact must compile end-to-end; this fails loudly with the
        # compiler's NonConforming message while a gap remains.
        compile_verifier(ED25519_VERIFIER)

        key = Ed25519PrivateKey.generate()
        public_key = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        body_hash = b"\x42" * 32
        proof = key.sign(body_hash)

        (
            valid_reference,
            valid_compiled,
            valid_reference_time,
            valid_compiled_time,
        ) = self._run_pair(body_hash, proof, public_key)
        self.assertEqual(get_expr_builtin_tag(valid_reference["top"]), "bytes")
        self.assertEqual(valid_reference["top"].value, b"\x01")
        self.assertEqual(valid_compiled["top"].value, b"\x01")

        corrupted = bytearray(proof)
        corrupted[-1] ^= 0x01
        (
            bad_reference,
            bad_compiled,
            bad_reference_time,
            bad_compiled_time,
        ) = self._run_pair(body_hash, bytes(corrupted), public_key)
        self.assertEqual(get_expr_builtin_tag(bad_reference["top"]), "bytes")
        self.assertEqual(bad_reference["top"].value, b"\x00")
        self.assertEqual(bad_compiled["top"].value, b"\x00")

        print(
            "ed25519 differential wall times: "
            f"valid reference={valid_reference_time:.2f}s "
            f"compiled={valid_compiled_time:.2f}s; "
            f"corrupted reference={bad_reference_time:.2f}s "
            f"compiled={bad_compiled_time:.2f}s; "
            f"valid eval={valid_compiled['eval']} "
            f"storage={valid_compiled['storage']}, "
            f"corrupted eval={bad_compiled['eval']} "
            f"storage={bad_compiled['storage']}"
        )


if __name__ == "__main__":
    unittest.main()
