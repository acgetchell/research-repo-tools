"""Scoped pytest substitutions and explicit call histories for consumer fixtures."""

import os
from collections.abc import Callable, Generator, Iterable, Mapping, MutableMapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

import pytest


def deny_stat_once(monkeypatch: pytest.MonkeyPatch, target: Path) -> None:
    """Fail one metadata lookup while allowing subsequent recovery and inspection."""
    stat = os.stat

    def check(path, *args, **kwargs):
        if path == target:
            monkeypatch.setattr(os, "stat", stat)
            raise PermissionError("metadata unavailable")
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", check)


@contextmanager
def substitute[T](path: str, replacement: T, *, raising: bool = True) -> Generator[T]:
    """Limit a dotted-name substitution to a single operation, including ExitStack scopes."""
    with pytest.MonkeyPatch.context() as scope:
        scope.setattr(path, replacement, raising=raising)
        yield replacement


@contextmanager
def attribute[T](owner: object, name: str, replacement: T, *, raising: bool = True) -> Generator[T]:
    with pytest.MonkeyPatch.context() as scope:
        scope.setattr(owner, name, replacement, raising=raising)
        yield replacement


@contextmanager
def temporary_mapping(mapping: MutableMapping[Any, Any], values: Mapping[Any, Any], *, clear: bool = False) -> Generator[None]:
    """Restore changes made by the operation itself as well as the supplied keys."""
    original = dict(mapping)
    try:
        if clear:
            mapping.clear()
        mapping.update(values)
        yield
    finally:
        mapping.clear()
        mapping.update(original)


def returns[T](value: T) -> Callable[..., T]:
    def respond(*args, **kwargs):
        return value

    return respond


def raises(error: BaseException) -> Callable[..., Any]:
    def fail(*args, **kwargs):
        raise error

    return fail


def scripted(values: Iterable[Any]) -> Callable[..., Any]:
    """Consume one scripted result per attempt and fail on unexpected retries."""
    remaining = iter(values)

    def respond(*args, **kwargs):
        try:
            value = next(remaining)
        except StopIteration:
            raise AssertionError("unexpected extra attempt") from None
        if isinstance(value, BaseException):
            raise value
        return value

    return respond


class Call(NamedTuple):
    args: tuple[Any, ...]
    kwargs: dict[str, Any]


def expected_call(*args, **kwargs) -> Call:
    return Call(args, kwargs)


@dataclass
class Recorder:
    """Record arguments even when the supplied operation fails."""

    action: Callable[..., Any] = returns(None)
    calls: list[Call] = field(default_factory=list, init=False)

    def __call__(self, *args, **kwargs) -> Any:
        self.calls.append(Call(args, kwargs))
        return self.action(*args, **kwargs)
