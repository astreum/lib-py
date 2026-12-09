from astreum.communication.message_pow import (
    MAX_INLINE_MESSAGE_BYTES,
    MESSAGE_FRAMING_BYTES,
)
from astreum.communication.models.peer_info import PEER_INFO_BYTES
from astreum.communication.storage_request.code import StorageRequestCode
from astreum.expression.expr import (
    RESOLUTION_DYNAMIC,
    RESOLUTION_RADIX_ALL,
    RESOLUTION_RADIX_KEY,
)
from astreum.expression.shape import parse_shape

# STORAGE_PUT layout (after the 1-byte request code):
#   provider_count u8 (1 or 2) + provider_count * provider_payload (70B)
#   + count u16 + count * (expr_id 32B + payload_type 1B)
MAX_PUT_PROVIDERS = 2
BATCH_COUNT_BYTES = 2
BATCH_ENTRY_BYTES = 32 + 1

# STORAGE_INDEX_REQUEST layout: request code + after u8[32]

# STORAGE_INDEX_REPLY layout: request code + provider_count u8
#   + provider_count * provider_payload (70B) + expr_id 32B + payload_type 1B
# An exhausted reply has provider_count 0 and is exactly two bytes.

# STORAGE_GET layout (after the 1-byte request code):
#   count u16 + count * entry
# A plain entry is expr_id 32B + resolution 1B. A scoped entry sets the high
# bit of the resolution byte and is followed by the block_hash 32B whose
# provider holds the expr: it is routed by that hash. Resolution 0 (DYNAMIC)
# is followed by a shape: a varint length and that many shape bytes. The shape
# comes after the block_hash of a scoped entry. Resolution 4 (RADIX) is
# followed by a radix param: the key bit offset as a varint, the key length as a
# varint, the key bytes, then a value shape (a varint length and that many shape
# bytes, length 0 for none). Resolution 5 (RADIX_ALL) is followed by a value
# shape only. A radix param comes after the block_hash of a scoped entry.
GET_HEADER_BYTES = 2
GET_ENTRY_BYTES = 32 + 1
SCOPED_GET_ENTRY_BYTES = GET_ENTRY_BYTES + 32
SCOPED_FLAG = 0x80


def _varint_bytes(value: int) -> bytes:
    """Encode a non-negative integer as a little-endian base 128 varint.

    Args:
        value (int): The integer to encode.

    Returns:
        bytes: The varint. One byte covers 0 to 127.
    """
    out = bytearray()
    while True:
        low = value & 0x7F
        value >>= 7
        if value:
            out.append(low | 0x80)
        else:
            out.append(low)
            return bytes(out)


def _read_varint(data: bytes, pos: int) -> tuple[int, int]:
    """Read a varint from ``data`` at ``pos``.

    Args:
        data (bytes): The bytes to read from.
        pos (int): The offset of the first varint byte.

    Returns:
        tuple[int, int]: The value and the offset after the varint.

    Raises:
        ValueError: If the varint is cut short or longer than 3 bytes.
    """
    value = 0
    for index in range(3):
        if pos + index >= len(data):
            raise ValueError("STORAGE_GET truncated shape length")
        byte = data[pos + index]
        value |= (byte & 0x7F) << (7 * index)
        if not byte & 0x80:
            return value, pos + index + 1
    raise ValueError("STORAGE_GET shape length is too long")


def _encode_shape(shape: bytes) -> bytes:
    """Encode a shape field: a varint length and the shape bytes.

    Args:
        shape (bytes): The shape bytes. Empty for none.

    Returns:
        bytes: The length varint and the shape bytes.
    """
    return _varint_bytes(len(shape)) + shape


def _read_shape(data: bytes, pos: int) -> tuple[bytes, int]:
    """Read a shape field from ``data`` at ``pos``.

    Args:
        data (bytes): The bytes to read from.
        pos (int): The offset of the length varint.

    Returns:
        tuple[bytes, int]: The shape bytes and the offset after them.

    Raises:
        ValueError: If the field is cut short.
    """
    length, pos = _read_varint(data, pos)
    if pos + length > len(data):
        raise ValueError("STORAGE_GET truncated shape")
    return bytes(data[pos : pos + length]), pos + length


def _encode_value_shape(value_shape: bytes) -> bytes:
    """Encode the value shape of a radix param. Empty is allowed.

    Raises:
        ValueError: If the shape is not empty and cannot be parsed.
    """
    if value_shape:
        parse_shape(value_shape)
    return _encode_shape(value_shape)


