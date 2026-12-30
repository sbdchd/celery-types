from __future__ import annotations

import datetime
import errno
import logging
import sys
from collections.abc import Callable, Hashable, Mapping, Sequence
from contextlib import contextmanager
from datetime import timedelta
from threading import Lock
from typing import TYPE_CHECKING, Any, Literal, ParamSpec, Protocol, TypeVar
from weakref import ReferenceType, WeakSet

import amqp.protocol
import celery
import celery.events.state
from celery import Celery, bootsteps, shared_task, signature
from celery._state import get_current_task
from celery.app.log import TaskFormatter
from celery.app.task import Task
from celery.apps.beat import Beat
from celery.backends.base import Backend, BaseKeyValueStoreBackend
from celery.backends.database.session import SessionManager
from celery.backends.redis import RedisBackend
from celery.beat import BeatPidbox, Service
from celery.canvas import Signature, StampingVisitor, chain, chord, group
from celery.contrib.django.task import DjangoTask
from celery.events.receiver import EventReceiver
from celery.exceptions import Reject
from celery.fixups.django import DjangoFixup, DjangoWorkerFixup
from celery.result import (
    AsyncResult,
    EagerResult,
    GroupResult,
    ResultBase,
    allow_join_result,
    denied_join_result,
    result_from_tuple,
)
from celery.schedules import crontab, schedule
from celery.utils.log import ColorFormatter, LoggingProxy, get_task_logger
from celery.utils.nodenames import default_nodename
from celery.utils.sysinfo import (
    AUTO_CONCURRENCY,
    CpuBudget,
    available_cpu_count,
    cgroup_cpu_quota,
    cpu_budget,
    is_auto_concurrency,
)
from celery.worker.request import Request
from celery.worker.state import (
    merge_revoked,
    revoked,
    scheduled_requests,
    task_ready,
    task_reserved,
    task_scheduled,
)
from kombu import Connection, Consumer, Exchange, Producer, Queue, binding
from kombu.mixins import ConsumerMixin
from kombu.transport.native_delayed_delivery import (
    bind_queue_to_native_delayed_delivery_exchange,
    declare_native_delayed_delivery_exchanges_and_queues,
    level_name,
)
from typing_extensions import assert_type, override
from vine import barrier, promise

if TYPE_CHECKING:
    from collections.abc import Iterator
    from weakref import WeakMethod

    from celery.backends.couchbase import CouchbaseBackend
    from celery.contrib.abortable import AbortableTask
    from celery.exceptions import CeleryWarning, DuplicateTaskNameWarning
    from celery.utils.dispatch import Signal
    from celery.worker import WorkController
    from kombu.exceptions import BatchPublishError, KombuError
    from kombu.transport.base import StdChannel

P = ParamSpec("P")
R = TypeVar("R")
app = celery.Celery()

logger = get_task_logger(__name__)


@app.task(bind=True)
def add_2(self: Task[Any, Any], x: int, y: int) -> None:
    logger.info(self.request.id)


@shared_task(name="main.add")
def add(x: int, y: int) -> int:
    return x + y


@app.task(name="main.sub")
def sub(x: int, y: int) -> int:
    return x - y


@shared_task(acks_late=True, acks_on_failure=False, acks_on_timeout=True)
def ack_options(x: int) -> int:
    return x


@app.task(bind=True, retry_on_worker_lost=True)
def retry_options(self: Task[Any, Any], x: int) -> int:
    assert_type(self.acks_on_failure, bool)
    assert_type(self.acks_on_timeout, bool)
    assert_type(self.retry_on_worker_lost, bool)
    return x


def test_app_finalized(celery_app: Celery, *, finalized: bool) -> None:
    assert_type(celery_app.finalized, bool)
    celery_app.finalized = finalized
    assert_type(celery_app.finalized, bool)


def test_app_finalized_rejects_non_boolean(celery_app: Celery) -> None:
    # Expected error: the writable lifecycle flag is boolean, not arbitrary data.
    # Unused-ignore checks catch a regression that widens its type.
    celery_app.finalized = "yes"  # type: ignore[assignment]  # pyright: ignore[reportAttributeAccessIssue]  # ty: ignore[invalid-assignment]


def test_task_send_event(task: Task[P, R]) -> None:
    assert_type(task.send_event("task-progress"), None)
    assert_type(
        task.send_event(
            "task-progress", retry=False, retry_policy={"max_retries": 1}, progress=50
        ),
        None,
    )


def test_task_send_event_override() -> None:
    class MonitoredTask(Task[Any, Any]):
        @override
        def send_event(
            self,
            type_: str,
            retry: bool = True,
            retry_policy: Mapping[str, int] | None = None,
            **fields: Any,
        ) -> None:
            super().send_event(type_, retry=retry, retry_policy=retry_policy, **fields)

    assert_type(MonitoredTask().send_event("task-progress"), None)


def test_task_constructor_signature(func: Callable[P, R]) -> None:
    """
    The constructor form of the task creation decorator passes the function
    signature through to the newly created task.
    """
    task_from_constructor = app.task(func)
    assert_type(task_from_constructor, Task[P, R])


def test_task_decorator_signature(func: Callable[P, R]) -> None:
    """
    The task creation decorator passes the function signature through to the
    newly created task.
    """

    @app.task(max_retries=1)
    def signature_passthrough(*args: P.args, **kwargs: P.kwargs) -> R:
        return func(*args, **kwargs)

    assert_type(signature_passthrough, Task[P, R])


def test_bound_shared_task_decorator_signature() -> None:
    @shared_task(bind=True, name="add")
    def add(self: Task[Any, Any], x: int, *, y: int) -> int:
        return x + y

    assert_type(add.delay(1, y=2), AsyncResult[int])
    add.delay("1", y=2)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


