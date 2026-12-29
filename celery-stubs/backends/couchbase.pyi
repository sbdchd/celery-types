from typing import Any

from celery.backends.base import KeyValueStoreBackend
from typing_extensions import override

__all__ = ("CouchbaseBackend",)

class CouchbaseBackend(KeyValueStoreBackend):
    bucket: str
    host: str
    port: int
    username: str | None
    password: str | None
    quiet: bool
    timeout: float
    key_t: type[str]  # type: ignore[assignment]  # pyright: ignore[reportIncompatibleMethodOverride]

    @property
    def connection(self) -> Any: ...
    def __init__(self, url: str | None = None, *args: Any, **kwargs: Any) -> None: ...
    @override
    def get_key_for_chord(self, group_id: str, key: str = "") -> str: ...  # type: ignore[override]  # pyright: ignore[reportIncompatibleMethodOverride]  # ty: ignore[invalid-method-override]
    @override
    def get_key_for_group(self, group_id: str, key: str = "") -> str: ...  # type: ignore[override]  # pyright: ignore[reportIncompatibleMethodOverride]  # ty: ignore[invalid-method-override]
    @override
    def get_key_for_task(self, task_id: str, key: str = "") -> str: ...  # type: ignore[override]  # pyright: ignore[reportIncompatibleMethodOverride]  # ty: ignore[invalid-method-override]
