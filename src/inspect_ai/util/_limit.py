from __future__ import annotations

import abc
import ast
import itertools
import logging
import math
import operator
import re
from contextlib import AbstractContextManager, ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from types import TracebackType
from typing import (
    TYPE_CHECKING,
    Callable,
    Generic,
    Iterable,
    Iterator,
    Literal,
    Mapping,
    NamedTuple,
    Sequence,
    TypeAlias,
    TypeVar,
)

import anyio
from pydantic import BaseModel, ConfigDict, Field, field_validator
from typing_extensions import Self, override

from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.logger import warn_once
from inspect_ai._util.working import SampleTiming, sample_timing, sample_wait

if TYPE_CHECKING:
    # These imports are used as type hints only - prevent circular imports.
    from inspect_ai.log._samples import ActiveSample
    from inspect_ai.model._model import Model
    from inspect_ai.model._model_output import ModelUsage
    from inspect_ai.solver._task_state import TaskState


logger = logging.getLogger(__name__)
TNode = TypeVar("TNode", bound="_Node")


class LimitExceededError(Exception):
    """Exception raised when a limit is exceeded.

    In some scenarios this error may be raised when `value >= limit` to
    prevent another operation which is guaranteed to exceed the limit from being
    wastefully performed.

    Args:
       type: Type of limit exceeded.
       value: Value compared to.
       limit: Limit applied.
       message (str | None): Optional. Human readable message.
       source (Limit | None): Optional. The `Limit` instance which was responsible for raising this error.
       limits (Sequence[LimitExceededError] | None): Optional. The limit errors
         this error combines, when several limits were reached together. Its other
         fields should be those of the first of them in `limits` order. The
         errors as given become this error's `__cause__`, an exception group,
         so that their histories stay reachable from it.
    """

    def __init__(
        self,
        type: Literal[
            "message", "time", "working", "token", "turn", "cost", "operator", "custom"
        ],
        *,
        value: float,
        limit: float,
        message: str | None = None,
        source: Limit | None = None,
        limits: Sequence[LimitExceededError] | None = None,
    ) -> None:
        self.type = type
        self.value = value
        self.value_str = self._format_float_or_int(value)
        self.limit = limit
        self.limit_str = self._format_float_or_int(limit)
        self.message = message or f"Exceeded {type} limit: {limit:,}"
        self.source = source
        self._limits = _ordered_limit_errors(limits) if limits else None
        super().__init__(self.message)
        if limits:
            self.__cause__ = ExceptionGroup("limits", list(limits))

    @property
    def limits(self) -> list[LimitExceededError]:
        """Every limit this error stands for; `[self]` for one limit.

        Ordered by when each limit was entered, the earliest first, then the
        limits with no entry order (a time or working limit, or an error with
        no `source`) in the order they arrived. Each limit appears once.
        """
        return list(self._limits) if self._limits is not None else [self]

    def with_state(self, state: TaskState) -> LimitExceededError:
        warn_once(
            logger,
            "LimitExceededError.with_state() is deprecated (no longer required).",
        )
        return self

    def _format_float_or_int(self, value: float | int) -> str:
        if isinstance(value, int):
            return f"{value:,}"
        else:
            return f"{value:,.2f}"


def _ordered_limit_errors(
    errors: Iterable[LimitExceededError],
) -> list[LimitExceededError]:
    """Flatten combined errors, keep one error per limit, and order them.

    Errors with a source are one per source node (the first to arrive); the
    order is by entry number, then the errors with none in arrival order.
    """
    unique: list[LimitExceededError] = []
    seen: set[int] = set()
    for error in errors:
        for member in error.limits:
            key = id(member.source) if member.source is not None else id(member)
            if key not in seen:
                seen.add(key)
                unique.append(member)
    return sorted(unique, key=_entry_order)


def _entry_order(error: LimitExceededError) -> tuple[bool, int]:
    entry = error.source._entry_number if isinstance(error.source, _Node) else None
    return (entry is None, entry or 0)


def _combine_limit_errors(
    errors: Sequence[LimitExceededError],
) -> LimitExceededError | None:
    """One error for `errors`: the only error itself, or a new error for their limits."""
    if not errors:
        return None
    if len(errors) == 1:
        return errors[0]
    return _error_for_limits(errors)


def _error_for_limits(errors: Sequence[LimitExceededError]) -> LimitExceededError:
    """A new error for the limits in `errors`, with the first limit's fields."""
    primary = _ordered_limit_errors(errors)[0]
    return LimitExceededError(
        primary.type,
        value=primary.value,
        limit=primary.limit,
        message=primary.message,
        source=primary.source,
        limits=errors,
    )


def _limit_error_leaves(error: BaseException) -> list[LimitExceededError]:
    if isinstance(error, BaseExceptionGroup):
        return [leaf for e in error.exceptions for leaf in _limit_error_leaves(e)]
    return [error] if isinstance(error, LimitExceededError) else []


def combined_limit_error(error: BaseException) -> LimitExceededError | None:
    """The limit errors in an error, as one error.

    Returns a limit error (bare or combined) unchanged. For an exception
    group, returns `None` when it holds no limit error, and otherwise a new
    error for its limits (one or several), whose `__cause__` is the group so
    that the group's history, and each member's, stays reachable from it.
    Combined members are flattened.

    Args:
      error: A limit error, a combined error, or an exception group.
    """
    if isinstance(error, LimitExceededError):
        return error
    leaves = _limit_error_leaves(error)
    if not leaves:
        return None
    combined = _error_for_limits(leaves)
    combined.__cause__ = error
    return combined


def first_or_combined_limit(error: BaseException) -> BaseException:
    """Reduce an error to its first leaf, or to its limits when that leaf is a limit.

    A group whose first leaf is not a limit error reduces to that leaf; one
    whose first leaf is a limit error reduces to the combined error of every
    limit in the group. An error that is not a group is returned unchanged.

    Args:
      error: The error to reduce.
    """
    first = error
    while isinstance(first, BaseExceptionGroup):
        first = first.exceptions[0]
    if first is error or not isinstance(first, LimitExceededError):
        return first
    combined = combined_limit_error(error)
    assert combined is not None
    return combined


class Limit(abc.ABC):
    """Base class for all limit context managers."""

    def __init__(self) -> None:
        self._entered = False
        # live override source for a sample-root node (attached by
        # inspect_ai.util._limit_overrides.sample_limit_override_scope and
        # resolved by the node's `limit` property); None for ordinary nodes
        self._limit_override: Callable[[], int | None] | None = None

    def _limit_override_value(self) -> int | None:
        """The live override for this node, or ``None`` when none applies."""
        return self._limit_override() if self._limit_override is not None else None

    @abc.abstractmethod
    def __enter__(self) -> Limit:
        pass

    @abc.abstractmethod
    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        pass

    @property
    @abc.abstractmethod
    def limit(self) -> float | None:
        """The value of the limit being applied.

        Can be None which represents no limit.
        """
        pass

    @property
    @abc.abstractmethod
    def usage(self) -> float:
        """The current usage of the resource being limited."""
        pass

    @property
    def remaining(self) -> float | None:
        """The remaining "unused" amount of the resource being limited.

        Returns None if the limit is None.
        """
        if self.limit is None:
            return None
        return self.limit - self.usage

    def _check_reuse(self) -> None:
        if self._entered:
            raise RuntimeError(
                "Each Limit may only be used once in a single 'with' block. Please "
                "create a new instance of the Limit."
            )
        self._entered = True


@contextmanager
def apply_limits(
    limits: list[Limit], catch_errors: bool = False
) -> Iterator[LimitScope]:
    """
    Apply a list of limits within a context manager.

    Optionally catches a `LimitExceededError` raised by the applied limits or by
    limits entered inside the scope, while allowing other limit errors (e.g. the
    Sample's) to propagate.

    When the block ends normally, the token, cost and turn limits in `limits`
    are checked, and those that are exceeded raise as if raised in the block.

    Yields a `LimitScope` object which can be used once the context manager is closed
    to determine which, if any, limits were exceeded.

    Args:
      limits: List of limits to apply while the context manager is open. Should a
        limit be exceeded, a `LimitExceededError` is raised.
      catch_errors: If True, catch a limit error (or an exception group of limit
        errors) whose limits were all applied here or entered inside the scope.
        An error that holds any other limit propagates unchanged. Callers can
        determine whether any limits were exceeded by checking the limit_error
        property of the `LimitScope` object yielded by this function, which holds
        the combined error when several limits raised together (see
        `LimitExceededError.limits`). If False, all `LimitExceededError`
        exceptions will be allowed to propagate.
    """
    limit_scope = LimitScope()
    # Try scope is outside the `with ExitStack()` so that we can catch any errors raised
    # when exiting it (which will be where time_limit() would raise LimitExceededError).
    try:
        with limit_scope_marker() as marker, ExitStack() as stack:
            limit_scope._marker = marker
            for limit in limits:
                stack.enter_context(limit)
            yield limit_scope
            check_limits_at_exit(limits)
    except Exception as e:
        error = _covered_limit_error(e, limits, limit_scope._marker)
        if error is None:
            raise
        limit_scope.limit_error = error
        if not catch_errors:
            raise


