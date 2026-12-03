"""Default models for live tests that don't depend on a particular model.

A live test that needs a specific model, API or feature names that model
itself. A test that only needs some model from a provider uses the default
here, so a provider retiring a model is a one-line change.

Set `INSPECT_TEST_<PROVIDER>_MODEL` to a full model name (for example
`INSPECT_TEST_OPENAI_MODEL=openai/gpt-5.6-luna`) to run those tests against
another model.
"""

import os


def _default(provider: str, model: str) -> str:
    return os.environ.get(f"INSPECT_TEST_{provider.upper()}_MODEL") or model


ANTHROPIC_MODEL = _default("anthropic", "anthropic/claude-haiku-5-5")
OPENAI_MODEL = _default("openai", "openai/gpt-6-luna")
