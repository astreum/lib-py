from __future__ import annotations

from dataclasses import replace
from fractions import Fraction
from typing import Any, Tuple

from astreum.expression import Expr, NIL
from astreum.expression import ZERO32
from astreum.expression.helpers import exprs_to_linked_expr
from astreum.storage.radix import RadixTree, get_from_radix_tree, put_in_radix_tree
from astreum.consensus.constants import STORAGE_ADDRESS, TREASURY_ADDRESS
from astreum.consensus.account import create_account
from astreum.consensus.models.receipt import STATUS_FAILED, STATUS_SUCCESS, Receipt
from astreum.consensus.transaction.deferred import TransactionDeferred
from astreum.consensus.block.rate import calculate_rate_fraction, calculate_storage_fee
from astreum.crypto.bloom_search import make_involved_variants, make_search_variants
from astreum.consensus.transaction.code import TransactionCode
from astreum.consensus.transaction.from_storage import get_transaction_from_storage
from astreum.consensus.transaction.accounts.create import handle_expression_account_create
from astreum.consensus.transaction.accounts.expression import handle_expression_account_call
from astreum.consensus.transaction.channel.close import handle_channel_close
from astreum.consensus.transaction.channel.update import handle_channel_update
from astreum.consensus.transaction.channel.withdraw import handle_channel_withdraw
from astreum.consensus.transaction.storage.contract import receipt_at_fixed_point
from astreum.consensus.transaction.storage.initial import (
    handle_storage_initial_contract,
    storage_walk_fee,
    storage_walk_size,
)
from astreum.consensus.transaction.storage.payment import handle_storage_payment_contract
from astreum.consensus.transaction.treasury.issue import handle_treasury_issue
from astreum.consensus.transaction.bloom.pending import (
    finalize_pending_bloom_inserts,
    pending_bloom_fee,
)
from astreum.consensus.transaction.treasury.record import (
    BondType,
    TreasuryBondRecord,
    TreasuryUserRecord,
    load_user_record,
)
from astreum.consensus.transaction.treasury.bonds import write_user_bond
from astreum.consensus.transaction.treasury.utils import (
    _PendingNodes,
    default_premium,
)
from astreum.consensus.transaction.treasury.redeem import handle_treasury_redeem
from astreum.consensus.transaction.treasury.coupon import handle_treasury_coupon
from astreum.consensus.transaction.treasury.buy import handle_treasury_buy
from astreum.consensus.transaction.treasury.claim import handle_treasury_claim
from astreum.consensus.transaction.fees import settle_fees
from astreum.expression.helpers import get_expr_builtin_tag


def _claim_fee_per_block(claim_fee: int, rate: Fraction | None) -> int:
    """Return the per-block service of a financed claim storage fee.

    The service is ``ceil(claim_fee * r)`` with ``r`` the block's
    discount rate, as the plan fixes it.

    Args:
        claim_fee: The claim's storage fee ``C``.
        rate: The block's discount rate ``r``, an exact `Fraction`, or None
            when the rate cannot be measured.

    Returns:
        The per-block payment. Zero when the fee is not positive or the rate
        is absent or not positive; the caller fails the issue when the rate
        is zero.
    """
    if claim_fee <= 0 or rate is None or rate <= 0:
        return 0
    return (
        claim_fee * rate.numerator + rate.denominator - 1
    ) // rate.denominator


# A safety bound on the fixed-point iteration. The wall guard and the
# prepayment cap keep the real run to a handful of steps; this stops a
# malformed value from looping.
MAX_CLAIM_FIXED_POINT_STEPS = 4096


def _claim_fee_shares(
    claim_fee: int, items: list[tuple[int, int]]
) -> list[int] | None:
    """Split a claim's storage fee across its items by encoded weight.

    Every share is ``floor(claim_fee * weight / total_weight)`` except the
    last, which takes the remainder, so the shares sum to ``claim_fee``
    exactly. Returns None when there are no items or their weights sum to
    zero.

    Args:
        claim_fee: The transaction's storage fee ``C``.
        items: ``(mode, weight)`` for every payload item, in order.

    Returns:
        One share per item, or None.
    """
    total_weight = sum(weight for _mode, weight in items)
    if not items or total_weight <= 0:
        return None
    shares: list[int] = []
    running = 0
    for index, (_mode, weight) in enumerate(items):
        if index + 1 == len(items):
            share = claim_fee - running
        else:
            share = claim_fee * weight // total_weight
        shares.append(share)
        running += share
    return shares