def test_bound_task_decorator_signature(func: Callable[P, R]) -> None:
    """
    The bound task creation decorator creates a new task with a function
    signature that does not include the first `self` parameter.
    """

    @app.task(bind=True)
    def signature_passthrough(
        self: Task[Any, Any], *args: P.args, **kwargs: P.kwargs
    ) -> R:
        return func(*args, **kwargs)

    assert_type(signature_passthrough, Task[P, R])


class Table(Protocol):
    def all(self) -> Iterator[dict[str, object]]: ...


class DB(Protocol):
    @property
    def table(self) -> Table: ...


class DatabaseTask(Task[Any, Any]):
    @property
    def db(self) -> DB:
        raise Exception  # noqa: TRY002


@app.task(base=DatabaseTask)
def process_rows(param_1: int) -> None:
    assert_type(process_rows, DatabaseTask)

    for row in process_rows.db.table.all():
        print(row)


@shared_task(base=DatabaseTask)
def process_rows_2(param_1: int) -> None:
    assert_type(process_rows_2, DatabaseTask)

    for row in process_rows_2.db.table.all():
        print(row)


@shared_task(base=DatabaseTask, bind=True)
def process_rows_3(self: DatabaseTask, param_1: int) -> None:
    assert_type(process_rows_3, DatabaseTask)

    for row in process_rows_3.db.table.all():
        print(row)


# Here, a typeignore is needed so that when the overload stops working correctly,
# pyright and mypy will report that the typeignore is unnecessary.
@shared_task(base=DatabaseTask, bind=True)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
def process_rows_4(self: int, param_1: int) -> None:
    assert_type(process_rows_4, DatabaseTask)

    for row in process_rows_4.db.table.all():
        print(row)


database_app = Celery[DatabaseTask]()


@database_app.task(name="main.process_rows_5")
def process_rows_5(param_1: DatabaseTask) -> None:
    assert_type(process_rows_5, DatabaseTask)
    for row in process_rows_5.db.table.all():
        print(row)


@database_app.task(name="main.process_rows_6", bind=True)
def process_rows_6(self: DatabaseTask, param_1: int) -> None:
    assert_type(process_rows_6, DatabaseTask)

    for row in process_rows_6.db.table.all():
        print(row)


# Here, a typeignore is needed so that when the overload stops working correctly,
# pyright and mypy will report that the typeignore is unnecessary.
@database_app.task(name="main.process_rows_7", bind=True)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
def process_rows_7(self: int, param_1: int) -> None:
    assert_type(process_rows_7, DatabaseTask)

    for row in process_rows_7.db.table.all():
        print(row)


# Here, a typeignore is needed so that when the overload stops working correctly,
# pyright and mypy will report that the typeignore is unnecessary.
@database_app.task(name="main.process_rows_8", bind=True, base=Task[..., None])  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
def binded_task_8_fail(self: int, param_1: int) -> None:
    pass


@database_app.task(name="main.process_rows_8", bind=True, base=Task[[int], None])
def binded_task_8_ok(self: Task[[int], None], param_1: int) -> None:
    assert_type(binded_task_8_ok, Task[[int], None])


@app.task(bind=True, default_retry_delay=10)
def send_twitter_status(self: Task[[str, str], Any], oauth: str, tweet: str) -> None:
    try:
        print("fetch stuff")
    except KeyError as exc:
        raise self.retry(exc=exc, countdown=10)
    except ValueError as exc:
        raise Reject(exc, requeue=False)
    except OSError as exc:
        if exc.errno == errno.ENOMEM:
            raise Reject(exc, requeue=False)

        delivery_info = self.request.delivery_info or {}
        if not delivery_info.get("redelivered"):
            msg = "no reason"
            raise Reject(msg, requeue=True)

    self.update_state(state="SUCCESS", meta={"foo": "bar"})


class HttpNotFoundError(Exception): ...


logger = get_task_logger(__name__)


@app.task(bind=True)
def add_5(self: Task[Any, Any], x: int, y: int) -> int:
    old_outs = sys.stdout, sys.stderr
    rlevel = self.app.conf.worker_redirect_stdouts_level
    try:
        self.app.log.redirect_stdouts_to_logger(logger, rlevel)
        print(f"Adding {x} + {y}")
        return x + y
    finally:
        sys.stdout, sys.stderr = old_outs


app.send_task(name="main.add", args=(1, 2))
app.send_task(name="main.add", args=[1, 2])


@app.task(throws=(KeyError, HttpNotFoundError))
def foo() -> None:
    print("foo")


assert_type(foo.name, str)

app_2 = celery.Celery("worker")

add.chunks(zip(range(100), range(100)), 10).group().skew(start=1, stop=10)()


class MyTask(celery.Task[Any, Any]):
    throws = (ValueError,)

    @override
    def on_failure(
        self,
        exc: Exception,
        task_id: str,
        args: object,
        kwargs: object,
        einfo: object,
    ) -> None:
        print(f"{task_id!r} failed: {exc!r}")

    def foo(self) -> None:
        print("foo")


@app_2.task(base=MyTask)
def add_3(x: int, y: int) -> None:
    raise KeyError


add_3.foo()


def test_task_request_class() -> None:
    class MyRequest(Request):
        pass

    class CustomRequestTask(Task[Any, Any]):
        Request = MyRequest

    assert_type(Task[Any, Any].Request, str | type[Request])
    CustomRequestTask()


def test_celery_set_task_class() -> None:
    class BaseTask(Task[Any, Any]):
        pass

    custom_app = Celery()
    custom_app.Task = BaseTask
    custom_app.Task = int  # type: ignore[assignment]  # pyright: ignore[reportAttributeAccessIssue]  # ty: ignore[invalid-assignment]