def _covered_limit_error(
    error: BaseException, limits: Sequence[Limit], marker: object | None
) -> LimitExceededError | None:
    """The combined error of `error`'s limits when the scope covers all of them.

    `error` is covered when every leaf of it is a `LimitExceededError` and
    every limit in it is one of `limits` or was entered inside the scope with
    `marker`. A limit with no source is never covered.
    """
    if not isinstance(error, (LimitExceededError, BaseExceptionGroup)):
        return None
    leaves = _limit_error_leaves(error)
    if not leaves or len(leaves) != _leaf_count(error):
        return None
    for leaf in leaves:
        for member in leaf.limits:
            source = member.source
            if source is None:
                return None
            if not any(source is limit for limit in limits) and (
                marker is None or not entered_inside(source, marker)
            ):
                return None
    return combined_limit_error(error)


def _leaf_count(error: BaseException) -> int:
    if isinstance(error, BaseExceptionGroup):
        return sum(_leaf_count(e) for e in error.exceptions)
    return 1


class LimitScope:
    """Object returned from `apply_limits()`.

    Used to check which, if any, limits were exceeded.
    """

    def __init__(self) -> None:
        self.limit_error: LimitExceededError | None = None
        # the scope marker the limits entered inside the scope record
        self._marker: object | None = None


_scope_markers: ContextVar[tuple[object, ...]] = ContextVar(
    "limit_scope_markers", default=()
)
"""Markers of the scopes enclosing the current context, outermost first."""

_entry_numbers = itertools.count(1)
"""Entry numbers of token, cost, turn and message limits, across kinds and tasks."""


@contextmanager
def limit_scope_marker() -> Iterator[object]:
    """Open a scope that the limits entered inside it record.

    Every limit entered while the scope is open, in this context or in a task
    started inside it, records the scope's marker (and those of the scopes
    around it). A sibling task's limits do not. See `entered_inside()`.
    """
    marker = object()
    token = _scope_markers.set(_scope_markers.get() + (marker,))
    try:
        yield marker
    finally:
        _scope_markers.reset(token)


def entered_inside(limit: Limit, marker: object) -> bool:
    """Whether a limit was entered inside the scope with this marker."""
    return isinstance(limit, _Node) and marker in limit._scope_markers


@dataclass
class SampleLimits:
    """Data class to hold the limits applied to a Sample.

    This is used to return the limits from `sample_limits()`.
    """

    token: Limit
    """Token limit."""

    cost: Limit
    """Cost limit."""

    message: Limit
    """Message limit."""

    turn: Limit
    """Turn limit."""

    working: Limit
    """Working limit."""

    time: Limit
    """Time limit."""


def sample_limits() -> SampleLimits:
    """Get the top-level limits applied to the current `Sample`."""
    # if there is _sample_limit_data recorded then the limit trees have
    # gone out of scope for the sample so we just return that snapshot
    limit_data = _sample_limit_data.get()
    if limit_data is not None:
        return limit_data

    def require_root(tree: _Tree[TNode], name: str) -> TNode:
        root = _tree_root(tree)
        if root is None:
            raise RuntimeError(
                f"No {name} limit node found. Is there a running sample?"
            )
        return root

    return SampleLimits(
        token=require_root(token_limit_tree, "token"),
        cost=require_root(cost_limit_tree, "cost"),
        message=require_root(message_limit_tree, "message"),
        turn=require_root(turn_limit_tree, "turn"),
        working=require_root(working_limit_tree, "working"),
        time=require_root(time_limit_tree, "time"),
    )


def record_sample_limit_data(message_usage: float) -> None:
    current_limits = sample_limits()
    _sample_limit_data.set(
        SampleLimits(
            token=_LimitData(current_limits.token),
            cost=_LimitData(current_limits.cost),
            message=_LimitData(current_limits.message, usage=message_usage),
            turn=_LimitData(current_limits.turn),
            working=_LimitData(current_limits.working),
            time=_LimitData(current_limits.time),
        )
    )


def reset_sample_limit_data() -> None:
    """Clear any previously recorded sample limit snapshot.

    Called at the start of each sample attempt. A sample retried via
    `retry_on_error` re-runs in the same context that `record_sample_limit_data`
    populated at the end of the prior attempt; without a reset, `sample_limits()`
    (and everything built on it) would keep returning the prior attempt's frozen
    snapshot instead of reading the new attempt's live limit trees.
    """
    _sample_limit_data.set(None)


_sample_limit_data: ContextVar[SampleLimits | None] = ContextVar(
    "SampleLimitData", default=None
)


def _tree_root(tree: _Tree[TNode]) -> TNode | None:
    """Outermost (root) node of a limit tree, or `None` when the tree is empty."""
    node = tree.get()
    if node is None:
        return None
    while node.parent is not None:
        node = node.parent
    return node


def token_limit_usage() -> int | None:
    """Metered token usage for the current sample's token limit.

    Returns the computed metered value for the outermost token limit,
    respecting the limit's `type` (`all` meters total tokens, `output` meters
    output tokens, and a formula meters its floored result). Returns `None`
    when no token limit ceiling is configured (an unlimited sample) or when
    there is no active token limit scope. Tokens consumed while limits are
    suspended (see `suspend_token_limit()`) are not metered.

    This is snapshot-aware: it reflects the live value while the sample is
    running and the final value after the sample's limit scopes have closed.
    """
    data = _sample_limit_data.get()
    root: Limit | None = (
        data.token if data is not None else _tree_root(token_limit_tree)
    )
    if root is None or root.limit is None:
        return None
    return int(root.usage)


def turn_count() -> int | None:
    """Turn count for the current sample.

    Returns the number of turns recorded against the outermost turn limit
    (a turn being one top-level `generate()` call), or `None` when there is
    no active turn limit scope. Turns taken while limits are suspended (see
    `suspend_turn_limit()`) are not counted.

    This is snapshot-aware: it reflects the live value while the sample is
    running and the final value after the sample's limit scopes have closed.
    """
    data = _sample_limit_data.get()
    root: Limit | None = data.turn if data is not None else _tree_root(turn_limit_tree)
    return int(root.usage) if root is not None else None


_TOKEN_FORMULA_VARS = ("input", "output")
"""Variables available in a token limit metering formula."""

_TOKEN_FORMULA_BINOPS: dict[type[ast.operator], Callable[[float, float], float]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}
_TOKEN_FORMULA_UNARYOPS: dict[type[ast.unaryop], Callable[[float], float]] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}


def _compile_token_formula(
    formula: str,
) -> Callable[[Mapping[str, float]], float]:
    """Parse and validate an arithmetic token metering formula.

    Supports `+ - * /`, parentheses, unary minus, numeric literals, and the
    variables in `_TOKEN_FORMULA_VARS`. The formula is validated eagerly (so an
    invalid formula raises `ValueError` at construction, not mid-run) and a
    closure evaluating it against a variable mapping is returned.

    Args:
      formula: Arithmetic expression, e.g. "(input * 0.1) + output".
    """
    try:
        tree = ast.parse(formula, mode="eval")
    except SyntaxError as ex:
        raise ValueError(f"token limit: invalid formula {formula!r}: {ex.msg}") from ex

    def validate(node: ast.AST) -> None:
        if isinstance(node, ast.Expression):
            validate(node.body)
        elif isinstance(node, ast.BinOp) and type(node.op) in _TOKEN_FORMULA_BINOPS:
            validate(node.left)
            validate(node.right)
        elif isinstance(node, ast.UnaryOp) and type(node.op) in _TOKEN_FORMULA_UNARYOPS:
            validate(node.operand)
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, (int, float))
            and not isinstance(node.value, bool)
        ):
            if not math.isfinite(node.value):
                raise ValueError(
                    f"token limit: non-finite constant {node.value} in formula "
                    f"{formula!r}"
                )
        elif isinstance(node, ast.Name):
            if node.id not in _TOKEN_FORMULA_VARS:
                raise ValueError(
                    f"token limit: unknown variable {node.id!r} in formula "
                    f"{formula!r} (allowed: {', '.join(_TOKEN_FORMULA_VARS)})"
                )
        else:
            raise ValueError(
                f"token limit: unsupported expression in formula {formula!r}"
            )

    validate(tree)

    def evaluate(node: ast.AST, vars: Mapping[str, float]) -> float:
        if isinstance(node, ast.Expression):
            return evaluate(node.body, vars)
        if isinstance(node, ast.BinOp):
            return _TOKEN_FORMULA_BINOPS[type(node.op)](
                evaluate(node.left, vars), evaluate(node.right, vars)
            )
        if isinstance(node, ast.UnaryOp):
            return _TOKEN_FORMULA_UNARYOPS[type(node.op)](evaluate(node.operand, vars))
        if isinstance(node, ast.Constant):
            assert isinstance(node.value, (int, float))
            return float(node.value)
        assert isinstance(node, ast.Name)
        return vars[node.id]

    def compiled(vars: Mapping[str, float]) -> float:
        try:
            return evaluate(tree, vars)
        except ZeroDivisionError as ex:
            raise ValueError(
                f"token limit: division by zero evaluating formula {formula!r}"
            ) from ex

    return compiled