def _claim_bond_terms(
    *,
    financed_total: int,
    rate: Fraction | None,
    prepay_blocks: int,
    claim_fee: int,
) -> tuple[int, int] | None:
    """Return ``(principal, coupon_per_block)`` for a prepaid claim bond.

    The bond solves ``payment = ceil((financed_total + prepay_blocks *
    payment) * rate)``, starting from ``ceil(financed_total * rate)``. The
    iteration is monotone and ``prepay_blocks * rate < 1`` makes it converge.

    The prepayment is rejected when it is not below the wall, when the
    prepaid service exceeds ``claim_fee``, or when the iteration does not
    settle. The returned principal is ``financed_total + prepay_blocks *
    payment``.

    Args:
        financed_total: The fee share the bond finances.
        rate: The block's discount rate, an exact `Fraction`, or None when
            the rate cannot be measured.
        prepay_blocks: The service paid ahead, in blocks.
        claim_fee: The claim's storage fee ``C``.

    Returns:
        ``(principal, coupon_per_block)``, or None when the bond cannot be
        priced or the prepayment breaks the cap.
    """
    if (
        financed_total <= 0
        or rate is None
        or rate <= 0
        or prepay_blocks < 0
        or claim_fee <= 0
    ):
        return None
    if prepay_blocks * rate >= 1:
        return None
    # The cap at the real-valued solution: prepaid service <= claim fee.
    # Checked before the solver so the run is bounded.
    if prepay_blocks * rate * (financed_total + claim_fee) > claim_fee:
        return None
    payment = _claim_fee_per_block(financed_total, rate)
    if payment <= 0:
        return None
    for _ in range(MAX_CLAIM_FIXED_POINT_STEPS):
        principal = financed_total + prepay_blocks * payment
        next_payment = _claim_fee_per_block(principal, rate)
        if next_payment == payment:
            if prepay_blocks * payment > claim_fee:
                return None
            return principal, payment
        payment = next_payment
    return None


def _data_nodes(data: Expr) -> list[Expr]:
    """Extract nodes from a data expression.

    Args:
        data: The data expression.

    Returns:
        List of expression nodes.
    """
    result = []
    current = data
    while current is not None and get_expr_builtin_tag(current) == "link":
        if current.head is not None:
            result.append(current.head)
        current = current.tail
    return result


