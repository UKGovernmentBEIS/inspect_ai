A "turn" is a single model generation (one call to the model that produces an assistant message). Turn limits are distinct from message limits, which count *all* messages in the conversation (user, assistant, and tool messages). One turn often results in several messages (e.g. an assistant message plus the tool messages from its tool calls).

A turn is recorded once per top-level `generate()` call (after retries and fallbacks have resolved, and including cache hits). A generation that exceeds a token or cost limit still counts as a turn. Generations made via `model.compact()` do not count as turns.

A turn limit of N allows N generations. The next model call is refused before it is sent to the provider, with the message "Turn limit reached". This applies to `model.compact()` and to requests from agents running in a sandbox as well. A response served from the cache is not refused: it counts as a turn, and the turn limit then raises.
