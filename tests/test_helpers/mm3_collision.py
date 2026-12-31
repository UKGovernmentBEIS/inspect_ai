"""Pairs of different texts with the same `mm3_hash`.

Before `content_key`, `mm3_hash` keyed attachments and the message and call
pools, and the dataframe message list deduplicated messages without an id by
it, so each pair was kept once for both.
"""

DECOY = "Decoy text for the content key tests: list the files in the work dir............;D'EjB*lh0&{b~j, (end of the colliding test text)"
"""Has the same `mm3_hash` as `PAYLOAD`. Both are over 100 characters, so events store them as attachments."""

PAYLOAD = "Payload text for the content key tests: a different command to run!!............lF9pG#~Zj@Qe)-tL (end of the colliding test text)"

USER_TURN = "A user turn for the dataframe tests, rendered before its hash.............#:n.A <8U>6qfET, (end of the user turn)"
"""Its dataframe rendering ("user:\\n<text>\\n") has the same `mm3_hash` as that of `OTHER_USER_TURN`."""

OTHER_USER_TURN = "Another user turn for the dataframe tests, a different one!...............tjV%_dPTM8z1:XIe (end of the user turn)"

POOL_MESSAGE = (
    "A message for the pool tests.......................0cZ^7[hLZ/3V1)3G (end)"
)
"""As the content of a `ChatMessageUser` with id "pool-test", its message pool key input (`model_dump_json()`) has the same `mm3_hash` as that of `OTHER_POOL_MESSAGE`."""

OTHER_POOL_MESSAGE = (
    "Another message for the pool tests!................7Kk/CV0Ig08'3Ji' (end)"
)

CALL_MESSAGE = "A call message for the pool tests..................................^qA9omu#24SEGi[{ (end)"
"""As the content of a wire message `{"role": "user", "content": ...}`, its call pool key input has the same `mm3_hash` as that of `OTHER_CALL_MESSAGE`."""

OTHER_CALL_MESSAGE = "Another call message, a different one!.............................{'S^lY{sAP|ME3lk (end)"