class _TokenMetering:
    """Derives the metered token count for a token limit `type`.

    `type` is either a keyword ("all" → total tokens, "output" → output tokens)
    or an arithmetic formula over `input`/`output` (see `_compile_token_formula`).
    """

    def __init__(self, type: str) -> None:
        self._type = type
        self._formula: Callable[[Mapping[str, float]], float] | None = (
            None if type in ("all", "output") else _compile_token_formula(type)
        )

    def value(self, usage: ModelUsage) -> int:
        if self._type == "all":
            return usage.total_tokens
        if self._type == "output":
            return usage.output_tokens
        assert self._formula is not None
        # `input` is the true prompt size (including cached tokens, which the
        # `input_tokens` field excludes); `output` includes reasoning tokens.
        input_tokens = (
            usage.input_tokens
            + (usage.input_tokens_cache_read or 0)
            + (usage.input_tokens_cache_write or 0)
        )
        result = self._formula({"input": input_tokens, "output": usage.output_tokens})
        if not math.isfinite(result):
            raise ValueError(
                f"token limit: formula {self._type!r} produced a non-finite value "
                f"({result})"
            )
        return math.floor(result)


class TokenLimit(BaseModel):
    """Specification of a token limit (count plus which tokens are metered)."""

    model_config = ConfigDict(extra="forbid")

    tokens: int = Field(ge=0)
    """Maximum number of tokens."""

    type: str = Field(default="all")
    """Which tokens are metered.

    Either a keyword ("all" counts total tokens, "output" counts only output
    tokens, which include reasoning tokens) or an arithmetic formula over the
    variables `input` and `output`, e.g. "(input * 0.1) + output". In a formula,
    `input` is the true prompt size (including cached tokens) and `output`
    includes reasoning tokens; the result is floored to an integer.
    """

    @field_validator("type")
    @classmethod
    def _validate_type(cls, value: str) -> str:
        # constructs the metering (compiling any formula) to reject invalid
        # types/formulas at model construction rather than mid-run
        _TokenMetering(value)
        return value


_TOKEN_COUNT_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([kmb]?)\s*$", re.IGNORECASE)
_TOKEN_LIMIT_UNITS = {"k": 1_000, "m": 1_000_000, "b": 1_000_000_000}


def parse_token_limit(value: str) -> int | TokenLimit:
    """Parse a token limit string.

    The format is `[<type>:]<number>[k|m|b]` (case-insensitive), e.g.
    `500000`, `500k`, `1m`, or `output:1m`. Suffixes are decimal
    (`k` = 1,000, `m` = 1,000,000, `b` = 1,000,000,000) and decimal numbers
    are allowed as long as the result is a whole number of tokens.

    `<type>` is either a keyword (`all` or `output`) or an arithmetic formula
    over `input`/`output` (see `TokenLimit`), e.g. `(input*0.1)+output:1m`.

    Args:
      value: String to parse.

    Returns:
      A plain `int` for limits which meter all tokens, otherwise a `TokenLimit`.
    """
    # a formula never contains a colon, so the type/formula (if any) is
    # everything before the final colon and the count is everything after
    if ":" in value:
        type_prefix, count = value.rsplit(":", 1)
        type_prefix = type_prefix.strip()
    else:
        type_prefix, count = "all", value

    m = _TOKEN_COUNT_RE.match(count)
    if m is None:
        raise ValueError(
            f"token limit: expected [<type>:]<number>[k|m|b], got {value!r}"
        )
    number, unit = m.groups()
    tokens = float(number) * (_TOKEN_LIMIT_UNITS[unit.lower()] if unit else 1)
    if not tokens.is_integer():
        raise ValueError(
            f"token limit: must resolve to a whole number of tokens, got {value!r}"
        )

    if type_prefix.lower() == "all":
        return int(tokens)
    # "output" keyword (case-insensitive) or a formula; _TokenMetering validates
    type = "output" if type_prefix.lower() == "output" else type_prefix
    return TokenLimit(tokens=int(tokens), type=type)


def resolve_token_limit(
    value: int | str | TokenLimit | None,
) -> int | TokenLimit | None:
    """Normalize a token limit value to its canonical form.

    Strings are parsed with `parse_token_limit()`; a `TokenLimit` which meters
    all tokens is collapsed to a plain `int` (so that e.g. serialized configs
    only carry the richer form when output-metering is actually used).

    Args:
      value: Token limit value to normalize.
    """
    if isinstance(value, str):
        value = parse_token_limit(value)
    if isinstance(value, TokenLimit) and value.type == "all":
        return value.tokens
    return value


class TokenLimitFields(NamedTuple):
    """Decomposed form of a token limit (numeric limit plus metering type).

    Used for config storage where the numeric limit must remain a plain `int`
    for backwards compatibility (e.g. `EvalConfig`).
    """

    tokens: int | None
    type: str | None
    """Metering type (None indicates "all")."""


def token_limit_fields(value: int | str | TokenLimit | None) -> TokenLimitFields:
    """Decompose a token limit into a numeric limit and metering type.

    The type field is None (rather than "all") when all tokens are metered, so
    that serialized configs only carry a type when output-metering is used.

    Args:
      value: Token limit value to decompose.
    """
    resolved = resolve_token_limit(value)
    if isinstance(resolved, TokenLimit):
        return TokenLimitFields(tokens=resolved.tokens, type=resolved.type)
    return TokenLimitFields(tokens=resolved, type=None)


def token_limit(
    limit: int | TokenLimit | None,
    type: str = "all",
) -> _TokenLimit:
    """Limits the total number of tokens which can be used.

    The counter starts when the context manager is opened and ends when it is closed.

    These limits can be stacked.

    Each model call records its tokens against every active token limit, then
    the token, cost and turn limits are checked together. When a limit is
    exceeded, a `LimitExceededError` is raised; several limits can raise as one
    error (see `LimitExceededError.limits`). Once the limit is reached, later
    requests to the provider in its scope are refused. Calls already in flight
    can take token usage past the limit.

    Args:
      limit: The maximum number of tokens that can be used while the context manager is
        open. Tokens used before the context manager was opened are not counted. A value
        of None means unlimited tokens. Can also be a `TokenLimit` which specifies both
        the count and the metering type (in which case `type` may not also be passed).
      type: Which tokens are metered. Either a keyword ("all" — total tokens, the
        default; "output" — output tokens only, which include reasoning tokens) or an
        arithmetic formula over the variables `input` and `output`, e.g.
        "(input * 0.1) + output". In a formula, `input` is the true prompt size
        (including cached tokens) and `output` includes reasoning tokens; the result is
        floored to an integer. Use a formula whose value does not fall as tokens are
        used, such as a sum of `input` and `output` with non-negative weights.
    """
    if isinstance(limit, TokenLimit):
        if type != "all":
            raise ValueError(
                "Pass 'type' via either TokenLimit or the 'type' parameter, not both."
            )
        return _TokenLimit(limit.tokens, type=limit.type)
    return _TokenLimit(limit, type=type)


def record_model_usage(usage: ModelUsage) -> None:
    """Record model usage against any active token limits.

    Does not check if the limit has been exceeded.

    No-op when token limits are suspended (see `suspend_token_limit()`).
    """
    if token_limit_tree.is_suspended():
        return
    node = token_limit_tree.get()
    if node is None:
        return
    node.record(usage)


def check_token_limit(raise_for_equal: bool = False) -> None:
    """Check if the current token usage exceeds _any_ of the token limits.

    Within the current execution context (e.g. async task) and its parent contexts only.

    Note that all active token limits are checked, not just the most recent one.

    No-op when token limits are suspended (see `suspend_token_limit()`).

    Args:
      raise_for_equal: If True, also raise when usage equals a limit (used before a
        model call, which is guaranteed to exceed a limit that has been reached).
    """
    if token_limit_tree.is_suspended():
        return
    node = token_limit_tree.get()
    if node is None:
        return
    node.check(raise_for_equal)


