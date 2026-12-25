# lib

Python library to interact with the Astreum blockchain and its virtual machine.

[View on PyPI](https://pypi.org/project/astreum/)

## Content

- [Configuration](#configuration)
- [Validation Overview](#validation-overview)
- [Transaction Overview](#transaction-overview)
- [Treasury Overview](#treasury-overview)
- [Query API](#query-api)
- [Language Syntax](#language-syntax)
- [Machine Overview](#machine-overview)
- [Operators](#operators)
- [Actor Model](#actor-model)
- [Quickstart Example](#quickstart-example)
- [Console Mode](#console-mode)
- [Logging](#logging)
- [Testing](#testing)

## Configuration

When initializing an `astreum.Node`, pass a dictionary with any of the options below. Only the parameters you want to override need to be present – everything else falls back to its default.

After startup, `node.config` is an `astreum.NodeConfig` object. Each option below is an attribute with the same name, for example `node.config.port` and `node.config.chain_id`. The values are checked when the node starts. `NodeConfig()` holds the default of every option.

### Core Configuration

| Parameter                        | Type       | Default        | Description                                                                                                                                                                            |
| -------------------------------- | ---------- | -------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `chain`                          | string     | `"test"`       | Chain name (`"main"` or `"test"`). If `chain_id` is omitted, `main` maps to `1`; all other values default to test (`0`).                                                           |
| `chain_id`                       | int        | `0`            | Chain identifier used for validation (0 = test, 1 = main). If `chain` is omitted, `chain` is derived from this value (`1` => `main`, otherwise `test`).                             |
| `hot_storage_limit`              | int        | `1073741824`   | Maximum bytes kept in the hot cache before new atoms are skipped (1 GiB).                                                                                                            |
| `cold_storage_limit`             | int        | `10737418240`  | Cold storage size (10 GiB by default) tracked and logged for reporting; enforcement is not implemented (see research backlog).                                                        |
| `cold_storage_path`              | string     | `None`         | Directory where persisted atoms live; Astreum creates it on startup and skips cold storage when unset.                                                                               |
| `cold_storage_scale`             | string     | `"MB"`         | Base unit for cold storage roll-up thresholds (`KB`, `MB`, or `GB`). This sets the derived `cold_storage_base_size` used for `level_0` collation and higher-level merges; `level_0` also collates when its file count exceeds `cold_storage_max_level_0_files`. |
| `cold_storage_max_level_0_files` | int        | `2500`         | Maximum un-collated `level_0` `.bin` files per table before collation is triggered, alongside the byte threshold; minimum `1`. Bounds the files processed per collation event, not total blocked time. |
| `atom_fetch_interval`            | float      | `0.25`         | Poll interval (seconds) while waiting for missing atoms in `get_atom_list_from_storage`; `0` disables waiting.                                                                       |
| `atom_fetch_retries`             | int        | `8`            | Number of poll attempts for missing atoms; max wait is roughly `interval * retries`, `0` disables waiting.                                                                           |
| `verify_blockchain_interval`     | float      | `10.0`         | Delay (seconds) between consensus verification worker iterations. Defaults to `peer_timeout_interval` when not explicitly set.                                                        |
| `verification_max_stale_seconds` | int        | `10`           | Ignore otherwise-valid candidate heads whose block timestamp is older than this many seconds when selecting the latest verified chain head.                                           |
| `verification_max_future_skew`   | int        | `2`            | Ignore candidate heads whose block timestamp is more than this many seconds in the future when selecting the latest verified chain head.                                              |
| `latest_block_hash`              | hex string | `None`         | Optional 32-byte block-hash override used to preload the node's starting `latest_block_hash` from config.                                                                            |
| `verified_up_to`                 | hex string | `None`         | Optional 32-byte hash override used to preload the verification anchor (`node.verified_up_to`) from config.                                                                          |
| `sent_transactions_path`         | string     | `None`         | Off by default. When set, `send_transaction` appends one UTF-8 CSV line for each successful send (`\n` line ends). Header: `tx_hash,sender,recipient,code,sent_height,sent_time`. Hashes and keys are lowercase hex without `0x`; `code` is the integer transaction code; `sent_height` is the latest block height when the send started; `sent_time` is Unix seconds. The parent folder is created on the first write. A write error logs a warning and never makes the send fail. |
| `logging_enabled`               | bool       | `True`         | When **False**, disable logger setup entirely, including file creation and the background logging listener thread.                                                                   |
| `logging_retention_days`         | int        | `7`            | Number of days to keep rotated log files (daily gzip).                                                                                                                                |
| `log_level`                      | string     | `"INFO"`       | Lowest level written to `node.csv`: `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`. A level number such as `10` is also accepted. `NOTSET` is rejected.                             |
| `verbose`                        | bool       | `False`        | When **True**, also mirror JSON logs to stdout with a human-readable format. Console output stops at `INFO` even when `log_level` is `DEBUG`.                                         |

### Communication

| Parameter                     | Type        | Default                       | Description                                                                                                                                          |
| ----------------------------- | ----------- | ----------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------- |
| `relay_secret_key`            | hex string  | Auto-generated                | X25519 private key used for the relay route; a new keypair is created when this field is omitted.                                                   |
| `relay_payment_secret_key`    | hex string  | `None`                        | Optional Ed25519 private key used for relay/storage payment channels; when set, the node can advertise a relay payment public key for paid objects. |
| `validation_secret_key`       | hex string  | `None`                        | Optional Ed25519 key that lets the node join the validation route; leave blank to opt out of validation.                                            |
| `use_ipv6`                    | bool        | `False`                       | Bind the incoming/outgoing sockets on IPv6 (the OS still listens on IPv4 if a peer speaks both).                                                   |
| `port`                        | int         | `52780`                       | UDP port the relay binds to; pass `0` or omit to let the OS pick an ephemeral port.                                                                 |
| `default_seed`                | string      | `"bootstrap.astreum.org:52780"` | Default address to ping before joining; set to `None` to disable the built-in default.                                                            |
| `additional_seeds`            | list\[str\] | `[]`                          | Extra addresses appended to the bootstrap list; each must look like `host:port` or `[ipv6]:port`.                                                   |
| `peer_timeout`                | int         | `900`                         | Evict peers that have not been seen within this many seconds (15 minutes).                                                                          |
| `peer_timeout_interval`       | int         | `10`                          | How often (seconds) the peer manager checks for stale peers.                                                                                        |
| `bootstrap_retry_interval`    | int         | `30`                          | How often (seconds) to retry bootstrapping when the peer list is empty.                                                                             |
| `storage_index_interval`      | int         | `600`                         | Seconds between held-record announce passes. Each pass sends the records table to the network, skipping records this node already indexes and records not committed in the latest block. |
| `storage_index_reply_timeout` | float       | `5.0`                         | Seconds to wait for an index reply before resending the same cursor to the same peer.                                                               |
| `storage_index_reply_attempts` | int        | `3`                           | Sends per cursor per peer before the sweep gives up on that peer; minimum `1`.                                                                      |
| `storage_put_retry_limit`     | int         | `3`                           | Requeues of a `STORAGE_PUT` entry whose admission check raised; `0` drops it at once.                                                               |
| `storage_request_minimum_price` | int       | `1`                           | Floor price for storage/object requests; the dynamic storage request price never drops below this value.                                            |
| `storage_request_price_interval` | float    | `5.0`                         | How often (seconds) the storage thread recomputes request pricing from inbound queue pressure.                                                      |
| `storage_claim_band`          | int         | `1000`                        | Entries examined per lock hold during the claim worker's record scan; minimum `1`.                                                                    |
| `storage_found_max_bytes`     | int         | `1232`                        | Largest `STORAGE_FOUND` datagram. Every page stays inside one unfragmented IPv4/IPv6 datagram, so a path that drops IP fragments still receives the reply.   |
| `storage_found_max_pages`     | int         | `64`                          | Most pages one `STORAGE_FOUND` reply may span. A reply that needs more pages is not sent.                                                           |
| `fair_use_limit`              | int         | `1048576`                     | Bytes a peer may receive via shared object uploads before fair-use ratio enforcement begins (1 MiB by default).                                     |
| `fair_use_ratio`              | float       | `0.5`                         | Minimum `download/upload` ratio a peer must maintain after `fair_use_limit` is exceeded; set `0` to disable the fair-use gate.                     |
| `incoming_queue_size_limit`   | int         | `67108864`                    | Soft cap (bytes) for inbound queue usage tracked by `enqueue_incoming`; set to `0` to disable.                                                      |
| `incoming_queue_timeout`      | float       | `1.0`                         | When > 0, `enqueue_incoming` waits up to this many seconds for space before dropping the payload.                                                   |
| `message_timestamp_window`    | int         | `60`                          | Drop incoming messages whose envelope timestamp differs from local time by more than this many seconds (anti-replay); set `0` to disable the check. |

Advertisements: `node.atom_advertisments` holds `(atom_id, payload_type, expires_at)` tuples. Use `node.add_atom_advertisement` or `node.add_atom_advertisements` to enqueue entries (`expires_at=None` keeps them indefinite). Validators automatically advertise block, transaction (main and detail lists), receipt, and account trie lists for 15 minutes by default.

> **Note**
> The peer‑to‑peer *route* used for object discovery is always enabled.
> If `validation_secret_key` is provided the node automatically joins the validation route too.

### Usage

```python
from astreum.node import Node

config = {
    "relay_secret_key": "ab…cd",             # optional – hex encoded
    "validation_secret_key": "12…34",        # optional – validator
    "hot_storage_limit": 1073741824,         # cap hot cache at 1 GiB
    "cold_storage_limit": 10737418240,       # cap cold storage at 10 GiB
    "cold_storage_path": "./data/node1",
    "port": 52780,
    "use_ipv6": False,
    "default_seed": None,
    "additional_seeds": [
        "127.0.0.1:7374"
    ]
}

node = Node(config)
# … your code …
```

## Validation Overview

To start creating blocks, call `validate_blockchain(node, validation_secret_key)`. Validation connects the node, prepares validator state, initializes fork tracking, runs consensus verification when no `default_seed` is configured as a trusted head provider, and starts the consensus validation worker.

```python
from astreum.consensus.validation.node import validate_blockchain
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

validation_secret_key = Ed25519PrivateKey.generate()

validate_blockchain(node, validation_secret_key)
```

The validation worker only creates blocks when this node is the scheduled validator for the current head. It applies queued transactions when available, can create empty blocks when the queue is empty, stores the new block atoms locally, advertises them to peers, and updates `node.latest_block_hash` / `node.latest_block`.

## Transaction Overview

Use `send_transaction(...)` to atomize, store, advertise, and forward an already-signed transaction to available validators.

```python
from astreum.consensus.transaction import (
    create_transaction,
    send_transaction,
)

tx = create_transaction(
    chain_id=node.config.chain_id,
    amount=100,
    counter=sender_account.counter + 1,
    recipient=recipient_public_key,
    sender=sender_public_key,
)
tx.sign(sender_key)
tx_hash = send_transaction(node, tx)
print(tx_hash.hex())
```

The node must already be connected and have a `latest_block`; otherwise the function raises `RuntimeError`. It writes the transaction's atoms to local storage, advertises them on the P2P network, and sends the transaction hash to peers on the validation route.


## Treasury Overview

The treasury account (`TREASURY_ADDRESS`) tracks per-participant state in a `TreasuryUserRecord`, keyed by address inside the treasury account's own data trie: staked `balance`, a `bonds_root_hash` trie of secured and unsecured bonds, `total_coupons_paid`, and two unsecured-lending counters — `issued` and `defaulted` (see below).

A bond is perpetual: it has no term, no maturity and no final lump sum. `TreasuryBondRecord` has eight fields: `issue_block`, `bond_type`, `face_value` (the par value `L` the bond is written for: the secured handler disburses it, an unsecured face value is minted, and a claim-cost face value is the financed storage fee — no discount applies), `coupon` (the fixed payment per block), `coupon_paid_until` (the last block whose coupon is settled; `0` once redeemed), `default_premium` (the per-block insurance premium collected with the coupon), `defaulted_blocks` (blocks that defaulted), and `holder` (the treasury at issue, the buyer after a purchase).

The coupon never repays the face value: a perpetual bond pays interest forever. The whole payment is the coupon.

### Issuing (`TREASURY_ISSUE`)

`transaction.amount` is the face value `L`. An issue locks the coupon at the discount rate of its issue block, `r = calculate_rate_fraction(block)`:

```
coupon = ceil(L * r)
```

The discount rate is `r = weighted_fees / weighted_balance`, read from the previous block's statistics. It is zero when the previous block has no statistics or the weighted balance is zero, so no issue is priced until the first fee is paid.

The new bond records `coupon_paid_until = current_height`. A **secured** issue (`bond_type=SECURED`) posts the issuer's staked balance as collateral: the handler requires `balance - sum of open secured face value >= L`, and the treasury must hold `L`, which is paid to the issuer. An **unsecured** issue (`bond_type=UNSECURED`) is **uncapped**: it needs no collateral and no guarantor. The treasury **mints** the face value, so `L` is credited to the issuer and the treasury is not debited; the chain's total balance grows by `L`.

```python
tx = create_transaction(
    chain_id=node.config.chain_id,
    counter=sender_account.counter + 1,
    sender=sender_public_key,
    recipient=TREASURY_ADDRESS,
    code=TransactionCode.TREASURY_ISSUE,
    amount=1_000,                         # face value L
    bond_type=BondType.UNSECURED,
)
tx.sign(sender_key)
```

The **per-block insurance premium** is the whole cost of an unsecured bond. It is derived entirely from network history — no fixed rate is set by either party:

```
default_premium = ceil(face_value * (issuer.defaulted * gc + gd) / (issuer.issued * gc + gl))
```

where `gc`/`gd`/`gl` are the block's running `total_bond_count`/`total_defaulted`/`total_issued` totals. A first-ever unsecured bond on the network (`gc == 0`) pays a zero premium. The premium is recorded on the bond and collected with the coupon at payment and netting; it is never deducted from the face value at issue. **Premiums are treasury income, like fees**: the treasury account's balance receives them. There is no insurance fund and no premium ledger. A premium at or above the face value fails the issue.

A **claim-cost** bond (`CLAIM_COST`) is insured too. Its premium is the same estimator applied to the financed storage fee `C`: `default_premium = ceil(C * (issuer.defaulted * gc + gd) / (issuer.issued * gc + gl))`.

### `TREASURY_COUPON`

A coupon payment references the bond with `bond_transaction_id` and must be a positive whole multiple of `coupon`. Each `coupon` buys one block:

```
blocks_paid = transaction.amount // coupon
coupon_paid_until += blocks_paid
```

The pointer can pass `current_height`, so an issuer can prepay any whole number of blocks to avoid lateness. The whole payment is the coupon: it is credited to the treasury (or to `bond.holder` after a purchase) and added to the issuer's `total_coupons_paid`. A secured bond's overdue blocks stay charged and are collected at redemption. An unsecured bond's overdue blocks default instead: the handler advances the pointer to `current_height`, adds the overdue count to `defaulted_blocks`, and adds `overdue_blocks * coupon` to the issuer's `defaulted` and the block's `total_defaulted` (both permanent).

### `TREASURY_REDEEM`

A redemption references the bond with `bond_transaction_id`, requires `transaction.amount` to cover the cost, refunds the excess to the sender, and sets `coupon_paid_until = 0`. The issuer must send it: the handler reads the bond from the sender's own record.

Every type is priced at the present value of the remaining coupon stream, at the discount rate of the redeeming block:

```
price = ceil(coupon / r)     # r = calculate_rate_fraction(block)
```

- **Secured:** `total_cost = price + max(0, current_height - coupon_paid_until) * coupon`. The catch-up is the accrued coupons; it is added to `total_coupons_paid`.
- **Unsecured:** `total_cost = price`. The overdue blocks default, and are not collected: the overdue count is added to `defaulted_blocks`, and `overdue_blocks * coupon` is added to the issuer's `defaulted` and the block's `total_defaulted`.
- **Claim-cost:** `total_cost = price`. Nothing remains owed, so no arrears default.

The whole cost goes to the bond's holder.

### `TREASURY_BUY`

A purchase references the bond with `bond_transaction_id`, requires `bond.holder != sender`, and prices the coupon stream at the discount rate of the buying block, by the same formula as a redemption.

The buyer pays `price`; the excess of `transaction.amount` over `price` stays with the buyer. The price goes to the current `bond.holder` (or to the treasury), and `bond.holder` becomes the sender.

The path serves two cases. A third party **purchases** the bond from its holder. The issuer may also buy its own bond back — a **buyback** — which pairs the same price with ownership by the issuer.

### `TREASURY_CLAIM`

A claim references the bond with `bond_transaction_id` and pays its overdue blocks:

```
payout = max(0, current_height - coupon_paid_until) * coupon
```

- **Secured:** only the non-treasury holder may claim. The treasury pays `payout` to the holder, and a claim writes nothing off: secured arrears are coupons, not a default.
- **Insured (`UNSECURED` or `CLAIM_COST`):** initiation is permissionless — any sender may claim and pays the claim's own fees. The defaulted coupon is **minted** to the bond's holder, so the treasury is not debited and the chain's total balance grows by `payout`; a treasury-owned bond pays the treasury. The payout is the default event: the overdue count is added to `defaulted_blocks`, and `payout` is added to the issuer's `defaulted` and the block's `total_defaulted`. No premium is collected by the claim.

Both paths set `coupon_paid_until = current_height`. A claim with no arrears fails, and a redeemed bond fails.


## Query API

Query functions let you fetch blocks and search transactions by height or search key from the chain tip.

```python
from astreum import get_block, find_transactions, get_receipt
from astreum.crypto.bloom_search import make_search_variants, make_involved_variants
```

### `get_block(node, *, height)`

Fetch a single block by its chain height. Returns the `Block` object or `None` if the block hasn't been mined yet or isn't reachable.

| Parameter | Type | Description |
|-----------|------|-------------|
| `node` | `Node` | An initialised, connected Astreum node. |
| `height` | `int` | The target block height. Must be ≤ the node's latest block. |

```python
block = get_block(node, height=100_000)
if block:
    print(f"block hash: {block.expr_id.hex()[:16]}...")
    print(f"tx count:   {len(block.transactions) if block.transactions else 0}")
```

Internally walks the `previous_block` chain to the target era, then binary-descents the bloom tree by offset — approximately 11 storage fetches (O(log N)) plus the chain walk.

### `find_transactions(node, keys, *, start_height=None, end_height=0, limit=1)`

Search for transactions that match one or more search keys. Returns a generator that yields `(tx, matched_keys)` tuples, newest first. `matched_keys` is the subset of `keys` that the transaction matched. `matched_keys` lists the matched keys that were still under their per-key limit; a key already at its limit is not reported again.

Build the keys with `make_search_variants` or `make_involved_variants`. Both functions return 160-byte keys:

- `make_search_variants(tx_hash, sender, receiver)` returns the base keys for a transaction hash, a sender, or a receiver.
- `make_involved_variants(tx_hash, account)` returns the keys for a transaction that `account` was involved in.

Pass a field that must match anything as 32 zero bytes (`ZERO32`). A transaction that matches several keys is yielded once, and `matched_keys` lists every key that matched. `limit` applies to each key separately.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `node` | `Node` | — | An initialised, connected Astreum node. |
| `keys` | `list[bytes]` | — | Candidate 160-byte search keys from `make_search_variants` or `make_involved_variants`. |
| `start_height` | `int` | `None` | Search backward from this height. `None` starts at the node's latest block. If the height is not reachable, nothing is yielded. |
| `end_height` | `int` | `0` | Stop when the block height drops below this value. `0` searches the whole chain. |
| `limit` | `int` | `1` | Maximum results per key; pass `0` for no limit. |

```python
from astreum.expression import ZERO32

# Find up to 10 transactions from a specific sender
keys = make_search_variants(ZERO32, addr, ZERO32)
for tx, matched_keys in find_transactions(node, keys, limit=10):
    print(f"{tx.hash.hex()}: {len(matched_keys)} key(s) matched")

# Find transactions in a specific height range
keys = make_search_variants(ZERO32, ZERO32, addr)
for tx, matched_keys in find_transactions(
    node,
    keys,
    start_height=50_000,
    end_height=40_000,
    limit=5,
):
    ...

# Find transactions that an account was involved in
keys = make_involved_variants(ZERO32, account)[:1]  # ZERO32 tx-hash makes both variants identical
for tx, matched_keys in find_transactions(node, keys, limit=0):
    ...
```

Each yielded `Transaction` has its `block_hash` field set to the expr hash of the block that included it, so you can locate the containing block.

Internally uses the bloom tree index to skip eras that can't contain a match, then walks individual blocks inside candidate eras.

### `get_receipt(node, block_hash, tx_hash)`

Fetch the receipt of a transaction in a block. Returns the `Receipt`, or `None` when the receipt is not available now: the block has no receipts, the transaction is not in the receipts trie of the block, or a trie node could not be fetched. `None` does not tell whether the receipt will ever exist, so try again later.

Raises `ValueError` when the block cannot be loaded, when a receipt is malformed, or when a receipt cell could not be fetched. A fetch failure is temporary, as in the `None` case.

| Parameter | Type | Description |
|-----------|------|-------------|
| `node` | `Node` | An initialised, connected Astreum node. |
| `block_hash` | `bytes` | Hash of the block that holds the transaction. |
| `tx_hash` | `bytes` | Hash of the transaction. |

A `Receipt` has these fields:

| Field | Description |
|-------|-------------|
| `transaction_hash` | Hash of the transaction. |
| `status` | Result status of the transaction. |
| `base_fee` | Base fee charged: the sender's bid, capped by what the balance paid. |
| `data_fee` | Data fee charged. |
| `storage_fee` | Storage fee charged. |
| `execution_fee` | Execution fee charged. |
| `total_fee` | Property. The sum of `base_fee`, `execution_fee`, `data_fee`, and `storage_fee`. |
| `logs_hash` | Hash of the transaction logs. |
| `mint` | New coin the transaction gave its sender: the sum of the valid storage claim payouts. It is `0` for failed transactions and for transactions that are not claims. |

```python
# Find a transaction, then read its receipt from the block that included it
keys = [tx_hash + b"\x00" * 128]
txs = list(find_transactions(node, keys, limit=1))
if txs:
    receipt = get_receipt(node, txs[0][0].block_hash, tx_hash)
    if receipt is None:
        ...  # not available now, try again later
    else:
        print(f"status: {receipt.status}, mint: {receipt.mint}")
```


## Language Syntax

Astreum Language is a homoiconic, stack-based concatenative language with runtime reflection and actor support. It has a functional programming style, but also supports state and effects; `deterministic` mode disables runtime effects and loading, making it suitable for on-chain evaluation. Its type system is open and nominally tagged, with tags structurally embedded in every value's canonical form.

Astreum uses S-expressions with prefix notation. Expressions are either atoms or parenthesised lists. Lists are right-linked `link` pairs — `(a b c)` parses as `link(a, link(b, c))`.

### Tokens

| Token | Meaning |
|-------|---------|
| `(` `)` | Delimit a list expression. |
| `'` | Quote token — when alone, parses as the symbol `'`. Inside a list it's a regular symbol. |
| `123` `-5` | Integer literals. Parsed as `int`. |
| `3.14` `-2.5` | Float literals. Parsed as `float`. |
| `"hello world"` | String literals. Everything between double quotes is one token (spaces, parens preserved). Parsed as `str`. |
| `0x1f` `0Xab` | Hex bytes. Raw hex digits, no two's complement. Parsed as `bytes`. |
| `#<64hex>` | Hash pointer — exactly 64 hex chars prefixed by `#`. References an expression by content hash. Parsed as a bare link (`head_hash` set, no `head`/`tail`). |
| `add` `def` | Everything else is a symbol. Parsed as `symbol`. |
| `;` | Line comment — skips to end of line. |
| `;;` | Expression skip — skips the next complete expression (including nested lists). |

### Type System

Every value is an `Expr` with a `base` slot (`"link"`, `"symbol"`, or `"bytes"`) and a `value` slot that holds the inline payload for scalar types (int, str, floats) or `None` for pair links (payload in `head`/`tail`). The `_tag`, `_value`, `_head`, and `_tail` properties expose the same read interface as before for backward compatibility. The type tag is the terminal symbol of the value's canonical linked form — the type is structurally embedded in the value itself. Types fall into three tiers:

- **Open** — any symbol passed to `init` introduces a new type at runtime; no declaration or registry required.
- **Dynamic** — tags are runtime symbols, introspected via `type` and dispatched by tag equality; no static checking.
- **Nominal** — type identity is tag-symbol equality, not structural shape.
- **Structurally embedded** — the tag is the terminal of the value's canonical linked form (`link(args…, symbol("tag"))`), making the type part of its content-addressed encoding.

#### Base types

The three terminal types with direct wire encoding. All other types decompose into these for hashing and serialization.

| Type | Wire tag | Description |
|------|----------|-------------|
| `link` | `0x00` | A pair `(head, tail)`. `link(None, None)` is NIL. |
| `symbol` | `0x01` | A named identifier. |
| `bytes` | `0x02` | Raw byte data. |

#### Builtin types

All eleven natively supported types. Includes the three base types (italicised) plus eight composed types that serialize as `link(bytes(payload), symbol(tag))`:

| Type | Tag | Encoding | Notes |
|------|-----|----------|-------|
| `int` | `"int"` | Variable-length signed LE | Composed |
| `e4m3` | `"e4m3"` | 1-byte (4-bit exp, 3-bit mantissa) | Composed |
| `e5m2` | `"e5m2"` | 1-byte (5-bit exp, 2-bit mantissa) | Composed |
| `fp16` | `"fp16"` | 2-byte IEEE 754 LE | Composed, half precision |
| `bf16` | `"bf16"` | 2-byte brain float | Composed |
| `fp32` | `"fp32"` | 4-byte IEEE 754 LE | Composed, single precision |
| `fp64` | `"fp64"` | 8-byte IEEE 754 LE | Composed, double precision (default literal) |
| `str` | `"str"` | UTF-8 | Composed |
| `symbol` | `"symbol"` | UTF-8 (wire 0x01) | *Base* |
| `bytes` | `"bytes"` | Raw (wire 0x02) | *Base* |
| `link` | `"link"` | — (wire 0x00) | *Base* |

#### Float arithmetic

Arithmetic on floats stays at the **same precision** — no automatic widening.
Finite overflow raises an error (NIL for bare ops, `("msg" . err)` for `?`
variants). Users explicitly cast to a wider type when computation requires
more headroom. Inf and NaN are valid values and round-trip through encoding.

#### User types

Any other tag string. User types are entirely open — passing any symbol to `init` creates a new type on the spot; no declaration, registry, or schema is required. Constructed via `init` and introspected via `type`:

```
(3 5 link 'point init)   → Expr("link", head=link(3, 5), tail=symbol("point"))
(point_val type)          → Symbol("point")
```

#### Type-name-as-constructor

Built-in type names (`int`, `bytes`, `e4m3`, `e5m2`, `fp16`, `bf16`, `fp32`, `fp64`, `str`, `symbol`, `link`) are polymorphic coercion operators. User types follow the same pattern — the type name is bound as a function that calls `init` with its quoted tag:

```
'( (x y link 'point init) (x y) closure) 'point def
'( (expr) expr head closure) 'point.x def
'( (expr) expr tail head closure) 'point.y def
```

`(3 5 point apply)` constructs a point. The explicit `apply` is required because function values are tagged link pairs. `init` is idempotent (re-tagging a value that already bears the target tag is a no-op). `type` returns the tag as a Symbol, following the tag-last canonical form — the type symbol is the terminal of the link chain.

### Environment

`Env(data={}, parent=None)` is a lexically-scoped binding store with parent-chain lookup. `env.get(key)` walks up parent environments. `env.put(key, value)` writes to the local environment only. Parent environments are structurally immutable — they are created once and never mutated, making them safe to share by reference for closures and continuations.

### Module Assembly

`assemble_env(node, script, target)` resolves a target definition from a
`.aex` source file, recursively resolving imports and tree-shaking only the
transitively referenced definitions into an ``Env``.

```python
from astreum.machine import assemble_env

env = assemble_env(
    node=None,
    script="calc.aex",
    target="calc_sum",
)
```

Dotted targets resolve across module boundaries — ``"math.calc_sum"`` finds the
``calc_sum`` definition inside the ``math`` import.  Pass a connected ``Node``
when modules reference HTTP-imported definitions (network fetch is triggered
during resolution).

## Machine Overview

The machine evaluates an expression tree against an environment, producing a result stack.

```python
from astreum.machine.main import Machine
from astreum.machine import Env, Expr, tokenize, parse
from astreum.node import Node

node = Node()
machine = Machine(node)

# Parse source text and evaluate (env is optional — run() creates a fresh one by default)
tokens = tokenize("(1 2 +)")
expr, _ = parse(tokens)

result = machine.run(expr)
# result = 3
```

`machine.run(expr, env=None)` walks the expression tree and returns the top value of the result stack (or NIL if the stack is empty). Each `run()` call without an explicit env creates a fresh top-level `Env()`, so `def` bindings from one call do not persist across subsequent calls. Pass an explicit env to share bindings. Symbols that match operators pop arguments and push results.

The `Machine` constructor accepts a `mode` parameter (`"dynamic"` or `"deterministic"`, default `"dynamic"`). In deterministic mode the operators `spawn`, `send`, `receive`, `ref`, `load`, `print`, `println`, and the terminal operators `terminal.size`, `terminal.clear`, `terminal.write`, and `terminal.style` push NIL instead of executing — this ensures reproducible evaluation for contexts such as block validation. Pure operators like `closure`, `apply`, and `eval` work normally.

### Console stream

By default `print` and `println` write to the current `sys.stdout` at write time.
Pass an optional `console_stream` keyword to `Machine`, or assign
`machine.console_stream` later, to route program console output elsewhere. A
stream is any text object with callable `write(str)` and `flush()` methods, such
as `io.StringIO`, an open text file, a host-owned capture/TUI stream, a discard
stream, or `sys.stdout`.

```python
import io
from astreum.machine.main import Machine

machine = Machine(node=None)                    # console_stream is None -> current sys.stdout
machine.console_stream = io.StringIO()          # capture console output
machine.console_stream = open("out.txt", "w")   # write to a text file
machine.console_stream = None                   # return to current sys.stdout
captured = Machine(node=None, console_stream=io.StringIO())
```

With `console_stream` set to `None` (the default), `print` and `println` resolve
the current `sys.stdout` on each write, so replacing `sys.stdout` after machine
construction is respected. An explicit constructor or assignment stream stores
that exact object until reassigned or cleared with `None`. Each machine has its
own `console_stream`; machines do not affect each other. Actors on the same
machine share that machine's current stream. Lib-py adds no console lock and
does not otherwise serialize writes: caller-supplied streams own thread safety
and line interleaving. Stream `write`/`flush` exceptions propagate like stdout
failures, and actor cleanup still runs. Console input (`@pipe` via
`enable_console`) and `tx.log`/`machine.logs` are separate and unchanged.
Terminal apps should set an explicit capture or discard stream here instead of
relying on stdout; see [Terminal buffer](#terminal-buffer).

### Terminal buffer

`Machine.terminal` holds the currently attached `TerminalBuffer` or `None`.
Hosts attach or detach a buffer with `machine.attach_terminal(buffer)` (which
returns the supplied buffer or `None`; any other non-buffer value raises
`TypeError`) and replace it with a fresh blank buffer with
`machine.resize_terminal(rows, cols)` (which constructs, attaches, and returns
the new `TerminalBuffer`). Both are plain attribute stores under the GIL and do
not take `machine.lock`.

`TerminalCell` and `TerminalBuffer` live in `src/astreum/machine/terminal.py`.
A `TerminalCell` is an immutable `(char, fg, bg, bold)` value: `char` is one
Unicode code point, `fg` and `bg` are `None` (host default style) or an
`(r, g, b)` triple of integers in `0..255`, and `bold` is a `bool`. The blank
cell is `TerminalCell(" ", None, None, False)`. lib-py stores only RGB triples
and a boolean; it never stores ANSI codes or style names. For ANSI hosts, the
renderer emits SGR bold `1` when `bold` is true and omits it when false, plus
24-bit `38;2;r;g;b` / `48;2;r;g;b` with resets when returning to defaults.

`TerminalBuffer(rows, cols)` requires positive integer dimensions (non-integer,
zero, and negative values raise `ValueError`). It exposes readable `rows`,
`cols`, and `grid` (rows of columns), read-only `mutation_count`, and the
methods `write(text, row, col)`, `style(row, col, fg, bg, bold)`, `clear()`,
and `snapshot()`. Character and style are separate per-cell fields: `write`
changes only characters at an absolute position, clipping silently with no
wrapping, and preserves each written cell's existing `fg`, `bg`, and `bold`;
`style` changes only the style of one cell position and preserves its existing
character. `style` accepts normalized values (`None` or an `(r, g, b)` tuple
for colors, `bool` for bold), validates all three atomically before mutating,
silently no-ops for out-of-bounds positions, and still counts the call. The
buffer has no cached or current style state, so writes over default cells leave
them default-styled, writes over styled cells keep their style, and nothing
is retained for later calls. `clear()` only blanks the grid to default cells.
A cell's style can be returned to default while preserving its character with
`style(row, col, None, None, False)` (or the operator equivalent with `NIL`).

The buffer is a single grid with no double buffering, `present` step, or frame
barrier. The app actor is the only writer and the host is the only reader;
terminal reads and writes take no lock. `snapshot()` returns a tuple of row
tuples copying the current rows; because cells are immutable, every cell value
is coherent, and a sample taken mid-frame is an acceptable partial frame. The
host re-reads `machine.terminal` on each frame. Operations capture the attached
buffer once at the start of the op, so a write racing `resize_terminal` finishes
on the old buffer and vanishes from the host's view. The new buffer is blank
with mutation count `0`; a previously captured old buffer stays intact. There
is no buffer-level style state to reset on resize.

`mutation_count` starts at `0` and increments by exactly `1` on each successful
`write()`, `style()`, or `clear()` buffer call and each successful
`terminal.write`, `terminal.style`, or `terminal.clear` operator call,
including empty and fully clipped writes, out-of-bounds style calls, and clears
of an already blank grid. Failed calls and no-buffer calls do not increment it.
The counter is readable only from Python host code; no operator exposes the
buffer or counter.

Terminal apps use the existing machine console stream contract: set an explicit
capture or discard stream on `machine.console_stream` (through the
`console_stream=` constructor keyword or assignment) before running the app
actor, so `print` and `println` never touch the TUI's `sys.stdout`. See
[Console stream](#console-stream) for exact `print`/`println` payloads, the
default dynamic stdout behavior, per-machine isolation, no-lock concurrency,
and exception propagation. Terminal work adds no callback API, stream lock, or
terminal-specific console API. Terminal hosts do not call `enable_console`;
the `@pipe` console input remains the existing `Actor` in `machine.actors`.
Hosts integrate with existing actor lifecycle pieces directly: enqueue tick,
key, and resize messages by taking `machine.lock`, looking up
`machine.actors.get(name)`, treating an absent or closed actor as not
delivered, and putting the message on `Actor.mailbox` while holding the lock;
liveness is presence in `machine.actors`; stop is the existing
`stop_machine(machine, timeout=2.0)`. No new lifecycle APIs are added.

### Metering

Every `Machine` carries a `Meter` that tracks computation cost:

```python
machine = Machine(node, meter_limit=1_000_000)
machine.meter.eval
machine.meter.storage
machine.meter.total
```

### Error handling

Operators raise `OpError` on type mismatches, stack underflow, out-of-bounds access, or other semantic errors. The dispatch layer catches `OpError` and responds differently depending on the operator name:

- **Bare form** (`+`, `/`, `split`, …) — catches the error and pushes NIL (`link(None, None)`). The program continues with NIL on the stack.
- **Tagged form** (`+?`, `/?`, `split?`, …) — appending `?` to any primitive operator name wraps the result as a tagged pair:
  - Success: `(result_value . ok)` — or `(nil . ok)` for void operators (`drop?`, `def?`, `print?`, `send?`, etc.)
  - Error: `("error message" . err)` — the message string describes what went wrong.

`MeterExceededError` is never caught and always propagates.

```python
from astreum.machine.main import Machine
from astreum.machine import tokenize, parse, Expr

machine = Machine(node=None)

# Bare form: error pushes NIL
result = machine.run(*parse(tokenize("(drop)")))

# Tagged form: error wraps as (reason . err)
result = machine.run(*parse(tokenize("(drop?)")))

# Tagged form: success wraps as (value . ok)
result = machine.run(*parse(tokenize("(7 8 +?)")))
```

## Operators

Operators are symbols that pop arguments from the stack and push a result. Any primitive operator can be suffixed with `?` to wrap the result as `(v ok)` on success or `(reason err)` on error (see [Error handling](#error-handling)).

### Arithmetic

| Operator | Stack effect | Description |
|----------|-------------|-------------|
| `+` | `(a b -- sum)` | Addition. Int/Int → Int. Floats require matching types; result stays at operand precision. Finite overflow raises OpError. Mixed float types error. |
| `-` | `(a b -- diff)` | Subtraction. Same type rules as `+`. |
| `*` | `(a b -- prod)` | Multiplication. Same type rules as `+`. |
| `/` | `(a b -- quot)` | Division. Int/Int → integer division (`//`). Floats require matching types; result stays at operand precision. Division by zero raises OpError. |
| `%` | `(a b -- rem)` | Modulo (Int only). Raises OpError on non-Int. |
| `sqrt` | `(a -- sqrt(a))` | Square root (Floats only). Result stays at operand precision. Raises OpError on non-float or negative. |
| `abs` | `(a -- abs(a))` | Absolute value (Int or Float). Result stays at operand precision. Raises OpError on non-numeric input. |

### Comparison

| Operator | Stack effect | Description |
|----------|-------------|-------------|
| `<` | `(a b -- 0\|1)` | Less than (Int/Int or matching Float types). Pushes `Bytes(b"\\x01")` if true, else `Bytes(b"\\x00")`. Raises OpError on type mismatch or mixed float types. |
| `>` | `(a b -- 0\|1)` | Greater than. Same type rules as `<`. |
| `<=` | `(a b -- 0\|1)` | Less than or equal. Same type rules as `<`. |
| `>=` | `(a b -- 0\|1)` | Greater than or equal. Same type rules as `<`. |

### Bitwise

| Operator | Stack effect | Description |
|----------|-------------|-------------|
| `&` | `(a b -- a&b)` | Bitwise AND (Bytes). |
| `\|` | `(a b -- a\|b)` | Bitwise OR (Bytes). |
| `^` | `(a b -- a^b)` | Bitwise XOR (Bytes). |
| `~` | `(a -- ~a)` | Bitwise NOT (Bytes, one's complement within the operand's byte width). |

### Shift & Rotate

| Operator | Stack effect | Description |
|----------|-------------|-------------|
| `<<` | `(value shifts -- result)` | Shift: value (Bytes or Int) left by `shifts` (Int > 0) or right by `shifts` (Int < 0). For Bytes the shift is logical (zero-fill), for Int it is arithmetic (sign-extend). No-op on 0. Raises OpError on type mismatch. |
| `<<<` | `(value shifts -- result)` | Rotate: value (Bytes or Int) left by `shifts` (Int > 0) or right by `shifts` (Int < 0). Rotation width is byte-rounded for Int. No-op on 0. Raises OpError on type mismatch. |

### Stack

| Operator | Stack effect | Description |
|----------|-------------|-------------|
| `dip` | `(v (expr) -- ... v)` | Temporarily remove `v`, evaluate `(expr)` on the remaining stack, then push `v` back. Raises OpError on underflow. |
| `drop` | `(a -- )` | Pop and discard one value. Raises OpError on underflow. |
| `dup` | `(a -- a a)` | Pop and push the same value twice. Raises OpError on underflow. |
| `swap` | `(a b -- b a)` | Pop two values and push them back in reversed order. Raises OpError on underflow. |
| `rot` | `(a b c -- b c a)` | Rotate the top three stack values left. Raises OpError on underflow. |

### Pairs (link)

| Operator | Stack effect | Description |
|----------|-------------|-------------|
| `link` | `(head tail -- link(head, tail))` | Construct a `link` pair. |
| `head` | `(link(h, t) -- h)` | Extract the head of a `link`; raises OpError on non-link. |
| `tail` | `(link(h, t) -- t)` | Extract the tail of a `link`; raises OpError on non-link. |

### Tag operators

| Operator | Stack effect | Description |
|----------|-------------|-------------|
| `ok` | `(a -- (a . ok))` | Wrap value as tagged success pair. |
| `err` | `(msg -- (msg . err))` | Wrap message as tagged error pair. |
| `result` | `(tagged -- a)` or `(tagged continuation -- ...)` | Monadic bind. If tag is `err`, forward the tagged value (short-circuit). Otherwise, extract the value and evaluate continuation. Provides Haskell-style `>>=` semantics for error propagation. |
| `match` | `(val succ_tag succ_cl fail_cl -- ...)` | Pattern match on tag. If `val` has tag matching `succ_tag`, unwrap and run `succ_cl`. Otherwise run `fail_cl`. |

### Predicates

| Operator | Stack effect | Description |
|----------|-------------|-------------|
| `is_atom` | `(expr -- 0\|1)` | Pushes `Bytes(b"\\x01")` if the value is not a `link`, else `Bytes(b"\\x00")`. |
| `is_eq` | `(a b -- 0\|1)` | Structural equality: atoms compared by value; `link` by recursive head+tail. Different types are never equal. |

### Type operators

| Operator | Stack effect | Description |
|----------|-------------|-------------|
| `init` | `(value 'tag -- expr)` | Wrap `value` in a typed Expr with tag `tag`. Idempotent for matching tags (`(42 'int init)` → `42`). |
| `type` | `(expr -- symbol)` | Return the tag of `expr` as a Symbol (`(42 type)` → `Symbol("int")`). |
| `id` | `(expr -- bytes)` | Push the 32-byte BLAKE3 content-addressable id of `expr`. Works on any expression type. |

### Conversion

| Operator | Stack effect | Description |
|----------|-------------|-------------|
| `int` | `(a -- int\|nil)` | Convert Bytes (LE signed), String, Symbol, or Float to `Int`. |
| `e4m3` | `(a -- e4m3\|nil)` | Convert Bytes (1 byte), Int, String, or Symbol to E4M3 float. |
| `e5m2` | `(a -- e5m2\|nil)` | Convert Bytes (1 byte), Int, String, or Symbol to E5M2 float. |
| `fp16` | `(a -- fp16\|nil)` | Convert Bytes (2 bytes), Int, String, or Symbol to FP16. |
| `bf16` | `(a -- bf16\|nil)` | Convert Bytes (2 bytes), Int, String, or Symbol to BF16. |
| `fp32` | `(a -- fp32\|nil)` | Convert Bytes (4 bytes), Int, String, or Symbol to FP32. |
| `fp64` | `(a -- fp64\|nil)` | Convert Bytes (8 bytes), Int, String, or Symbol to FP64. |
| `str` | `(a -- string\|nil)` | Convert any atom to `String`. Raises OpError on unsupported type. |
| `bytes` | `(a -- bytes\|nil)` | Convert Int (variable-length signed), Float (per-type byte width), String, or Symbol (UTF-8) to `Bytes`. |
| `symbol` | `(a -- symbol\|nil)` | Convert Bytes (UTF-8 decoded), String, Int, or Float to `Symbol`. Raises OpError on invalid UTF-8. |

### Sequence operators

Sequence operators work on `bytes`, `str`, and `link` (collectively referred to as sequences). Their fn argument is a **program** evaluated once per element with the element value(s) pre-pushed on the stack. Dispatch is explicit in the program, not inferred by the operator: a raw quotation runs concatenatively (`'(1 +) map`), an **eval-style spec** runs a named program (`'(rule eval)`), and an **apply-style spec** invokes a named function with the stack as arguments (`'((fn) apply)`). Tagged function values must be apply-wrapped — a raw tagged fn value raises `OpError`, as does any non-program fn (scalars, tagged results).

The `?` suffix follows standard error handling: bare form pushes NIL on error, tagged form wraps success as `(value . ok)` and error as `("message" . err)`.

| Operator | Stack effect | Description |
|----------|-------------|-------------|
| `concat` | `(a b -- a⊕b)` | Concatenate two sequences. Both must be the same type (bytes, str, or link). Raises OpError on type mismatch. |
| `count` | `(seq -- int)` | Return the number of elements. Empty seq → `0`. Raises OpError on non-sequence. |
| `each` | `(seq fn -- seq)` | Apply `fn` as a side effect on each element, then restore the original seq on the stack. |
| `filter` | `(seq pred -- filtered)` | Return a new seq containing only elements for which `pred` is truthy. Result type matches input. Empty if none match. |
| `find` | `(seq pred -- (elem . some)\|("not found" . none))` | Return the first element matching `pred`. On match pushes a `(elem . some)` tagged pair; on miss pushes a `("not found" . none)` tagged pair. |
| `fold` | `(seq acc fn -- result)` | Left-associative fold. Calls `fn(acc, elem)` (elem on top) for each element. Empty seq → `acc` unchanged. An apply-style spec with a 2-param closure binds `[acc, elem]`. |
| `index` | `(seq int -- elem)` | Return the element at position `k` (0-based). For bytes returns a 1-byte value; for str a single character; for link the nth element. Raises OpError on out-of-bounds. |
| `map` | `(seq fn -- mapped)` | Apply `fn` to each element, returning a new seq of the same type. `bytes`/`str` require results to be the same element tag; `link` allows heterogeneous results. |
| `reverse` | `(seq -- reversed)` | Return the seq with element order reversed. |
| `split` | `(seq int -- (left . right))` | Split a sequence at position `k`, returning `link(left, right)`. `k=0` on empty produces two empty values. Raises OpError on out-of-bounds. |
| `zip` | `(a b -- link-of-pairs)` | Pair elements of two sequences pairwise into `link(link(a_i, b_i), ...)`. Truncated to the shorter sequence. Operands may be different sequence types. |

### Control flow

| Operator | Stack effect | Description |
|----------|-------------|-------------|
| `if` | `((cond) then else -- result)` | Evaluate `cond` quotation; if truthy evaluate `then`, otherwise evaluate `else`. |
| `rec` | `(pred then_branch rec1 rec2 -- result)` | Tail/general recursion loop. Evaluates `pred`; if truthy evaluates `then_branch`. Otherwise evaluates `rec1`, recurses, then evaluates `rec2` on return. |

### Functions & binding

Astreum has two function models — **point-free** (unnamed, stack-based) and **named** (parameter-bound, explicitly scoped).

**Point-free (unnamed).** A quoted list `'(1 +)` is a raw expression body. Operators that consume it evaluate directly against the current stack — no parameter names, no environment setup:

```
5 '(1 +) eval                   → 6
'(1 2 3) '(1 +) map             → '(2 3 4)
```

**Named (tagged).** Use `closure` to bundle body + param list + environment capture into a tagged value (tag `'lex`). `apply` pops args from the stack, binds them to param names, and evaluates in a controlled environment:

```
5 '(a) '(a 1 +) closure apply   → 6        (1 param)
3 5 '(a b) '(a b +) closure apply → 8      (2 params)
```

Sequence ops dispatch the same two ways — via **spec** programs (`'(rule eval)` / `'((fn) apply)`). A named fn must be apply-wrapped; a raw tagged value raises `OpError`:

```
(('(a) '(a 1 +) closure) 'f def '(1 2 3) '((f) apply) map)   → '(2 3 4)
((('(a b) '(a b +) closure) 'f def) '(1 2 3) 0 '((f) apply) fold) → 6
```

`'dyn` and `'pure` are tag symbols that mark a function value's parent-env semantics — `apply` reads the tag to decide the parent at call time. Users construct tagged function values manually with `link`. `closure` is the only producer operator.

```
(3 5 '(a b +) '(a b) link 'dyn link apply)   -- live env (dyn tag)
(3 5 '(a b +) '(a b) link 'pure link apply)   -- closed env (pure tag)
```

| Operator | Stack effect | Description |
|----------|-------------|-------------|
| `closure` | `(params body -- tagged)` | Pop `params` (Symbol chain) and `body`. Snapshot the current environment and push a tagged link pair `(((env_uuid . body) . params) . 'lex)` for later use with `apply`. |
| `apply` | `(argN … arg1 tagged -- result)` | Pop a tagged function value and N args. Build a child environment parented per the tag: `'lex` → captured snapshot, `'dyn` → call-site env, `'pure` → `None`. Evaluate body and push the top result. |
| `def` | `(value name -- )` | Bind `name` (Symbol) to `value` in the current lexical environment. Write-once: raises `OpError` if already bound in the current scope. |

### Quotation

| Operator | Stack effect | Description |
|----------|-------------|-------------|
| `'` | `((' X) -- X)` | Quote special form — wraps a single unevaluated expression. `(' 42)` pushes `42`. |
| `quote` | `(a -- (' a))` | Stack operator — pops a value and pushes it back wrapped in a `(' …)` quotation. |

### Code & storage

| Operator | Stack effect | Description |
|----------|-------------|-------------|
| `eval` | `(expr -- result\|nil)` | Pop an expression and evaluate it as code in the current environment. Raises OpError on underflow. |
| `ref` | `(hash -- expr\|nil)` | Resolve a 32-byte hash to its stored expression (`node.get_expr`). For `link` values, returns thunk-wrapped `(head_h ref)` / `(tail_h ref)` for lazy traversal. Raises OpError on non-Bytes or wrong-size input. In deterministic mode pushes NIL. |
| `load` | `(hash -- full_expr\|nil)` | Deep-resolve a 32-byte hash recursively through the entire sub-tree (`node.get_expr_full`). Cost is 2× the resolved expression size. Raises OpError on non-Bytes or wrong-size input. In deterministic mode pushes NIL. |
| `parse` | `(str -- expr)` | Tokenize and parse a string into an Expr. Raises OpError on non-string, ParseError on empty/invalid input. |

### Consensus

| Operator | Stack effect | Description |
|----------|-------------|-------------|
| `acc.balance` | `( -- balance)` | Push the expression account's (`tx.recipient`) balance as Int. |
| `acc.get` | `(key -- value\|nil)` | Look up `key` (Bytes) in the expression account's (`tx.recipient`) data store. Pushes NIL if absent. |
| `acc.put` | `(key value -- )` | Store `value` (Bytes) under `key` (Bytes) in the expression account's (`tx.recipient`) data. Sender pays a storage fee. Void: pushes nothing. |
| `acc.pay` | `(recipient amount -- )` | Pay `amount` (Int) from the expression account (`tx.recipient`) to `recipient` (Bytes). Creates recipient account if missing; sender pays storage fee for new accounts. |
| `block.bloom.insert` | `(value -- )` | Record `value.hash()` as a bloom search key. Charges 8 storage bytes per non-dedup call. Deduped per-tx and per-block. Void: pushes nothing. |
| `block.chain_id` | `( -- chain_id)` | Push the current block's `chain_id` as Int. |
| `block.height` | `( -- height)` | Push the current block's `height` as Int. |
| `block.previous_block_hash` | `( -- hash)` | Push the current block's `previous_block_hash` as Bytes (32 bytes). |
| `block.timestamp` | `( -- timestamp)` | Push the current block's `timestamp` as Int. |
| `tx.amount` | `( -- amount)` | Push the current transaction's `amount` as Int. |
| `tx.new` | `(code recipient amount data -- 1\|nil)` | Construct an internal (unsigned) transaction and apply its effects inline as part of the current contract call. The contract appears as the nested tx's sender; the value transferred debits the contract's balance; execution + storage fees debit the outer tx sender. On success pushes `1`; on failure pushes NIL. |
| `tx.log` | `(value -- )` | Append `value` to the transaction's log list. Charges a storage fee. Void: pushes nothing. |
| `tx.recipient` | `( -- recipient)` | Push the current transaction's `recipient` public key as Bytes (32 bytes). |
| `tx.sender` | `( -- sender)` | Push the current transaction's `sender` public key as Bytes (32 bytes). |


### Console I/O

`print` and `println` write to `machine.console_stream` when set, otherwise to
the current `sys.stdout` at write time (see [Console stream](#console-stream)).
`print` writes `repr(value)` and `println` writes `repr(value) + "\n"`; each
write is followed by `flush()`. `println` on an empty stack writes `"\n"`. In
deterministic mode both push NIL without writing; in auth mode both are blocked
and raise `RuntimeError`. Stream `write`/`flush` exceptions propagate.

| Operator | Stack effect | Description |
|----------|-------------|-------------|
| `print` | `(text -- )` | Write `repr(text)` to the console stream (no newline), then flush. Void: pushes nothing. In deterministic mode pushes NIL without writing. |
| `println` | `(text -- )` | Write `repr(text)` plus a newline to the console stream, then flush; an empty stack writes a newline. Void: pushes nothing. In deterministic mode pushes NIL without writing. |

### Terminal

Four terminal operators write the attached `TerminalBuffer` from the app
actor. They reserve the dotted names `terminal.size`, `terminal.clear`,
`terminal.write`, and `terminal.style`; there is no reset operator and no `?`
variant. In dynamic mode a user `def` shadows any of these names like other
operators; deterministic and auth modes pin operator dispatch regardless of
bindings. In deterministic mode all four are blocked and push `NIL` without
executing or popping operands; in auth mode all four raise `RuntimeError`
(`auth: operator blocked: <name>`).

| Operator | Stack effect | Description |
|----------|-------------|-------------|
| `terminal.size` | `( -- (rows . cols) )` | Push a link pair whose `head` is the attached buffer's `rows` (int) and `tail` is `cols` (int). Pushes `NIL` when no buffer is attached. |
| `terminal.clear` | `( -- )` | Blank the whole grid to `TerminalCell(" ", None, None, False)`. Increments `mutation_count` once, even when already blank. Pushes `NIL` when no buffer is attached. |
| `terminal.write` | `(row col text -- )` | Write `text` at absolute `(row, col)` changing only characters and preserving each written cell's existing `fg`, `bg`, and `bold`. Top of stack is `text`, below it `col`, below it `row` (source order `row col text terminal.write`). Clips silently with no wrapping; use `col = 0` for a full row. `text` is `str` or strict-UTF-8 `bytes`; invalid UTF-8 raises `OpError("terminal.write: bytes are not valid UTF-8")` and other tags raise `OpError("terminal.write: text must be str or bytes")`. `row` and `col` must be ints (reject symbols, strings, bytes, `NIL`, and bools). Validation happens before mutation and leaves the grid and `mutation_count` unchanged on failure. Control characters are ordinary cell code points. One code point occupies one cell (no wide-glyph measuring). Increments `mutation_count` once on success. Pushes `NIL` when no buffer is attached. |
| `terminal.style` | `(row col fg bg bold -- )` | Change only the style of the cell at `(row, col)`, preserving its existing character. Top of stack is `bold`, below it `bg`, below it `fg`, below it `col`, below it `row` (source order `row col fg bg bold terminal.style`). `row` and `col` must be ints; out-of-bounds positions silently no-op and still increment `mutation_count` once. `fg` and `bg` are `NIL` (host default) or raw 3-byte RGB `bytes` in `[r, g, b]` order (no hex or text colors); invalid colors raise `OpError("terminal.style: invalid color")` before mutation and leave the cell, grid, and `mutation_count` unchanged. `bold` accepts any expression and is coerced with the existing `is_truthy` semantics; there is no invalid-bold error. `row col NIL NIL NIL terminal.style` restores that cell's style to default while preserving its character. Increments `mutation_count` once on success. Pushes `NIL` when no buffer is attached. |

All four are void on success except `terminal.size`; invalid dynamic arguments
raise `OpError` before mutation and therefore become `NIL` through normal
evaluator error handling. Text is iterated by code point: newline, carriage
return, tab, ESC, and other control characters are ordinary cell contents and
never start a row or get escaped; one cell holds one code point. Combining
marks and wide glyphs are not measured, so wide glyphs are unsupported and may
misalign in a host terminal. The host renderer owns display safety. With no
buffer attached, each operator still consumes its declared arguments (row, col,
text for `terminal.write`; row, col, fg, bg, bold for `terminal.style`) and
pushes `NIL`, checking the attachment before argument type validation;
missing-buffer calls do not fail on argument contents. Terminal operators are
unmetered: they never call `machine.meter.charge_bytes`, and an exhausted meter
does not block or fail them; buffer mutation proceeds independent of meter,
matching `print`/`println` being unmetered. `terminal.size` reads the current
attachment, so after `resize_terminal` it reports the new dimensions.

## Actor Model

The machine supports concurrent actors communicating through named endpoints. `Machine.actors` maps each endpoint name to an internal `Actor` record holding a raw `queue.Queue` mailbox and its thread. The `@pipe` console endpoint is an actor in the same `Machine.actors` map.

| Operator | Stack effect | Description |
|----------|-------------|-------------|
| `spawn` | `(body name -- name\|nil)` | Spawn a new actor thread running `body` in a child environment. `name` must be a Symbol. Raises OpError on non-symbol name or non-link body. Returns NIL if the name is already taken or threading is disabled. In deterministic mode pushes NIL. |
| `send` | `(target msg -- )` | Send `msg` to the endpoint of actor `target`. `target` must be a Symbol. Raises OpError on non-symbol target or if the endpoint doesn't exist. Void: pushes nothing. In deterministic mode pushes NIL. |
| `receive` | `(target -- msg\|nil)` | Block until a message arrives at the endpoint of actor `target`. Returns NIL if the endpoint doesn't exist. Raises OpError on non-symbol target. In deterministic mode pushes NIL. |

Actors run on daemon threads with their own environment (parented to the spawner's environment). In deterministic mode `spawn`, `send`, `receive`, `ref`, `load`, `print`, and `println` push NIL — they require concurrency, external content lookup, or I/O, all of which are disabled there for reproducible evaluation. Pure operators (`closure`, `apply`, `eval`) work normally.

`print` and `println` in any actor write to the machine's `console_stream` when set, otherwise to the current `sys.stdout` at write time (see [Console stream](#console-stream)).

### Stopping a machine

A host can permanently stop a machine and its actor threads with the module-level function `stop_machine`:

```python
from astreum.machine.main import stop_machine

stopped = stop_machine(machine, timeout=2.0)  # -> bool
```

`stop_machine` marks the machine and every endpoint in `machine.actors` closed, wakes blocked `receive` calls, and signals the `@pipe` console stop event. It is idempotent and safe to call repeatedly before, during, or after a stop. `timeout` bounds only the wait for spawned actor threads to exit and is shared across them; `timeout=None` waits indefinitely. Signaling always completes before any wait.

The return value is `True` when no spawned actor thread remains alive after the wait, and `False` when a spawned actor is still alive at the deadline. Only spawned actor threads count toward the result; a parked console reader does not. After a timeout, live actor records stay in `machine.actors` so a later `stop_machine` call can retry the join.

Stopping is permanent: later `spawn_actor` calls return `False` (`spawn` pushes NIL and `spawn?` reports `spawn failed`), `send` follows its unknown-actor behavior, `enable_console` is a no-op, and repeated `stop_machine` calls remain allowed. Direct synchronous `machine.run(...)` evaluation is unchanged.

A busy actor thread that never blocks in `receive` and never exhausts its meter cannot be forcibly killed; `stop_machine` returns `False` when the timeout expires and the daemon thread remains tracked on its actor record until it exits or a retry joins it. Use finite meter limits for long-running actor work.

## Quickstart Example

```python
from astreum.machine.main import Machine
from astreum.machine import Env, Expr, tokenize, parse, Meter
from astreum.node import Node

node = Node()
machine = Machine(node)

# Create a function that adds its two arguments, then add 2 to the result
src = "((3 5 '(x y) '(x y +) closure apply) 2 +)"
tokens = tokenize(src)
expr, _ = parse(tokens)

result = machine.run(expr)

print(result.value)  # 10
```

### Parse errors

`tokenize` and `parse` raise `ParseError` (from `astreum.machine.parser`) on malformed input:

```python
from astreum.machine import tokenize, parse, ParseError

try:
    tokens = tokenize("(1 2")
    expr, _ = parse(tokens)
except ParseError as e:
    print("Parse failed:", e)
```

Runtime errors during evaluation raise `OpError` and are caught by the dispatch layer — see [Error handling](#error-handling).

## Console Mode

`machine.enable_console()` starts a stdin daemon thread that sends line-delimited input to the `@pipe` console actor endpoint, registered in `machine.actors` like any other actor. A REPL actor can `('@pipe receive parse eval println) rec` to read, parse, evaluate, and print expressions interactively.

```python
from astreum.machine.main import Machine
from astreum.machine import Env, tokenize, parse

machine = Machine(node, mode="dynamic")
machine.enable_console()

repl_script = "0 drop ('@pipe receive parse eval println) drop rec"
tokens = tokenize(repl_script)
repl_expr, _ = parse(tokens)

env = Env()
machine.spawn_actor(repl_expr, "@repl", env)

# Console mode running — press Ctrl+C to exit
# machine.disable_console()
```

`disable_console()` signals the `@pipe` actor's stop event. The daemon reader thread exits on the next `readline()` call or when the process ends.

`stop_machine` also marks `@pipe` closed and signals its stop event, but it never joins the console reader because `sys.stdin.readline()` cannot be woken portably. After a machine is stopped, `enable_console()` is a no-op. The `@pipe` record remains closed in `machine.actors`, and a daemon reader already blocked in `readline()` exits on the next line, EOF, or process exit; the return value of `stop_machine` ignores that parked reader.

Lines are `\n`-delimited (LF), stripped by the daemon before sending as `str_` Exprs.

---


## Logging

Every `Node` instance wires up structured logging automatically:

- Set `config["logging_enabled"] = False` to skip logging setup entirely. This bypasses log directory creation, file rotation, console mirroring, and the background listener thread.
- Logs land in per-instance files named `node.csv` under `%LOCALAPPDATA%\Astreum\lib-py\logs/<instance_id>` on Windows and `$XDG_STATE_HOME` (or `~/.local/state`)/`Astreum/lib-py/logs/<instance_id>` on other platforms. The `<instance_id>` is the first 16 hex characters of a BLAKE3 hash of the caller's file path, so running the node from different entry points keeps their logs isolated.
- Files rotate at midnight UTC with gzip compression (`node-YYYY-MM-DD.csv.gz`) and retain 7 days by default. Override via `config["logging_retention_days"]`.
- Each event is a single CSV row with columns `ts`, `level`, `msg`, `module`, and `func`.
- Set `config["log_level"] = "DEBUG"` to write debug records to `node.csv`. The default is `INFO`. Names are case-insensitive and a level number such as `10` also works. The console mirror stays at `INFO`, so a TUI keeps a clean terminal while the file gets the detail.
- Set `config["verbose"] = True` to mirror logs to stdout in a human-friendly format like `[2025-04-13-42-59] [info] Starting Astreum Node`.
- The very first entry emitted is the banner `Starting Astreum Node`, signalling that the logging pipeline is live before other subsystems spin up.

## Testing

```bash
python3 -m venv venv
source venv/bin/activate
pip install -e .
python3 -m unittest discover -s tests/unit -t .
```

### Test summary

Tests are split in two folders:

- `tests/unit/` runs fast and never opens a live network. Run it with `python3 -m unittest discover -s tests/unit -t .`.
- `tests/e2e/` starts real nodes on localhost and waits for real blocks (2 s slots). Run it with `python3 -m unittest discover -s tests/e2e -t .`.

Each package under `tests/unit/` (`machine`, `consensus`, `communication`, `crypto`, `expression`, `storage`, `node`, `utils`) is covered by its own suite. Run a single package, e.g. `python3 -m unittest discover -s tests/unit/machine -t .`.
