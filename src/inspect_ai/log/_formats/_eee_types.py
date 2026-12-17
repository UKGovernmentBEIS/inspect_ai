# Vendored from every-eval-ever 0.3.0 (https://github.com/evaleval/every_eval_ever),
# file every_eval_ever/eval_types.py, generated from eval.schema.json.
# Changed by Inspect: constrained types are written as `Annotated[..., Field(...)]`,
# defaults are passed as `default=`, validators carry type annotations (for strict
# type checking), and the code is formatted with ruff.
#
# MIT License
#
# Copyright (c) 2026 EvalEval
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

from __future__ import annotations

from enum import Enum
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    field_serializer,
    field_validator,
    model_validator,
)


class SourceType(Enum):
    documentation = "documentation"
    evaluation_run = "evaluation_run"


class EvaluatorRelationship(Enum):
    first_party = "first_party"
    third_party = "third_party"
    collaborative = "collaborative"
    other = "other"


class SourceMetadata(BaseModel):
    source_name: str | None = Field(
        default=None,
        description="Name of the source (e.g. title of the source leaderboard or name of the platform used for the evaluation).",
    )
    source_type: SourceType = Field(
        default=...,
        description="What the artifact being converted is, not who produced it: 'evaluation_run' for raw per-item outputs (even when a third party ran them), 'documentation' for only-aggregate reported numbers such as a leaderboard scrape. Who ran the evaluation is evaluator_relationship.",
    )
    source_organization_name: str = Field(
        default=..., description="Name of the organization that provides the data"
    )
    source_organization_url: str | None = Field(
        default=None, description="URL for the organization that provides the data"
    )
    source_organization_logo_url: str | None = Field(
        default=None,
        description="URL for the Logo for the organization that provides the data",
    )
    evaluator_relationship: EvaluatorRelationship = Field(
        default=..., description="Relationship between the evaluator and the model"
    )
    additional_details: dict[str, str] | None = Field(
        default=None,
        description="Additional parameters (key-value pairs, all values must be strings)",
    )


class EvalLibrary(BaseModel):
    name: str = Field(
        default=...,
        description="Name of the evaluation library (e.g. inspect_ai, lm_eval, helm)",
    )
    version: str = Field(
        default=...,
        description="Version of the evaluation library. Use 'unknown' if the version is not available.",
    )
    additional_details: dict[str, str] | None = Field(
        default=None,
        description="Additional parameters (key-value pairs, all values must be strings)",
    )


class ScoreType(Enum):
    binary = "binary"
    continuous = "continuous"
    levels = "levels"


class AggregationMethod(Enum):
    majority_vote = "majority_vote"
    average = "average"
    weighted_average = "weighted_average"
    median = "median"


class StandardError(BaseModel):
    value: float = Field(default=..., description="The standard error value")
    method: str | None = Field(
        default=None,
        description="How the standard error was computed (e.g. 'analytic', 'bootstrap', 'jackknife')",
    )


class ConfidenceInterval(BaseModel):
    lower: float = Field(
        default=..., description="Lower bound of the confidence interval"
    )
    upper: float = Field(
        default=..., description="Upper bound of the confidence interval"
    )
    confidence_level: Annotated[float, Field(ge=0.0, le=1.0)] | None = Field(
        default=None,
        description="Confidence level (e.g. 0.95 for a 95% confidence interval)",
    )
    method: str | None = Field(
        default=None, description="How the confidence interval was computed"
    )


class Uncertainty(BaseModel):
    standard_error: StandardError | None = Field(
        default=None,
        description="Standard error of the score estimate (SE_mean = standard_deviation / sqrt(num_samples))",
    )
    confidence_interval: ConfidenceInterval | None = Field(
        default=None,
        description="Lower and upper bounds for the metric at a given confidence level.",
    )
    standard_deviation: float | None = Field(
        default=None, description="Standard deviation of the per-sample scores"
    )
    num_samples: int | None = Field(
        default=None,
        description="Number of samples used to compute the uncertainty estimates",
    )
    num_bootstrap_samples: int | None = Field(
        default=None,
        description="Number of bootstrap resamples used, if bootstrap method was applied",
    )


class ScoreDetails(BaseModel):
    score: float = Field(default=..., description="The score for the evaluation")
    details: dict[str, str] | None = Field(
        default=None,
        description="Additional parameters (key-value pairs, all values must be strings)",
    )
    uncertainty: Uncertainty | None = Field(
        default=None,
        description="Quantification of uncertainty around the reported score",
    )


class AvailableTool(BaseModel):
    name: str | None = Field(default=None, description="e.g. bash, calculator, ...")
    description: str | None = None
    parameters: dict[str, str] | None = Field(
        default=None,
        description="Additional parameters (key-value pairs, all values must be strings)",
    )


