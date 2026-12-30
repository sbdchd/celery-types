# celery-types 
[![PyPI](https://img.shields.io/pypi/v/celery-types.svg)](https://pypi.org/project/celery-types/)
[![Downloads](https://static.pepy.tech/personalized-badge/celery-types?period=month&units=international_system&left_color=black&right_color=orange&left_text=PyPI%20downloads%20per%20month)](https://pepy.tech/project/celery-types)
![PyPI - Types](https://img.shields.io/pypi/types/celery-types)
[![image](https://img.shields.io/pypi/pyversions/celery-types.svg)](https://pypi.python.org/pypi/celery-types)
[![uv](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json)](https://github.com/astral-sh/uv)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)


Type stubs for celery related projects:

- [`celery`](https://github.com/celery/celery)
- [`django-celery-results`](https://github.com/celery/django-celery-results)
- [`amqp`](http://github.com/celery/py-amqp)
- [`kombu`](https://github.com/celery/kombu)
- [`billiard`](https://github.com/celery/billiard)
- [`vine`](https://github.com/celery/vine)
- [`ephem`](https://github.com/brandon-rhodes/pyephem)

## install

```shell
pip install celery-types
```

## Task typing examples

### Server: decorate the task

`@app.task` keeps the function's parameter and return types as `Task[P, R]`.
Calling `delay` checks the same parameters and returns `AsyncResult[R]`.

```python
from __future__ import annotations

from celery import Celery
from celery.result import AsyncResult

app = Celery("server")


@app.task(name="example.add")
def add(a: int, b: int) -> int:
    return a + b


def queue_add(a: int, b: int) -> AsyncResult[int]:
    return add.delay(a, b)
```

### Client: call a task by name

A client without the task implementation can use `app.signature("example.add")`.
A name-based call returns `Signature[Any]`. The single type parameter of
`Signature` describes the result, and `apply_async` accepts raw keyword
arguments as `dict[str, Any]`. Use a typed wrapper to check callers' arguments
and a cast to declare the result type agreed with the worker.

```python
from __future__ import annotations

from typing import cast

from celery import Celery, Signature
from celery.result import AsyncResult

app = Celery("client")


def send_add(a: int, b: int) -> AsyncResult[int]:
    signature = cast("Signature[int]", app.signature("example.add"))
    return signature.apply_async(kwargs={"a": a, "b": b})
```

## dev

### initial setup

```shell
# install uv (https://docs.astral.sh/uv/)
curl -LsSf https://astral.sh/uv/install.sh | sh
```

### regular development

```shell
uv sync
```
```shell
# run formatting, linting, and typechecking
s/lint
```
or
```shell
uv run ruff check --fix
uv run ruff format
uv run basedpyright typings tests
uv run mypy tests
uv run ty typings tests
```
```shell
# build and publish
uv build && uv publish
```

### pre-commit

The project uses [pre-commit](https://pre-commit.com/) for code quality checks:

```shell
# install pre-commit hooks
uv run prek install

# run all checks manually
uv run prek run --all-files
```

### tooling

- [ruff](https://docs.astral.sh/ruff/) — formatting and linting
- [basedpyright](https://docs.basedpyright.com/) — type checking
- [mypy](https://mypy.readthedocs.io/) — type checking
- [ty](https://docs.astral.sh/ty/) — type checking

## related

- <https://github.com/sbdchd/django-types>
- <https://github.com/sbdchd/djangorestframework-types>
- <https://github.com/sbdchd/mongo-types>
- <https://github.com/sbdchd/msgpack-types>