def suspend_token_limit() -> AbstractContextManager[None]:
    """Suspend token limit metering within a block of code.

    While this context manager is open:

    - Token usage is not recorded against any active `token_limit()` scope
      (including sample-level, agent-scoped, and arbitrary block limits).
    - Token limits do not check or refuse the model calls made in the block,
      and calls to `check_token_limit()` are no-ops. Other kinds of limits
      still apply.
    - This applies to any `token_limit()` contexts opened inside the block
      as well — suspension wins over nested limits.

    Useful for running code whose token usage should not count against an
    agent's budget, e.g. one-shot summarization, routing, or auxiliary
    planning calls.

    Example:
        with token_limit(10_000):
            # tokens count against the 10k budget
            await generate()
            with suspend_token_limit():
                # tokens here do not count
                await expensive_summary()
            # tokens count again
            await generate()
    """
    return token_limit_tree.suspended()


def cost_limit(limit: float | None) -> _CostLimit:
    """Limits the total cost (in dollars) which can be used.

    The counter starts when the context manager is opened and ends when it is closed.

    These limits can be stacked.

    Each model call records its cost against every active cost limit, then the
    token, cost and turn limits are checked together. When a limit is exceeded,
    a `LimitExceededError` is raised; several limits can raise as one error
    (see `LimitExceededError.limits`). Once the limit is reached, later
    requests to the provider in its scope are refused. Calls already in flight
    can take spend past the limit.

    A cost limit requires cost data for each model a request is sent to (see
    `set_model_cost()` and `set_model_info()`), and reported usage in each
    successful provider response. Missing required cost data or usage fails
    the sample. Calls made while cost is suspended (see `suspend_cost_limit()`)
    are not metered.

    Args:
      limit: The maximum cost (in dollars) that can be used while the context manager is
        open. A value of None means unlimited cost.
    """
    return _CostLimit(limit)


def record_model_cost(cost: float) -> None:
    """Record model cost against any active cost limits.

    Does not check if the limit has been exceeded.

    No-op when cost limits are suspended (see `suspend_cost_limit()`).
    """
    if cost_limit_tree.is_suspended():
        return
    node = cost_limit_tree.get()
    if node is None:
        return
    node.record(cost)


def check_cost_limit(raise_for_equal: bool = False) -> None:
    """Check if the current cost exceeds _any_ of the cost limits.

    Within the current execution context (e.g. async task) and its parent contexts only.

    Note that all active cost limits are checked, not just the most recent one.

    No-op when cost limits are suspended (see `suspend_cost_limit()`).

    Args:
      raise_for_equal: If True, also raise when cost equals a limit (used before a
        model call, which is guaranteed to exceed a limit that has been reached).
    """
    if cost_limit_tree.is_suspended():
        return
    node = cost_limit_tree.get()
    if node is None:
        return
    node.check(raise_for_equal)


def suspend_cost_limit() -> AbstractContextManager[None]:
    """Suspend cost limit metering within a block of code.

    While this context manager is open:

    - Model cost is not recorded against any active `cost_limit()` scope
      (including sample-level, agent-scoped, and arbitrary block limits).
    - Calls to `check_cost_limit()` are no-ops.
    - This applies to any `cost_limit()` contexts opened inside the block
      as well — suspension wins over nested limits.

    Cost is still recorded in model and role usage. Useful for running
    code whose spend should not count against an agent's budget, e.g.
    monitoring or auxiliary judge calls.

    Example:
        with cost_limit(5.0):
            # cost counts against the $5 budget
            await generate()
            with suspend_cost_limit():
                # cost here does not count
                await judge()
            # cost counts again
            await generate()
    """
    return cost_limit_tree.suspended()


class UnmeteredCallError(PrerequisiteError):
    """A model call under a cost limit that the limit cannot meter.

    Raised before dispatch for a call to a model with no cost data of its
    own, so nothing is spent, and for a provider reply without reported
    usage (see `check_usage_reported()`). It is not a `LimitExceededError`:
    no limit owner catches it, nothing is marked, and it is never retried as
    a model attempt. When it reaches the sample runner the sample fails with
    it.
    """


def under_cost_limit() -> bool:
    """Whether a model call made here is under a cost limit.

    True when cost is not suspended (see `suspend_cost_limit()`) and an
    active cost limit has a budget (a limit that is not `None`).
    """
    if cost_limit_tree.is_suspended():
        return False
    node = cost_limit_tree.get()
    while node is not None:
        if node.limit is not None:
            return True
        node = node.parent
    return False


def usage_reported(usage: ModelUsage | None) -> bool:
    """Whether `usage` is reported, so that a cost limit can meter it.

    Usage is reported when it is present and at least one of its input,
    output, total, cache-read or cache-write counts is above zero.
    `reasoning_tokens` is part of output and `total_cost` is computed by
    Inspect, so neither is read.
    """
    if usage is None:
        return False
    counts = (
        usage.input_tokens,
        usage.output_tokens,
        usage.total_tokens,
        usage.input_tokens_cache_read,
        usage.input_tokens_cache_write,
    )
    return any(count is not None and count > 0 for count in counts)


def check_usage_reported(
    model: Model, usage: ModelUsage | None, rejection: bool = False
) -> None:
    """Refuse a provider reply without reported usage under a cost limit.

    Args:
        model: The model that was called.
        usage: The usage the provider returned for the whole call.
        rejection: Whether the reply is a rejection: an output the provider
            converted from an error it received before any output or usage.
            A rejection is exempt.

    Raises:
        UnmeteredCallError: If the call is under a cost limit (see
            `under_cost_limit()`), is not a rejection, and `usage` is not
            reported (see `usage_reported()`).
    """
    if rejection or usage_reported(usage) or not under_cost_limit():
        return
    raise UnmeteredCallError(
        "cost_limit requires usage for every model call made under it. "
        f"The provider returned a response from '{model}' without usage, so "
        "its cost is unknown. If the model streams its responses, its provider "
        "may not report usage for streams; turn streaming off with "
        "-M streaming=false (-M stream=false for OpenAI-compatible providers "
        "and SageMaker) where the provider accepts it, or see the cost limit "
        "documentation for providers that do not."
    )


def message_limit(limit: int | None) -> _MessageLimit:
    """Limits the number of messages in a conversation.

    The total number of messages in the conversation are compared to the limit (not just
    "new" messages).

    These limits can be stacked.

    This relies on "cooperative" checking - consumers must call check_message_limit()
    themselves whenever the message count is updated.

    When a limit is exceeded, a `LimitExceededError` is raised.

    Args:
      limit: The maximum conversation length (number of messages) allowed while the
        context manager is open. A value of None means unlimited messages.
    """
    return _MessageLimit(limit)


def check_message_limit(count: int, raise_for_equal: bool) -> None:
    """Check if the current message count exceeds the active message limit.

    Only the most recent message limit is checked. Ancestors are not checked.

    Args:
      count: The number of messages in the conversation.
      raise_for_equal: If True, raise an error if the message count is equal to the
        limit, otherwise, only raise an error if the message count is greater than the
        limit.
    """
    node = message_limit_tree.get()
    if node is None:
        return
    node.check(count, raise_for_equal)


def turn_limit(limit: int | None) -> _TurnLimit:
    """Limits the number of turns (model generations) which can be used.

    A "turn" is a single top-level model generation (one call to the model
    that produces an assistant message). This mirrors the upstream notion of
    an agent "turn budget" — distinct from `message_limit()`, which counts all
    messages in the conversation (user, assistant, tool, etc.).

    The counter starts when the context manager is opened and ends when it is
    closed.

    These limits can be stacked.

    Each generation records one turn against every active turn limit, then
    the token, cost and turn limits are checked together. A generation that
    exceeds a token or cost limit still counts as a turn. A limit of N allows N
    generations: once it is reached, later model calls in its scope, including
    `Model.compact()`, are refused with a `LimitExceededError`. Calls already in
    flight, or served from the cache, can take the count past N. Several limits
    can raise as one error (see `LimitExceededError.limits`).

    Args:
      limit: The maximum number of turns that can be used while the context
        manager is open. Turns used before the context manager was opened are
        not counted. A value of None means unlimited turns.
    """
    return _TurnLimit(limit)


def record_turn() -> None:
    """Record a turn (model generation) against any active turn limits.

    Records the turn for the most recent turn limit and its ancestors. Does
    not check if a limit has been exceeded.

    No-op when turn limits are suspended (see `suspend_turn_limit()`).
    """
    if turn_limit_tree.is_suspended():
        return
    node = turn_limit_tree.get()
    if node is None:
        return
    node.record()