def test_celery_register_task() -> None:
    bar = app_2.register_task(MyTask())
    bar.foo()

    baz = app_2.register_task(MyTask)
    baz.foo()


def test_celery_calling_task() -> None:
    signature("tasks.add", args=(2, 2), countdown=10)

    Signature("tasks.add")

    bar = add(x=10, y=100)
    print(bar)
    add.delay(x=10, y=100)
    add.delay(x=10, y=100)
    add.s(10).delay().get()
    add.s(x=10, y=100)
    add.s(10, 100).apply_async()
    add.s(10, 100).apply()
    add.s(10, 100).delay()

    foo = add.s(10, 10) | add.s(10)
    print(foo)

    sub.chunks([], 10).apply_async()

    app.control.broadcast("ping")

    job = celery.group(add.s(5, x) for x in range(10))
    print(job)

    celery.group([add.s(2, 2), add.s(4, 4)])

    celery.group(add.s(1, 1), add.s(1, 2), add.s(1, 3))


def test_backend_5_7_options(
    backend: Backend, kv_backend: BaseKeyValueStoreBackend
) -> None:
    assert_type(backend.supports_result_compression, bool)
    assert_type(backend.supports_failure_expires, bool)
    assert_type(backend.prepare_compression("gzip"), str | None)
    assert_type(backend.prepare_compression(None), str | None)
    assert_type(kv_backend.chord_expires, float | None)


def test_key_value_backend_keys(
    backend: RedisBackend, str_backend: CouchbaseBackend
) -> None:
    key = backend.get_key_for_task("task-id")
    assert_type(key, bytes)
    assert_type(backend.get_key_for_group("group-id"), bytes)
    assert_type(backend.get_key_for_chord("group-id"), bytes)
    assert_type(str_backend.get_key_for_task("task-id"), str)
    backend.set(key, "value")
    backend.get(key)
    backend.mget([key])
    backend.mget(["key"])
    backend.incr(key)
    backend.expire(key, 60)
    backend.delete(key)


def test_group_result_restore(app: Celery) -> None:
    assert_type(GroupResult.restore("group-id"), GroupResult | None)
    restored = app.GroupResult.restore("group-id")
    assert_type(restored, GroupResult | None)
    if restored is not None:
        assert_type(restored, GroupResult)
        restored.save()


def test_group_returns_group_result() -> None:
    job = celery.group(add.s(1, 1), add.s(1, 2))
    assert_type(job.apply_async(), GroupResult)
    assert_type(job.delay(), GroupResult)
    assert_type(job(), GroupResult)
    assert_type(job.apply(), GroupResult)
    assert_type(job.freeze(), GroupResult)
    result = job.apply_async()
    assert_type(result.completed_count(), int)
    result.join(timeout=10)
    result.save()


def test_chunks_returns_group_result() -> None:
    job = add.chunks(zip(range(100), range(100)), 10)
    assert_type(job.apply_async(), GroupResult)
    assert_type(job.delay(), GroupResult)
    assert_type(job(), GroupResult)
    assert_type(
        celery.chunks.apply_chunks(add, zip(range(100), range(100)), 10), GroupResult
    )
    job.apply_async().save()


def test_signature_args_are_writable(sig: Signature[R]) -> None:
    assert_type(sig.args, tuple[Any, ...])
    sig.args = (1, "value")
    sig.args = ()
    assert_type(sig.delay(), AsyncResult[R])


def test_signature_kwargs_are_writable(sig: Signature[R]) -> None:
    assert_type(sig.kwargs, dict[str, Any])
    sig.kwargs = {"value": 1}
    sig.kwargs = {}
    assert_type(sig.delay(), AsyncResult[R])


def test_signature_options_are_writable(sig: Signature[R]) -> None:
    assert_type(sig.options, dict[str, Any])
    sig.options = {"countdown": 1, "label": "example"}
    sig.options = {}
    assert_type(sig.delay(), AsyncResult[R])


def test_signature_argument_assignments_reject_invalid_types(
    sig: Signature[int],
) -> None:
    # Expected type errors: args is a tuple; kwargs and options are dictionaries.
    # If invalid values start passing, unused-ignore checks flag these markers.
    sig.args = 42  # type: ignore[assignment]  # pyright: ignore[reportAttributeAccessIssue]  # ty: ignore[invalid-assignment]
    sig.kwargs = 42  # type: ignore[assignment]  # pyright: ignore[reportAttributeAccessIssue]  # ty: ignore[invalid-assignment]
    sig.options = 42  # type: ignore[assignment]  # pyright: ignore[reportAttributeAccessIssue]  # ty: ignore[invalid-assignment]


def test_signature_set_accepts_custom_options(sig: Signature[R]) -> None:
    assert_type(sig.set(label="example"), Signature[R])
    assert_type(
        sig.set(countdown=1, label="example", custom_metadata={"enabled": True}),
        Signature[R],
    )
    assert_type(sig.set(True, label="example"), Signature[R])


def test_signature_set_checks_known_option_types(sig: Signature[int]) -> None:
    # Custom options must not weaken the types of known options such as countdown.
    # This call must fail; unused-ignore checks flag it if it starts passing.
    sig.set(countdown="soon", label="example")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


def test_stamping_visitor(sig: Signature[Any]) -> None:
    class MonitoringIdVisitor(StampingVisitor):
        @override
        def on_signature(self, sig: Signature[Any], **headers: Any) -> dict[str, Any]:
            return {"monitoring_id": "1", "stamped_headers": ["monitoring_id"]}

    visitor = MonitoringIdVisitor()
    sig.stamp(visitor=visitor)
    group(sig, sig).stamp(visitor)
    chain(sig, sig).stamp(visitor, append_stamps=True)
    chord([sig], sig).stamp(visitor)
    sig.stamp(stamp="your_custom_stamp")

    sig.stamp(visitor="monitoring_id")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