class AgenticEvalConfig(BaseModel):
    available_tools: list[AvailableTool] | None = Field(
        default=None,
        description="List of all available tools with their configurations",
    )
    additional_details: dict[str, str] | None = Field(
        default=None,
        description="Additional parameters (key-value pairs, all values must be strings)",
    )


class EvalPlan(BaseModel):
    name: str | None = None
    steps: list[str] | None = Field(
        default=None,
        description="Array of evaluation plan steps (each step is a JSON-serialized string)",
    )
    config: dict[str, str] | None = Field(
        default=None,
        description="Additional parameters (key-value pairs, all values must be strings)",
    )


class EvalLimits(BaseModel):
    time_limit: int | None = Field(
        default=None, description="Time limit for evaluation."
    )
    message_limit: int | None = Field(
        default=None, description="Message limit for evaluation."
    )
    token_limit: int | None = Field(
        default=None, description="Token limit for evaluation."
    )


class Sandbox(BaseModel):
    type: str | None = Field(default=None, description="Type of sandbox e.g. docker")
    config: str | None = Field(
        default=None,
        description="Config file name/path e.g. compose.yaml. TODO or full config? Not sure based on the Inspect docs",
    )


class GenerationArgs(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
    )
    temperature: float | None = Field(default=None, description="Sampling temperature")
    top_p: float | None = Field(default=None, description="Nucleus sampling parameter")
    top_k: float | None = Field(default=None, description="Top-k sampling parameter")
    max_tokens: Annotated[int, Field(ge=1)] | None = Field(
        default=None, description="Maximum number of tokens to generate"
    )
    execution_command: str | None = Field(
        default=None, description="Command used to run the model to generate results"
    )
    reasoning: bool | None = Field(
        default=None,
        description="Whether reasoning orchain-of-thought was used to generate results",
    )
    prompt_template: str | None = Field(
        default=None,
        description="Input prompt template for task (should contain agentic info if needed).",
    )
    agentic_eval_config: AgenticEvalConfig | None = Field(
        default=None, description="General configuration for agentic evaluations."
    )
    eval_plan: EvalPlan | None = Field(
        default=None,
        description="Plan (solvers) used in evaluation. Solvers are crucial parts of Inspect evaluations which can serve a wide variety of purposes like providing system prompts, prompt engineering, model generation or multi-turn dialog.",
    )
    eval_limits: EvalLimits | None = Field(
        default=None,
        description="Listed evaluation limits like time limit, message limit, token limit.",
    )
    sandbox: Sandbox | None = None
    max_attempts: int | None = Field(
        default=None, description="Maximum number of submission attempts."
    )
    incorrect_attempt_feedback: str | None = Field(
        default=None, description="Feedback from the model after incorrect attempt."
    )


class GenerationConfig(BaseModel):
    generation_args: GenerationArgs | None = Field(
        default=None,
        description="Parameters used to generate results - properties may vary by model type",
    )
    additional_details: dict[str, str] | None = Field(
        default=None,
        description="Additional parameters (key-value pairs, all values must be strings)",
    )


class Format(Enum):
    jsonl = "jsonl"


class HashAlgorithm(Enum):
    sha256 = "sha256"
    md5 = "md5"


class DetailedEvaluationResults(BaseModel):
    format: Format = Field(
        default=..., description="Format of the detailed evaluation results"
    )
    file_path: Annotated[
        str,
        Field(
            pattern=r"^data/[^/]+/[^/]+/[^/]+/[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-4[0-9A-Fa-f]{3}-[89ABab][0-9A-Fa-f]{3}-[0-9A-Fa-f]{12}_samples\.jsonl$"
        ),
    ] = Field(
        default=...,
        description="Canonical repository-relative path to the detailed evaluation results file, rooted at data/",
    )
    hash_algorithm: HashAlgorithm | None = Field(
        default=None,
        description="Hash algorithm used for checksum and sample_hash in instance-level data",
    )
    checksum: str | None = Field(default=None, description="Checksum value of the file")
    total_rows: int | None = Field(
        default=None,
        description="Total number of rows in the detailed evaluation results file",
    )
    additional_details: dict[str, str] | None = Field(
        default=None,
        description="Additional parameters (key-value pairs, all values must be strings)",
    )


class InferenceEngine(BaseModel):
    name: str | None = Field(default=None, description="Name of the inference engine")
    version: str | None = Field(
        default=None, description="Version of the inference engine"
    )


