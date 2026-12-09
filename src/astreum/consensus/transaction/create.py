from __future__ import annotations

from typing import Optional, Union

from astreum.expression import Expr, NIL, bytes_, int_, link
from astreum.expression.refs import stored_ref_target
from astreum.consensus.transaction.auth import (
    auth_program_address,
    parse_credential_sender,
)
from astreum.consensus.transaction.code import TransactionCode
from astreum.consensus.transaction.model import Transaction
from astreum.consensus.transaction.treasury.record import BondType
from astreum.utils.config import DEFAULT_MAX_AUTH_KEY_BYTES

RECIPIENT_SIZE = 32
SIGNATURE_SIZE = 64
BOND_TRANSACTION_ID_SIZE = 32
PROGRAM_HASH_SIZE = 32
EXPR_LIST_ID_SIZE = 32


def create_transaction(
    *,
    chain_id: int,
    sender: bytes,
    counter: int,
    recipient: bytes,
    code: TransactionCode = TransactionCode.TRANSFER,
    amount: int = 0,
    cost_limit: int = 0,
    base_fee: int = 1,
    secret_key=None,
    bond_transaction_id: Optional[bytes] = None,
    bond_type: Union[int, BondType] = BondType.SECURED,
    counterparty: Optional[bytes] = None,
    new_withdrawal_window: Optional[int] = None,
    withdraw_signature: Optional[bytes] = None,
    withdraw_counter: Optional[int] = None,
    withdraw_amount: Optional[int] = None,
    payer: Optional[bytes] = None,
    channel_close_op: bool = False,
    expr_list_id: Optional[bytes] = None,
    program_hash: Optional[bytes] = None,
    auth_ref: Optional[Expr] = None,
    auth_key: Optional[bytes] = None,
    data: Expr = NIL,
    sender_node: Optional[Expr] = None,
) -> Transaction:
    _validate_params(
        code=code,
        amount=amount,
        recipient=recipient,
        bond_transaction_id=bond_transaction_id,
        bond_type=bond_type,
        counterparty=counterparty,
        withdraw_signature=withdraw_signature,
        withdraw_counter=withdraw_counter,
        withdraw_amount=withdraw_amount,
        payer=payer,
        expr_list_id=expr_list_id,
        program_hash=program_hash,
        auth_ref=auth_ref,
        auth_key=auth_key,
    )

    data = _build_data_expr(
        code=code,
        data=data,
        bond_transaction_id=bond_transaction_id,
        bond_type=bond_type,
        counterparty=counterparty,
        new_withdrawal_window=new_withdrawal_window,
        withdraw_signature=withdraw_signature,
        withdraw_counter=withdraw_counter,
        withdraw_amount=withdraw_amount,
        channel_close_op=channel_close_op,
        expr_list_id=expr_list_id,
        program_hash=program_hash,
        auth_ref=auth_ref,
        auth_key=auth_key,
    )

    tx = Transaction(
        chain_id=chain_id,
        amount=amount,
        code=code,
        counter=counter,
        cost_limit=cost_limit,
        base_fee=base_fee,
        data=data,
        recipient=recipient,
        sender=sender,
    )

    if sender_node is not None:
        credential = parse_credential_sender(sender_node)
        if credential is None:
            raise ValueError("sender_node is not a credential")
        auth_algo, auth_algo_block, credential_key = credential
        if auth_program_address(auth_algo, credential_key) != sender:
            raise ValueError("sender_node does not match the sender")
        tx.sender_node = sender_node
        tx.auth_algo = auth_algo
        tx.auth_algo_block = auth_algo_block
        tx.auth_key = credential_key

    if secret_key is not None:
        tx.sign(secret_key)

    return tx