def _apply_tx_effects(
    node: Any,
    block: object,
    transaction: Any,
    transaction_hash: bytes,
    *,
    nested: bool = False,
    auth_eval: int = 0,
) -> Tuple[int, int, int, list]:
    """Apply a transaction's effects.

    When *nested* is False (top-level apply_transaction): deducts all fees from
    the sender and records consensus artifacts (bloom, receipt, trie).

    When *nested* is True (tx.new): deducts only the transfer amount from the
    sender (the contract). Return execution and storage fees for the
    caller to charge to the parent meter. No consensus recording.

    A top-level storage claim from a sender with no account starts from an
    empty account, or from the credential the transaction carries when it has
    one. Either account pays for its own cell. If that claim fails, the block
    is restored and ValueError is raised, so no account is created.

    The execution fee is the auth fee plus the code processing fee.
    *auth_eval* is the auth fee the gate already metered; a nested transaction
    runs no gate, so it is ignored.

    Returns (receipt_status, execution_fee, storage_fee, collected_logs).
    """
    if transaction.chain_id != block.chain_id:
        raise ValueError("transaction chain_id does not match block chain_id")

    if not nested:
        # Only writes made by this transaction count as involved.
        block.accounts.involved.clear()
        block.accounts.start_supply_tracking(
            lambda delta: setattr(
                block, "total_balance", block.total_balance + delta
            )
        )

    sender_account = block.accounts.get_account(address=transaction.sender, node=node)
    sender_is_new = False
    if sender_account is None:
        if (
            nested
            or transaction.code != TransactionCode.STORAGE_PAYMENT
            or transaction.recipient != STORAGE_ADDRESS
        ):
            raise ValueError("sender account not found")
        if transaction.auth_algo is None:
            sender_account = create_account()
        else:
            sender_account = create_account(
                auth_algo=transaction.auth_algo,
                auth_algo_block=transaction.auth_algo_block,
                auth_key=transaction.auth_key,
            )
        sender_is_new = True
    storage_account = block.accounts.get_account(address=STORAGE_ADDRESS, node=node)

    receipt_status = STATUS_SUCCESS
    # The sum of the claim payouts. The receipt shows it only for a success.
    minted = 0
    # The claim header's prepayment and the per-item (mode, weight) list.
    prepay_blocks = 0
    claim_items: list[tuple[int, int]] = []
    # The sender's bid. Consensus rejects a bid below 1, so it is read as is.
    bid = transaction.base_fee
    # The execution fee is the auth fee plus the code processing fee. The auth
    # fee was metered before apply; the code fee is added when a call runs.
    # tx_fee holds the base fee and the whole execution fee, so the sender is
    # charged once and the receipt reports both parts once.
    execution_fee = max(0, auth_eval) if not nested else 0
    tx_fee = bid + execution_fee if not nested else 0

    # A claim's fee is elected by its amount when it applies: zero finances
    # its storage fee as a bond, an amount of at least that fee pays it. The
    # cash fees (the base fee) are still owed and are checked after the
    # handler credits the claim's payout.
    claim_elects_fee = (
        not nested
        and transaction.code == TransactionCode.STORAGE_PAYMENT
        and transaction.recipient == STORAGE_ADDRESS
    )

    # Pre-fee guard: a top-level sender must cover at least the base tx_fee.
    # A claim is checked after its handler credits the payout.
    if not nested and not claim_elects_fee and sender_account.balance < tx_fee:
        raise ValueError("insufficient balance for transaction fee")

    transfer_amount = transaction.amount
    if transaction.code in (
        TransactionCode.CHANNEL_WITHDRAW,
        TransactionCode.TREASURY_ISSUE,
        TransactionCode.TREASURY_BUY,
    ):
        transfer_amount = 0

    # A claim's fee split: zero for every other transaction. Set when the
    # receipt prices the claim, and used to settle the cash share and to
    # issue the financed bond.
    claim_fee = 0
    claim_rate = Fraction(0)
    claim_cash_total = 0
    claim_financed = False
    claim_principal = 0
    claim_payment = 0
    claim_pointer = 0

    # Counter guard (top-level only): a valid tx carries counter equal to the
    # sender account's counter; processing increments it. A mismatch fails the
    # receipt (fees still charged) without consuming the sender's counter, so
    # junk txs cannot grief-bump an account's counter. Nested txs are stamped
    # and incremented by the tx.new operator itself.
    counter_matched = nested or (transaction.counter == sender_account.counter)
    if not counter_matched:
        receipt_status = STATUS_FAILED
        transfer_amount = 0

    if (
        transaction.recipient == STORAGE_ADDRESS
        and transaction.code == TransactionCode.STORAGE_CREATE
        and transfer_amount > 0
    ):
        receipt_status = STATUS_FAILED
        transfer_amount = 0
    max_execution_fee = (
        max(0, transaction.cost_limit)
        if transaction.code == TransactionCode.CODE_ACCOUNT_CALL
        else 0
    )

    # Pre-match affordability guard.
    if nested:
        # Nested: contract only needs to cover the value it sends.
        if sender_account.balance < transfer_amount:
            receipt_status = STATUS_FAILED
            transfer_amount = 0
    else:
        # Top-level: historical combined check. A claim is exempt: the
        # amount election is applied after the receipt prices the fee.
        if (
            not claim_elects_fee
            and sender_account.balance < tx_fee + transfer_amount + max_execution_fee
        ):
            receipt_status = STATUS_FAILED
            transfer_amount = 0

    def _get_or_create_recipient_account() -> tuple["Account", bool]:
        """Get or create the recipient account.

        Args:
            None.

        Returns:
            Tuple of (account, is_new).
        """
        if transaction.recipient == transaction.sender:
            return sender_account, False
        if transaction.recipient == STORAGE_ADDRESS:
            return storage_account, False
        account = block.accounts.get_account(address=transaction.recipient, node=node)
        if account is None:
            return (create_account(), True)

        return (account, False)

    recipient_account = None
    is_recipient_new = False

    # A failed top-level transaction keeps only its fees, counter, receipt, logs
    # and search elements. Everything else returns to this snapshot.
    snapshot = None if nested else block.snapshot()
    rolled_back = False

    def _rollback() -> None:
        """Restore the block and read the accounts again.

        Args:
            None.

        Returns: None
        """
        nonlocal sender_account, storage_account, recipient_account
        nonlocal is_recipient_new, transfer_amount, rolled_back
        block.restore(snapshot)
        sender_account = block.accounts.get_account(address=transaction.sender, node=node)
        storage_account = block.accounts.get_account(address=STORAGE_ADDRESS, node=node)
        recipient_account = None
        is_recipient_new = False
        transfer_amount = 0
        rolled_back = True

    def _reject_new_sender() -> None:
        """Restore the block and reject a failed claim from a new sender.

        Args:
            None.

        Raises:
            ValueError: Always. The new sender account is not created.
        """
        block.restore(snapshot)
        raise ValueError("new sender claim failed")

    # data fee is sender + receiptient sizes
    current_data_fee = 0
    current_evaluation_fee = 0
    current_storage_fee = 0
    collected_logs: list[Expr] = []

    match transaction.code:
        case TransactionCode.TRANSFER:
            (recipient_account, is_recipient_new) = _get_or_create_recipient_account()
            recipient_account.balance += transfer_amount

        case TransactionCode.CHANNEL_UPDATE:
            if transaction.recipient != transaction.sender:
                receipt_status = STATUS_FAILED
                transfer_amount = 0
            else:
                recipient_account = sender_account
                if receipt_status == STATUS_SUCCESS:
                    nodes = _data_nodes(transaction.data)
                    if len(nodes) < 1 or len(nodes) > 2:
                        receipt_status = STATUS_FAILED
                        transfer_amount = 0
                    else:
                        cp_node = nodes[-1]
                        if get_expr_builtin_tag(cp_node) != "bytes":
                            receipt_status = STATUS_FAILED
                            transfer_amount = 0
                        else:
                            counterparty = cp_node.value
                            window = (
                                nodes[0].value
                                if len(nodes) == 2 and get_expr_builtin_tag(nodes[0]) == "int"
                                else None
                            )
                            channel_update_success = handle_channel_update(
                                node=node,
                                block=block,
                                sender_account=sender_account,
                                counterparty=counterparty,
                                new_withdrawal_window=window,
                                tx_amount=transaction.amount,
                            )
                    if not channel_update_success:
                        receipt_status = STATUS_FAILED
                        transfer_amount = 0

        case TransactionCode.CHANNEL_WITHDRAW:
            transfer_amount = 0
            recipient_account = block.accounts.get_account(address=transaction.recipient, node=node)
            if receipt_status == STATUS_SUCCESS:
                if recipient_account is None:
                    receipt_status = STATUS_FAILED
                else:
                    channel_withdraw_success = handle_channel_withdraw(
                        node=node,
                        block=block,
                        sender_account=sender_account,
                        transaction=transaction,
                    )
                    if not channel_withdraw_success:
                        receipt_status = STATUS_FAILED

        case TransactionCode.CHANNEL_CLOSE:
            transfer_amount = 0
            if transaction.recipient != transaction.sender:
                receipt_status = STATUS_FAILED
            elif receipt_status == STATUS_SUCCESS:
                nodes = _data_nodes(transaction.data)
                if len(nodes) != 1 or get_expr_builtin_tag(nodes[0]) != "bytes":
                    receipt_status = STATUS_FAILED
                else:
                    channel_close_success = handle_channel_close(
                        node=node,
                        block=block,
                        sender_account=sender_account,
                        counterparty=nodes[0].value,
                    )
                    if not channel_close_success:
                        receipt_status = STATUS_FAILED

        case TransactionCode.TREASURY_DEPOSIT:
            (recipient_account, is_recipient_new) = _get_or_create_recipient_account()
            if transaction.recipient != TREASURY_ADDRESS:
                transfer_amount = 0
                pass
            elif receipt_status == STATUS_SUCCESS:
                stake_trie = recipient_account.data
                treasury_user_record = load_user_record(
                    node, stake_trie, transaction.sender, contact=block.contact
                )
                if treasury_user_record is None:
                    receipt_status = STATUS_FAILED
                    transfer_amount = 0
                else:
                    updated_stake_record = replace(
                        treasury_user_record,
                        balance=treasury_user_record.balance + transfer_amount,
                    )
                    updated_record_head = updated_stake_record.expr().hash()
                    put_in_radix_tree(stake_trie, node, transaction.sender, updated_record_head)
                recipient_account.data_hash = stake_trie.root_hash or ZERO32
                recipient_account.balance += transfer_amount

        case TransactionCode.TREASURY_ISSUE:
            transfer_amount = 0
            treasury_account = block.accounts.get_account(address=TREASURY_ADDRESS, node=node)
            recipient_account = treasury_account
            if receipt_status == STATUS_SUCCESS:
                receipt_status = handle_treasury_issue(
                    node=node,
                    block=block,
                    transaction=transaction,
                    transaction_hash=transaction_hash,
                    sender_account=sender_account,
                    treasury_account=treasury_account,
                )

        case TransactionCode.TREASURY_REDEEM:
            treasury_account = block.accounts.get_account(address=TREASURY_ADDRESS, node=node)
            if treasury_account is not None:
                recipient_account = treasury_account
            if receipt_status == STATUS_SUCCESS:
                receipt_status = handle_treasury_redeem(
                    node=node,
                    block=block,
                    transaction=transaction,
                )
                if receipt_status != STATUS_SUCCESS:
                    transfer_amount = 0
            else:
                transfer_amount = 0

        case TransactionCode.TREASURY_COUPON:
            treasury_account = block.accounts.get_account(address=TREASURY_ADDRESS, node=node)
            if transaction.recipient == TREASURY_ADDRESS:
                recipient_account = treasury_account
            if receipt_status == STATUS_SUCCESS:
                receipt_status = handle_treasury_coupon(
                    node=node,
                    block=block,
                    transaction=transaction,
                )
                if receipt_status != STATUS_SUCCESS:
                    transfer_amount = 0
            else:
                transfer_amount = 0

        case TransactionCode.TREASURY_BUY:
            transfer_amount = 0
            treasury_account = block.accounts.get_account(address=TREASURY_ADDRESS, node=node)
            recipient_account = treasury_account
            if receipt_status == STATUS_SUCCESS:
                receipt_status = handle_treasury_buy(
                    node=node,
                    block=block,
                    transaction=transaction,
                    transaction_hash=transaction_hash,
                )

        case TransactionCode.TREASURY_CLAIM:
            transfer_amount = 0
            treasury_account = block.accounts.get_account(address=TREASURY_ADDRESS, node=node)
            recipient_account = treasury_account
            if receipt_status == STATUS_SUCCESS:
                receipt_status = handle_treasury_claim(
                    node=node,
                    block=block,
                    transaction=transaction,
                    transaction_hash=transaction_hash,
                )

        case TransactionCode.STORAGE_CREATE:
            (recipient_account, is_recipient_new) = _get_or_create_recipient_account()
            if transaction.recipient != STORAGE_ADDRESS:
                transfer_amount = 0
                pass
            else:
                if transfer_amount > 0:
                    receipt_status = STATUS_FAILED
                    transfer_amount = 0
                if receipt_status == STATUS_SUCCESS:
                    nodes = _data_nodes(transaction.data)
                    if len(nodes) != 1 or get_expr_builtin_tag(nodes[0]) != "link" or (
                        nodes[0].head_hash is None and nodes[0].head is None
                    ):
                        receipt_status = STATUS_FAILED
                    else:
                        expr_list_id = (
                            nodes[0].head_hash
                            if nodes[0].head_hash is not None
                            else nodes[0].head.hash()
                        )
                        try:
                            initial_contract_storage_fee = handle_storage_initial_contract(
                                node=node,
                                block=block,
                                transaction=transaction,
                                sender_account=sender_account,
                                storage_account=storage_account,
                                expr_list_id=expr_list_id,
                                current_fees=tx_fee + transfer_amount,
                            )
                        except TransactionDeferred:
                            if not nested:
                                _rollback()
                            raise
                        if initial_contract_storage_fee is None:
                            receipt_status = STATUS_FAILED
                if transfer_amount > 0:
                    recipient_account.balance += transfer_amount

        case TransactionCode.STORAGE_PAYMENT:
            (recipient_account, is_recipient_new) = _get_or_create_recipient_account()
            if transaction.recipient != STORAGE_ADDRESS:
                transfer_amount = 0
                pass
            else:
                if receipt_status == STATUS_SUCCESS:
                    try:
                        minted, prepay_blocks, claim_items = (
                            handle_storage_payment_contract(
                                node=node,
                                block=block,
                                transaction=transaction,
                                sender_account=sender_account,
                                storage_account=storage_account,
                                payload=transaction.data,
                            )
                        )
                    except TransactionDeferred:
                        if not nested:
                            _rollback()
                        raise
                    if minted == 0:
                        receipt_status = STATUS_FAILED
                # The fee split is applied after the receipt prices the fee.

        case TransactionCode.CODE_ACCOUNT_CREATE:
            if receipt_status == STATUS_SUCCESS:
                expression_create_success = handle_expression_account_create(
                    node=node,
                    block=block,
                    transaction=transaction,
                    transaction_hash=transaction_hash,
                )
                if not expression_create_success:
                    receipt_status = STATUS_FAILED
                    transfer_amount = 0
            else:
                transfer_amount = 0

        case TransactionCode.CODE_ACCOUNT_CALL:
            if receipt_status == STATUS_SUCCESS:
                receipt_status, used_eval, nested_storage, collected_logs = handle_expression_account_call(
                    node=node,
                    block=block,
                    transaction=transaction,
                )
                current_evaluation_fee = int(used_eval)
                execution_fee += current_evaluation_fee
                tx_fee += current_evaluation_fee
                if receipt_status != STATUS_SUCCESS:
                    transfer_amount = 0
                else:
                    sender_account = block.accounts.get_account(
                        address=transaction.sender,
                        node=node,
                    )
                    storage_account = block.accounts.get_account(
                        address=STORAGE_ADDRESS,
                        node=node,
                    )
                    recipient_account = block.accounts.get_account(
                        address=transaction.recipient,
                        node=node,
                    )
            else:
                transfer_amount = 0

        case _:
            (recipient_account, is_recipient_new) = _get_or_create_recipient_account()
            transfer_amount = 0
            pass

    # Point 1: the handler failed. Its writes do not stay.
    if not nested and receipt_status != STATUS_SUCCESS:
        if sender_is_new:
            _reject_new_sender()
        _rollback()

    def _cash_due() -> int:
        """The cash the sender must hold at an early fee check.

        A claim's storage fee is financed at zero or paid by its amount; only
        its cash fees (the base fee and the data fee) are owed at this point.
        The final settlement checks the amount and the full bill.

        Args:
            None.

        Returns:
            The cash due at this check.
        """
        if claim_elects_fee:
            return tx_fee + current_data_fee
        return (
            tx_fee + transfer_amount + current_data_fee + current_storage_fee
        )

    # Bloom Filter — top-level only.
    # (account, elements) pairs for the involved accounts. The elements are
    # priced here and inserted after the final status is known.
    involved_batches: list[tuple[bytes, list[bytes]]] = []
    if not nested:
        bloom_inserts: list[bytes] = make_search_variants(
            tx_hash=transaction_hash,
            sender=transaction.sender,
            receiver=transaction.recipient,
        )

        block_offset = block.height % 1024
        # The snapshot does not hold the bloom tree. A new sender can still be
        # rejected below, so its elements go in after the final checks.
        if not sender_is_new:
            block.bloom_tree.insert(block_offset, bloom_inserts)

        bloom_storage_fee = calculate_storage_fee(block, 2 * len(bloom_inserts))
        current_storage_fee += bloom_storage_fee

        if receipt_status == STATUS_SUCCESS:
            excluded = (
                transaction.sender,
                transaction.recipient,
                STORAGE_ADDRESS,
                TREASURY_ADDRESS,
            )
            for account_address in sorted(block.accounts.involved):
                if account_address in excluded:
                    continue
                elements = make_involved_variants(transaction_hash, account_address)
                if account_address in block.involved_accounts:
                    # The block element is already in the leaf.
                    elements = elements[1:]
                involved_batches.append((account_address, elements))
                current_storage_fee += calculate_storage_fee(block, 2 * len(elements))
        if sender_account.balance < _cash_due():
            receipt_status = STATUS_FAILED

        operator_bloom_fee = pending_bloom_fee(block, transaction, receipt_status)
        current_storage_fee += operator_bloom_fee
        if sender_account.balance < _cash_due():
            receipt_status = STATUS_FAILED
    else:
        transaction.pending_bloom_keys.clear()
        transaction.pending_bloom_inserts.clear()

    # Transaction expr — top-level only. Nothing is registered for it: the
    # block record covers it, and the sender pays for its cells.
    if not nested:
        transaction_storage_fee = storage_walk_fee(
            node,
            block,
            transaction.expr(),
            exclude=(transaction.sender,),
        )
        if transaction_storage_fee is None:
            # The transaction's own tree references a cell it does not carry.
            # That is the sender's fault, so the transaction fails.
            receipt_status = STATUS_FAILED
        else:
            current_storage_fee += transaction_storage_fee
            if sender_account.balance < _cash_due():
                receipt_status = STATUS_FAILED

    # Logs — both top-level and nested (nested logs bubble to outer machine).
    logs_expr = NIL
    if collected_logs:
        logs_expr = exprs_to_linked_expr(collected_logs)
        logs_storage_fee = storage_walk_fee(node, block, logs_expr)
        if logs_storage_fee is None:
            raise TransactionDeferred("log cells are not resolvable")
        current_storage_fee += logs_storage_fee
        if not nested and sender_account.balance < _cash_due():
            receipt_status = STATUS_FAILED

    # New account: the sender pays for its cell before the balance is deducted.
    # (to_expr, not expr(): expr() caches, and the account changes later.)
    if is_recipient_new:
        new_account_fee = storage_walk_fee(node, block, recipient_account.to_expr())
        if new_account_fee is None:
            raise TransactionDeferred("new account cells are not resolvable")
        current_storage_fee += new_account_fee

    # New sender: it pays for its own cell, as for a new recipient.
    if sender_is_new:
        new_sender_fee = storage_walk_fee(node, block, sender_account.to_expr())
        if new_sender_fee is None:
            raise TransactionDeferred("new sender cells are not resolvable")
        current_storage_fee += new_sender_fee

    # Receipt — top-level only. Its own fee is part of its storage_fee, which
    # changes its size, so the fee is a fixed point.
    receipt = None
    if not nested:
        def _build_receipt(storage_fee: int) -> Receipt:
            """Build a receipt with the given storage fee.

            Args:
                storage_fee: The storage fee amount.

            Returns:
                The constructed Receipt.
            """
            # The execution fee is the auth run plus the code run. A sender
            # that cannot pay the full bill sees it clamped to what was taken;
            # the base fee is the rest.
            execution_fee_value = min(execution_fee, tx_fee)
            base_fee_value = tx_fee - execution_fee_value
            return Receipt(
                transaction_hash=transaction_hash,
                base_fee=base_fee_value,
                storage_fee=storage_fee,
                data_fee=current_data_fee,
                execution_fee=execution_fee_value,
                status=receipt_status,
                logs_hash=logs_expr.hash(),
                mint=minted if receipt_status == STATUS_SUCCESS else 0,
            )

        # The transaction and its logs are charged above; the receipt only
        # names them.
        named = (transaction_hash, logs_expr.hash())
        receipt = receipt_at_fixed_point(
            node, block, _build_receipt, current_storage_fee, named
        )
        if receipt is None:
            raise TransactionDeferred("receipt cells are not resolvable")
        current_storage_fee = receipt.storage_fee

        # Claim issuance: the claim items carry the payment mode, and the
        # transaction header carries the prepayment. The fee is split by
        # encoded weight once the receipt fixes C. The base fee is never part
        # of C; it is paid in cash like every transaction's base fee.
        if claim_elects_fee and receipt_status == STATUS_SUCCESS:
            claim_fee = receipt.storage_fee
            claim_rate = calculate_rate_fraction(block)
            if claim_rate is None and any(
                mode == 0 for mode, _weight in claim_items
            ):
                if not nested:
                    _rollback()
                raise TransactionDeferred("claim rate is not available")
            if transaction.amount != 0:
                receipt_status = STATUS_FAILED
                transfer_amount = 0
            elif not claim_items:
                receipt_status = STATUS_FAILED
                transfer_amount = 0
            else:
                shares = _claim_fee_shares(claim_fee, claim_items)
                if shares is None:
                    receipt_status = STATUS_FAILED
                    transfer_amount = 0
                else:
                    claim_cash_total = sum(
                        share
                        for (mode, _weight), share in zip(claim_items, shares)
                        if mode == 1
                    )
                    transfer_amount = 0
                    financed_total = claim_fee - claim_cash_total
                    if financed_total == 0 and prepay_blocks > 0:
                        receipt_status = STATUS_FAILED
                    elif financed_total > 0:
                        terms = _claim_bond_terms(
                            financed_total=financed_total,
                            rate=claim_rate,
                            prepay_blocks=prepay_blocks,
                            claim_fee=claim_fee,
                        )
                        if terms is None:
                            receipt_status = STATUS_FAILED
                        else:
                            claim_principal, claim_payment = terms
                            claim_pointer = int(block.height) + prepay_blocks
                            claim_financed = True

    # Final affordability check — top-level only. A sender that cannot pay
    # everything fails the transaction and still pays min(balance, fees).
    # See consensus/transaction/fees.py.
    settlement = None
    if not nested:
        if (
            receipt_status == STATUS_SUCCESS
            and sender_account.balance < (
                tx_fee
                + transfer_amount
                + current_data_fee
                + (claim_cash_total if claim_elects_fee else current_storage_fee)
            )
        ):
            receipt_status = STATUS_FAILED
        if sender_is_new and receipt_status != STATUS_SUCCESS:
            _reject_new_sender()
        # Point 2: a late check failed. The handler writes do not stay.
        if receipt_status != STATUS_SUCCESS and not rolled_back:
            _rollback()
        if claim_elects_fee and receipt_status == STATUS_SUCCESS:
            # Only the cash share is due. The financed share is a book entry:
            # the receipt keeps it for fee income and the statistics.
            settlement = settle_fees(
                sender_account.balance,
                tx_fee,
                current_data_fee,
                claim_cash_total,
                0,
            )
        else:
            settlement = settle_fees(
                sender_account.balance,
                tx_fee,
                current_data_fee,
                current_storage_fee,
                transfer_amount,
            )
        if not settlement.affordable:
            if sender_is_new:
                _reject_new_sender()
            receipt_status = STATUS_FAILED
            transfer_amount = 0
            claim_financed = False
            if not rolled_back:
                # The handler writes (a claim payout) do not stay.
                _rollback()
                settlement = settle_fees(
                    sender_account.balance,
                    tx_fee,
                    current_data_fee,
                    current_storage_fee,
                    transfer_amount,
                )
        if (
            receipt.status != receipt_status
            or settlement.transaction_fee != tx_fee
            or settlement.data_fee != current_data_fee
            or (
                not claim_elects_fee
                and settlement.storage_fee != current_storage_fee
            )
        ):
            # The receipt records the final status and the fees taken.
            tx_fee = settlement.transaction_fee
            current_data_fee = settlement.data_fee
            if not claim_elects_fee:
                current_storage_fee = settlement.storage_fee
            receipt = _build_receipt(current_storage_fee)

    # Operator bloom inserts and logs — top-level, with the final status.
    if not nested:
        if sender_is_new:
            block.bloom_tree.insert(block_offset, bloom_inserts)
        finalize_pending_bloom_inserts(node, block, transaction, receipt_status)
        if collected_logs:
            block.pending_exprs.append(logs_expr)

    # Involved accounts — insert only when the final status is success.
    if receipt_status == STATUS_SUCCESS:
        for account_address, elements in involved_batches:
            block.bloom_tree.insert(block.height % 1024, elements)
            block.involved_accounts.add(account_address)

    # Balance deductions.
    if nested:
        sender_account.balance -= transfer_amount
    else:
        sender_account.balance -= settlement.total
        storage_account.balance += settlement.storage_fee

    # Claim-cost issuance: a financed claim writes its CLAIM_COST bond
    # once the receipt is final. The bond is bookkeeping: the fee is already
    # booked in the receipt for fee income and the statistics, and no
    # cash moved for it.
    if not nested and claim_financed and receipt_status == STATUS_SUCCESS:
        treasury_account = block.accounts.get_account(
            address=TREASURY_ADDRESS, node=node
        )
        if treasury_account is None:
            treasury_account = create_account()
        # One estimator prices every insured bond: the same smoothed blend of
        # the claimant's own history and the global counters, applied to the
        # bond principal and rounded up. Earlier transactions of this block
        # may have written the record, so read the pending exprs first.
        lookup = _PendingNodes(node, block.pending_exprs)
        issuer_record = load_user_record(
            lookup, treasury_account.data, transaction.sender, contact=block.contact
        )
        premium = default_premium(
            principal=claim_principal,
            issued=issuer_record.issued if issuer_record is not None else 0,
            defaulted=issuer_record.defaulted if issuer_record is not None else 0,
            block=block,
        )
        bond = TreasuryBondRecord(
            issue_block=int(block.height),
            bond_type=BondType.CLAIM_COST,
            face_value=claim_principal,
            coupon=claim_payment,
            coupon_paid_until=claim_pointer,
            holder=TREASURY_ADDRESS,
            default_premium=premium if premium is not None else 0,
        )
        write_user_bond(
            node=node,
            treasury_account=treasury_account,
            issuer=transaction.sender,
            user_record=issuer_record,
            bond_transaction_id=transaction_hash,
            bond=bond,
            pending_exprs=block.pending_exprs,
            contact=block.contact,
        )
        block.accounts.set_account(TREASURY_ADDRESS, treasury_account)

    # Accounts write-back (cache).
    if not nested and counter_matched:
        sender_account.counter += 1
    if recipient_account is not None:
        block.accounts.set_account(transaction.recipient, recipient_account)
    block.accounts.set_account(transaction.sender, sender_account)
    if not nested:
        block.accounts.set_account(STORAGE_ADDRESS, storage_account)

    # Consensus recording — top-level only.
    if not nested:
        if block.transactions is None:
            block.transactions = []
        block.transactions.append(transaction)

        if block.receipts_trie is None:
            block.receipts_trie = RadixTree()
        put_in_radix_tree(block.receipts_trie, node, transaction_hash, receipt.expr())

        if block.receipts is None:
            block.receipts = []
        block.receipts.append(receipt)

    if not nested:
        block.accounts.stop_supply_tracking()

    storage_fee = current_storage_fee if nested else 0
    return receipt_status, current_evaluation_fee, storage_fee, collected_logs


