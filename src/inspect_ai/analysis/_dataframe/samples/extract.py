import re
from typing import Any, Callable, Mapping, cast

import jsonpath_ng
from jsonpath_ng import (
    Child,
    Descendants,
    Fields,
    Index,
    JSONPath,
    Root,
    Slice,
    This,
    Where,
)
from jsonpath_ng.ext.filter import Filter

from inspect_ai.log._log import EvalSample, EvalSampleSummary

from ..columns import JsonLike, parse
from ..extract import auto_id, messages_as_str
from ..validate import Schema, _expand_union, iter_tokens, resolved_schema

_SUMMARY_SCHEMA = resolved_schema(EvalSampleSummary)
_FULL_SCHEMA = resolved_schema(EvalSample)
_WILDCARD_TYPE: type[JSONPath] | None = getattr(jsonpath_ng, "Wildcard", None)


def _schema_types(sch: Schema) -> set[str]:
    t = sch.get("type")
    return set(t) if isinstance(t, list) else {t} if t else set()


def _open_dict(node: Schema) -> list[Schema]:
    if "additionalProperties" not in node:
        return [{}] if not node.get("properties") else []
    ap = node["additionalProperties"]
    if ap is True:
        return [{}]
    if isinstance(ap, Mapping):
        return [ap]
    return []


def _normalize_items(items: Any, index: int | None = None) -> list[Schema]:
    if isinstance(items, list):
        if index is None:
            return items
        if 0 <= index < len(items):
            return [items[index]]
        return []
    if isinstance(items, Mapping):
        return [items]
    return []


def _descend_wildcard(sch: Schema) -> list[Schema]:
    if sch == {}:
        return [{}]
    outs: list[Schema] = []
    if "properties" in sch:
        outs.extend(sch["properties"].values())
    if "object" in _schema_types(sch):
        outs.extend(_open_dict(sch))
    if "array" in _schema_types(sch) and "items" in sch:
        outs.extend(_normalize_items(sch["items"]))
    return outs


def _descend_filter(sch: Schema) -> list[Schema]:
    if sch == {}:
        return [{}]
    outs: list[Schema] = []
    if "array" in _schema_types(sch) and "items" in sch:
        outs.extend(_normalize_items(sch["items"]))
    if "properties" in sch:
        outs.extend(sch["properties"].values())
    if "object" in _schema_types(sch):
        outs.extend(_open_dict(sch))
    return outs


def _descend_field(sch: Schema, field: str) -> list[Schema]:
    if sch == {}:
        return [{}]
    if "properties" in sch and field in sch["properties"]:
        return [sch["properties"][field]]
    if "additionalProperties" in sch or "object" in _schema_types(sch):
        return _open_dict(sch)
    return []


def _descend_index(sch: Schema, index: int) -> list[Schema]:
    if sch == {}:
        return [{}]
    if "array" in _schema_types(sch) and "items" in sch:
        return _normalize_items(sch["items"], index=index)
    return []


def _collect_descendants(states: list[Schema]) -> list[Schema]:
    seen: set[str] = set()
    queue = list(states)
    out: list[Schema] = []
    while queue:
        sch = queue.pop(0)
        for branch in _expand_union(sch):
            branch_key = repr(branch)
            if branch_key in seen:
                continue
            seen.add(branch_key)
            out.append(branch)
            queue.extend(_descend_wildcard(branch))
    return out


def _descend_expr(node: JSONPath, states: list[Schema]) -> list[Schema]:
    if not states or isinstance(node, (Root, This)):
        return states
    if isinstance(node, Child):
        return _descend_expr(node.right, _descend_expr(node.left, states))
    if isinstance(node, Descendants):
        left_states = _descend_expr(node.left, states)
        return _descend_expr(node.right, _collect_descendants(left_states))
    if hasattr(node, "left") and hasattr(node, "right"):
        union_node = cast(Any, node)
        return _descend_expr(union_node.left, states) + _descend_expr(
            union_node.right, states
        )

    next_states: list[Schema] = []
    for sch in states:
        for branch in _expand_union(sch):
            if isinstance(node, Fields):
                for field in node.fields:
                    next_states.extend(_descend_field(branch, field))
            elif isinstance(node, Index):
                for idx in node.indices:
                    next_states.extend(_descend_index(branch, idx))
            elif isinstance(node, Slice) or (
                _WILDCARD_TYPE is not None and isinstance(node, _WILDCARD_TYPE)
            ):
                next_states.extend(_descend_wildcard(branch))
            elif isinstance(node, (Filter, Where)):
                next_states.extend(_descend_filter(branch))
            else:
                next_states.append(branch)
    return next_states


def _path_matches_schema(expr: JSONPath, schema: Schema) -> bool:
    return bool(_descend_expr(expr, [schema]))


def sample_input_as_str(sample: EvalSample) -> str:
    return messages_as_str(sample.input)


def sample_total_tokens(sample: EvalSampleSummary) -> int:
    total_tokens = 0
    for usage in sample.model_usage.values():
        total_tokens += usage.total_tokens
    return total_tokens


def sample_total_fallbacks(sample: EvalSampleSummary) -> int:
    return sum(fallback.count for fallback in sample.model_fallbacks or [])


def sample_messages_as_str(sample: EvalSample) -> str:
    return messages_as_str(sample.messages)


def sample_path_requires_full(
    path: str | JSONPath | Callable[..., JsonLike],
) -> bool:
    if callable(path):
        return False
    expr = path if isinstance(path, JSONPath) else parse(path)
    if next(iter_tokens(expr), None) == "choices":
        return True
    return not _path_matches_schema(expr, _SUMMARY_SCHEMA) and _path_matches_schema(
        expr, _FULL_SCHEMA
    )


def sample_path_reads_metadata(path: str | JSONPath | None) -> bool:
    """Whether `path` reads sample `metadata`.

    Sample summaries keep only scalar metadata values and truncate long
    strings, so `samples_df(full=True)` reads full samples for these columns.
    """
    if path is None:
        return False
    # jsonpath-ng < 1.9 renders parsed paths with parentheses, e.g. "(metadata).x"
    return re.match(r"metadata(?!\w)", str(path).lstrip("(")) is not None


def auto_sample_id(eval_id: str, sample: EvalSample | EvalSampleSummary) -> str:
    return auto_id(eval_id, f"{sample.id}_{sample.epoch}")


def auto_detail_id(sample_id: str, name: str, index: int) -> str:
    return auto_id(sample_id, f"{name}_{index}")
