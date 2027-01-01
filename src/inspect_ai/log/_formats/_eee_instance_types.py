# Vendored from every-eval-ever 0.3.0 (https://github.com/evaleval/every_eval_ever),
# file every_eval_ever/instance_level_types.py, generated from instance_level_eval.schema.json.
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
from typing import Annotated, Any

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    model_validator,
)


class InteractionType(Enum):
    single_turn = "single_turn"
    multi_turn = "multi_turn"
    agentic = "agentic"


class Input(BaseModel):
    raw: str = Field(default=..., description="The raw input as defined in the eval")
    formatted: str | None = Field(
        default=None,
        description="Includes chat template, CoT and all relevant modifications - basically the un-tokenized version of what the model sees",
    )
    reference: list[str] = Field(
        default=...,
        description="Ground truths or reference answers for comparison/scoring",
    )
    choices: list[str] | None = Field(
        default=None,
        description="Optional list of choices for multiple-choice questions",
    )


class Output(BaseModel):
    raw: list[str] = Field(default=..., description="Complete model responses")
    reasoning_trace: list[str] | None = Field(
        default=None,
        description="Reasoning traces of the model if applicable (e.g. chain-of-thought tokens)",
    )


class ToolCall(BaseModel):
    id: str = Field(default=..., description="Unique identifier for the tool call")
    name: str = Field(default=..., description="Name of tool/function")
    arguments: dict[str, Any] | None = Field(
        default=None,
        description="Arguments used to call the tool (all values must be strings)",
    )


class Message(BaseModel):
    turn_idx: Annotated[int, Field(ge=0)] = Field(
        default=...,
        description="Index starting from 0 indicating the position in the conversation",
    )
    role: str = Field(
        default=...,
        description="Role of the speaker (e.g. user, assistant, system, tool)",
    )
    content: str | None = Field(
        default=None,
        description="The actual raw text for that particular turn (can be null if empty)",
    )
    reasoning_trace: str | None = Field(
        default=None,
        description="Reasoning trace for that particular turn if applicable",
    )
    tool_calls: list[ToolCall] | None = Field(
        default=None,
        description="List of tool invocations for this turn, if applicable",
    )
    tool_call_id: list[str] | None = Field(
        default=None,
        description="Reference to the tool call ID(s) this message has the content payload for.",
    )


class AnswerAttributionItem(BaseModel):
    turn_idx: Annotated[int, Field(ge=0)] = Field(
        default=..., description="Turn index in messages. 0 for single_turn"
    )
    source: str = Field(
        default=...,
        description="Source of the extracted value (e.g. 'output.raw' or 'messages[turn_idx].content')",
    )
    extracted_value: str = Field(default=..., description="Value that was extracted")
    extraction_method: str = Field(
        default=...,
        description="Method used to extract the value (e.g. regex, exact_match, llm_judge, custom)",
    )
    is_terminal: bool = Field(
        default=...,
        description="Whether this is the final answer (false if intermediate outputs are used to build up to a final answer)",
    )


class Evaluation(BaseModel):
    score: float = Field(default=..., description="Instance-level score")
    is_correct: bool = Field(
        default=..., description="Whether the final answer is correct"
    )
    num_turns: Annotated[int, Field(ge=1)] | None = Field(
        default=None, description="Number of turns in the interaction"
    )
    tool_calls_count: Annotated[int, Field(ge=0)] | None = Field(
        default=None, description="Count of tool calls across all turns in messages"
    )


class TokenUsage(BaseModel):
    input_tokens: Annotated[int, Field(ge=0)] = Field(
        default=..., description="Total input tokens used"
    )
    output_tokens: Annotated[int, Field(ge=0)] = Field(
        default=..., description="Total output tokens used"
    )
    total_tokens: Annotated[int, Field(ge=0)] = Field(
        default=..., description="Total tokens used"
    )
    input_tokens_cache_write: Annotated[int, Field(ge=0)] | None = Field(
        default=None, description="Number of tokens written to the cache"
    )
    input_tokens_cache_read: Annotated[int, Field(ge=0)] | None = Field(
        default=None, description="Number of tokens retrieved from the cache"
    )
    reasoning_tokens: Annotated[int, Field(ge=0)] | None = Field(
        default=None, description="Number of tokens used for reasoning"
    )