class ModelInfo(BaseModel):
    name: str = Field(
        default=..., description="Model name provided by evaluation source"
    )
    id: str = Field(
        default=...,
        description="Model name in HuggingFace format (e.g. meta-llama/Llama-3.1-8B-Instruct for models available on HuggingFace or openai/azure/gpt-4o-mini-2024-07-18 for closed API models)",
    )
    developer: str | None = Field(
        default=None,
        description="Name of organization that provides the model (e.g. 'OpenAI'), as the source states it. The datastore directory is taken from id's prefix, not from this field, so the two may legitimately differ (id 'Qwen/Qwen3-32B', developer 'alibaba'); this field is read for the path only when id is flat.",
    )
    inference_platform: str | None = Field(
        default=None,
        description="Name of inference platform which provides an access to models by API to run the evaluations or provides models weights to run them locally (e.g. HuggingFace, Bedrock, Together AI)",
    )
    inference_engine: InferenceEngine | None = Field(
        default=None,
        description="Name of inference engine which provides an access to optimized models to use them for local evaluations (e.g. vLLM, Ollama).",
    )
    additional_details: dict[str, str] | None = Field(
        default=None,
        description="Additional parameters (key-value pairs, all values must be strings)",
    )

    # --- validator (added by every_eval_ever.post_codegen) ---

    @model_validator(mode="after")
    def default_model_metadata(self) -> "ModelInfo":
        """Emit compatibility placeholders for the new model metadata axes."""
        details = dict(self.additional_details or {})
        details.setdefault("deployment_type", "unknown")
        details.setdefault("model_availability", "unknown")
        allowed = {
            "deployment_type": {
                "self_deployed",
                "externally_managed",
                "unknown",
            },
            "model_availability": {"open_weights", "closed_weights", "unknown"},
        }
        for name, values in allowed.items():
            if details[name] not in values:
                raise ValueError(
                    f"{name} must be one of {sorted(values)}, got {details[name]!r}"
                )
        self.additional_details = details
        return self


class SourceDataUrl(BaseModel):
    dataset_name: str = Field(default=..., description="Name of the source dataset")
    source_type: Literal["url"]
    url: list[str] = Field(
        default=...,
        description="URL(s) for the source of the evaluation data",
        min_length=1,
    )
    additional_details: dict[str, str] | None = Field(
        default=None,
        description="Additional parameters (key-value pairs, all values must be strings)",
    )


class SourceDataHf(BaseModel):
    dataset_name: str = Field(default=..., description="Name of the source dataset")
    source_type: Literal["hf_dataset"]
    hf_repo: str | None = Field(
        default=None, description="HuggingFace repository identifier"
    )
    hf_split: str | None = Field(default=None, description="One of train, val or test.")
    samples_number: int | None = Field(
        default=None, description="Number of samples in the dataset"
    )
    sample_ids: list[str] | None = Field(
        default=None, description="Array of sample ids used for evaluation"
    )
    additional_details: dict[str, str] | None = Field(
        default=None,
        description="Additional parameters (key-value pairs, all values must be strings)",
    )


class SourceDataPrivate(BaseModel):
    dataset_name: str = Field(default=..., description="Name of the source dataset")
    source_type: Literal["other"]
    additional_details: dict[str, str] | None = Field(
        default=None,
        description="Additional parameters (key-value pairs, all values must be strings)",
    )


class JudgeConfig(BaseModel):
    model_info: ModelInfo
    temperature: float | None = None
    weight: float | None = Field(
        default=None,
        description="Weight of this judge's score in aggregation (used in jury)",
    )
    additional_details: dict[str, str] | None = Field(
        default=None,
        description="Additional parameters (key-value pairs, all values must be strings)",
    )


class LlmScoring(BaseModel):
    judges: list[JudgeConfig] = Field(
        default=...,
        description="LLM judge(s) - single item for judge, multiple for jury",
        min_length=1,
    )
    input_prompt: str = Field(
        default=..., description="Prompt template used for judging"
    )
    aggregation_method: AggregationMethod | None = Field(
        default=None, description="How to aggregate scores when multiple judges"
    )
    expert_baseline: float | None = Field(
        default=None, description="Expert/human baseline score for comparison"
    )
    additional_details: dict[str, str] | None = Field(
        default=None,
        description="Additional parameters (key-value pairs, all values must be strings)",
    )


