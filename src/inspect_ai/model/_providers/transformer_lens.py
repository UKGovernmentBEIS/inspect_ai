from typing import Any

from transformer_lens import TransformerBridge  # type: ignore

from inspect_ai._util.content import (
    ContentAudio,
    ContentDocument,
    ContentImage,
    ContentVideo,
)
from inspect_ai.model import (
    ChatCompletionChoice,
    ChatMessage,
    ChatMessageAssistant,
    GenerateConfig,
    ModelAPI,
    ModelOutput,
)
from inspect_ai.model._reasoning import emulate_reasoning_history
from inspect_ai.tool import (
    ToolChoice,
    ToolInfo,
)


class TransformerLensAPI(ModelAPI):
    def __init__(
        self,
        model_name: str,
        config: GenerateConfig = GenerateConfig(),
        **model_args: Any,
    ):
        super().__init__(
            model_name=model_name,
            config=config,
        )

        # Get the model from external code that initialized it
        # Using 'tl_model' to avoid conflict with get_model's 'model' parameter
        assert "tl_model" in model_args, "tl_model is required in model_args"
        assert isinstance(model_args["tl_model"], TransformerBridge), (
            "tl_model must be a transformer_lens.TransformerBridge"
        )

        self.model = model_args["tl_model"]

        assert "tl_generate_args" in model_args, (
            "tl_generate_args is required in model_args"
        )
        self.tl_generate_args = model_args["tl_generate_args"]

    async def generate(
        self,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> ModelOutput:
        messages = message_content_to_list(input)
        tokenizer = getattr(self.model, "tokenizer", None)
        if tokenizer is not None and getattr(tokenizer, "chat_template", None):
            input_str = tokenizer.apply_chat_template(
                messages,
                add_generation_prompt=True,
                tokenize=False,
            )
            # Templates handle special tokens themselves. Preserve an explicit
            # BOS override from the caller.
            generation_args = {
                "prepend_bos": False,
                **self.tl_generate_args,
                "return_type": "tokens",
            }
            # The template produces a single unpadded prompt. With tensor input,
            # padding_side can make generate treat a genuine BOS token as padding.
            padding_side = generation_args.pop("padding_side", None)
            model_config = getattr(
                getattr(self.model, "original_model", None), "config", None
            )
            is_encoder_decoder = getattr(model_config, "is_encoder_decoder", False)
            if generation_args["prepend_bos"] is not False and not is_encoder_decoder:
                input_tokens = self.model.to_tokens(
                    input_str,
                    prepend_bos=generation_args["prepend_bos"],
                    padding_side=padding_side,
                    truncate=False,
                )
            else:
                input_tokens = tokenizer(
                    input_str, add_special_tokens=False, return_tensors="pt"
                )["input_ids"]
            output_tokens = self.model.generate(input=input_tokens, **generation_args)
            # Only decoder-only models include the prompt in the output tokens.
            completion_start = 0 if is_encoder_decoder else input_tokens.shape[-1]
            response = tokenizer.decode(
                output_tokens[0, completion_start:],
                skip_special_tokens=True,
            )
        else:
            input_str = "".join(
                f"{message['role']}: {message['content']}\n" for message in messages
            )
            input_and_response = self.model.generate(
                input=input_str,
                **self.tl_generate_args,
            )
            assert isinstance(input_and_response, str), (
                "List[str] and Tensor are not supported yet"
            )
            response = input_and_response[len(input_str) :]

        choice = ChatCompletionChoice(
            message=ChatMessageAssistant(
                content=response,
                model=self.model_name,
                source="generate",
            ),
        )

        return ModelOutput(model=self.model_name, choices=[choice])


def message_content_to_list(messages: list[ChatMessage]) -> list[dict[str, str]]:
    """Convert chat messages to text-only role and content dictionaries."""
    result = []
    for message in emulate_reasoning_history(messages):
        if isinstance(message.content, list):
            is_multimodal = any(
                isinstance(
                    item, ContentAudio | ContentImage | ContentVideo | ContentDocument
                )
                for item in message.content
            )
            if is_multimodal:
                raise NotImplementedError(
                    "TransformerLens provider does not support multimodal content, please provide text inputs only."
                )
        result.append({"role": message.role, "content": message.text})

    return result