def test_celery_signals() -> None:
    app = Celery()

    app.autodiscover_tasks(packages=["foo", "bar"])
    app.autodiscover_tasks(packages=lambda: ["foo", "bar"])

    @app.on_after_configure.connect
    def setup_periodic_tasks(sender: Celery, **kwargs: object) -> None:
        # Calls test('hello') every 10 seconds.
        sender.add_periodic_task(10.0, test.s("hello"), name="add every 10")

        # Calls test('world') every 30 seconds
        sender.add_periodic_task(30.0, test.s("world"), expires=10)

        # Executes every Monday morning at 7:30 a.m.
        sender.add_periodic_task(
            crontab(hour=7, minute=30, day_of_week=1),
            test.s("Happy Mondays!"),
        )

    @app.task()
    def test(arg: object) -> None:
        print(arg)

    @app.task()
    def add(x: int, y: int) -> None:
        z = x + y
        print(z)

    add.delay(1, 2)


def test_schedule_timezone_and_seconds(app: Celery) -> None:
    assert_type(app.timezone, datetime.tzinfo)
    assert_type(crontab(minute=0, app=app).tz, datetime.tzinfo)
    assert_type(schedule(run_every=0.5, app=app).seconds, float)


def test_covariant_assignment() -> None:
    @app.task()
    def foo() -> None:
        pass

    sig: Signature[None] = foo.s()
    result: AsyncResult[None] = sig.apply_async()
    assert_type(result.args, tuple[Any, ...] | list[Any] | None)

    def test_covariance(
        t: Task[[], object], s: Signature[object], r: AsyncResult[object]
    ) -> None:
        pass

    test_covariance(foo, sig, result)


def test_link() -> None:
    @app.task()
    def foo() -> None:
        pass

    @app.task()
    def bar() -> None:
        pass

    @app.task()
    def baz() -> None:
        pass

    foo.apply_async(link=bar.s(), link_error=bar.s())
    foo.apply(link=bar.s(), link_error=bar.s())

    foo.apply_async(link=[bar.s(), baz.s()], link_error=[bar.s(), baz.s()])
    foo.apply(link=[bar.s(), baz.s()], link_error=[bar.s(), baz.s()])

    foo.s().apply_async(link=bar.s(), link_error=bar.s())
    foo.s().apply(link=bar.s(), link_error=bar.s())

    foo.s().apply_async(link=[bar.s(), baz.s()], link_error=[bar.s(), baz.s()])
    foo.s().apply(link=[bar.s(), baz.s()], link_error=[bar.s(), baz.s()])


def test_apply_async_list_args(task: Task[[int, int], int]) -> None:
    assert_type(task.apply_async([1, 2], countdown=10), AsyncResult[int])
    task.apply_async(args=[1, 2], argsrepr="(<x>, <y>)", kwargsrepr="{}")
    task.apply([1, 2])
    task.s().apply_async([1, 2])
    (task.s() | task.s(1)).apply_async([1, 2])
    # Celery raises TypeError unless args is a list or a tuple.
    task.apply_async("12")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


def run_chord() -> AsyncResult[Any]:
    @app.task()
    def foo() -> None:
        pass

    @app.task()
    def bar() -> None:
        pass

    @app.task()
    def baz() -> None:
        pass

    return chord([foo.s(), bar.s()])(baz.si())


with allow_join_result():
    ...

with denied_join_result():
    ...


def test_celery_top_level_exports() -> None:
    celery.Celery[Task[Any, Any]]
    celery.Signature[Any]
    celery.Task[Any, Any]
    celery.chain
    celery.chord
    celery.chunks
    celery.current_app
    celery.current_task
    celery.group
    celery.local
    celery.shared_task
    celery.signature
    celery.uuid
    celery.xmap
    celery.xstarmap


def test_get_current_task() -> None:
    task = get_current_task()
    assert_type(task, Task[Any, Any] | None)
    if task is not None:
        assert_type(task.request.id, str | None)


def test_djangotask(task: DjangoTask[[int, int], Any]) -> None:
    task.delay_on_commit(1, 2)
    task.apply_async_on_commit((1, 2), countdown=10.0)


def test_djangotask_base_decorator_signature(func: Callable[P, R]) -> None:
    """
    `base=DjangoTask` keeps the function signature on the new task, unlike an
    arbitrary `base=` which can only name the bare base type.
    """

    @shared_task(base=DjangoTask)
    def shared_passthrough(*args: P.args, **kwargs: P.kwargs) -> R:
        return func(*args, **kwargs)

    @app.task(base=DjangoTask)
    def app_passthrough(*args: P.args, **kwargs: P.kwargs) -> R:
        return func(*args, **kwargs)

    assert_type(shared_passthrough, DjangoTask[P, R])
    assert_type(app_passthrough, DjangoTask[P, R])


@shared_task(base=DjangoTask)
def add_on_commit(x: int, y: int) -> int:
    return x + y


def test_djangotask_base_methods() -> None:
    assert_type(add_on_commit.delay_on_commit(1, 2), None)
    assert_type(add_on_commit.apply_async_on_commit((1, 2), countdown=10.0), None)


def test_djangotask_base_bound_decorator_signature(func: Callable[P, R]) -> None:
    @shared_task(base=DjangoTask, bind=True)
    def shared_passthrough(
        self: DjangoTask[Any, Any], *args: P.args, **kwargs: P.kwargs
    ) -> R:
        return func(*args, **kwargs)

    @app.task(base=DjangoTask, bind=True)
    def app_passthrough(
        self: DjangoTask[Any, Any], *args: P.args, **kwargs: P.kwargs
    ) -> R:
        return func(*args, **kwargs)

    assert_type(shared_passthrough, DjangoTask[P, R])
    assert_type(app_passthrough, DjangoTask[P, R])


