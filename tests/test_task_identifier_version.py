from dataclasses import dataclass
from typing import Any

from inspect_ai import Task, task
from inspect_ai._eval.evalset import (
    TASK_IDENTIFIER_VERSION,
    EvalSetArgsInTaskIdentifier,
    task_identifier,
)
from inspect_ai._eval.loader import resolve_tasks
from inspect_ai._eval.task.task import task_with
from inspect_ai.dataset import Sample
from inspect_ai.model import GenerateConfig, Model, get_model
from inspect_ai.scorer import exact
from inspect_ai.solver import generate
from inspect_ai.tool import MCPServerConfigHTTP

# Expected task identifiers for each version. These values must NOT be changed.
# If the computed identifier changes, add a new version entry with the new
# expected value and bump TASK_IDENTIFIER_VERSION. A logic change that leaves
# the identifier unchanged (proven by this test still passing) is not a new
# version.
_EXPECTED_TASK_IDENTIFIERS: dict[int, str] = {
    1: "tests/test_task_identifier_version.py@version_test_task#44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a/mockllm/model/29797164a2ed3858f2e5b9a08f6594cfe398a975e2094dadb17a15f84e53613c",
    2: "tests/test_task_identifier_version.py@version_test_task#44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a/mockllm/model/83650e91c9e6d632029a66c6c00022eadbc3ba23687c82c324f9f41cfc193104",
    # 3 also excludes stream_idle_timeout, added (and excluded) later without
    # a version bump: excluding a field no prior config could set changes no
    # existing hash (the fixture sets it to prove the exclusion holds).
    3: "tests/test_task_identifier_version.py@version_test_task#44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a/mockllm/model/7d262bcd59b6c9bd5c8acdf7c3f1342cede8c626a416c5b4b4a77a2e7ade7e99",
    # 4 hashes credentials in model args and extra_headers in their redacted
    # form (the fixture sets both, so its hash is not comparable with 3's).
    4: "tests/test_task_identifier_version.py@version_test_task#44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a/mockllm/model/d483f9479695fa68ca7dec4fd29dcdb4488a8e503cf371baf26899a7c8128c34",
    # 5 hashes a credential in a query parameter of a base URL in its redacted
    # form, for a model passed as a task or solver argument (the fixture passes
    # one, so its hash is not comparable with 4's).
    5: "tests/test_task_identifier_version.py@version_test_task#95e888356760e6f5e9df80254d2a51218b9b5a424cc8a36e34e6f84324ff52bb/mockllm/model/d483f9479695fa68ca7dec4fd29dcdb4488a8e503cf371baf26899a7c8128c34",
    # 6 hashes credential-named headers and URL credentials of an MCP server config
    # passed as a task or solver argument in their redacted form (the fixture
    # passes one, so its hash is not comparable with 5's).
    6: "tests/test_task_identifier_version.py@version_test_task#3399a575ab4dd588c0f97497323e4dc311096f4bf66bff51b7d1959ea546fed2/mockllm/model/d483f9479695fa68ca7dec4fd29dcdb4488a8e503cf371baf26899a7c8128c34",
    # 7 hashes an azure_ad_token_provider that is not a plain function (a
    # dataclass, say) as None, as a plain function already was (the fixture
    # passes one, so its hash is not comparable with 6's).
    7: "tests/test_task_identifier_version.py@version_test_task#3399a575ab4dd588c0f97497323e4dc311096f4bf66bff51b7d1959ea546fed2/mockllm/model/0aaad13031aa6dc235a764210a956e06a8963b4cf9257d3426a73dd5456abaab",
    # 8 hashes integer cost limits as floats, as recorded in logs. The fixture
    # now passes 1 instead of 1.5 to exercise this change.
    8: "tests/test_task_identifier_version.py@version_test_task#3399a575ab4dd588c0f97497323e4dc311096f4bf66bff51b7d1959ea546fed2/mockllm/model/c07d7ffc9dfa5467fec55111959153abdf7d25441d7b447695c097961dad82f5",
}


@dataclass
class _TokenProvider:
    value: str

    def __call__(self) -> str:
        return self.value