def apply_transaction(
    node: Any,
    block: object,
    transaction_hash: bytes,
    *,
    auth_eval: int = 0,
) -> None:
    """Apply a transaction, collecting results on *block*.

    This is the top-level entry point used by block verification / production.

    Args:
        node: The node.
        block: The block to apply to.
        transaction_hash: The transaction hash.
        auth_eval: The eval units the auth gate metered for this transaction.

    Returns:
        None

    Raises:
        TransactionDeferred: The node could not read a cell the transaction
            names. The block is restored, no receipt is written, and the
            caller retries the transaction later.
    """
    # A verified block's transactions are asked from its provider.
    block_hash = block.expr_id
    scope = {} if not block_hash or block_hash == ZERO32 else {"block_hash": block_hash}
    transaction = get_transaction_from_storage(
        node, transaction_hash, contact=block.contact, **scope
    )
    _apply_with_restore(node, block, transaction, transaction_hash, auth_eval=auth_eval)


def apply_transaction_obj(
    node: Any, block: object, transaction: Any, *, auth_eval: int
) -> None:
    """Apply an already-decoded Transaction.

    This is the whole-message path without re-parsing or fetching from storage.

    Args:
        node: The node.
        block: The block to apply to.
        transaction: The transaction object.
        auth_eval: The eval units the auth gate metered for this transaction.
            The gate runs before apply, so the caller always has the number.

    Returns:
        None

    Raises:
        TransactionDeferred: The node could not read a cell the transaction
            names. The block is restored, no receipt is written, and the
            caller retries the transaction later.
    """
    _apply_with_restore(
        node, block, transaction, transaction.hash, auth_eval=auth_eval
    )


def _apply_with_restore(
    node: Any,
    block: object,
    transaction: Any,
    transaction_hash: bytes,
    *,
    auth_eval: int = 0,
) -> None:
    """Apply a transaction and restore the block when it is deferred.

    Args:
        node: The node.
        block: The block to apply to.
        transaction: The decoded transaction.
        transaction_hash: The transaction hash.
        auth_eval: The eval units the auth gate metered for this transaction.

    Raises:
        TransactionDeferred: The apply needs a cell this node cannot read.
    """
    snapshot = block.snapshot()
    try:
        _apply_tx_effects(
            node, block, transaction, transaction_hash, auth_eval=auth_eval
        )
    except TransactionDeferred:
        block.restore(snapshot)
        raise
