from logging import Logger, LogRecord
from typing import Any, ClassVar

from celery.app.base import Celery
from celery.utils.log import ColorFormatter, LoggingProxy
from celery.utils.term import colored
from typing_extensions import override

__all__ = ("Logging", "TaskFormatter")

class TaskFormatter(ColorFormatter):
    @override
    def format(self, record: LogRecord) -> str: ...

class Logging:
    app: Celery
    loglevel: int
    format: str
    task_format: str
    datefmt: str | None
    task_datefmt: str | None
    colorize: bool
    def __init__(self, app: Celery) -> None: ...
    def setup(
        self,
        loglevel: int | str | None = ...,
        logfile: str | None = ...,
        redirect_stdouts: bool = ...,
        redirect_level: str = ...,
        colorize: bool | None = ...,
        hostname: str | None = ...,
    ) -> list[tuple[Any, Any]]: ...
    def redirect_stdouts(
        self, loglevel: int | str | None = ..., name: str = ...
    ) -> None: ...
    def setup_logging_subsystem(
        self,
        loglevel: int | str | None = ...,
        logfile: Any | None = ...,
        format: str | None = ...,
        colorize: bool | None = ...,
        hostname: str | None = ...,
        datefmt: str | None = ...,
        **kwargs: Any,
    ) -> Any: ...
    def setup_task_loggers(
        self,
        loglevel: int | str | None = ...,
        logfile: Any | None = ...,
        format: str | None = ...,
        colorize: bool | None = ...,
        propagate: bool = ...,
        datefmt: str | None = ...,
        **kwargs: Any,
    ) -> Logger: ...
    def redirect_stdouts_to_logger(
        self,
        logger: Logger,
        loglevel: int | str | None = ...,
        stdout: bool = ...,
        stderr: bool = ...,
    ) -> LoggingProxy: ...
    def supports_color(
        self, colorize: bool | None = ..., logfile: Any | None = ...
    ) -> bool: ...
    def colored(
        self, logfile: Any | None = ..., enabled: bool | None = ...
    ) -> colored: ...  # ty: ignore[invalid-type-form]
    def setup_handlers(
        self,
        logger: Logger,
        logfile: Any,
        format: str,
        colorize: bool,
        formatter: Any = ...,
        datefmt: str | None = ...,
        **kwargs: Any,
    ) -> Logger: ...
    def get_default_logger(self, name: str = ..., **kwargs: Any) -> Logger: ...
    already_setup: ClassVar[bool]