def check_turn_limit() -> None:
    """Check if the current turn count exceeds _any_ of the turn limits.

    Within the current execution context (e.g. async task) and its parent
    contexts only.

    Note that all active turn limits are checked, not just the most recent one.

    No-op when turn limits are suspended (see `suspend_turn_limit()`).
    """
    if turn_limit_tree.is_suspended():
        return
    node = turn_limit_tree.get()
    if node is None:
        return
    node.check()


def check_limits(raise_for_equal: bool = False) -> None:
    """Check the token, cost and turn limits active in this context.

    Walks each tree from root to leaf, skipping the kinds that are suspended,
    and raises every limit that has been exceeded: its own error for one
    limit, their combined error (see `LimitExceededError.limits`) for several.
    Each limit that raises records its `SampleLimitEvent`.

    Args:
      raise_for_equal: If True, also raise a limit whose usage equals its value
        (used before a model call, which could only exceed a reached limit).
    """
    nodes: list[_CheckedNode] = []
    for tree in _CHECKED_TREES:
        if not tree.is_suspended():
            nodes.extend(_root_to_leaf(tree.get()))
    _raise_reached(nodes, raise_for_equal)


def check_limits_at_exit(limits: Sequence[Limit]) -> None:
    """Check an owner's own token, cost and turn limits as it ends.

    Raises every one of `limits` that is exceeded (`>`), as `check_limits()`
    raises, without checking their ancestors. Skips other kinds of limits and
    the kinds that are suspended.

    Args:
      limits: The limits the owner entered.
    """
    nodes: list[_CheckedNode] = [
        limit
        for limit in limits
        if isinstance(limit, (_TokenLimit, _CostLimit, _TurnLimit))
        and not _tree_of(limit).is_suspended()
    ]
    _raise_reached(nodes, raise_for_equal=False)


def check_sample_limits_at_exit() -> None:
    """Check the sample's token, cost and turn limits as its solvers end.

    Reads each limit from the root of its tree, as `sample_limits()` does,
    and raises those that are exceeded (see `check_limits_at_exit()`).
    """
    check_limits_at_exit(
        [
            root
            for root in (
                _tree_root(token_limit_tree),
                _tree_root(cost_limit_tree),
                _tree_root(turn_limit_tree),
            )
            if root is not None
        ]
    )


def _root_to_leaf(node: TNode | None) -> list[TNode]:
    nodes: list[TNode] = []
    while node is not None:
        nodes.append(node)
        node = node.parent
    nodes.reverse()
    return nodes


def _raise_reached(nodes: Iterable[_CheckedNode], raise_for_equal: bool) -> None:
    errors: list[LimitExceededError] = []
    for node in nodes:
        try:
            node._check_self(raise_for_equal)
        except LimitExceededError as ex:
            errors.append(ex)
    error = _combine_limit_errors(errors)
    if error is not None:
        raise error


def suspend_turn_limit() -> AbstractContextManager[None]:
    """Suspend turn limit metering within a block of code.

    While this context manager is open:

    - Turns are not recorded against any active `turn_limit()` scope
      (including sample-level, agent-scoped, and arbitrary block limits).
    - Calls to `check_turn_limit()` are no-ops.
    - This applies to any `turn_limit()` contexts opened inside the block
      as well — suspension wins over nested limits.

    Useful for running model generations whose turns should not count against
    an agent's budget, e.g. one-shot summarization, routing, or auxiliary
    planning calls.

    Example:
        with turn_limit(10):
            # generations count against the 10 turn budget
            await generate()
            with suspend_turn_limit():
                # generations here do not count
                await auxiliary_generate()
            # generations count again
            await generate()
    """
    return turn_limit_tree.suspended()


def time_limit(limit: float | None) -> _TimeLimit:
    """Limits the wall clock time which can elapse.

    The timer starts when the context manager is opened and stops when it is closed.

    These limits can be stacked.

    When a limit is exceeded, the code block is cancelled and a `LimitExceededError` is
    raised.

    Uses anyio's cancellation scopes meaning that the operations within the context
    manager block are cancelled if the limit is exceeded. The `LimitExceededError` is
    therefore raised at the level that the `time_limit()` context manager was opened,
    not at the level of the operation which caused the limit to be exceeded (e.g. a call
    to `generate()`). Ensure you handle `LimitExceededError` at the level of opening the context manager.

    Args:
      limit: The maximum number of seconds that can pass while the context manager is
        open. A value of None means unlimited time.
    """
    return _TimeLimit(limit)


def working_limit(limit: float | None) -> _WorkingLimit:
    """Limits the working time which can elapse.

    Working time is the wall clock time minus any waiting time e.g. waiting before
    retrying in response to rate limits or waiting on a semaphore. The sample
    counts as waiting while any known wait is open and no model call, sandbox
    command or tool call is running (not counting commands run with
    `exec_remote()` or inside `sandbox_agent_bridge()`), so other work done
    during a wait (for example a sub-agent's own code or a background process)
    is not charged and working time can undercount. Set a `time_limit()` as well to bound wall
    clock time.

    The timer starts when the context manager is opened and stops when it is closed.

    These limits can be stacked.

    When a limit is exceeded, the code block is cancelled using anyio's cancellation
    scopes and a `LimitExceededError` is raised at the level that the `working_limit()`
    context manager was opened (mirroring `time_limit()`).

    Enforcement depends on execution context:
    - Inside a sample's solvers: checked against sample working time on the
      working-limit monitor's 1 second tick.
    - Inside a sample before solvers start or after solvers end (e.g. hooks or
      scorers): entering `working_limit()` with a non-`None` limit raises
      `RuntimeError` (use `time_limit()` there instead); `working_limit(None)`
      remains allowed.
    - During solver cleanup after the working-limit monitor exits (e.g. shielded
      cleanup in a `finally` block): not enforced (no clock-time deadline and no
      error).
    - Outside any sample (e.g. standalone `run()`, scripts, or tests): enforces
      wall-clock time directly.

    Args:
      limit: The maximum number of seconds of working that can pass while the context
        manager is open. A value of None means unlimited time.
    """
    return _WorkingLimit(limit)


def sample_working_limit(limit: float | None) -> _WorkingLimit:
    """Create the sample-root working limit enforced by `monitor_working_limit()`."""
    return _WorkingLimit(limit, _is_sample_root=True)


def suspend_working_limit() -> AbstractContextManager[None]:
    """Count the time spent in a block of code as waiting time.

    While this context manager is open, the sample counts as waiting, for
    `working_limit()` and for the sample's logged working time, except while
    another task in the sample runs a model call, a sandbox command or a tool
    call (not counting commands run with `exec_remote()` or inside
    `sandbox_agent_bridge()`). Model calls, sandbox commands and tool calls made inside the block
    are not charged.

    Useful for time the agent should not be charged for, such as waiting on a
    person or running a monitor. Inspect already does this for tool approval
    and review.

    Only code in the eval process can call it (not agent code running in a
    sandbox). Outside a running sample it has no effect.

    Because work done during the block is not charged, a sample can run longer
    than its working limit. Set a `time_limit()` as well to bound clock time.

    Example:
        with suspend_working_limit():
            # time spent here is not charged as working time
            await wait_for_operator()
    """
    return sample_wait()


@contextmanager
def suspend_limits() -> Iterator[None]:
    """Suspend cost, token, turn and working limits within a block of code.

    Combines `suspend_cost_limit()`, `suspend_token_limit()`,
    `suspend_turn_limit()` and `suspend_working_limit()`. Useful for work
    that should not be charged to the agent's budget, such as a monitor or
    judge that makes its own model calls.

    Example:
        with suspend_limits():
            # cost, tokens, turns and working time here are not charged
            await run_monitor()
    """
    with (
        suspend_cost_limit(),
        suspend_token_limit(),
        suspend_turn_limit(),
        suspend_working_limit(),
    ):
        yield


def check_working_limit() -> None:
    from inspect_ai.event._sample_limit import SampleLimitEvent
    from inspect_ai.log._transcript import transcript

    error = working_limit_exceeded()
    if error is not None:
        transcript()._event(
            SampleLimitEvent(type="working", message=error.message, limit=error.limit)
        )

        raise error


def monitor_working_limit(interval: float = 1) -> None:
    from inspect_ai.log._samples import sample_active

    # get the active sample
    sample = sample_active()
    if sample is None:
        raise RuntimeError(
            "monitor_working_limit() must be called from a running sample."
        )
    if sample.tg is None:
        raise RuntimeError(
            "monitor_working_limit() must be called after sample has been started."
        )

    root = working_limit_tree.get()
    timing = root._timing if root is not None else sample_timing()
    registry: dict[_WorkingLimit, None] | None = {} if timing is not None else None
    if timing is not None:
        timing._scoped_limits = registry

    # check every second
    async def run() -> None:
        try:
            while True:
                await anyio.sleep(interval)

                # don't continue after the sample is completed or cancelled
                if sample.completed or (
                    sample.tg is not None and sample.tg.cancel_scope.cancel_called
                ):
                    return

                if _check_working_limits(sample, root, registry):
                    return
        finally:
            if timing is not None and timing._scoped_limits is registry:
                timing._scoped_limits = None

    # kick it off
    try:
        sample.tg.start_soon(run)
    except BaseException:
        if timing is not None and timing._scoped_limits is registry:
            timing._scoped_limits = None
        raise