def _read_value_shape(data: bytes, pos: int) -> tuple[bytes, int]:
    """Read the value shape of a radix param. Empty is allowed.

    Raises:
        ValueError: If the field is cut short or the shape cannot be parsed.
    """
    value_shape, pos = _read_shape(data, pos)
    if value_shape:
        parse_shape(value_shape)
    return value_shape, pos


def encode_radix_key_param(
    key_bit_offset: int, key: bytes, value_shape: bytes = b""
) -> bytes:
    """Encode the param of a RADIX_KEY entry.

    Args:
        key_bit_offset (int): The number of key bits that earlier nodes matched.
        key (bytes): The key to walk to.
        value_shape (bytes): The shape to apply to the value of the node at
            the key. Empty for none.

    Returns:
        bytes: The offset varint, the key length varint, the key, the value
        shape length varint and the value shape.

    Raises:
        ValueError: If the offset is negative or past the end of the key, or
            the value shape cannot be parsed.
    """
    if not 0 <= key_bit_offset <= len(key) * 8:
        raise ValueError("radix key bit offset is outside the key")
    return (
        _varint_bytes(key_bit_offset)
        + _varint_bytes(len(key))
        + key
        + _encode_value_shape(value_shape)
    )


def read_radix_key_param(data: bytes, pos: int) -> tuple[int, bytes, bytes, int]:
    """Read the param of a RADIX_KEY entry from ``data`` at ``pos``.

    Args:
        data (bytes): The bytes to read from.
        pos (int): The offset of the first param byte.

    Returns:
        tuple[int, bytes, bytes, int]: The key bit offset, the key, the value
        shape and the offset after the param.

    Raises:
        ValueError: If the param is cut short, the offset is past the end of
            the key, or the value shape cannot be parsed.
    """
    key_bit_offset, pos = _read_varint(data, pos)
    length, pos = _read_varint(data, pos)
    if pos + length > len(data):
        raise ValueError("STORAGE_GET truncated radix key")
    key = bytes(data[pos : pos + length])
    if key_bit_offset > length * 8:
        raise ValueError("radix key bit offset is outside the key")
    value_shape, pos = _read_value_shape(data, pos + length)
    return key_bit_offset, key, value_shape, pos


def parse_radix_key_param(param: bytes) -> tuple[int, bytes, bytes]:
    """Decode the param of a RADIX_KEY entry.

    Args:
        param (bytes): The encoded param.

    Returns:
        tuple[int, bytes, bytes]: The key bit offset, the key and the value
        shape.

    Raises:
        ValueError: If the param is malformed or has bytes left over.
    """
    key_bit_offset, key, value_shape, pos = read_radix_key_param(param, 0)
    if pos != len(param):
        raise ValueError("radix param has bytes left over")
    return key_bit_offset, key, value_shape


def encode_radix_all_param(value_shape: bytes = b"") -> bytes:
    """Encode the param of a RADIX_ALL entry.

    Args:
        value_shape (bytes): The shape to apply to the value of each node.
            Empty for none.

    Returns:
        bytes: The value shape length varint and the value shape.

    Raises:
        ValueError: If the value shape cannot be parsed.
    """
    return _encode_value_shape(value_shape)


def read_radix_all_param(data: bytes, pos: int) -> tuple[bytes, int]:
    """Read the param of a RADIX_ALL entry from ``data`` at ``pos``.

    Args:
        data (bytes): The bytes to read from.
        pos (int): The offset of the first param byte.

    Returns:
        tuple[bytes, int]: The value shape and the offset after the param.

    Raises:
        ValueError: If the param is cut short or the value shape cannot be
            parsed.
    """
    return _read_value_shape(data, pos)


def parse_radix_all_param(param: bytes) -> bytes:
    """Decode the param of a RADIX_ALL entry.

    Args:
        param (bytes): The encoded param.

    Returns:
        bytes: The value shape. Empty for none.

    Raises:
        ValueError: If the param is malformed or has bytes left over.
    """
    value_shape, pos = read_radix_all_param(param, 0)
    if pos != len(param):
        raise ValueError("radix param has bytes left over")
    return value_shape