class Performance(BaseModel):
    latency_ms: Annotated[float, Field(ge=0.0)] | None = Field(
        default=None, description="Total latency in milliseconds"
    )
    time_to_first_token_ms: Annotated[float, Field(ge=0.0)] | None = Field(
        default=None, description="Time to first token in milliseconds"
    )
    generation_time_ms: Annotated[float, Field(ge=0.0)] | None = Field(
        default=None, description="Time for generation in milliseconds"
    )
    additional_details: dict[str, Any] | None = Field(
        default=None,
        description="Additional performance metrics (key-value pairs, all values must be strings)",
    )


class InstanceLevelEvaluationLog(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
    )
    schema_version: str = Field(
        default=..., description="Version of the schema used for this instance data"
    )
    evaluation_id: str = Field(
        default=...,
        description="Foreign key linking to the aggregate evaluation JSON. Must match the evaluation_id in the aggregate file.",
    )
    model_id: str = Field(
        default=...,
        description="Identifier of the model in HuggingFace format (e.g. meta-llama/Llama-3.2-1B-Instruct)",
    )
    evaluation_name: str = Field(
        default=...,
        description="The specific eval name, ideally unique (e.g. GSM8K, mmlu_physics). Primarily for display/filtering when evaluation_result_id is unavailable. If an evaluation run reports multiple aggregate results/metrics for the same sample, emit multiple instance records (one per aggregate result) rather than trying to attach a single instance record to many aggregate results.",
    )
    evaluation_result_id: str | None = Field(
        default=None,
        description="Preferred deterministic foreign key to aggregate evaluation_results[].evaluation_result_id. This is intended to point to exactly one aggregate evaluation result; if a single underlying interaction/sample contributes to multiple aggregate results, emit multiple instance records with different evaluation_result_id values.",
    )
    sample_id: str = Field(
        default=...,
        description="Question/sample identifier from the original dataset (e.g. gsm8k_0001)",
    )
    sample_hash: str | None = Field(
        default=None,
        description="Hash of (input.raw + input.reference) to ensure comparison is between the same sample across models, in case sample_id is not consistent",
    )
    interaction_type: InteractionType = Field(
        default=...,
        description="Type of interaction: single_turn for simple Q&A, multi_turn for conversations, agentic for tool-using agents",
    )
    input: Input = Field(
        default=..., description="Input data for the evaluation sample"
    )
    output: Output | None = Field(
        default=None,
        description="Output data - only used for single_turn interactions, null for multi_turn/agentic",
    )
    messages: list[Message] | None = Field(
        default=None,
        description="Full message transcript - used for multi_turn and agentic, null for single_turn. Contains all system, user, assistant, and tool messages in order.",
    )
    answer_attribution: list[AnswerAttributionItem] = Field(
        default=...,
        description="Information about how the answer was extracted from the model output",
    )
    evaluation: Evaluation = Field(
        default=..., description="Evaluation results and scoring data"
    )
    token_usage: TokenUsage | None = Field(
        default=None, description="Token usage for the model completion"
    )
    performance: Performance | None = Field(
        default=None, description="Performance and latency metrics"
    )
    error: str | None = Field(
        default=None,
        description="Information about any error that occurred (e.g. timeout, refusal, API error)",
    )
    metadata: dict[str, Any] | None = Field(
        default=None,
        description="Optional metadata about the sample (e.g. subject, difficulty, tags)",
    )

    # --- validators (added by every_eval_ever.post_codegen) ---

    @model_validator(mode="after")
    def validate_interaction_type_consistency(
        self,
    ) -> "InstanceLevelEvaluationLog":
        if self.interaction_type == InteractionType.single_turn:
            if self.output is None:
                raise ValueError("single_turn interaction_type requires output")
            if self.messages is not None:
                raise ValueError("single_turn interaction_type must not have messages")
        else:
            if self.messages is None:
                raise ValueError(
                    f"{self.interaction_type.value} interaction_type requires messages"
                )
            if self.output is not None:
                raise ValueError(
                    f"{self.interaction_type.value} interaction_type must not have output"
                )
        return self