django_app = Celery[DjangoTask[Any, Any]]()


def test_djangotask_app_constructor_signature(func: Callable[P, R]) -> None:
    task_from_constructor = django_app.task(func)
    assert_type(task_from_constructor, DjangoTask[P, R])


def test_djangotask_app_decorator_signature(func: Callable[P, R]) -> None:
    @django_app.task(max_retries=1)
    def signature_passthrough(*args: P.args, **kwargs: P.kwargs) -> R:
        return func(*args, **kwargs)

    assert_type(signature_passthrough, DjangoTask[P, R])


def test_djangotask_app_bound_decorator_signature(func: Callable[P, R]) -> None:
    @django_app.task(bind=True)
    def signature_passthrough(
        self: DjangoTask[Any, Any], *args: P.args, **kwargs: P.kwargs
    ) -> R:
        return func(*args, **kwargs)

    assert_type(signature_passthrough, DjangoTask[P, R])


@django_app.task
def add_on_commit_2(x: int, y: int) -> int:
    return x + y


def test_djangotask_app_methods() -> None:
    assert_type(add_on_commit_2.delay_on_commit(1, 2), None)
    assert_type(add_on_commit_2.apply_async_on_commit((1, 2), countdown=10.0), None)


def test_push_request(task: Task[[int, int], None]) -> None:
    # push_request builds a `Context` from its fields, not the task's arguments.
    task.push_request(retries=3)
    task.push_request({"id": "abc"}, retries=1)
    task.pop_request()


def test_beat_service_remote_control() -> None:
    # Service takes the beat remote-control options added in celery 5.7,
    # and BeatPidbox is the mailbox node that answers `celery inspect ping`
    # for beat.
    service = Service(app, remote_control=True, hostname="beat@host")
    assert_type(service.remote_control, bool)
    assert_type(service.hostname, str | None)
    assert_type(service.schedule_filename, str)
    pidbox = BeatPidbox(service)
    assert_type(pidbox.service, Service)
    assert_type(pidbox.app, Celery)
    assert_type(pidbox.hostname, str)
    assert_type(pidbox.max_tick_age, float)
    assert_type(pidbox.tick_age(), float | None)
    assert_type(pidbox.is_stale(), bool)
    assert_type(pidbox.fanout_support(), tuple[bool, Any])


def test_beat_remote_control_options() -> None:
    # celery 5.7: `celery beat --enable-remote-control -n NAME` passes these
    # through to apps.beat.Beat, and the settings turn it on from config.
    Celery(beat_enable_remote_control=True, beat_remote_control_max_tick_age=600.0)
    Celery(beat_remote_control_max_tick_age=None)
    Beat(app=app, remote_control=True, hostname="celerybeat@%h").run()
    Beat(app=app, remote_control=None, hostname=None)
    assert_type(default_nodename("host"), str)
    assert_type(default_nodename("host", "celerybeat"), str)


def test_abortabletask(task: AbortableTask[[], None]) -> None:
    task.is_aborted()


@app.task(bind=True)
def add_6(self: Task[Any, Any], x: int, y: int) -> None:
    # `Context.children` holds the `AsyncResult`s of any subtasks started by
    # this task (populated via `Task.add_trail`), not their string ids.
    assert_type(self.request.children, list[AsyncResult[Any]])
    for child in self.request.children:
        assert_type(child, AsyncResult[Any])


def test_async_result_as_list(result: AsyncResult[None]) -> None:
    assert_type(result.as_list(), list[str])


def test_async_result_children(result: AsyncResult[R]) -> None:
    assert_type(
        result.children,
        list[AsyncResult[Any] | GroupResult | tuple[object, ...] | list[object]] | None,
    )
    for child in result.children or []:
        # Narrow away serialized metadata before using the result-object API.
        if isinstance(child, (AsyncResult, GroupResult)):
            assert_type(child.id, str | None)
            assert_type(child.ready(), bool)


def test_async_result_state_and_status(result: AsyncResult[R]) -> None:
    assert_type(result.state, str)
    assert_type(result.status, str)
    assert_type(result.state == "REVOKED", bool)
    assert_type(result.status == "PROGRESS", bool)


def test_eager_result_state_and_status(result: EagerResult[R]) -> None:
    assert_type(result.state, str)
    assert_type(result.status, str)
    assert_type(result.state == "REVOKED", bool)
    assert_type(result.status == "PROGRESS", bool)


def test_async_result_traceback(result: AsyncResult[R]) -> None:
    traceback = result.traceback
    assert_type(traceback, str | None)
    if traceback is not None:
        assert_type(traceback.splitlines(), list[str])


def test_eager_result_traceback(result: EagerResult[R]) -> None:
    traceback = result.traceback
    assert_type(traceback, str | None)
    if traceback is not None:
        assert_type(traceback.splitlines(), list[str])


def test_async_result_reduce_args(result: AsyncResult[R]) -> None:
    assert_type(
        result.__reduce_args__(), tuple[str, Backend, None, None, ResultBase | None]
    )
    assert_type(result.__copy__(), AsyncResult[R])


def test_eager_result_reduce_args(result: EagerResult[R]) -> None:
    # Failed eager tasks serialize their captured exception as the result payload.
    # Older versions omit the final task-name argument.
    assert_type(
        result.__reduce_args__(),
        tuple[str, R | BaseException, str, str | None]
        | tuple[str, R | BaseException, str, str | None, str | None],
    )
    assert_type(result.__copy__(), EagerResult[R])


