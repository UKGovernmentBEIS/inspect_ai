"""Tests for format_traceback caching (issue #4316)."""

import sys
from unittest.mock import patch

import pytest

from inspect_ai._util.rich import (
    _TRACEBACK_CACHE_MAX_SIZE,
    _traceback_cache,
    format_traceback,
    rich_traceback,
)


def _make_exc() -> tuple:
    try:
        raise ConnectionError("API timeout: model endpoint unreachable")
    except ConnectionError:
        return sys.exc_info()


def setup_function() -> None:
    _traceback_cache.clear()


def test_format_traceback_returns_text_and_ansi() -> None:
    exc_type, exc_value, exc_tb = _make_exc()
    text, ansi = format_traceback(exc_type, exc_value, exc_tb)
    assert "ConnectionError" in text
    assert "ConnectionError" in ansi


def test_format_traceback_caches_repeated_calls() -> None:
    exc_type, exc_value, exc_tb = _make_exc()

    # Count renders rather than timing them: a cache hit still builds its key
    # from the traceback text, so its cost against a first call depends on the
    # machine and its load (a pause during the hits can fail a timing check
    # while the cache works).
    with patch("inspect_ai._util.rich.rich_traceback", wraps=rich_traceback) as render:
        first = format_traceback(exc_type, exc_value, exc_tb)
        for _ in range(49):
            assert format_traceback(exc_type, exc_value, exc_tb) == first

    # The first call renders; the other 49 are cache hits
    assert render.call_count == 1


def test_format_traceback_cache_keyed_by_traceback_text() -> None:
    try:
        raise ValueError("error A")
    except ValueError:
        exc_a = sys.exc_info()

    try:
        raise RuntimeError("error B")
    except RuntimeError:
        exc_b = sys.exc_info()

    text_a, ansi_a = format_traceback(*exc_a)
    text_b, ansi_b = format_traceback(*exc_b)

    # Different errors produce different results
    assert text_a != text_b
    assert ansi_a != ansi_b
    # Both cached separately
    assert len(_traceback_cache) == 2


def test_format_traceback_same_result_on_cache_hit() -> None:
    exc_type, exc_value, exc_tb = _make_exc()
    result1 = format_traceback(exc_type, exc_value, exc_tb)
    result2 = format_traceback(exc_type, exc_value, exc_tb)
    assert result1 == result2


def test_format_traceback_not_cached_with_traceback_locals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("INSPECT_TRACEBACK_LOCALS", "1")
    exc_type, exc_value, exc_tb = _make_exc()
    format_traceback(exc_type, exc_value, exc_tb)
    assert len(_traceback_cache) == 0


def test_format_traceback_cache_evicts_lru() -> None:
    for i in range(_TRACEBACK_CACHE_MAX_SIZE + 5):
        try:
            raise ValueError(f"error {i}")
        except ValueError:
            format_traceback(*sys.exc_info())

    assert len(_traceback_cache) == _TRACEBACK_CACHE_MAX_SIZE
    # oldest entries evicted, newest retained
    assert not any("error 0" in key for key in _traceback_cache)
    assert any(
        f"error {_TRACEBACK_CACHE_MAX_SIZE + 4}" in key for key in _traceback_cache
    )