def _check_working_limits(
    sample: ActiveSample,
    root: _WorkingLimit | None,
    scoped_limits: dict[_WorkingLimit, None] | None,
) -> bool:
    """Check the sample root and all active scoped working limits.

    Checks the sample root first so a sample-level limit always takes precedence
    over any inner scoped limit, then checks each active scoped limit in entry
    order and cancels its cancel scope when exceeded. When an outer and inner
    unshielded scope are both cancelled, anyio delivers only the outermost
    cancel scope; shielded cleanup scopes and detached background tasks still
    enforce their own limits independently.

    Returns `True` if the sample root limit was exceeded and
    `sample.limit_exceeded()` was called.
    """
    if root is not None:
        root_error = root._check_self()
        if root_error is not None:
            sample.limit_exceeded(root_error)
            return True

    if scoped_limits is not None:
        for node in list(scoped_limits):
            cancel_scope = node._cancel_scope
            if cancel_scope is None or cancel_scope.cancel_called:
                continue
            if node._check_self() is not None:
                cancel_scope.cancel()

    return False


def working_limit_exceeded() -> LimitExceededError | None:
    node = working_limit_tree.get()
    if node is None:
        return None
    return node.check()


class _Tree(Generic[TNode]):
    """A tree data structure of limit nodes.

    Each node has a pointer to its parent, or None if it is a root node.

    Each additional context manager inserts a new child node into the tree. The fact
    that there can be multiple execution contexts is what makes this a tree rather than
    a stack and why a context variable is used to store the leaf node.
    """

    def __init__(self, id: str, *, numbered: bool) -> None:
        self._leaf_node: ContextVar[TNode | None] = ContextVar(id, default=None)
        self._suspended: ContextVar[int] = ContextVar(f"{id}_suspended", default=0)
        # whether this kind's nodes get an entry number
        self._numbered = numbered

    def get(self) -> TNode | None:
        return self._leaf_node.get()

    def push(self, new_node: TNode) -> None:
        current_leaf = self._leaf_node.get()
        new_node.parent = current_leaf
        new_node._scope_markers = _scope_markers.get()
        if self._numbered:
            new_node._entry_number = next(_entry_numbers)
        self._leaf_node.set(new_node)

    def pop(self) -> TNode:
        current_leaf = self._leaf_node.get()
        if current_leaf is None:
            raise RuntimeError("Limit tree is empty. Cannot pop from an empty tree.")
        self._leaf_node.set(current_leaf.parent)
        return current_leaf

    def is_suspended(self) -> bool:
        return self._suspended.get() > 0

    @contextmanager
    def suspended(self) -> Iterator[None]:
        token = self._suspended.set(self._suspended.get() + 1)
        try:
            yield
        finally:
            self._suspended.reset(token)


token_limit_tree: _Tree[_TokenLimit] = _Tree("token_limit_tree", numbered=True)
cost_limit_tree: _Tree[_CostLimit] = _Tree("cost_limit_tree", numbered=True)
message_limit_tree: _Tree[_MessageLimit] = _Tree("message_limit_tree", numbered=True)
turn_limit_tree: _Tree[_TurnLimit] = _Tree("turn_limit_tree", numbered=True)
working_limit_tree: _Tree[_WorkingLimit] = _Tree("working_limit_tree", numbered=False)
time_limit_tree: _Tree[_TimeLimit] = _Tree("time_limit_tree", numbered=False)

_CheckedNode: TypeAlias = "_TokenLimit | _CostLimit | _TurnLimit"
_CHECKED_TREES: tuple[
    _Tree[_TokenLimit] | _Tree[_CostLimit] | _Tree[_TurnLimit], ...
] = (
    token_limit_tree,
    cost_limit_tree,
    turn_limit_tree,
)
"""The trees `check_limits()` checks, in this order."""


def _tree_of(
    node: _TokenLimit | _CostLimit | _TurnLimit,
) -> _Tree[_TokenLimit] | _Tree[_CostLimit] | _Tree[_TurnLimit]:
    if isinstance(node, _TokenLimit):
        return token_limit_tree
    if isinstance(node, _CostLimit):
        return cost_limit_tree
    return turn_limit_tree


class _Node:
    """Mixin for objects used as nodes in a limit tree.

    This allows us to have an "internal" parent property which is not exported as part
    of the public API.
    """

    parent: Self | None

    # set when the node is pushed on its tree: its order of entry (token, cost,
    # turn and message limits only) and the markers of the scopes it was
    # entered inside (see `limit_scope_marker()`)
    _entry_number: int | None = None
    _scope_markers: tuple[object, ...] = ()

    def _pop_and_check_identity(self, tree: _Tree[TNode]) -> None:
        popped = tree.pop()
        if popped is not self:
            raise RuntimeError(
                "The limit context manager being closed is not the leaf node in the "
                "tree. Make sure to open and close the context managers in a "
                "stack-like manner using a `with` statement."
            )


def _after_event(
    error: LimitExceededError, value: float, limit: float
) -> LimitExceededError:
    """`error` with the usage and budget read after its `SampleLimitEvent`.

    A synchronous transcript subscriber can change a node's budget or usage
    while the event is delivered; the raised error reports the values read
    afterwards, with the message built before.
    """
    return LimitExceededError(
        error.type,
        value=value,
        limit=limit,
        message=error.message,
        source=error.source,
    )


class _TokenLimit(Limit, _Node):
    def __init__(self, limit: int | None, type: str = "all") -> None:
        from inspect_ai.model._model_output import ModelUsage

        super().__init__()
        self._validate_token_limit(limit)
        # constructs (and validates) the metering; raises ValueError on an
        # invalid type keyword or formula
        self._metering = _TokenMetering(type)
        self._limit = limit
        self._type = type
        self._usage = ModelUsage()

    def __enter__(self) -> _TokenLimit:
        super()._check_reuse()
        token_limit_tree.push(self)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self._pop_and_check_identity(token_limit_tree)

    @property
    def usage(self) -> float:
        return self._metering.value(self._usage)

    @property
    def type(self) -> str:
        """Which tokens are metered by this limit."""
        return self._type

    @property
    def limit(self) -> int | None:
        """Get the configured token limit value (a live override when one is set)."""
        override = self._limit_override_value()
        return override if override is not None else self._limit

    @limit.setter
    def limit(self, value: int | None) -> None:
        """Update the token limit value.

        This does not trigger a check of the token limit (which could now have been
        exceeded).
        """
        self._validate_token_limit(value)
        self._limit = value

    def record(self, usage: ModelUsage) -> None:
        """Record model usage for this node and its ancestor nodes."""
        if self.parent is not None:
            self.parent.record(usage)
        self._usage += usage

    def check(self, raise_for_equal: bool = False) -> None:
        """Check if this token limit or any ancestor limits have been exceeded.

        The checks occur from root to leaf. This is so that if multiple limits are
        simultaneously exceeded, the outermost (closest to root) one raises the error,
        preventing certain sub-agent architectures from ending up in an infinite loop.
        """
        if self.parent is not None:
            self.parent.check(raise_for_equal)
        self._check_self(raise_for_equal)

    def _validate_token_limit(self, value: int | None) -> None:
        if value is not None and value < 0:
            raise ValueError(
                f"Token limit value must be a non-negative integer or None: {value}"
            )

    def _check_self(self, raise_for_equal: bool = False) -> None:
        from inspect_ai.event._sample_limit import SampleLimitEvent
        from inspect_ai.log._transcript import transcript

        if self.limit is None:
            return
        error = self._reached(raise_for_equal)
        if error is not None:
            transcript()._event(
                SampleLimitEvent(type="token", limit=self.limit, message=error.message)
            )
            raise _after_event(error, value=error.value, limit=self.limit)

    def _reached(self, raise_for_equal: bool = False) -> LimitExceededError | None:
        """The error `_check_self()` would raise now, or `None`.

        Logs no event and returns a reached limit rather than raising it. A
        metering failure of a formula type propagates here, as it does from
        `_check_self()`: for example, the `ValueError` of a division by zero
        or a non-finite result.
        """
        if self.limit is None:
            return None
        total = self._metering.value(self._usage)
        if total > self.limit or (raise_for_equal and total == self.limit):
            status = "reached" if total == self.limit else "exceeded"
            if self._type == "all":
                message = (
                    f"Token limit {status}. value: {total:,}; limit: {self.limit:,}"
                )
            elif self._type == "output":
                message = f"Output token limit {status}. value: {total:,}; limit: {self.limit:,}"
            else:
                message = f"Token limit {status} ({self._type}). value: {total:,}; limit: {self.limit:,}"
            return LimitExceededError(
                "token", value=total, limit=self.limit, message=message, source=self
            )
        return None