def test_async_result_transport_tuple(result: AsyncResult[R]) -> None:
    data = result.as_tuple()
    header, children = data
    task_id, parent = header
    assert_type(task_id, str)
    assert_type(children, None)
    assert_type(result_from_tuple(data), AsyncResult[Any])
    if parent is not None:
        restored_parent: ResultBase = result_from_tuple(parent)
        assert_type(restored_parent.parent, ResultBase | None)


def test_group_result_transport_tuple(group: GroupResult, leaf: AsyncResult[R]) -> None:
    data = group.as_tuple()
    header, children = data
    group_id, _parent = header
    assert_type(group_id, str | None)
    assert_type(result_from_tuple(data), GroupResult)
    children.append(leaf.as_tuple())
    for child in children:
        assert_type(result_from_tuple(child), AsyncResult[Any] | GroupResult)


def test_result_from_tuple_preserves_result_objects(
    result: AsyncResult[R], eager: EagerResult[R], group: GroupResult, base: ResultBase
) -> None:
    assert_type(result_from_tuple(result), AsyncResult[R])
    assert_type(result_from_tuple(eager), EagerResult[R])
    assert_type(result_from_tuple(group), GroupResult)
    assert_type(result_from_tuple(base), ResultBase)


def test_result_from_tuple_accepts_dynamic_data(
    data: tuple[object, ...] | list[object], result: AsyncResult[R]
) -> None:
    assert_type(result_from_tuple(data), AsyncResult[Any] | GroupResult)
    for child in result.children or []:
        assert_type(result_from_tuple(child), AsyncResult[Any] | GroupResult)


def test_result_from_tuple_recognizes_tuple_kinds(result: AsyncResult[R]) -> None:
    assert_type(result_from_tuple(("leaf-id", None)), AsyncResult[Any])
    assert_type(result_from_tuple(("empty-group-id", [])), GroupResult)
    assert_type(result_from_tuple((None, [])), GroupResult)
    children = [result.as_tuple()]
    assert_type(result_from_tuple((("group-id", None), children)), GroupResult)


def test_result_from_tuple_rejects_scalar_inputs() -> None:
    # Expected type errors: only result objects or tuple/list records are valid.
    # Unused-ignore checks catch a regression that starts accepting scalars.
    result_from_tuple("not-a-record")  # type: ignore[call-overload]  # pyright: ignore[reportCallIssue, reportArgumentType]  # ty: ignore[no-matching-overload]
    result_from_tuple(None)  # type: ignore[call-overload]  # pyright: ignore[reportCallIssue, reportArgumentType]  # ty: ignore[no-matching-overload]


def test_django_fixup(fixup: DjangoFixup) -> None:
    assert_type(fixup.install(), DjangoFixup)
    assert_type(fixup.autodiscover_tasks(), list[str])
    assert_type(fixup.worker_fixup, DjangoWorkerFixup)
    fixup.worker_fixup = DjangoWorkerFixup(fixup.app)


def test_django_worker_fixup(worker_fixup: DjangoWorkerFixup) -> None:
    assert_type(worker_fixup.install(), DjangoWorkerFixup)
    assert_type(worker_fixup.db_reuse_max, int | None)
    worker_fixup.validate_models()
    worker_fixup.close_database()
    worker_fixup.close_cache()


def test_event_state_workers_and_tasks(state: celery.events.state.State) -> None:
    for hostname, worker in state.workers.items():
        assert_type(hostname, str)
        assert_type(worker, celery.events.state.Worker)
    assert_type(state.tasks.get("uuid"), celery.events.state.Task | None)
    assert_type(
        state.tasks_by_type["proj.tasks.add"], WeakSet[celery.events.state.Task]
    )
    assert_type(
        state.tasks_by_worker["worker1.example.com"], WeakSet[celery.events.state.Task]
    )
    state.tasks_by_type("proj.tasks.add", limit=10)


def test_signal_dispatch_ids(
    signal: Signal, receiver: Callable[P, R], custom_uid: Hashable
) -> None:
    dispatch_ids: tuple[Hashable | None, ...] = (
        "receiver",
        42,
        ("receiver", 42),
        None,
        custom_uid,
    )
    for dispatch_uid in dispatch_ids:
        assert_type(signal.connect(receiver, dispatch_uid=dispatch_uid), Callable[P, R])
        assert_type(signal.connect(dispatch_uid=dispatch_uid)(receiver), Callable[P, R])
        assert_type(signal.disconnect(receiver, dispatch_uid=dispatch_uid), bool)

    assert_type(signal.connect(receiver), Callable[P, R])
    assert_type(signal.connect()(receiver), Callable[P, R])
    assert_type(signal.disconnect(receiver), bool)


def test_signal_dispatch_ids_reject_unhashable_values(
    signal: Signal, receiver: Callable[..., object]
) -> None:
    # Expected errors in mypy/pyright: dispatch IDs must be hashable, not lists/dicts.
    # ty currently misses these errors; no ty ignores are needed.
    # Unused-ignore checks flag a regression if the other checkers accept them.
    signal.connect(receiver, dispatch_uid=[1])  # type: ignore[call-overload]  # pyright: ignore[reportArgumentType]
    signal.connect(dispatch_uid={"id": 1})  # type: ignore[call-overload]  # pyright: ignore[reportArgumentType]
    signal.disconnect(receiver, dispatch_uid=[1])  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]


def test_signal_lock(signal: Signal) -> None:
    lock = signal.lock
    assert_type(lock, Lock)
    acquired = lock.acquire(blocking=False)
    assert_type(acquired, bool)
    if acquired:
        lock.release()
    with lock:
        assert_type(lock.locked(), bool)


def test_signal_receiver_entries(signal: Signal) -> None:
    assert_type(
        signal.receivers,
        list[
            tuple[
                tuple[Hashable, Hashable],
                Callable[..., Any] | ReferenceType[Callable[..., Any]],
            ]
        ],
    )


