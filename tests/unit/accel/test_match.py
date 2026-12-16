"""``match`` control flow with bind-in-arm hoisting.

``match`` pops four values: ``VAL 'TAG '(succ) '(fail) match``. It charges
nothing itself; the val's walk charges are its normal compiled form. On a
tag match the payload (``val.head``) runs the succ closure; otherwise
``val`` runs the fail closure. See ``tag/_match.py`` and ``test_match.py``
in the machine operator tests.

The brief's first two sources left out the tag quote between ``VAL`` and the
closures. The evaluator then takes ``match``'s underflow path (charge 1,
push NIL) and never runs the succ arm, so those comments do not hold. The
differential tests use the tag quote that the brief's comments describe; the
bare sources stay pinned as rejected patterns below.
"""

from unittest import TestCase

from tests.unit.accel._both import assert_both

from astreum.accel.compiler import compile_source
from astreum.accel.ir import NonConforming
from astreum.expression import NIL, bytes_, link


class MatchTests(TestCase):
    # match pops four values: VAL 'TAG '(succ) '(fail) match.
    # It charges nothing itself; the val's walk charges are its normal
    # compiled form; on tag match the payload (val.head) runs the succ
    # closure, else val runs the fail closure. See tag/_match.py and
    # test_match.py in the machine operator tests.

    def test_match_dispatches_on_tag(self):
        # A quoted tag. The ok-tagged value sends its payload (0x01) to the
        # succ closure, which pushes 0x02.
        top = assert_both("0x01 ok 'ok '(0x02) '(0x03) match")
        assert top.hash() == bytes_(b"\x02").hash()

    def test_bind_inside_continuation_persists(self):
        # the artifact's idiom: 'x def inside a match arm, read after the
        # match; the arm's def binds into the ambient frame
        top = assert_both("0x01 ok 'ok '(0x05 'x def) '(0x06) match x")
        assert top.hash() == bytes_(b"\x05").hash()

    def test_unmatched_arm_leaves_name_unbound(self):
        # the fail arm runs; x was never bound; the read degrades to the
        # evaluator's unbound marker
        top = assert_both("0x01 err 'ok '(0x05 'x def) '(0x06) match x")
        assert top.hash() == link(None, None).hash()

    def test_string_tag_matches_like_quoted_symbol(self):
        # The machine accepts a string literal tag as well as a quoted
        # symbol; both compare equal to the live value's tag.
        top = assert_both('0x01 ok "ok" \'(0x02) \'(0x03) match')
        assert top.hash() == bytes_(b"\x02").hash()

    def test_fail_arm_bind_persists(self):
        # Only the fail arm binds x. The err-tagged value takes that arm,
        # so the read after the join sees 0x06.
        top = assert_both("0x01 err 'ok '(0x02) '(0x06 'x def) match x")
        assert top.hash() == bytes_(b"\x06").hash()

    def test_both_arms_bind_the_same_name(self):
        # Both arms bind x to one-byte literals, so the read after the join
        # is definitely bound and uses the static local-get charge.
        top = assert_both(
            "0x01 ok 'ok '(0x05 'x def) '(0x06 'x def) match x")
        assert top.hash() == bytes_(b"\x05").hash()

    def test_different_size_binds_use_the_runtime_value_size(self):
        # Both arms bind x, but to values of different static sizes. The
        # read must charge the live bound size, not either baked size.
        top = assert_both(
            "0x01 err 'ok '(0x05 'x def) '(0x0102 'x def) match x")
        assert top.hash() == bytes_(b"\x01\x02").hash()

    def test_match_underflow_leaves_operands_and_continues(self):
        # The tag and both closures are present but the val is missing.
        # `match` raises before popping, so the caller charges 1, pushes
        # NIL and continues with all three operands still on the stack.
        top = assert_both("'ok '(0x02) '(0x03) match")
        assert top.hash() == NIL.hash()

    def test_blocked_operator_in_chosen_arm_aborts_on_both_paths(self):
        # `println` is blocked in auth mode. Both paths must raise and
        # agree on the charge spent before the abort.
        assert_both("0x01 ok 'ok '(println) '(0x03) match")

    def test_brief_sources_without_a_tag_quote_are_rejected(self):
        # The brief's first two sources have only two operands before
        # `match`; the walk sees the bare `ok` operator as the would-be
        # tag. That is not a quoted symbol or a string literal, so the
        # compiler tiers instead of inventing a shorter pattern.
        for source in (
            "(0x01 ok '(0x02) '(0x03) match)",
            "(0x01 ok '(0x05 'x def) '(0x06) match x)",
        ):
            with self.assertRaisesRegex(
                NonConforming,
                r"match succ_tag must be a quoted symbol or string literal",
            ):
                compile_source(source)

    def test_non_quoted_tag_is_rejected(self):
        with self.assertRaisesRegex(
            NonConforming,
            r"match succ_tag must be a quoted symbol or string literal",
        ):
            compile_source("(0x01 ok 5 '(0x02) '(0x03) match)")

    def test_nested_match_cascade_hoists_bind_from_inner_succ(self):
        # The outer match dispatches to a succ closure holding a nested
        # match. The inner match's succ arm binds x and its fail arm does
        # not, so the inner join makes x maybe bound. The outer join keeps
        # that maybe-bound state, and the trailing read sees the set slot.
        top = assert_both(
            "0x01 ok 'ok '(0x01 ok 'ok '(0x05 'x def) '(0x08) match) "
            "'(0x03) match x"
        )
        assert top.hash() == bytes_(b"\x05").hash()

    def test_consuming_arm_pairs_with_literal_arm(self):
        # The succ arm adds a literal (+1) while the fail arm drops the
        # value match pushed (-1). Both count as zero beyond the base, so
        # the join accepts the pair on both dispatch paths.
        top = assert_both("0x01 ok 'ok '(0x05) '(drop) match")
        assert top.hash() == bytes_(b"\x05").hash()
        top = assert_both("0x01 err 'ok '(0x05) '(drop) match")
        assert top.hash() == NIL.hash()

    def test_fewer_than_three_operands_is_rejected(self):
        with self.assertRaisesRegex(
            NonConforming, r"match needs a tag and two closures"
        ):
            compile_source("(match)")

    def test_arms_with_different_effects_do_not_compile(self):
        # Beyond the value match pushes, dup adds one and `dup dup` adds
        # two, so the two arms cannot share a join depth.
        with self.assertRaisesRegex(
            NonConforming, r"match arms disagree: succ \+1, fail \+2"
        ):
            compile_source("(0x01 ok 'ok '(dup) '(dup dup) match)")

    def test_computed_def_in_an_arm_matches_evaluator(self):
        # The def binds the run-time value left by `+` (bytes `+` fails and
        # pushes NIL). Both paths still agree on top and meters.
        top = assert_both("0x01 ok 'ok '(0x05 0x06 + 'x def) '(0x03) match")
        assert top.hash() == bytes_(b"\x01").hash()
