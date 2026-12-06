import os
from typing import Any, Final, NamedTuple

__all__ = (
    "AUTO_CONCURRENCY",
    "CpuBudget",
    "available_cpu_count",
    "cgroup_cpu_quota",
    "cpu_budget",
    "df",
    "is_auto_concurrency",
    "load_average",
)

AUTO_CONCURRENCY: Final = "auto"

def is_auto_concurrency(value: object) -> bool: ...
def available_cpu_count() -> int: ...
def cgroup_cpu_quota() -> float | None: ...

class CpuBudget(NamedTuple):
    count: int  # type: ignore[assignment]  # pyright: ignore[reportIncompatibleMethodOverride]
    available: int
    quota: float | None

def cpu_budget(use_cgroup_quota: bool = True) -> CpuBudget: ...
def load_average() -> tuple[float, float, float] | None: ...

class df:
    def __init__(self, path: str | bytes | os.PathLike[Any]) -> None: ...
    @property
    def available(self) -> float: ...
    @property
    def capacity(self) -> int: ...
    @property
    def stat(self) -> os.statvfs_result: ...
    @property
    def total_blocks(self) -> float: ...
