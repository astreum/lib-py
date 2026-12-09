from enum import IntEnum


class StorageRequestCode(IntEnum):
    STORAGE_GET = 0
    STORAGE_PUT = 1
    STORAGE_INDEX_REQUEST = 2
    STORAGE_INDEX_REPLY = 3