class _TurnLimit(Limit, _Node):
    def __init__(self, limit: int | None) -> None:
        super().__init__()
        self._validate_turn_limit(limit)
        self._limit = limit
        self._turns = 0

    def __enter__(self) -> Limit:
        super()._check_reuse()
        turn_limit_tree.push(self)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self._pop_and_check_identity(turn_limit_tree)

    @property
    def usage(self) -> float:
        return self._turns

    @property
    def limit(self) -> int | None:
        """Get the configured turn limit value."""
        return self._limit

    @limit.setter
    def limit(self, value: int | None) -> None:
        """Update the turn limit value.

        This does not trigger a check of the turn limit (which could now have
        been exceeded).
        """
        self._validate_turn_limit(value)
        self._limit = value

    def record(self) -> None:
        """Record a turn for this node and its ancestor nodes."""
        if self.parent is not None:
            self.parent.record()
        self._turns += 1

    def check(self) -> None:
        """Check if this turn limit or any ancestor limits have been exceeded.

        The checks occur from root to leaf. This is so that if multiple limits are
        simultaneously exceeded, the outermost (closest to root) one raises the error,
        preventing certain sub-agent architectures from ending up in an infinite loop.
        """
        if self.parent is not None:
            self.parent.check()
        self._check_self()

    def _validate_turn_limit(self, value: int | None) -> None:
        if value is not None and value < 0:
            raise ValueError(
                f"Turn limit value must be a non-negative integer or None: {value}"
            )

    def _check_self(self, raise_for_equal: bool = False) -> None:
        from inspect_ai.event._sample_limit import SampleLimitEvent
        from inspect_ai.log._transcript import transcript

        if self.limit is None:
            return
        error = self._reached(raise_for_equal)
        if error is not None:
            transcript()._event(
                SampleLimitEvent(type="turn", limit=self.limit, message=error.message)
            )
            raise _after_event(error, value=self._turns, limit=self.limit)

    def _reached(self, raise_for_equal: bool = False) -> LimitExceededError | None:
        """The error `_check_self()` would raise now, or `None`.

        Logs no event and raises nothing.
        """
        if self.limit is None:
            return None
        if self._turns > self.limit or (raise_for_equal and self._turns == self.limit):
            status = "reached" if self._turns == self.limit else "exceeded"
            message = (
                f"Turn limit {status}. value: {self._turns:,}; limit: {self.limit:,}"
            )
            return LimitExceededError(
                "turn",
                value=self._turns,
                limit=self.limit,
                message=message,
                source=self,
            )
        return None


class _CostLimit(Limit, _Node):
    def __init__(self, limit: float | None) -> None:
        super().__init__()
        self._validate_cost_limit(limit)
        self._limit = limit
        self._cost: float = 0.0

    def __enter__(self) -> Limit:
        super()._check_reuse()
        cost_limit_tree.push(self)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self._pop_and_check_identity(cost_limit_tree)

    @property
    def usage(self) -> float:
        return self._cost

    @property
    def limit(self) -> float | None:
        """Get the configured cost limit value."""
        return self._limit

    @limit.setter
    def limit(self, value: float | None) -> None:
        """Update the cost limit value.

        This does not trigger a check of the cost limit (which could now have been
        exceeded).
        """
        self._validate_cost_limit(value)
        self._limit = value

    def record(self, cost: float) -> None:
        """Record cost for this node and its ancestor nodes."""
        if self.parent is not None:
            self.parent.record(cost)
        self._cost += cost

    def check(self, raise_for_equal: bool = False) -> None:
        """Check if this cost limit or any ancestor limits have been exceeded.

        The checks occur from root to leaf. This is so that if multiple limits are
        simultaneously exceeded, the outermost (closest to root) one raises the error,
        preventing certain sub-agent architectures from ending up in an infinite loop.
        """
        if self.parent is not None:
            self.parent.check(raise_for_equal)
        self._check_self(raise_for_equal)

    def _validate_cost_limit(self, value: float | None) -> None:
        if value is not None and value < 0:
            raise ValueError(
                f"Cost limit value must be a non-negative float or None: {value}"
            )

    def _check_self(self, raise_for_equal: bool = False) -> None:
        from inspect_ai.event._sample_limit import SampleLimitEvent
        from inspect_ai.log._transcript import transcript

        if self.limit is None:
            return
        error = self._reached(raise_for_equal)
        if error is not None:
            transcript()._event(
                SampleLimitEvent(type="cost", limit=self.limit, message=error.message)
            )
            raise _after_event(error, value=self._cost, limit=self.limit)

    def _reached(self, raise_for_equal: bool = False) -> LimitExceededError | None:
        """The error `_check_self()` would raise now, or `None`.

        Logs no event and raises nothing.
        """
        if self.limit is None:
            return None
        if self._cost > self.limit or (raise_for_equal and self._cost == self.limit):
            status = "reached" if self._cost == self.limit else "exceeded"
            message = f"Cost limit {status}. value: ${self._cost:,.4f}; limit: ${self.limit:,.4f}"
            return LimitExceededError(
                "cost",
                value=self._cost,
                limit=self.limit,
                message=message,
                source=self,
            )
        return None


class _MessageLimit(Limit, _Node):
    def __init__(self, limit: int | None) -> None:
        super().__init__()
        self._validate_message_limit(limit)
        self._limit = limit

    def __enter__(self) -> Limit:
        super()._check_reuse()
        message_limit_tree.push(self)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self._pop_and_check_identity(message_limit_tree)

    @property
    def usage(self) -> float:
        raise NotImplementedError(
            "Retrieving the message count from a limit is not supported. Please query "
            "the messages property on the task or agent state instead."
        )

    @property
    def limit(self) -> int | None:
        """Get the configured message limit value (a live override when one is set)."""
        override = self._limit_override_value()
        return override if override is not None else self._limit

    @limit.setter
    def limit(self, value: int | None) -> None:
        """Update the message limit value.

        This will affect the limit for all active message limit nodes derived from this
        context manager.

        This does not trigger a check of the message limit (which could now have been
        exceeded).
        """
        self._validate_message_limit(value)
        self._limit = value

    def check(self, count: int, raise_for_equal: bool) -> None:
        """Check if this message limit has been exceeded.

        Does not check ancestors.
        """
        from inspect_ai.event._sample_limit import SampleLimitEvent
        from inspect_ai.log._transcript import transcript

        if self.limit is None:
            return
        if count > self.limit or (raise_for_equal and count == self.limit):
            reached_or_exceeded = "reached" if count == self.limit else "exceeded"
            message = (
                f"Message limit {reached_or_exceeded}. count: {count:,}; "
                f"limit: {self.limit:,}"
            )
            transcript()._event(
                SampleLimitEvent(type="message", limit=self.limit, message=message)
            )
            raise LimitExceededError(
                "message", value=count, limit=self.limit, message=message, source=self
            )

    def _validate_message_limit(self, value: int | None) -> None:
        if value is not None and value < 0:
            raise ValueError(
                f"Message limit value must be a non-negative integer or None: {value}"
            )