class MetricConfig(BaseModel):
    evaluation_description: str | None = Field(
        default=None, description="Description of the evaluation"
    )
    metric_id: str | None = Field(
        default=None,
        description="Stable metric identifier for joining/deduping/querying. Use a canonical global id when applicable (e.g. accuracy, f1_macro, auroc, rmse, pass_at_k). For benchmark/leaderboard-specific metrics, use a namespaced id (e.g. rewardbench.overall, lmarena.elo).",
    )
    metric_name: str | None = Field(
        default=None,
        description="Display name for the metric (e.g. Accuracy, F1-macro, pass@1).",
    )
    metric_kind: str | None = Field(
        default=None,
        description="Normalized metric family/type used for safe aggregation (e.g. accuracy, f1, auroc, rmse, mae, pass_rate, elo).",
    )
    metric_unit: str | None = Field(
        default=None,
        description="Unit of the metric values (e.g. proportion, percent, points, ms, tokens).",
    )
    metric_parameters: dict[str, str | float | bool | None] | None = Field(
        default=None,
        description='Metric-specific parameters (e.g. {"k": 1} for pass@k).',
    )
    lower_is_better: bool = Field(
        default=..., description="Whether a lower score is better"
    )
    score_type: ScoreType | None = Field(default=None, description="Type of score")
    level_names: list[str] | None = Field(
        default=None, description="Names of the score levels"
    )
    level_metadata: list[str] | None = Field(
        default=None, description="Additional Description for each Score Level"
    )
    has_unknown_level: bool | None = Field(
        default=None,
        description="Indicates whether there is an Unknown Level - if True, then a score of -1 will be treated as Unknown",
    )
    min_score: float | None = Field(
        default=None,
        description="Minimum possible score for a continuous metric. Use -inf if unbounded below; null means not provided.",
    )

    max_score: float | None = Field(
        default=None,
        description="Maximum possible score for a continuous metric. Use inf if unbounded above; null means not provided.",
    )

    llm_scoring: LlmScoring | None = Field(
        default=None, description="Configuration when LLM is used as scorer/judge"
    )
    additional_details: dict[str, str] | None = Field(
        default=None,
        description="Additional parameters (key-value pairs, all values must be strings)",
    )

    # --- validators (added by every_eval_ever.post_codegen) ---

    @field_validator("min_score", "max_score", mode="before")
    @classmethod
    def validate_bound_wire_type(cls, value: Any) -> Any:
        if value == "Infinity":
            return float("inf")
        if value == "-Infinity":
            return float("-inf")
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(
                "metric bounds must be JSON numbers or the exact strings "
                "'Infinity'/'-Infinity'"
            )
        return value

    @model_validator(mode="after")
    def validate_score_type_requirements(self) -> "MetricConfig":
        if self.score_type == ScoreType.levels:
            if self.level_names is None:
                raise ValueError("score_type 'levels' requires level_names")
            if self.has_unknown_level is None:
                raise ValueError("score_type 'levels' requires has_unknown_level")
        elif self.score_type == ScoreType.continuous:
            if self.min_score is None:
                raise ValueError("score_type 'continuous' requires min_score")
            if self.max_score is None:
                raise ValueError("score_type 'continuous' requires max_score")
        for name in ("min_score", "max_score"):
            value = getattr(self, name)
            if value is not None and value != value:
                raise ValueError(f"{name} must not be NaN")
        return self

    @field_serializer("min_score", "max_score", when_used="json")
    def _serialize_bound(self, value: float | None) -> float | str | None:
        if value == float("inf"):
            return "Infinity"
        if value == float("-inf"):
            return "-Infinity"
        return value


class EvaluationResult(BaseModel):
    evaluation_result_id: str | None = Field(
        default=None,
        description="Stable identifier for this metric result inside an evaluation run. Recommended deterministic join key for instance-level records.",
    )
    evaluation_name: str = Field(default=..., description="Name of the evaluation")
    source_data: Annotated[
        SourceDataUrl | SourceDataHf | SourceDataPrivate,
        Discriminator("source_type"),
    ] = Field(
        default=...,
        description="Source of dataset for this evaluation: URL, HuggingFace dataset, or private/custom dataset.",
    )
    evaluation_timestamp: str | None = Field(
        default=None, description="Timestamp for when the evaluations were run"
    )
    metric_config: MetricConfig = Field(
        default=..., description="Details about the metric"
    )
    score_details: ScoreDetails = Field(
        default=..., description="The score for the evaluation and related details"
    )
    generation_config: GenerationConfig | None = None


class EvaluationLog(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
    )
    schema_version: str = Field(
        default=..., description="Version of the schema used for this evaluation data"
    )
    evaluation_id: str = Field(
        default=...,
        description="Unique identifier for this specific evaluation run. Use eval_name/model_id/retrieved_timestamp format",
    )
    evaluation_timestamp: str | None = Field(
        default=None, description="Timestamp for when the evaluation was run"
    )
    retrieved_timestamp: str = Field(
        default=...,
        description="Timestamp for when this record was created - using Unix Epoch time format",
    )
    source_metadata: SourceMetadata = Field(
        default=..., description="Metadata about the source of the leaderboard data"
    )
    eval_library: EvalLibrary = Field(
        default=...,
        description="Evaluation library/framework used to run the evaluation",
    )
    model_info: ModelInfo
    evaluation_results: list[EvaluationResult] = Field(
        default=..., description="Array of evaluation results"
    )
    detailed_evaluation_results: DetailedEvaluationResults | None = Field(
        default=None,
        description="Reference to the evaluation results for all individual samples in the evaluation",
    )