def test_signal_receiver_storage_types(
    signal: Signal,
    receiver: Callable[..., int],
    weak_receiver: ReferenceType[Callable[..., int]],
    bound_receiver: WeakMethod[Callable[..., str]],
) -> None:
    # Check the internal storage shapes, not a replacement for connect().
    signal.receivers = [
        ((1, 2), receiver),
        ((("dispatch", 1), "sender"), weak_receiver),
        ((b"dispatch", b"sender"), bound_receiver),
    ]


def test_producer_batch(connection: Connection) -> None:
    producer = Producer(connection)
    assert_type(producer.supports_batch_publish, bool)
    with producer.batch(max_size=100) as batch:
        assert_type(batch.max_size, int)
        producer.publish({"hello": "world"}, routing_key="queue")
        assert_type(batch.flush(), None)
    with producer.batch():
        producer.publish(b"payload", routing_key="queue")


def test_batch_publish_error(exc: BatchPublishError) -> KombuError:
    return exc


def test_log_levels_accept_names_and_numbers(app: Celery) -> None:
    # Celery passes every loglevel through mlevel(), so names and numbers both work.
    app.log.setup(loglevel="INFO")
    app.log.setup(loglevel=logging.INFO)
    app.log.setup_logging_subsystem(loglevel="INFO")
    app.log.setup_logging_subsystem(loglevel=logging.INFO)
    app.log.redirect_stdouts("WARNING")
    app.log.redirect_stdouts(logging.WARNING)
    LoggingProxy(get_task_logger(__name__), "INFO")
    LoggingProxy(get_task_logger(__name__), logging.INFO)


def test_task_request_time_limits(task: Task[Any, Any]) -> None:
    assert_type(task.request.time_limit, float | None)
    assert_type(task.request.soft_time_limit, float | None)


def test_settings_assignment(app: Celery) -> None:
    app.conf.broker_url = "redis://localhost:6379/0"
    app.conf.broker_url = ["amqp://host1//", "amqp://host2//"]
    app.conf.broker_read_url = "amqp://user:pass@broker.example.com:56721"
    app.conf.broker_write_url = "amqp://user:pass@broker.example.com:56722"
    app.conf.result_backend = "redis://localhost:6379/0"
    app.conf.task_default_exchange = "tasks"
    app.conf.task_default_routing_key = "task.default"
    app.conf.timezone = "Europe/London"
    app.conf.timezone = 1  # type: ignore[assignment]  # pyright: ignore[reportAttributeAccessIssue]  # ty: ignore[invalid-assignment]


def test_log_datefmt(app: Celery) -> None:
    # Celery 5.7: worker_log_datefmt / worker_task_log_datefmt
    assert_type(app.log.datefmt, str | None)
    assert_type(app.log.task_datefmt, str | None)
    TaskFormatter("%(asctime)s %(task_name)s %(message)s", datefmt="%H:%M:%S")
    ColorFormatter("%(asctime)s %(message)s", use_color=False, datefmt="%H:%M:%S")
    app.log.setup_logging_subsystem(datefmt="%H:%M:%S")


def test_duplicate_task_name_warning(
    warning: DuplicateTaskNameWarning,
) -> CeleryWarning:
    return warning


def test_worker_pool_start_method(worker: WorkController) -> None:
    Celery(worker_pool_start_method="fork")
    Celery(worker_pool_start_method="spawn")
    worker.setup_defaults(pool_start_method="fork")
    worker.setup_defaults(pool_start_method="spawn")
    worker.setup_defaults(pool_start_method=None)
    assert_type(worker.pool_start_method, Literal["fork", "spawn"] | None)


def test_worker_concurrency_auto(worker: WorkController) -> None:
    Celery(worker_concurrency="auto")
    Celery(worker_concurrency=4)
    worker.setup_defaults(concurrency="auto")
    assert_type(AUTO_CONCURRENCY, Literal["auto"])
    assert_type(is_auto_concurrency(" AUTO "), bool)
    assert_type(available_cpu_count(), int)
    assert_type(cgroup_cpu_quota(), float | None)
    budget = cpu_budget(use_cgroup_quota=False)
    assert_type(budget, CpuBudget)
    assert_type(budget.count, int)
    assert_type(budget.available, int)
    assert_type(budget.quota, float | None)


def test_bootstep_requires(app: Celery) -> None:
    class DeadlockDetection(bootsteps.StartStopStep):
        requires = {"celery.worker.components:Timer"}  # noqa: RUF012

    class ExampleStep(bootsteps.ConsumerStep):
        requires = ("celery.worker.consumer.connection:Connection", DeadlockDetection)

    app.steps["worker"].add(DeadlockDetection)
    app.steps["consumer"].add(ExampleStep)


def test_async_result_exists(result: AsyncResult[int], backend: Backend) -> None:
    assert_type(result.exists(), bool)
    assert_type(backend.task_result_exists("task-id"), bool)


def test_native_delayed_delivery_prefix(connection: Connection, queue: Queue) -> None:
    # kombu 5.7: an optional prefix namespaces the delayed exchanges and queues.
    declare_native_delayed_delivery_exchanges_and_queues(connection, "quorum")
    declare_native_delayed_delivery_exchanges_and_queues(
        connection, "quorum", "my_prefix"
    )
    bind_queue_to_native_delayed_delivery_exchange(connection, queue, prefix=None)
    bind_queue_to_native_delayed_delivery_exchange(connection, queue, "my_prefix")
    assert_type(level_name(27), str)
    assert_type(level_name(27, "my_prefix"), str)