def _create_resolved_task_with_all_fields(
    credentials: bool = True,
    url_credentials: bool = True,
    mcp_credentials: bool = True,
    mcp_region: str | None = None,
    token_provider: bool = True,
):
    """Create a ResolvedTask that exercises all fields contributing to task_identifier.

    Every field that feeds into the task_identifier hash is set to a non-default
    value so that changes to any field's inclusion will be detected.

    Fields exercised:
      - task_file (via resolve_tasks with a file path)
      - task_name (via @task decorator name)
      - task_args (non-empty dict, SHA256 hashed)
      - model name (str(model))
      - model_generate_config (model.config with non-default temperature)
      - model_roles (non-empty, hashed)
      - eval_plan (from resolve_plan + plan_to_eval_plan, includes solver steps)
      - additional_hash_fields:
          - model_args (non-empty)
          - version (non-default)
          - message_limit
          - token_limit
          - turn_limit
          - time_limit
          - working_limit
          - cost_limit
    """
    # Each GenerateConfig site (primary model, role model, and the
    # EvalSetArgsInTaskIdentifier.config that becomes eval_plan.config) sets
    # both a task-identity-relevant field (temperature) and a runtime knob
    # that task_identifier excludes (max_connections / max_retries). The role
    # also sets base_url, which is excluded for the same reason. The excluded
    # values must be present so that future changes to what task_identifier
    # excludes are detectable here.
    # The model also sets credentials (a header and a model arg), which are
    # hashed in the redacted form that logs record. So is the credential in the
    # base URL of a model passed as a task argument.
    model_args: dict[str, Any] = {"auth_token": "credential"} if credentials else {}
    if token_provider:
        model_args["azure_ad_token_provider"] = _TokenProvider("credential")
    model = get_model(
        "mockllm/model",
        config=GenerateConfig(
            temperature=0.5,
            max_connections=10,
            max_transient_retries=1,
            stream_idle_timeout=30,
            extra_headers={"Authorization": "Bearer credential"}
            if credentials
            else None,
        ),
        **model_args,
    )
    scorer_model = get_model(
        "mockllm/scorer",
        base_url="http://test:8000",
        config=GenerateConfig(temperature=0.3, max_connections=5),
    )

    @task
    def version_test_task(
        task_arg: str = "test_value",
        grader: Model | None = None,
        servers: list[MCPServerConfigHTTP] | None = None,
    ):
        return Task(
            dataset=[Sample(input="test input", target="test target")],
            solver=[generate()],
            scorer=exact(),
            version=2,
            message_limit=50,
            token_limit=1000,
            turn_limit=25,
            time_limit=120,
            working_limit=60,
            cost_limit=0.5,
        )

    task_kwargs: dict[str, Any] = {}
    if url_credentials:
        task_kwargs["grader"] = get_model(
            "mockllm/grader", base_url="http://test:8000/v1?token=credential&v=1"
        )
    # an MCP server config with a credential header and a credential in its URL
    if mcp_credentials:
        task_kwargs["servers"] = [
            MCPServerConfigHTTP(
                name="vault",
                type="http",
                url="https://mcp.example.com/mcp?token=credential",
                headers={"Authorization": "Bearer credential"}
                | ({"X-Region": mcp_region} if mcp_region else {}),
            )
        ]
    t = version_test_task(**task_kwargs)
    task_with(t, model=model, model_roles={"scorer": scorer_model})
    resolved = resolve_tasks([t], {}, model, None, None, None)
    return resolved[0]


def test_task_identifier_version_stability():
    """Verify that the task_identifier output has not changed for the current version.

    If this test fails, it means the task_identifier computation has changed.
    Do NOT update the expected value. Instead:
      1. Bump TASK_IDENTIFIER_VERSION in evalset.py
      2. Add a new entry to _EXPECTED_TASK_IDENTIFIERS with the new hash
    """
    assert TASK_IDENTIFIER_VERSION in _EXPECTED_TASK_IDENTIFIERS, (
        f"No expected task identifier registered for version {TASK_IDENTIFIER_VERSION}. "
        f"Run this test to get the computed value and add it to _EXPECTED_TASK_IDENTIFIERS."
    )

    identifier = _task_identifier(
        credentials=True, url_credentials=True, mcp_credentials=True, cost_limit=1
    )
    assert identifier == _EXPECTED_TASK_IDENTIFIERS[TASK_IDENTIFIER_VERSION], (
        f"Task identifier for version {TASK_IDENTIFIER_VERSION} has changed! "
        f"Expected: {_EXPECTED_TASK_IDENTIFIERS[TASK_IDENTIFIER_VERSION]}\n"
        f"Got:      {identifier}\n"
        f"If this is intentional, bump TASK_IDENTIFIER_VERSION and add a new entry."
    )


def test_task_identifier_without_credentials_is_unchanged_by_version_4():
    identifier = _task_identifier(
        credentials=False,
        url_credentials=False,
        mcp_credentials=False,
        token_provider=False,
    )
    assert identifier == _EXPECTED_TASK_IDENTIFIERS[3]


def test_task_identifier_without_url_credentials_is_unchanged_by_version_5():
    identifier = _task_identifier(
        credentials=True,
        url_credentials=False,
        mcp_credentials=False,
        token_provider=False,
    )
    assert identifier == _EXPECTED_TASK_IDENTIFIERS[4]


def test_task_identifier_without_mcp_credentials_is_unchanged_by_version_6():
    identifier = _task_identifier(
        credentials=True,
        url_credentials=True,
        mcp_credentials=False,
        token_provider=False,
    )
    assert identifier == _EXPECTED_TASK_IDENTIFIERS[5]


def test_task_identifier_without_token_provider_is_unchanged_by_version_7():
    identifier = _task_identifier(
        credentials=True,
        url_credentials=True,
        mcp_credentials=True,
        token_provider=False,
    )
    assert identifier == _EXPECTED_TASK_IDENTIFIERS[6]


def test_task_identifier_with_float_cost_limit_is_unchanged_by_version_8():
    identifier = _task_identifier(
        credentials=True, url_credentials=True, mcp_credentials=True, cost_limit=1.5
    )
    assert identifier == _EXPECTED_TASK_IDENTIFIERS[7]


def _task_identifier(
    credentials: bool,
    url_credentials: bool,
    mcp_credentials: bool,
    mcp_region: str | None = None,
    token_provider: bool = True,
    cost_limit: float = 1.5,
) -> str:
    return task_identifier(
        _create_resolved_task_with_all_fields(
            credentials, url_credentials, mcp_credentials, mcp_region, token_provider
        ),
        EvalSetArgsInTaskIdentifier(
            config=GenerateConfig(temperature=0.7, max_retries=3),
            message_limit=100,
            token_limit=5000,
            turn_limit=75,
            time_limit=300,
            working_limit=200,
            cost_limit=cost_limit,
        ),
    )


def test_task_identifiers_distinguish_noncredential_mcp_headers() -> None:
    assert _task_identifier(True, True, True, mcp_region="eu") != _task_identifier(
        True, True, True, mcp_region="us"
    )