def get_entry_size(entry: tuple) -> int:
    """Return the encoded size in bytes of one STORAGE_GET entry.

    Args:
        entry (tuple): ``(expr_id, resolution, block_hash, shape)``. A
            shorter tuple is taken as unscoped and shapeless. For a
            RADIX_KEY or RADIX_ALL entry the last field holds the encoded
            radix param.

    Returns:
        int: 33 for a plain entry, plus 32 if scoped, plus the length varint
        and the shape bytes if the entry carries a shape, or the param bytes
        if it is a RADIX_KEY or RADIX_ALL entry.
    """
    block_hash = entry[2] if len(entry) > 2 else None
    shape = entry[3] if len(entry) > 3 else b""
    size = GET_ENTRY_BYTES
    if block_hash is not None:
        size += 32
    if entry[1] == RESOLUTION_DYNAMIC:
        size += len(_varint_bytes(len(shape))) + len(shape)
    elif entry[1] in (RESOLUTION_RADIX_KEY, RESOLUTION_RADIX_ALL):
        size += len(shape)
    return size


def max_get_entry_bytes(shape_max_bytes: int, radix_key_max_bytes: int = 0) -> int:
    """Return the size of the longest STORAGE_GET entry.

    Args:
        shape_max_bytes (int): The longest shape that is allowed. It is also
            the longest value shape of a radix param.
        radix_key_max_bytes (int): The longest radix key that is allowed.

    Returns:
        int: The size of a scoped entry with a shape of that length, or of a
        scoped RADIX_KEY entry with a key and a value shape of that length,
        whichever is longer. A RADIX_ALL entry is shorter than a RADIX_KEY
        entry.
    """
    shape = len(_varint_bytes(shape_max_bytes)) + shape_max_bytes
    radix_key = (
        len(_varint_bytes(radix_key_max_bytes * 8))
        + len(_varint_bytes(radix_key_max_bytes))
        + radix_key_max_bytes
        + shape
    )
    return SCOPED_GET_ENTRY_BYTES + max(shape, radix_key)


def get_body_budget(budget_bytes: int) -> int:
    """Return how many entry bytes fit in one STORAGE_GET datagram.

    Args:
        budget_bytes (int): The maximum byte budget for the datagram.

    Returns:
        int: The budget less the message framing, the request code and the
        entry count.
    """
    return budget_bytes - MESSAGE_FRAMING_BYTES - 1 - GET_HEADER_BYTES


def batch_header_bytes(providers: int = 1) -> int:
    """Return the STORAGE_PUT header size after the request code.

    Args:
        providers: The number of provider payloads in the request.

    Returns:
        int: The count of provider bytes plus the count field.
    """
    return 1 + providers * PEER_INFO_BYTES + BATCH_COUNT_BYTES


def max_batch_entries(budget_bytes: int, providers: int = 1) -> int:
    """Return how many entries fit in one STORAGE_PUT datagram.

    Args:
        budget_bytes (int): The maximum byte budget for the datagram.
        providers: The number of provider payloads in the request.

    Returns:
        int: The number of entries that fit.
    """
    return (
        budget_bytes - MESSAGE_FRAMING_BYTES - 1 - batch_header_bytes(providers)
    ) // BATCH_ENTRY_BYTES