def test_celery_5_7_expiry_and_retry_settings() -> None:
    # Celery 5.7 settings: separate expiry for chord bookkeeping and for
    # failed results, and retrying tasks whose worker process died.
    Celery(
        result_chord_expires=timedelta(hours=6),
        result_failure_expires=7 * 24 * 3600,
        task_retry_on_worker_lost=True,
    )
    Celery(result_chord_expires=None, result_failure_expires=0)
    Celery(task_retry_on_worker_lost="yes")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


def test_celery_5_7_ack_pool_log_and_engine_settings() -> None:
    # Celery 5.7 settings that were still unchecked extra keyword arguments.
    def register_do_connect(engine: Any) -> None: ...

    Celery(
        task_acks_on_failure=False,
        task_acks_on_timeout=True,
        task_repr_maxlevels=5,
        broker_pool_acquire_timeout=120,
        database_engine_callback=register_do_connect,
        worker_log_datefmt="%Y-%m-%d %H:%M:%S",
        worker_task_log_datefmt="%H:%M:%S",
    )
    # None is the documented default (or "no limit" for task_repr_maxlevels)
    Celery(
        task_acks_on_failure=None,
        task_acks_on_timeout=None,
        task_repr_maxlevels=None,
        broker_pool_acquire_timeout=None,
        database_engine_callback=None,
        worker_log_datefmt=None,
        worker_task_log_datefmt=None,
    )
    Celery(database_engine_callback="myapp.db:register_do_connect")
    Celery(task_acks_on_failure="no")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    Celery(broker_pool_acquire_timeout="120")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]

    SessionManager()
    SessionManager(engine_callback=register_do_connect)


def test_connection_callable_password(app: Celery) -> None:
    # kombu 5.7: a callable password is called on each (re)connect, so an
    # expiring token can be refreshed.
    def fetch_token() -> str:
        return "token"

    conn = Connection("amqp://guest@localhost//", password=fetch_token)
    assert_type(conn.password, str | Callable[[], str] | None)
    app.connection(password=fetch_token)


def test_consumer_mixin_generators_and_context_managers() -> None:
    class Worker(ConsumerMixin):
        def __init__(self, connection: Connection) -> None:
            self.connection = connection

        @override
        def get_consumers(
            self, Consumer: Callable[..., Consumer], channel: StdChannel
        ) -> list[Consumer]:
            return [Consumer(queues=[Queue("tasks")])]

        @override
        @contextmanager
        def extra_context(
            self, connection: Connection, channel: StdChannel
        ) -> Iterator[None]:
            with super().extra_context(connection, channel):
                yield

    worker = Worker(Connection("memory://"))
    for event in worker.consume(limit=1, timeout=1):
        assert_type(event, None)
    with worker.establish_connection() as connection:
        assert_type(connection, Connection)
    with worker.consumer_context() as (connection, _channel, consumers):
        assert_type(connection, Connection)
        assert_type(consumers, Sequence[Consumer])
    with worker.Consumer() as (connection, _channel, consumers):
        assert_type(connection, Connection)
        assert_type(consumers, Sequence[Consumer])


def test_event_receiver_consume(app: Celery) -> None:
    with app.connection_for_read() as connection:
        receiver = EventReceiver(connection, handlers={"*": print}, app=app)
        for event in receiver.consume(limit=1, timeout=1):
            assert_type(event, None)
        for event in receiver.itercapture(limit=1, timeout=1):
            assert_type(event, None)
        with receiver.establish_connection() as conn:
            assert_type(conn, Connection)
        with receiver.consumer_context(wakeup=False) as (conn, _channel, consumers):
            assert_type(conn, Connection)
            assert_type(consumers, list[Consumer])


def test_queue_bindings() -> None:
    media_exchange = Exchange("media", type="direct")
    bindings = [
        binding(media_exchange, routing_key="media.video"),
        binding(media_exchange, routing_key="media.image"),
    ]
    queue = Queue("media", bindings)
    assert_type(queue.bindings, set[binding])
    Queue("media", tuple(bindings))
    Queue("media", set(bindings))
    Queue("media", bindings=queue.bindings)
    Queue("media", media_exchange, routing_key="media.video")

    Queue("media", ["media.video"])  # type: ignore[list-item]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


def test_queue_declare_result(queue: Queue) -> None:
    result = queue.queue_declare(passive=True)
    assert_type(result, amqp.protocol.queue_declare_ok_t)
    assert_type(result.message_count, int)
    _name, messages, _consumers = result
    assert_type(messages, int)
    assert_type(
        queue.queue_declare(nowait=True), amqp.protocol.queue_declare_ok_t | None
    )


def test_barrier_methods_return_none(callback: Callable[..., None]) -> None:
    group = barrier()
    assert_type(group.add(promise()), None)
    assert_type(group.then(callback), None)


def test_celery_5_7_scheduled_requests() -> None:
    # Celery 5.7 tracks requests that wait for their ETA/countdown.
    request = object()
    task_scheduled(request)
    assert_type(request in scheduled_requests, bool)
    task_reserved(request, discard_scheduled_request=scheduled_requests.discard)
    task_ready(request, discard_scheduled_request=scheduled_requests.discard)


def test_celery_5_7_merge_revoked() -> None:
    merge_revoked(["task-id"])
    merge_revoked({"task-id": 1.5})
    merge_revoked(revoked)


def test_celery_5_7_config_source_silent() -> None:
    Celery(config_source="celeryconfig", config_source_silent=True)
    Celery(config_source_silent="yes")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


def test_celery_5_7_chord_header_delay(app: Celery) -> None:
    header = celery.group(add.s(1, 2))
    chord(header, app=app).run(header, add.s(3), (), header_delay={"countdown": 10})


def test_celery_5_7_redis_backend_set_expires(app: Celery) -> None:
    backend = RedisBackend(app=app)
    backend.set("key", "value", expires=60)
    backend.set("key", "value", max_retries=3)