def _validate_params(
    *,
    code: TransactionCode,
    amount: int,
    recipient: Optional[bytes] = None,
    bond_transaction_id: Optional[bytes] = None,
    bond_type: Union[int, BondType] = BondType.SECURED,
    counterparty: Optional[bytes] = None,
    withdraw_signature: Optional[bytes] = None,
    withdraw_counter: Optional[int] = None,
    withdraw_amount: Optional[int] = None,
    payer: Optional[bytes] = None,
    expr_list_id: Optional[bytes] = None,
    program_hash: Optional[bytes] = None,
    auth_ref: Optional[Expr] = None,
    auth_key: Optional[bytes] = None,
) -> None:
    match code:
        case TransactionCode.TRANSFER:
            if recipient is None:
                raise ValueError("TRANSFER requires recipient")

        case TransactionCode.CHANNEL_UPDATE:
            if recipient is None or len(recipient) != RECIPIENT_SIZE:
                raise ValueError("CHANNEL_UPDATE requires recipient (32 bytes)")
            if counterparty is None or len(counterparty) != RECIPIENT_SIZE:
                raise ValueError("CHANNEL_UPDATE requires counterparty (32 bytes)")
            if amount < 0:
                raise ValueError("CHANNEL_UPDATE amount must be >= 0")

        case TransactionCode.CHANNEL_WITHDRAW:
            if recipient is None or len(recipient) != RECIPIENT_SIZE:
                raise ValueError("CHANNEL_WITHDRAW requires recipient (32 bytes)")
            if counterparty is None or len(counterparty) != RECIPIENT_SIZE:
                raise ValueError("CHANNEL_WITHDRAW requires counterparty (32 bytes)")
            if withdraw_signature is None or len(withdraw_signature) != SIGNATURE_SIZE:
                raise ValueError("CHANNEL_WITHDRAW requires withdraw_signature (64 bytes)")
            if withdraw_counter is None or withdraw_counter < 0:
                raise ValueError("CHANNEL_WITHDRAW requires withdraw_counter >= 0")
            if withdraw_amount is None or withdraw_amount < 0:
                raise ValueError("CHANNEL_WITHDRAW requires withdraw_amount >= 0")
            if payer is None or len(payer) != RECIPIENT_SIZE:
                raise ValueError("CHANNEL_WITHDRAW requires payer (32 bytes)")

        case TransactionCode.CHANNEL_CLOSE:
            if recipient is None or len(recipient) != RECIPIENT_SIZE:
                raise ValueError("CHANNEL_CLOSE requires recipient (32 bytes)")
            if counterparty is None or len(counterparty) != RECIPIENT_SIZE:
                raise ValueError("CHANNEL_CLOSE requires counterparty (32 bytes)")

        case TransactionCode.TREASURY_DEPOSIT:
            if amount <= 0:
                raise ValueError("TREASURY_DEPOSIT requires amount > 0")

        case TransactionCode.TREASURY_ISSUE:
            if amount <= 0:
                raise ValueError("TREASURY_ISSUE requires amount > 0")

        case TransactionCode.TREASURY_COUPON:
            if amount <= 0:
                raise ValueError("TREASURY_COUPON requires amount > 0")
            if bond_transaction_id is None or len(bond_transaction_id) != BOND_TRANSACTION_ID_SIZE:
                raise ValueError("TREASURY_COUPON requires bond_transaction_id (32 bytes)")

        case TransactionCode.TREASURY_REDEEM:
            if amount <= 0:
                raise ValueError("TREASURY_REDEEM requires amount > 0")
            if bond_transaction_id is None or len(bond_transaction_id) != BOND_TRANSACTION_ID_SIZE:
                raise ValueError("TREASURY_REDEEM requires bond_transaction_id (32 bytes)")

        case TransactionCode.STORAGE_CREATE:
            if expr_list_id is None or len(expr_list_id) != EXPR_LIST_ID_SIZE:
                raise ValueError("STORAGE_CREATE requires expr_list_id (32 bytes)")

        case TransactionCode.CODE_ACCOUNT_CREATE:
            if auth_ref is None:
                if program_hash is None or len(program_hash) != PROGRAM_HASH_SIZE:
                    raise ValueError(
                        "CODE_ACCOUNT_CREATE requires program_hash (32 bytes)"
                    )
                if auth_key is not None:
                    raise ValueError(
                        "CODE_ACCOUNT_CREATE without auth_ref must not set auth_key"
                    )
            else:
                if stored_ref_target(auth_ref) is None:
                    raise ValueError(
                        "CODE_ACCOUNT_CREATE requires auth_ref "
                        "(auth_algo_block auth_algo ref)"
                    )
                if not isinstance(auth_key, (bytes, bytearray)) or not auth_key:
                    raise ValueError("CODE_ACCOUNT_CREATE requires auth_key bytes")
                if len(auth_key) > DEFAULT_MAX_AUTH_KEY_BYTES:
                    raise ValueError(
                        "CODE_ACCOUNT_CREATE auth_key is longer than "
                        f"{DEFAULT_MAX_AUTH_KEY_BYTES} bytes"
                    )
                if (
                    program_hash is not None
                    and len(program_hash) != PROGRAM_HASH_SIZE
                ):
                    raise ValueError(
                        "CODE_ACCOUNT_CREATE program_hash must be 32 bytes"
                    )

        case TransactionCode.CODE_ACCOUNT_CALL:
            if recipient is None:
                raise ValueError("CODE_ACCOUNT_CALL requires recipient")


def _build_data_expr(
    *,
    code: TransactionCode,
    data: Expr,
    bond_transaction_id: Optional[bytes] = None,
    bond_type: Union[int, BondType] = BondType.SECURED,
    counterparty: Optional[bytes] = None,
    new_withdrawal_window: Optional[int] = None,
    withdraw_signature: Optional[bytes] = None,
    withdraw_counter: Optional[int] = None,
    withdraw_amount: Optional[int] = None,
    channel_close_op: bool = False,
    expr_list_id: Optional[bytes] = None,
    program_hash: Optional[bytes] = None,
    auth_ref: Optional[Expr] = None,
    auth_key: Optional[bytes] = None,
) -> Expr:
    match code:
        case TransactionCode.CHANNEL_UPDATE:
            result = link(bytes_(counterparty), NIL)  # type: ignore[arg-type]
            if new_withdrawal_window is not None:
                result = link(int_(new_withdrawal_window), result)
            return result

        case TransactionCode.CHANNEL_WITHDRAW:
            return link(
                int_(withdraw_counter),  # type: ignore[arg-type]
                link(
                    int_(withdraw_amount),  # type: ignore[arg-type]
                    link(bytes_(withdraw_signature), NIL),  # type: ignore[arg-type]
                ),
            )

        case TransactionCode.CHANNEL_CLOSE:
            return link(bytes_(counterparty), NIL)  # type: ignore[arg-type]

        case TransactionCode.TREASURY_ISSUE:
            return link(int_(BondType(bond_type)), NIL)

        case TransactionCode.TREASURY_COUPON | TransactionCode.TREASURY_REDEEM:
            return link(bytes_(bond_transaction_id), NIL)

        case TransactionCode.STORAGE_CREATE:
            return link(Expr("link", head_hash=expr_list_id), NIL)

        case TransactionCode.CODE_ACCOUNT_CREATE:
            code_ref = (
                NIL if program_hash is None else Expr("link", head_hash=program_hash)
            )
            if auth_ref is None:
                return link(code_ref, NIL)
            return link(auth_ref, link(bytes_(auth_key), link(code_ref, NIL)))

        case TransactionCode.STORAGE_PAYMENT | TransactionCode.CODE_ACCOUNT_CALL:
            return data

    return data