class _TimeLimit(Limit, _Node):
    def __init__(self, limit: float | None) -> None:
        super().__init__()
        _validate_time_limit("Time", limit)
        self._limit = limit
        # the limit the cancel-scope deadline was last derived from (the
        # effective limit as of __enter__ / the last _refresh_deadline) — the
        # honest value for the exceeded error even if the override changed
        # between the deadline firing and __exit__ observing it
        self._active_limit: float | None = None
        self._start_time: float | None = None
        self._end_time: float | None = None
        # elapsed time carried from a prior attempt that counts toward
        # reported usage but never the cancel-scope deadline — set by a
        # scoring-only checkpoint resume (a normal resume backdates
        # _start_time instead, so the deadline charges the prior attempt too)
        self._prior_elapsed: float = 0.0

    def __enter__(self) -> Limit:
        super()._check_reuse()
        time_limit_tree.push(self)
        # `self.limit` (not `self._limit`) so a sample started after a live
        # override was set opens its scope with the override already applied
        self._active_limit = self.limit
        self._cancel_scope = anyio.CancelScope()
        self._cancel_scope.__enter__()
        # derive the deadline from _start_time (as _refresh_deadline does)
        # rather than a separate clock read, so deadline, usage, and any
        # later retune are all measured from the same instant
        self._start_time = anyio.current_time()
        if self._active_limit is not None:
            self._cancel_scope.deadline = self._start_time + self._active_limit
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        from inspect_ai.event._sample_limit import SampleLimitEvent
        from inspect_ai.log._transcript import transcript

        self._cancel_scope.__exit__(exc_type, exc_val, exc_tb)
        self._end_time = anyio.current_time()
        self._pop_and_check_identity(time_limit_tree)
        # the limit the cancel-scope deadline was last derived from (not a
        # fresh `self.limit` read, which an override cleared after the
        # deadline fired would turn None — silently swallowing the
        # cancellation the deadline already delivered)
        limit = self._active_limit
        # use cancelled_caught (not cancel_called): if the deadline fired but
        # the body raised a non-Cancelled exception (e.g. cleanup in `finally`
        # crashed), the cancel scope did not catch a Cancelled and we must let
        # the original exception propagate rather than masking it.
        if self._cancel_scope.cancelled_caught and limit is not None:
            message = f"Time limit exceeded. limit: {limit} seconds"
            assert self._start_time is not None
            # Note we've measured the elapsed time independently of anyio's cancel scope
            # so this is an approximation.
            time_elapsed = self._end_time - self._start_time
            transcript()._event(
                SampleLimitEvent(type="time", message=message, limit=limit)
            )
            raise LimitExceededError(
                "time",
                value=time_elapsed,
                limit=limit,
                message=message,
                source=self,
            ) from exc_val

    @property
    def limit(self) -> float | None:
        """Get the configured time limit value (a live override when one is set)."""
        override = self._limit_override_value()
        return override if override is not None else self._limit

    def _refresh_deadline(self) -> None:
        """Re-derive the entered cancel scope's deadline from the effective limit.

        Called when a live ``time_limit`` override is set or cleared — a
        deadline is slept on, not consulted, so a retune must reschedule the
        scope directly (anyio applies a deadline change to a running scope on
        both backends). No-op before enter / after exit: a not-yet-entered
        node reads the override at ``__enter__``, and lowering a deadline
        below the elapsed time cancels the scope now (the incident case) —
        though a scope whose deadline already fired stays cancelled even if
        the override is raised or cleared.
        """
        if self._start_time is None or self._end_time is not None:
            return
        # a fired deadline is never rescinded (anyio ignores deadline changes
        # once the scope has cancelled) — leave _active_limit at the value
        # that actually governed the cancel, so __exit__ reports it honestly
        # instead of a later override (or, on a clear back to an unlimited
        # launch config, swallowing the delivered cancellation entirely)
        if self._cancel_scope.cancel_called:
            return
        self._active_limit = self.limit
        self._cancel_scope.deadline = (
            self._start_time + self._active_limit
            if self._active_limit is not None
            else math.inf
        )

    @property
    def usage(self) -> float:
        if self._start_time is None:
            return 0.0
        if self._end_time is None:
            return anyio.current_time() - self._start_time + self._prior_elapsed
        return self._end_time - self._start_time + self._prior_elapsed


class _WorkingLimit(Limit, _Node):
    def __init__(self, limit: float | None, *, _is_sample_root: bool = False) -> None:
        super().__init__()
        _validate_time_limit("Working time", limit)
        self._limit = limit
        self.parent: _WorkingLimit | None = None
        self._start_time: float | None = None
        self._end_time: float | None = None
        # the sample this node measures against (None outside a sample, where
        # usage is wall clock time)
        self._timing: SampleTiming | None = None
        # working time of prior attempts, restored on a normal resume
        self._prior_usage = 0.0
        # True on the sample root entered by the sample runner and enforced via
        # monitor_working_limit() -> ActiveSample.limit_exceeded()
        self._is_sample_root = _is_sample_root
        # cancel scope for enforced scoped working limits; None on the sample
        # root, on unlimited limits, and during post-monitor solver cleanup
        self._cancel_scope: anyio.CancelScope | None = None

    def __enter__(self) -> Limit:
        from inspect_ai.log._samples import sample_active

        sample = sample_active()
        if (
            self._limit is not None
            and not self._is_sample_root
            and sample is not None
            and (sample.started is None or sample.solve_has_ended)
        ):
            raise RuntimeError(
                "working_limit() can only be used in a sample's solvers "
                "(not in hooks or scorers); use time_limit() instead."
            )

        super()._check_reuse()
        self._timing = sample_timing()
        self._start_time = self._now()

        # Enter the cancel scope before pushing onto working_limit_tree so an
        # entry failure cannot strand `self` on the tree.
        cancel_scope: anyio.CancelScope | None = None
        registered = False
        if self._limit is not None and not self._is_sample_root:
            if sample is not None:
                # Inside a sample's solvers: enforce only while the working
                # limit monitor is running (registry present on SampleTiming).
                # During solver cleanup after the monitor exits, do not arm a
                # clock-time deadline and do not raise.
                if self._timing is not None and self._timing._scoped_limits is not None:
                    try:
                        cancel_scope = anyio.CancelScope()
                    except anyio.NoEventLoopError:
                        cancel_scope = None
                    if cancel_scope is not None:
                        cancel_scope.__enter__()
                        self._cancel_scope = cancel_scope
                        registered = True
            else:
                # Outside any sample: enforce wall-clock time directly.
                try:
                    cancel_scope = anyio.CancelScope()
                except anyio.NoEventLoopError:
                    cancel_scope = None
                if cancel_scope is not None:
                    cancel_scope.__enter__()
                    # Use anyio's clock epoch directly (Trio's clock epoch
                    # differs from time.monotonic() used by SampleTiming).
                    deadline_base = (
                        self._start_time
                        if self._timing is None
                        else anyio.current_time()
                    )
                    cancel_scope.deadline = deadline_base + self._limit
                    self._cancel_scope = cancel_scope

        working_limit_tree.push(self)
        if registered:
            assert self._timing is not None
            assert self._timing._scoped_limits is not None
            self._timing._scoped_limits[self] = None
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        from inspect_ai.event._sample_limit import SampleLimitEvent
        from inspect_ai.log._transcript import transcript

        cancel_scope = self._cancel_scope
        try:
            if cancel_scope is not None:
                cancel_scope.__exit__(exc_type, exc_val, exc_tb)
        finally:
            self._end_time = self._now()
            if self._timing is not None and self._timing._scoped_limits is not None:
                self._timing._scoped_limits.pop(self, None)
            self._pop_and_check_identity(working_limit_tree)

        if (
            cancel_scope is not None
            and cancel_scope.cancelled_caught
            and self._limit is not None
        ):
            message = f"Working time limit exceeded. limit: {self._limit} seconds"
            transcript()._event(
                SampleLimitEvent(type="working", message=message, limit=self._limit)
            )
            raise LimitExceededError(
                "working",
                value=self.usage,
                limit=self._limit,
                message=message,
                source=self,
            ) from exc_val

    @property
    def limit(self) -> float | None:
        return self._limit

    @property
    def usage(self) -> float:
        # computed from the waits inside the node's own interval when read,
        # so waits recorded after the fact (retried attempts) are included
        if self._start_time is None:
            return 0.0
        end = self._end_time if self._end_time is not None else self._now()
        waiting = (
            self._timing.waiting(self._start_time, end)
            if self._timing is not None
            else 0.0
        )
        return self._prior_usage + (end - self._start_time) - waiting

    def _now(self) -> float:
        return self._timing.now() if self._timing is not None else anyio.current_time()

    def check(self) -> LimitExceededError | None:
        """Check if this working time limit or any ancestor limits have been exceeded.

        The checks occur from root to leaf. This is so that if multiple limits are
        simultaneously exceeded, the outermost (closest to root) one raises the error,
        preventing certain sub-agent architectures from ending up in an infinite loop.
        """
        if self.parent is not None:
            error = self.parent.check()
            if error is not None:
                return error
        return self._check_self()

    def _check_self(self) -> LimitExceededError | None:
        if self._limit is None:
            return None
        if self.usage > self._limit:
            message = f"Working time limit exceeded. limit: {self._limit} seconds"
            return LimitExceededError(
                "working",
                value=self.usage,
                limit=self._limit,
                message=message,
                source=self,
            )
        else:
            return None


def _validate_time_limit(name: str, value: float | None) -> None:
    if value is not None and value < 0:
        raise ValueError(
            f"{name} limit value must be a non-negative float or None: {value}"
        )


class _LimitData(Limit):
    """Limit which copies its values from another limit."""

    def __init__(self, limit: Limit, *, usage: float | None = None) -> None:
        self._limit = limit.limit
        self._usage = usage if usage is not None else limit.usage

    @override
    def __enter__(self) -> Limit:
        return self

    @override
    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        pass

    @property
    @override
    def limit(self) -> float | None:
        return self._limit

    @property
    @override
    def usage(self) -> float:
        return self._usage