class StorageRequest:
    code: StorageRequestCode
    data: bytes
    expr_id: bytes
    payload_type: int | None
    entries: list[tuple] | None
    after: bytes

    def __init__(
        self,
        code: StorageRequestCode,
        data: bytes = b"",
        expr_id: bytes = None,
        payload_type: int | None = None,
        entries: list[tuple] | None = None,
        after: bytes = b"\x00" * 32,
    ):
        """Initialize a StorageRequest.

        *entries* are ``(expr_id, payload_type)`` for STORAGE_PUT and
        STORAGE_INDEX_REPLY. For STORAGE_GET they are ``(expr_id, resolution,
        block_hash | None, shape)``. A shorter tuple is taken as unscoped and
        shapeless.

        Args:
            code (StorageRequestCode): The request type code.
            data (bytes): The provider payload for STORAGE_PUT and
                STORAGE_INDEX_REPLY. Defaults to b"".
            expr_id (bytes): The expression ID. Defaults to None.
            payload_type (int | None): The payload type. Defaults to None.
            entries (list[tuple] | None): The entry list. Defaults to None.
            after (bytes): The STORAGE_INDEX_REQUEST cursor, 32 bytes. Defaults
                to 32 zero bytes.

        Returns:
            None
        """
        self.code = code
        self.data = data
        self.expr_id = expr_id
        self.payload_type = payload_type
        self.after = after
        if code == StorageRequestCode.STORAGE_GET and entries is not None:
            entries = [
                (
                    e[0],
                    e[1],
                    e[2] if len(e) > 2 else None,
                    e[3] if len(e) > 3 else b"",
                )
                for e in entries
            ]
        self.entries = entries

    def to_bytes(self):
        """Encode the storage request to bytes.

        Args:
            None

        Returns:
            bytes: The encoded request bytes.
        """
        if self.code == StorageRequestCode.STORAGE_PUT:
            return self._put_to_bytes()
        if self.code == StorageRequestCode.STORAGE_GET:
            return self._get_to_bytes()
        if self.code == StorageRequestCode.STORAGE_INDEX_REQUEST:
            if len(self.after) != 32:
                raise ValueError("STORAGE_INDEX_REQUEST cursor must be 32 bytes")
            return bytes([self.code.value]) + self.after
        if self.code == StorageRequestCode.STORAGE_INDEX_REPLY:
            return self._index_reply_to_bytes()
        raise ValueError(f"Cannot encode StorageRequestCode {self.code!r}")

    def _get_to_bytes(self) -> bytes:
        """Encode a STORAGE_GET request to bytes.

        Args:
            None

        Returns:
            bytes: The encoded STORAGE_GET bytes.
        """
        if not self.entries:
            raise ValueError("STORAGE_GET requires at least one entry")
        if len(self.entries) > 0xFFFF:
            raise ValueError("STORAGE_GET entry count exceeds u16")
        parts = [
            bytes([self.code.value]),
            len(self.entries).to_bytes(2, "big"),
        ]
        for expr_id, resolution, block_hash, shape in self.entries:
            if len(expr_id) != 32:
                raise ValueError("STORAGE_GET expr_id must be 32 bytes")
            if resolution == RESOLUTION_DYNAMIC:
                parse_shape(shape)
            elif resolution == RESOLUTION_RADIX_KEY:
                parse_radix_key_param(shape)
            elif resolution == RESOLUTION_RADIX_ALL:
                parse_radix_all_param(shape)
            elif shape:
                raise ValueError("STORAGE_GET shape needs resolution 0")
            tail = b""
            if resolution == RESOLUTION_DYNAMIC:
                tail = _encode_shape(shape)
            elif resolution in (RESOLUTION_RADIX_KEY, RESOLUTION_RADIX_ALL):
                tail = shape
            if block_hash is None:
                parts.append(expr_id + bytes([resolution]) + tail)
                continue
            if len(block_hash) != 32:
                raise ValueError("STORAGE_GET block_hash must be 32 bytes")
            parts.append(
                expr_id + bytes([resolution | SCOPED_FLAG]) + block_hash + tail
            )
        body = b"".join(parts)
        if len(body) > MAX_INLINE_MESSAGE_BYTES:
            raise ValueError(
                f"STORAGE_GET too large ({len(body)} > {MAX_INLINE_MESSAGE_BYTES})"
            )
        return body

    def _put_to_bytes(self) -> bytes:
        """Encode a STORAGE_PUT request to bytes.

        Args:
            None

        Returns:
            bytes: The encoded STORAGE_PUT bytes.
        """
        providers, remainder = divmod(len(self.data), PEER_INFO_BYTES)
        if remainder or not 1 <= providers <= MAX_PUT_PROVIDERS:
            raise ValueError(
                f"STORAGE_PUT provider data must be 1 to {MAX_PUT_PROVIDERS} "
                f"payloads of {PEER_INFO_BYTES} bytes"
            )
        if not self.entries:
            raise ValueError("STORAGE_PUT requires at least one entry")
        if len(self.entries) > 0xFFFF:
            raise ValueError("STORAGE_PUT entry count exceeds u16")
        parts = [
            bytes([self.code.value, providers]),
            self.data,
            len(self.entries).to_bytes(2, "big"),
        ]
        for expr_id, payload_type in self.entries:
            if len(expr_id) != 32:
                raise ValueError("STORAGE_PUT expr_id must be 32 bytes")
            parts.append(expr_id + bytes([payload_type]))
        body = b"".join(parts)
        if len(body) > MAX_INLINE_MESSAGE_BYTES:
            raise ValueError(
                f"STORAGE_PUT too large ({len(body)} > {MAX_INLINE_MESSAGE_BYTES})"
            )
        return body

    def _index_reply_to_bytes(self) -> bytes:
        """Encode a STORAGE_INDEX_REPLY request to bytes.

        An exhausted reply carries no provider payload and no entries.

        Args:
            None

        Returns:
            bytes: The encoded STORAGE_INDEX_REPLY bytes.

        Raises:
            ValueError: If the request is malformed.
        """
        if not self.entries:
            if self.data:
                raise ValueError(
                    "an exhausted index reply has no provider data and no entries"
                )
            return bytes([self.code.value, 0])
        if len(self.entries) != 1:
            raise ValueError("an index reply carries exactly one entry")
        providers, remainder = divmod(len(self.data), PEER_INFO_BYTES)
        if remainder or not 1 <= providers <= MAX_PUT_PROVIDERS:
            raise ValueError(
                f"STORAGE_INDEX_REPLY provider data must be 1 to "
                f"{MAX_PUT_PROVIDERS} payloads of {PEER_INFO_BYTES} bytes"
            )
        expr_id, payload_type = self.entries[0]
        if len(expr_id) != 32:
            raise ValueError("STORAGE_INDEX_REPLY expr_id must be 32 bytes")
        body = (
            bytes([self.code.value, providers])
            + self.data
            + expr_id
            + bytes([payload_type])
        )
        if len(body) > MAX_INLINE_MESSAGE_BYTES:
            raise ValueError(
                f"STORAGE_INDEX_REPLY too large ({len(body)} > "
                f"{MAX_INLINE_MESSAGE_BYTES})"
            )
        return body

    @classmethod
    def from_bytes(cls, data: bytes) -> "StorageRequest":
        """Decode a storage request from bytes.

        Args:
            data (bytes): The encoded request bytes.

        Returns:
            StorageRequest: The decoded storage request.
        """
        if len(data) < 1:
            raise ValueError("Too short for StorageRequest (0 bytes)")

        type_val = data[0]
        try:
            req_type = StorageRequestCode(type_val)
        except ValueError:
            raise ValueError(f"Unknown StorageRequestCode: {type_val!r}")

        if req_type == StorageRequestCode.STORAGE_PUT:
            return cls._put_from_bytes(data)

        if req_type == StorageRequestCode.STORAGE_GET:
            return cls._get_from_bytes(data)

        if req_type == StorageRequestCode.STORAGE_INDEX_REQUEST:
            if len(data) != 33:
                raise ValueError(
                    f"STORAGE_INDEX_REQUEST must be 33 bytes ({len(data)} bytes)"
                )
            return cls(code=req_type, after=bytes(data[1:33]))
        if req_type == StorageRequestCode.STORAGE_INDEX_REPLY:
            return cls._index_reply_from_bytes(data)
        raise ValueError(f"Unsupported StorageRequestCode: {req_type!r}")

    @classmethod
    def _get_from_bytes(cls, data: bytes) -> "StorageRequest":
        """Decode a STORAGE_GET request from bytes.

        Args:
            data (bytes): The encoded STORAGE_GET bytes.

        Returns:
            StorageRequest: The decoded storage request.
        """
        if len(data) > MAX_INLINE_MESSAGE_BYTES:
            raise ValueError(
                f"STORAGE_GET too large ({len(data)} > {MAX_INLINE_MESSAGE_BYTES})"
            )
        if len(data) < 1 + GET_HEADER_BYTES:
            raise ValueError(f"STORAGE_GET too short ({len(data)} bytes)")
        count = int.from_bytes(data[1 : 1 + GET_HEADER_BYTES], "big")
        if count < 1:
            raise ValueError("STORAGE_GET count must be at least 1")
        body = data[1 + GET_HEADER_BYTES :]
        entries: list[tuple[bytes, int, bytes | None, bytes]] = []
        pos = 0
        for _ in range(count):
            if pos + GET_ENTRY_BYTES > len(body):
                raise ValueError(
                    f"STORAGE_GET length mismatch (count={count}, body={len(body)} bytes)"
                )
            expr_id = bytes(body[pos : pos + 32])
            resolution = body[pos + 32]
            pos += GET_ENTRY_BYTES
            block_hash = None
            if resolution & SCOPED_FLAG:
                if pos + 32 > len(body):
                    raise ValueError("STORAGE_GET truncated scoped entry")
                resolution &= ~SCOPED_FLAG
                block_hash = bytes(body[pos : pos + 32])
                pos += 32
            shape = b""
            if resolution == RESOLUTION_DYNAMIC:
                shape, pos = _read_shape(body, pos)
                parse_shape(shape)
            elif resolution == RESOLUTION_RADIX_KEY:
                start = pos
                *_, pos = read_radix_key_param(body, pos)
                shape = bytes(body[start:pos])
            elif resolution == RESOLUTION_RADIX_ALL:
                start = pos
                _, pos = read_radix_all_param(body, pos)
                shape = bytes(body[start:pos])
            entries.append((expr_id, resolution, block_hash, shape))
        if pos != len(body):
            raise ValueError(
                f"STORAGE_GET length mismatch (count={count}, body={len(body)} bytes)"
            )
        return cls(StorageRequestCode.STORAGE_GET, entries=entries)

    @classmethod
    def _put_from_bytes(cls, data: bytes) -> "StorageRequest":
        """Decode a STORAGE_PUT request from bytes.

        Args:
            data (bytes): The encoded STORAGE_PUT bytes.

        Returns:
            StorageRequest: The decoded storage request.
        """
        if len(data) > MAX_INLINE_MESSAGE_BYTES:
            raise ValueError(
                f"STORAGE_PUT too large ({len(data)} > {MAX_INLINE_MESSAGE_BYTES})"
            )
        if len(data) < 2:
            raise ValueError(f"STORAGE_PUT too short ({len(data)} bytes)")
        providers = data[1]
        if not 1 <= providers <= MAX_PUT_PROVIDERS:
            raise ValueError(f"STORAGE_PUT provider count must be 1 to {MAX_PUT_PROVIDERS}")
        header_end = 1 + batch_header_bytes(providers)
        if len(data) < header_end:
            raise ValueError(f"STORAGE_PUT too short ({len(data)} bytes)")
        provider_end = 2 + providers * PEER_INFO_BYTES
        provider_payload = data[2:provider_end]
        count = int.from_bytes(data[provider_end:header_end], "big")
        if count < 1:
            raise ValueError("STORAGE_PUT count must be at least 1")
        body = data[header_end:]
        if len(body) != count * BATCH_ENTRY_BYTES:
            raise ValueError(
                f"STORAGE_PUT length mismatch (count={count}, body={len(body)} bytes)"
            )
        entries = [
            (bytes(body[i : i + 32]), body[i + 32])
            for i in range(0, len(body), BATCH_ENTRY_BYTES)
        ]
        return cls(
            StorageRequestCode.STORAGE_PUT,
            provider_payload,
            entries=entries,
        )

    @classmethod
    def _index_reply_from_bytes(cls, data: bytes) -> "StorageRequest":
        """Decode a STORAGE_INDEX_REPLY request from bytes.

        Args:
            data (bytes): The encoded STORAGE_INDEX_REPLY bytes.

        Returns:
            StorageRequest: The decoded storage request.

        Raises:
            ValueError: If the request is malformed.
        """
        if len(data) > MAX_INLINE_MESSAGE_BYTES:
            raise ValueError(
                f"STORAGE_INDEX_REPLY too large ({len(data)} > "
                f"{MAX_INLINE_MESSAGE_BYTES})"
            )
        if len(data) < 2:
            raise ValueError(f"STORAGE_INDEX_REPLY too short ({len(data)} bytes)")
        providers = data[1]
        if providers == 0:
            if len(data) != 2:
                raise ValueError(
                    "an exhausted index reply has exactly 2 bytes "
                    f"({len(data)} bytes)"
                )
            return cls(code=StorageRequestCode.STORAGE_INDEX_REPLY, entries=[])
        if not 1 <= providers <= MAX_PUT_PROVIDERS:
            raise ValueError(
                f"STORAGE_INDEX_REPLY provider count must be 1 to {MAX_PUT_PROVIDERS}"
            )
        expected = 1 + 1 + providers * PEER_INFO_BYTES + 32 + 1
        if len(data) != expected:
            raise ValueError(
                f"STORAGE_INDEX_REPLY length mismatch (expected {expected}, "
                f"got {len(data)} bytes)"
            )
        provider_end = 2 + providers * PEER_INFO_BYTES
        expr_id = bytes(data[provider_end : provider_end + 32])
        payload_type = data[provider_end + 32]
        return cls(
            StorageRequestCode.STORAGE_INDEX_REPLY,
            bytes(data[2:provider_end]),
            entries=[(expr_id, payload_type)],
        )
