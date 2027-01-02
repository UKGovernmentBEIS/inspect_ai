# Changelog

## [0.3.300](https://github.com/UKGovernmentBEIS/inspect_ai/compare/0.3.299...0.3.300) (2027-01-02)


### Features

* **google:** add Gemini Interactions API support for Gemini Developer API and Vertex AI ([#6862](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6862)) ([0d87071](https://github.com/UKGovernmentBEIS/inspect_ai/commit/0d87071c832bc22db420d25ebdb1b365dc163399))


### Bug Fixes

* **agent:** IndexError when a handoff's input filter returns no messages ([#7725](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7725)) ([d8894b2](https://github.com/UKGovernmentBEIS/inspect_ai/commit/d8894b2cf8741f1d59a5eca7265d90e7d789c984))
* **anthropic:** batch evals stop when the model name is wrong ([#7730](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7730)) ([68fba4a](https://github.com/UKGovernmentBEIS/inspect_ai/commit/68fba4aebbf165de831d3a7955113945f4055327))
* **anthropic:** report output that fails its requested schema as an error, and don't cache it ([#7775](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7775)) ([a80dc08](https://github.com/UKGovernmentBEIS/inspect_ai/commit/a80dc0866e5156162aa94946e2bab138de393cae))
* **anthropic:** the refusal warning suggests the fallback model recommended for the refusal category ([#7792](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7792)) ([95a422a](https://github.com/UKGovernmentBEIS/inspect_ai/commit/95a422acd3285fc7d71853e36f449800acfab518))
* free host disk space during samples that checkpoint to S3 ([#7648](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7648)) ([4d2ede4](https://github.com/UKGovernmentBEIS/inspect_ai/commit/4d2ede423f21d4e1cd7a590390046c3798d18d1b))
* **litellm-proxy:** send Gemini xhigh reasoning effort instead of clamping to high ([#7591](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7591)) ([95c1e32](https://github.com/UKGovernmentBEIS/inspect_ai/commit/95c1e32ff99a99b37536d7b4e14c1c42859d1b4f))
* **mistral:** report tool_calls when a Conversations reply requests a client tool ([#7726](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7726)) ([3808c2e](https://github.com/UKGovernmentBEIS/inspect_ai/commit/3808c2e2d5806d58297a7504ecc24bfb4f0bc204))
* **mistral:** send a configured system message once instead of twice ([#7727](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7727)) ([69499b3](https://github.com/UKGovernmentBEIS/inspect_ai/commit/69499b324698840619e96d02f6554dd802b6926a))
* **ollama:** send reasoning_effort "none" to turn thinking off ([#7671](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7671)) ([9fb4c9e](https://github.com/UKGovernmentBEIS/inspect_ai/commit/9fb4c9e259c7981e3b54b242a73eb2bcacd569d3))
* **openai:** allow transient zero-usage chunks in Chat Completions streams ([#7645](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7645)) ([85f59c4](https://github.com/UKGovernmentBEIS/inspect_ai/commit/85f59c41418fc276b59dea1f9ab65458db1a6bdd))
* **openai:** Azure deployments accept your own Azure AD token ([#7707](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7707)) ([2b7955e](https://github.com/UKGovernmentBEIS/inspect_ai/commit/2b7955e6e5cd4da5ddf21ed4487cde91eb5f7523))
* **openai:** don't turn on response storage when computer() is sent as a function tool ([#7372](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7372)) ([2a84860](https://github.com/UKGovernmentBEIS/inspect_ai/commit/2a84860b3580a740586b10550af7ac3aacef4266))
* Prefill creates a new message for HF provider ([#7475](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7475)) ([ef8f567](https://github.com/UKGovernmentBEIS/inspect_ai/commit/ef8f567ddb3452e4d218c585a31f2ef9a38e4bb2))
* scan filter example matches samples without an error on inspect-scout 0.7.4 ([#7737](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7737)) ([a28d4a6](https://github.com/UKGovernmentBEIS/inspect_ai/commit/a28d4a63167a615738fa6d192573b3b73cfd90d3))
* **scorer:** math() no longer ends the eval on an equation with a percentage ([#7706](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7706)) ([fa859c8](https://github.com/UKGovernmentBEIS/inspect_ai/commit/fa859c8748818c93dcd6e8c6554d85235d3dddef))
* **scorer:** model-graded scores say when the grader refused instead of reporting a missing grade ([#7791](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7791)) ([d0f4d23](https://github.com/UKGovernmentBEIS/inspect_ai/commit/d0f4d23f7385c02ceb6db0a8f9942b6fa1113b12))
* **sentinel:** an ACP card says when a sidecar's question expired unanswered ([#7221](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7221)) ([4fa9c91](https://github.com/UKGovernmentBEIS/inspect_ai/commit/4fa9c916f1a9657aa6903559430e4c25cf8f6107))
* **solver:** basic_agent() no longer hangs when it hands off to a react() agent ([#7728](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7728)) ([bf73810](https://github.com/UKGovernmentBEIS/inspect_ai/commit/bf73810a32ed35b213142f003ada43fe7ca1c1f0))
* the log schema no longer requires a `default` on tool parameters ([#7759](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7759)) ([483f614](https://github.com/UKGovernmentBEIS/inspect_ai/commit/483f614e87f5cfd41f4068d482800352a571bc51))
* use each vLLM and SGLang server's context window from the first compaction ([#7385](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7385)) ([bcc464e](https://github.com/UKGovernmentBEIS/inspect_ai/commit/bcc464e6b1937985d36e652ed25a4828a3857dc8))

## [0.3.299](https://github.com/UKGovernmentBEIS/inspect_ai/compare/0.3.298...0.3.299) (2026-12-29)


### Breaking Changes

* On a local filesystem, writing a log to a path that is a symbolic link now raises an error where it wrote the linked file before. On Linux and macOS the same applies to `logs.json`, `eval-set.json`, `.eval-set-id`, `listing.json` and the embedded viewer files. To write to such a path again, remove the link or replace it with a regular file. Writes that this PR does not change can still write the linked file. Among them: a header-only edit of an `.eval` log; a streamed conversion of a log onto its own location (`inspect log convert --stream`); the directory form of `inspect log convert` when the link leads inside the output directory; a chunked conversion (`inspect log convert-chunked`); and `logs.json`, `eval-set.json` or `listing.json` written with `fs_options` that make fsspec compress it.
* Calling `grouped()` with a metric declared with `@metric(scores="unreduced")` now raises a `ValueError` at that call, before the eval runs. Before this change, `grouped()` passed such a metric the epoch-reduced scores instead of the per-epoch scores it declares, so its grouped values were not what the metric defines whenever a run had more than one epoch. With one epoch the two inputs are the same, and those runs now raise as well. The built-in `frequency()` is one such metric, and `grouped(frequency())` already failed under `eval()` with a `TypeError` before this change. For a custom metric, there are two ways to migrate. Remove `scores="unreduced"` if epoch-reduced scores are what the metric needs, noting that this also changes its input wherever it is used without `grouped()`. Otherwise, move the grouping into the metric itself: an unreduced metric receives every epoch's `SampleScore`, each with its `sample_metadata`, so it can split the scores by the group key and compute one value per group.
* `eval_retry()` and `inspect score` (without `--scorer`) now refuse a log whose saved MCP config has redacted credentials; run the eval again with the credentials, use an eval set, or pass the scorer again. `TASK_IDENTIFIER_VERSION` is now 6, so an eval-set directory written earlier by a task with such a config no longer matches, as #6875 accepted for `GenerateConfig` arguments. Tasks without one keep their version 5 identifier. Two tasks in one eval set that differ only in a redacted MCP credential are now the same task.
* `web_search("google")` and the implicit Google CSE fallback are removed. Anyone using the external `"google"` provider should switch to `"tavily"` (`TAVILY_API_KEY`) or `"exa"` (`EXA_API_KEY`). On Gemini models, the internal `"gemini"` provider (grounding) remains available. The `GOOGLE_CSE_ID` and `GOOGLE_CSE_API_KEY` environment variables are no longer read. No other provider, tool option, or log format changes.

### Security

* eval.yaml templates from the Hugging Face Hub can only substitute plain field values ([#7471](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7471)) ([5976023](https://github.com/UKGovernmentBEIS/inspect_ai/commit/597602302af21b76370440681fcc37feaaf705ec))
* npm releases publish only the log viewer tarball the release checked ([#7472](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7472)) ([858c0f1](https://github.com/UKGovernmentBEIS/inspect_ai/commit/858c0f19692147b891ed7db6d9fa7224d07e4fa8))
* publish the log viewer npm package only under the name, version and registry the release checked ([#7429](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7429)) ([6ddd290](https://github.com/UKGovernmentBEIS/inspect_ai/commit/6ddd29028dd523b71c52fde7d3b8969cdbcfdf88))
* refuse symlinks for atomic local log writes and, on Linux and macOS, for uncompressed eval set files and embedded viewers ([#6900](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6900)) ([977df2b](https://github.com/UKGovernmentBEIS/inspect_ai/commit/977df2bced016eb5321a1941d742076d49251706))
* release publishing uses only the commit and files the release checks verified ([#7476](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7476)) ([3275cf8](https://github.com/UKGovernmentBEIS/inspect_ai/commit/3275cf85183a1e66727c6146f4e3ff1a99a74908))
* the release workflow uses only this repository's release PR and branch, and skips release PR checks when the branch lookup finds no branch ([#7676](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7676)) ([abc6a8e](https://github.com/UKGovernmentBEIS/inspect_ai/commit/abc6a8ebfbcb7c56c0189b4228d76790d36f1198))
* **vllm,sglang:** bind managed HTTP APIs to loopback and generate API keys by default ([#7368](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7368)) ([ea43134](https://github.com/UKGovernmentBEIS/inspect_ai/commit/ea431340aa93dc83e41428ead2175e4323fc677d))


### Features

* accept a dict of scorers in Task ([#6712](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6712)) ([9d0029d](https://github.com/UKGovernmentBEIS/inspect_ai/commit/9d0029dfaf995d8328b414a31fdea33e90eabb26))
* **anthropic:** support Claude Opus 5.6 and Sonnet 5.6 ([#7524](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7524)) ([2231944](https://github.com/UKGovernmentBEIS/inspect_ai/commit/223194403545f661b9ebbab11be3aa4548650007))
* convert eval logs to Every Eval Ever results and ATIF trajectories, after a run or as each task ends ([#7301](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7301)) ([fff36dc](https://github.com/UKGovernmentBEIS/inspect_ai/commit/fff36dca998ae802361c737d63c6b19d49884f13))
* **google:** support Gemini Helium ([#7477](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7477)) ([50ae848](https://github.com/UKGovernmentBEIS/inspect_ai/commit/50ae8482b83ddd0411c829c14fbdb08aab29d848))
* limit retries for transient model errors separately from rate limits ([#7363](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7363)) ([28da2f6](https://github.com/UKGovernmentBEIS/inspect_ai/commit/28da2f67733eb96a18d40f5b98328e97316d1253))
* **meta:** support Muse Ember 1.1 ([#7432](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7432)) ([2b3d733](https://github.com/UKGovernmentBEIS/inspect_ai/commit/2b3d733e185c7629bb23541f8126247b6dc91102))
* **mistral:** model info for Mistral 5 Flash and Mistral 5 Nano ([#7457](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7457)) ([25fa1a6](https://github.com/UKGovernmentBEIS/inspect_ai/commit/25fa1a6c49c145c4da22f568bf0f2935da1feee9))
* **moonshot:** add Kimi K3.2 Flash model info and send medium and xhigh reasoning effort as requested ([#7554](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7554)) ([e1238bc](https://github.com/UKGovernmentBEIS/inspect_ai/commit/e1238bc8768af8b4bf82878626dedc10f07e75ae))
* **openrouter:** record OpenRouter's reported cost on every response ([#7527](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7527)) ([ef09b2f](https://github.com/UKGovernmentBEIS/inspect_ai/commit/ef09b2f55b323ee7e833c0f687983244a60c8797))
* publish the tamper-evident HTTP store protocol as a downloadable OpenAPI 3.1 spec ([#7449](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7449)) ([6aec58b](https://github.com/UKGovernmentBEIS/inspect_ai/commit/6aec58b509d16edf229788a5120f7390f25b62f2))
* remove web_search() Google provider ([#7410](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7410)) ([4897bca](https://github.com/UKGovernmentBEIS/inspect_ai/commit/4897bcada9e84999817569032945c3b0d2016f72))
* **sentinel:** Google models' agent calls are judged by a sentinel sidecar ([#7494](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7494)) ([9ff8c74](https://github.com/UKGovernmentBEIS/inspect_ai/commit/9ff8c74279dbb81c3acfe28723d35eab3ee290d8))
* **sentinel:** word the sidecar's terminated and completed causes ([#7416](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7416)) ([1432ec9](https://github.com/UKGovernmentBEIS/inspect_ai/commit/1432ec93ad9a7c1d9aef398c7feb813895e52489))
* **vllm:** support video inputs in Chat Completions ([#7484](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7484)) ([4c57ffa](https://github.com/UKGovernmentBEIS/inspect_ai/commit/4c57ffad654a341886b8277ee85c81548bafb2cc))


### Bug Fixes

* Anthropic ignoring explicit api_key when ANTHROPIC_AUTH_TOKEN is set ([#5328](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5328)) ([498bbf4](https://github.com/UKGovernmentBEIS/inspect_ai/commit/498bbf4be5af69ce155aa34cf1b2d10b7e02372c))
* **anthropic:** a paused server-tool turn that ends in a client tool call no longer fails the next request with a 400 ([#7435](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7435)) ([b2ed122](https://github.com/UKGovernmentBEIS/inspect_ai/commit/b2ed122cd42ea83c464e30f4eb857c215c1693b5))
* **anthropic:** preserve head response metadata on pause_turn continuations ([#7473](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7473)) ([1f028db](https://github.com/UKGovernmentBEIS/inspect_ai/commit/1f028dbbeb81a52d5427884b315baef9566dc6c5))
* **anthropic:** return matching SDK block classes from assistant_message_blocks ([#7553](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7553)) ([b2c428a](https://github.com/UKGovernmentBEIS/inspect_ai/commit/b2c428a055353fb7f8bde15a3217c822d913171f))
* **anthropic:** warn instead of silently dropping assistant content blocks Inspect can't read ([#7522](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7522)) ([a7cab19](https://github.com/UKGovernmentBEIS/inspect_ai/commit/a7cab190ff70762f4406896ad09a2134d8ce4c7c))
* **azureai:** gpt-5 and o-series requests fail with a TypeError ([#7402](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7402)) ([04469cb](https://github.com/UKGovernmentBEIS/inspect_ai/commit/04469cbf12ccd72f7426d4d095a24fcfdb0ec542))
* **bedrock:** record content-filter ValidationExceptions as content_filter outputs ([#7632](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7632)) ([6ca823f](https://github.com/UKGovernmentBEIS/inspect_ai/commit/6ca823fa02556c186522b6b4e0d8be15abe37c65))
* **bridge:** bridged Gemini agents' seed is forwarded instead of dropped ([#6658](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6658)) ([c3f5102](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c3f5102c48823ac823e6949c608d5efbe2c788ff))
* **bridge:** convert all blocks in Anthropic custom content documents ([#7022](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7022)) ([c22d864](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c22d864e9bed8ca18e2c1c5fba349470b60912b5))
* **bridge:** count cached prompt tokens in Responses and Gemini usage ([#5672](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5672)) ([25566fc](https://github.com/UKGovernmentBEIS/inspect_ai/commit/25566fc563ee4ed6c20032a55d6b6df2ae77e0ce))
* **bridge:** Google SDK agents' tools keep their parameters ([#7705](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7705)) ([03db313](https://github.com/UKGovernmentBEIS/inspect_ai/commit/03db313d68807be04d2a8895ce1588b39b3a6c1d))
* checkpoint restore misplaces spans when a span stays open across a checkpoint ([#6548](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6548)) ([11208a9](https://github.com/UKGovernmentBEIS/inspect_ai/commit/11208a9d2c67ca23fcb7c368217f37367dc366b8))
* checkpoint staging dir left on local disk after sample completes ([#7503](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7503)) ([5b51f04](https://github.com/UKGovernmentBEIS/inspect_ai/commit/5b51f04b8877bb0af72352d811fa39dfef5c2c67))
* **cli:** honour INSPECT_EVAL_RETRY_ATTEMPTS for --retry-attempts ([#7400](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7400)) ([0faeb24](https://github.com/UKGovernmentBEIS/inspect_ai/commit/0faeb24835dff5859402a97dada507f39a7d198d))
* **cloudflare:** score samples blocked by Guardrails on the AI Gateway endpoint ([#7543](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7543)) ([454145b](https://github.com/UKGovernmentBEIS/inspect_ai/commit/454145b67391df3b28342fe54efe6b0fc0ee73bf))
* **dataset:** keep chat message metadata when loading JSON and JSONL ([#7647](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7647)) ([5425beb](https://github.com/UKGovernmentBEIS/inspect_ai/commit/5425bebd2b7999560ee006935af83fac6ee1416e))
* eval stall when a model or sandboxed agent sends text with many unclosed &lt;think&gt; markers ([#7470](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7470)) ([dfd6062](https://github.com/UKGovernmentBEIS/inspect_ai/commit/dfd6062502c1012a1525755db95cba7ab625bce7))
* file_dataset loads paths with # or ? in earlier segments ([#7423](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7423)) ([c37ee64](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c37ee6446bd2b7a4a5db2759cbea080ffdc2e9cc))
* **google:** avoid a 400 when disabling reasoning on Gemini 3.5 Flash-Lite ([#7595](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7595)) ([1bdda17](https://github.com/UKGovernmentBEIS/inspect_ai/commit/1bdda17b16cd18605090bdfdce19bcc4b64ee6bc))
* **google:** forward GenerateConfig.extra_body on direct, streamed, and batched requests ([#7590](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7590)) ([72a6aa9](https://github.com/UKGovernmentBEIS/inspect_ai/commit/72a6aa960b56704d096468ef943ddf5fb0e9c6b5))
* **google:** record HTTP response headers and request ids on aiohttp path ([#7483](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7483)) ([b94476e](https://github.com/UKGovernmentBEIS/inspect_ai/commit/b94476e1f7d6ee60193a1575d10481d74a57db91))
* **google:** send custom headers when counting tokens ([#7544](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7544)) ([b7f16e9](https://github.com/UKGovernmentBEIS/inspect_ai/commit/b7f16e9e9b0541fd5f336dab36ef76efb0621c73))
* **google:** send PDF inputs inline on Vertex AI and generateContent proxies ([#7495](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7495)) ([d8397d1](https://github.com/UKGovernmentBEIS/inspect_ai/commit/d8397d148971229813140aeead7bbbbd87c9c5c9))
* **google:** send xhigh to unlisted Gemini models and warn when it is lowered to high ([#7574](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7574)) ([d7c78a9](https://github.com/UKGovernmentBEIS/inspect_ai/commit/d7c78a9b73d1d0d9f9e36c10aabb320be142fa43))
* **google:** support gemini-4-helium model info and thinking config ([#7623](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7623)) ([79847fb](https://github.com/UKGovernmentBEIS/inspect_ai/commit/79847fbd6a5f893c5baf4a183ebdeee6b3690df3))
* grouped() no longer fails the eval when it wraps ci() or another dictionary-valued metric ([#7218](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7218)) ([054862d](https://github.com/UKGovernmentBEIS/inspect_ai/commit/054862d5348b658f9f751a37f436fbfd6709c0ea))
* hash log attachments with SHA-256 ([#7380](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7380)) ([094490f](https://github.com/UKGovernmentBEIS/inspect_ai/commit/094490f0769b07311a9ebcec9974e7d4e78e1101))
* **hf:** allow tool calls with empty arguments dict ([#7602](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7602)) ([438b99d](https://github.com/UKGovernmentBEIS/inspect_ai/commit/438b99d373cb8c15e30aac9009c3eeeb38cb9349))
* **hf:** report max_tokens and stop instead of unknown stop_reason ([#7436](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7436)) ([c91f884](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c91f884ea9b9666fef879b1855225d846e847563))
* **mistral:** report cached prompt tokens as input_tokens_cache_read ([#7582](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7582)) ([94b66a3](https://github.com/UKGovernmentBEIS/inspect_ai/commit/94b66a3f20e423db441a5b69160152425ff8d90d))
* mockllm evals fail offline when tiktoken encoding cannot download ([#7463](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7463)) ([848b5e9](https://github.com/UKGovernmentBEIS/inspect_ai/commit/848b5e9995eef0b540a949b6d5c9b2284bb29d0b))
* **openai:** `minimal`, `low` and `none` reasoning effort no longer fail with a 400 on models that don't take them ([#7559](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7559)) ([8df7756](https://github.com/UKGovernmentBEIS/inspect_ai/commit/8df7756078660b3bafab1961ff24cef0b2ed381b))
* **openai:** estimate encrypted reasoning tokens when input_tokens endpoint is unavailable ([#7482](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7482)) ([4917895](https://github.com/UKGovernmentBEIS/inspect_ai/commit/491789512a01a2d464b4d9e102c0350c23de0470))
* **openai:** extra_body fields are no longer dropped from Responses API requests ([#7426](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7426)) ([70ddb43](https://github.com/UKGovernmentBEIS/inspect_ai/commit/70ddb4368a4f502ab1c6e2979e06a2ae3aa2d42c))
* **openai:** preserve cache breakpoints on Responses tool results ([#7452](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7452)) ([7230ae6](https://github.com/UKGovernmentBEIS/inspect_ai/commit/7230ae6f42b62c18879d9333c0104d2a0f0d09ad))
* **openai:** stop forwarding reasoning config to responses.input_tokens.count ([#7464](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7464)) ([c228d96](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c228d962ecae3c874e308a68cdebe03aa39dcaae))
* **openrouter:** record content-blocked responses as content_filter outputs ([#7486](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7486)) ([bc9364b](https://github.com/UKGovernmentBEIS/inspect_ai/commit/bc9364bf587df5a0d62f9c70f0099209590ce6ce))
* **openrouter:** retry a rate limit or server error returned inside a 200 response ([#6713](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6713)) ([7bd2725](https://github.com/UKGovernmentBEIS/inspect_ai/commit/7bd2725868073469cc81c84f90b8e744d22452c1))
* preserve parallel tool-call ordering when extracting tool-result media ([#7438](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7438)) ([0ab27d9](https://github.com/UKGovernmentBEIS/inspect_ai/commit/0ab27d9437ee9755b9e57fd73cfc984adb514398))
* preserve recorded event order when rescoring logs ([#7353](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7353)) ([55ca613](https://github.com/UKGovernmentBEIS/inspect_ai/commit/55ca613c1310a96d6e06e7c6769dee7ea7106f31))
* **read_file:** read a relative name that looks like an awk assignment ([#7403](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7403)) ([39477dd](https://github.com/UKGovernmentBEIS/inspect_ai/commit/39477ddcdcf8a1ed43965757fb56c0a79a460d7b))
* redact HTTP MCP server credentials in the arguments eval logs record ([#7302](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7302)) ([deba631](https://github.com/UKGovernmentBEIS/inspect_ai/commit/deba6311e4677072277cc9dd172c1d0cf39060f6))
* say the control channel is unavailable on native Windows ([#7430](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7430)) ([a7858f3](https://github.com/UKGovernmentBEIS/inspect_ai/commit/a7858f3a82cde18a971c8c1ce807d087d3048a02))
* **scorer:** score decimal percentages correctly in math() ([#7617](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7617)) ([b1c94ee](https://github.com/UKGovernmentBEIS/inspect_ai/commit/b1c94eef3de31824058f86091d5e91404fecea9b))
* **scorer:** tuple score values reduce like lists instead of 0.0 ([#7222](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7222)) ([09b05cb](https://github.com/UKGovernmentBEIS/inspect_ai/commit/09b05cbbec4e7a9818d71e5d59f48133c0d13db8))
* **sentinel:** a retry is never scored on an earlier attempt's sidecar monitor state ([#7292](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7292)) ([7166bf7](https://github.com/UKGovernmentBEIS/inspect_ai/commit/7166bf7b89f49172e0a3842f2711c9d5e8ec2051))
* **sentinel:** a sidecar's counts are logged complete only once the sidecar says they are final ([#7434](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7434)) ([54884d0](https://github.com/UKGovernmentBEIS/inspect_ai/commit/54884d0e01349fce01111c83644c55bf32390b73))
* tamper-evident HTTP store accepts a host with '_', such as a Docker Compose service name ([#7394](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7394)) ([56c7beb](https://github.com/UKGovernmentBEIS/inspect_ai/commit/56c7beb218901d04417b1850e992fc986c79deb6))
* use the ModelInfo family registered under the full provider/model name ([#7643](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7643)) ([822e155](https://github.com/UKGovernmentBEIS/inspect_ai/commit/822e155bf381d59af3afd9f0d5ad902917ff3a74))


### Performance Improvements

* **view:** load in-progress samples from S3 faster ([#7406](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7406)) ([33559cb](https://github.com/UKGovernmentBEIS/inspect_ai/commit/33559cbc71f2768a418a253a83f43495366dcbcb))

## [0.3.298](https://github.com/UKGovernmentBEIS/inspect_ai/compare/0.3.297...0.3.298) (2026-12-16)


### Security

* Hugging Face eval.yaml tasks accept only plain data arguments for their solvers and scorers ([#7334](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7334)) ([4bfd494](https://github.com/UKGovernmentBEIS/inspect_ai/commit/4bfd49479a0ba825f77c2a573a21ac1eda8ab536))
* npm publish refuses extra or misplaced tarball members and always uses the npm registry ([#7369](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7369)) ([1945faf](https://github.com/UKGovernmentBEIS/inspect_ai/commit/1945faf131a0ba265ade405a9a316011bf4568c7))


### Features

* **eval-set:** external runners can use eval_set's completion verdicts ([#6460](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6460)) ([631cf46](https://github.com/UKGovernmentBEIS/inspect_ai/commit/631cf4659349481f32461847f4453c05b3d6f831))
* **eval-set:** keep an explicit ACP transport in selection mode ([#6462](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6462)) ([935d18c](https://github.com/UKGovernmentBEIS/inspect_ai/commit/935d18cb5d9685d85147f8be2e03532880051c8f))
* **hooks:** on_model_usage tells a hook which ModelEvent its usage belongs to ([#7390](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7390)) ([6cb5b63](https://github.com/UKGovernmentBEIS/inspect_ai/commit/6cb5b639a2ab216d9cd1d9cfb99e9bcb06410ace))
* **openai:** support GPT-6.3 Astra ([#7331](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7331)) ([41bccc8](https://github.com/UKGovernmentBEIS/inspect_ai/commit/41bccc80779ba2d7c9ad32d93f3a02277439989f))
* **sentinel:** a sentinel's monitors can call named HTTP endpoints, recorded in the log ([#7338](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7338)) ([352c10f](https://github.com/UKGovernmentBEIS/inspect_ai/commit/352c10fec51d92c53f9cac6f49b5a08277e1ffc5))
* **sentinel:** word the sidecar's `ended_by_sentinel` cause, keeping `run_ended` ([#7397](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7397)) ([6d6c38e](https://github.com/UKGovernmentBEIS/inspect_ai/commit/6d6c38eb54021d522c1ee252ec4d21c04a34dfcd))
* tamper-evident logs can use an HTTP append-only store, served by inspect log tamper-store serve ([#7362](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7362)) ([bbe4fee](https://github.com/UKGovernmentBEIS/inspect_ai/commit/bbe4fee3284a227df611133be277e235b6c04316))


### Bug Fixes

* a Claude release Inspect doesn't list yet takes `reasoning_effort` on Bedrock, as on the anthropic provider ([#7300](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7300)) ([1bd9d17](https://github.com/UKGovernmentBEIS/inspect_ai/commit/1bd9d17ec40cc4fccc79234c59e7023914c6cb68))
* **agent:** honor allowedFunctionNames for Google mode ANY ([#7121](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7121)) ([6e6e59a](https://github.com/UKGovernmentBEIS/inspect_ai/commit/6e6e59a42a81edf67075585a0d3e16c0135f1efe))
* Anthropic agent bridge keeps defer_loading on tools Claude Code loads through tool search ([#7350](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7350)) ([7a0296e](https://github.com/UKGovernmentBEIS/inspect_ai/commit/7a0296e0f35fd2f2deafdfc74933874698e05442))
* **anthropic:** report `model_length`, not `unknown`, when a response stops at the context window ([#7288](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7288)) ([593bf3c](https://github.com/UKGovernmentBEIS/inspect_ai/commit/593bf3c862213291b4837ab83c5864d54c00160e))
* **anthropic:** tailor refusal warning for reasoning_extraction ([#7354](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7354)) ([f388a12](https://github.com/UKGovernmentBEIS/inspect_ai/commit/f388a126fe5c24d6b3d0ca2c416bb3bae9d402c4))
* bash_session() timeout examples in the docs raise ValueError ([#6831](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6831)) ([c53f9cf](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c53f9cf703676d3063f93758333749c0c7ed20c9))
* **bedrock:** Mistral Large 3 is no longer stopped at 8,192 output tokens by default, and Llama 3.3 70B and Llama 3.1 8B and 70B default to 8,192 ([#7322](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7322)) ([5abe6f4](https://github.com/UKGovernmentBEIS/inspect_ai/commit/5abe6f402a8167e3df27de26f68c837bfb45c423))
* **bedrock:** Nova prompts over the context window stop with model_length instead of failing the sample ([#7307](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7307)) ([7c13d26](https://github.com/UKGovernmentBEIS/inspect_ai/commit/7c13d261098a6e13254e0558b15d09fee7f1259f))
* **bedrock:** retry a stream that is cut off or ends early ([#7309](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7309)) ([cc950fc](https://github.com/UKGovernmentBEIS/inspect_ai/commit/cc950fcdec4c1c0de1070ad45fcb9fbb3309c952))
* checkpoint staging and snapshot copies no longer follow symbolic links ([#7311](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7311)) ([afb2ac8](https://github.com/UKGovernmentBEIS/inspect_ai/commit/afb2ac84ca996099b6ed2dca0857053f2fae5f32))
* **dataset:** clamp limit to dataset length in hf_dataset ([#7290](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7290)) ([5b0fd59](https://github.com/UKGovernmentBEIS/inspect_ai/commit/5b0fd593b6977e9a2ef33915256254cabd96cf79))
* **dataset:** keep csv_dataset name instead of last column ([#7233](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7233)) ([de08dd6](https://github.com/UKGovernmentBEIS/inspect_ai/commit/de08dd60517b14184c682d5820fedf1bae8379cc))
* evals_df() keeps every scorer's value when scorers report the same score name ([#7235](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7235)) ([fc93282](https://github.com/UKGovernmentBEIS/inspect_ai/commit/fc93282fd23eb2c9e09e9dfa7212f96a43c7ebb9))
* Google SDK clients can parse reasoning signatures from Gemini models served via OpenRouter ([#7249](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7249)) ([02535c9](https://github.com/UKGovernmentBEIS/inspect_ai/commit/02535c945630cec89ee9c5376c7f51382fc09fde))
* **groq:** price cached prompt tokens at the cache rate and record reasoning tokens ([#7323](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7323)) ([9e2ee5f](https://github.com/UKGovernmentBEIS/inspect_ai/commit/9e2ee5fe7c71560a2aa466558878d10f51534b59))
* hedged multiple-choice answers like "ANSWER: A/B" no longer score CORRECT against the first choice ([#7238](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7238)) ([8de4b92](https://github.com/UKGovernmentBEIS/inspect_ai/commit/8de4b925552b6d4bc92053d11ae78fe5f1d67dc1))
* in-place streamed log convert no longer replaces the input with a partial log ([#7171](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7171)) ([f77060b](https://github.com/UKGovernmentBEIS/inspect_ai/commit/f77060bd1c9bfc3f504bab083e482dd04e383dd8))
* keep client tool input_schema intact through the anthropic agent bridge ([#7175](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7175)) ([149b459](https://github.com/UKGovernmentBEIS/inspect_ai/commit/149b459279888378ccc0589c1f22be6a184b1a4e))
* krippendorff_alpha() treats NaN ratings as missing ([#7393](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7393)) ([686c756](https://github.com/UKGovernmentBEIS/inspect_ai/commit/686c756ca62b6766d89516ff4ab730b77ae59537))
* **litellm-proxy:** send `xhigh` to Grok for a `max` reasoning effort, as the grok provider does ([#7285](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7285)) ([0d05dbe](https://github.com/UKGovernmentBEIS/inspect_ai/commit/0d05dbe266499082a23936fd4fb934d9a28503a2))
* log listing and dataframes respect log directory changes after import ([#7278](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7278)) ([91fd2f8](https://github.com/UKGovernmentBEIS/inspect_ai/commit/91fd2f8b21ed99d63f54105a70b1f8987c44ee3c))
* log_viewer fails on Windows paths with backslashes ([#7065](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7065)) ([5887841](https://github.com/UKGovernmentBEIS/inspect_ai/commit/5887841e7f402f835d315eddb6c96fcfa330b975))
* long non-streaming OpenAI requests retry forever after the 10-minute read timeout ([#7254](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7254)) ([1ca25ef](https://github.com/UKGovernmentBEIS/inspect_ai/commit/1ca25ef7c89cef3a64d4be09724ed19add7689d6))
* match(numeric=True) no longer treats integers that differ after five significant digits as equal ([#7325](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7325)) ([634e1c2](https://github.com/UKGovernmentBEIS/inspect_ai/commit/634e1c2f09f46697fbfc3d314d1ea509d03022f2))
* messages_from_openai() and the Chat Completions agent bridge now read 'file' (PDF) content parts ([#7214](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7214)) ([fee06b7](https://github.com/UKGovernmentBEIS/inspect_ai/commit/fee06b75faaf7874bbd2f79e602b57f9ac4959ed))
* model_graded_fact() and model_graded_qa() show the grader multiple targets on separate lines ([#7267](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7267)) ([afb9898](https://github.com/UKGovernmentBEIS/inspect_ai/commit/afb9898737d10bb0749c8b7974f52577f0437032))
* **nnterp:** support greedy decoding and temperature=0 ([#7347](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7347)) ([897321c](https://github.com/UKGovernmentBEIS/inspect_ai/commit/897321ce28bf89785ae7560f03a35ba941ca330f))
* on_model_usage hook always reporting 0 HTTP retries ([#5255](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5255)) ([21fb9bf](https://github.com/UKGovernmentBEIS/inspect_ai/commit/21fb9bfcd8cbcf7686c14062983bd8e846c166b7))
* preserve TaskState.tools when assigned from itself or a view over it ([#7282](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7282)) ([9e50b0b](https://github.com/UKGovernmentBEIS/inspect_ai/commit/9e50b0b7f05b6874d614e37a56dcea8e429c6e24))
* resolve attachments for in-memory eval logs in dataframes ([#7253](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7253)) ([455b3e9](https://github.com/UKGovernmentBEIS/inspect_ai/commit/455b3e9a97e881f31f53037a145111cc9dfc05de))
* **score:** preserve GenerateConfig precedence when rescoring with evaluated model ([#7241](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7241)) ([b0a4953](https://github.com/UKGovernmentBEIS/inspect_ai/commit/b0a495330a9284fb6a43ef1924a3351f98c99f13))
* **scorer:** exact() and f1() match "A" and other article-only targets again ([#7320](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7320)) ([9090cbc](https://github.com/UKGovernmentBEIS/inspect_ai/commit/9090cbc850c06f0eeba24b4dfa8ec0551e16717a))
* tamper-check no longer stops on one unreadable record; it reports the record and checks the other evals ([#7359](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7359)) ([5205035](https://github.com/UKGovernmentBEIS/inspect_ai/commit/5205035eeb8a018cb37b68105f8f5a876d4c5bdf))
* **transformer_lens:** apply tokenizer chat templates ([#7049](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7049)) ([5b05d6d](https://github.com/UKGovernmentBEIS/inspect_ai/commit/5b05d6d5eded8dae55de2e7e2775713f8f3b64ab))
* **view:** log viewer no longer answers 403 for a log dir given with ".." ([#7319](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7319)) ([78c24bd](https://github.com/UKGovernmentBEIS/inspect_ai/commit/78c24bde9e25db34226531e736c9a06189fdf3c5))
* vllm evals no longer fail every sample with AttributeError '_client_requests' ([#7280](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7280)) ([3a53272](https://github.com/UKGovernmentBEIS/inspect_ai/commit/3a532726956c68ad3099dffba0722092b87a6bca))
* warn when a sentinel sidecar bypasses the model output cache ([#7284](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7284)) ([58b31da](https://github.com/UKGovernmentBEIS/inspect_ai/commit/58b31da32653c0d28306f13d0e61ff42b3145c2c))

## [0.3.297](https://github.com/UKGovernmentBEIS/inspect_ai/compare/0.3.296...0.3.297) (2026-12-09)


### Breaking Changes

* **dataset:** datasets that rely on the default `FieldSpec` to read `sandbox`, `files`, or `setup` must now map those fields explicitly, and datasets read with a `FieldSpec` or a Hugging Face `eval.yaml` can no longer reference input media files outside the dataset's directory.
* An eval whose model base URL has a credential-named query parameter (such as `?api-key=...`) can no longer be retried from its log with `eval_retry()` when the retry creates that model from the log: the log records `<redacted>` in its place, and a retry cannot take the base URL again. Run the eval again, or use an eval set; the refusal now says so. Scoring such a log with a scorer that uses the model (`inspect score`, `score()`) needs the model passed again. When a scorer was given its own model with such a base URL, `inspect score` needs the scorer given again with `--scorer`. Persisted task identifiers must be recomputed, because `TASK_IDENTIFIER_VERSION` is now 5.

### Security

* credentials in a URL's query parameters are redacted in eval logs and in Inspect's HTTP log and error messages ([#7202](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7202)) ([2b5a82b](https://github.com/UKGovernmentBEIS/inspect_ai/commit/2b5a82b4f7fbd9bd23f325cb318b03b954bb4e1c))
* **dataset:** datasets set sample sandbox, files, and setup only when mapped, and input media must be inside the dataset's directory ([#7281](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7281)) ([e0f3aaa](https://github.com/UKGovernmentBEIS/inspect_ai/commit/e0f3aaa1b3c5941b7526bc8cc35f8468ccc8f8f3))


### Features

* **view:** log viewer shows a generate's sentinel reports inside its model event ([#7272](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7272)) ([38b91c7](https://github.com/UKGovernmentBEIS/inspect_ai/commit/38b91c7e841046d3cec6e44b9fe62a0bb933193e))


### Bug Fixes

* --run-config now applies -S solver args and keeps the file's epochs reducer with --epochs ([#7234](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7234)) ([edef726](https://github.com/UKGovernmentBEIS/inspect_ai/commit/edef7264c38e380743c0d2c1f694fe3bd120b303))
* add seed option so bootstrap_stderr and bootstrap ci are reproducible ([#7173](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7173)) ([b1c6107](https://github.com/UKGovernmentBEIS/inspect_ai/commit/b1c61076325b38a09372559c36dfe59625f2afba))
* bash and python commands containing code fences can no longer add markdown to the approval prompt ([#6921](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6921)) ([835ce19](https://github.com/UKGovernmentBEIS/inspect_ai/commit/835ce197a65e4c5bada164691606a66e89b8c24e))
* **bedrock:** Claude with a thinking budget now thinks on every request of a tool loop, not only the first ([#7215](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7215)) ([76c72da](https://github.com/UKGovernmentBEIS/inspect_ai/commit/76c72daf0ad1fcb31490dd85c7dffb946eda57a8))
* **checkpoint:** retention "delete" removes an eval's checkpoints after it succeeds ([#7194](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7194)) ([f957d01](https://github.com/UKGovernmentBEIS/inspect_ai/commit/f957d011d5b73630ee60e878ed0de16471f541b1))
* **eval_set:** keep task pruning active when selection entries share facets ([#7150](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7150)) ([6f82fbc](https://github.com/UKGovernmentBEIS/inspect_ai/commit/6f82fbc295f339efd052b852bebfe605fbe7ce76))
* exported run config fails to load when the eval used a --limit range ([#7239](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7239)) ([ca40a82](https://github.com/UKGovernmentBEIS/inspect_ai/commit/ca40a82c5f4d08bd83835ce90ee3e6f6901ff257))
* **litellm-proxy:** a malformed Gemini function call without streaming is recovered again on LiteLLM 1.112 and later ([#7246](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7246)) ([32fb813](https://github.com/UKGovernmentBEIS/inspect_ai/commit/32fb8139e520aed593cc6f9bafd81c1b1abb77aa))
* **litellm-proxy:** a reasoning_effort the model refuses no longer fails with a 400 on LiteLLM 1.110 and later ([#7243](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7243)) ([0c35703](https://github.com/UKGovernmentBEIS/inspect_ai/commit/0c35703ca790b2849ff71be52f45798b498e54d8))
* **litellm-proxy:** no false "could not read aliases" warning for a proxy without a database on LiteLLM 1.109 and later ([#7245](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7245)) ([a4983ca](https://github.com/UKGovernmentBEIS/inspect_ai/commit/a4983ca3eebb67ef502808c68365e3bf469f411b))
* math() no longer scores `11010_{2}` as incorrect against the target `11010_2` ([#7258](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7258)) ([b5dfb85](https://github.com/UKGovernmentBEIS/inspect_ai/commit/b5dfb85f3bc86baf33f44467d90344ac29014505))
* **mcp:** MCP tool arguments typed as pydantic models reach the model with their full schema instead of an empty one ([#7260](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7260)) ([f4d62b4](https://github.com/UKGovernmentBEIS/inspect_ai/commit/f4d62b471d891481d6369ef531a47817d01b1089))
* reading a log header no longer expands an oversized header into memory ([#6909](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6909)) ([e7a8b6b](https://github.com/UKGovernmentBEIS/inspect_ai/commit/e7a8b6bcca0813222f7f3212f5ccd61d364560da))
* samples_df(full=True) returns full values for custom metadata columns ([#7082](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7082)) ([e742735](https://github.com/UKGovernmentBEIS/inspect_ai/commit/e7427351624c8cbdb093c01301649e9919a17323))
* **score:** rescoring keeps model fallbacks from graders ([#7228](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7228)) ([34a490f](https://github.com/UKGovernmentBEIS/inspect_ai/commit/34a490fcbb320cfa8834d53f832b1bb8e4a92845))

## [0.3.296](https://github.com/UKGovernmentBEIS/inspect_ai/compare/0.3.295...0.3.296) (2026-12-08)


### Breaking Changes

* under a cost limit, a model call whose provider reports no usage now fails the sample. Turn streaming off for that provider, or ask it to report usage.
* A solver file passed to --solver (or SolverSpec) must define a @solver or @agent; undecorated agent functions are no longer bridged. Decorate the function with @agent and use agent_bridge() (see the agent bridge docs).
* **transformer_lens:** the `transformer_lens` provider now requires `transformer_lens>=4.0` and a `TransformerBridge` as `tl_model`. Upgrade with `pip install --upgrade "transformer_lens>=4.0"` and replace `HookedTransformer.from_pretrained(name)` with `TransformerBridge.boot_transformers(name)` (call `enable_compatibility_mode()` on it if you need HookedTransformer-equivalent numerics).

### Features

* **bedrock:** reasoning_effort now applies to OpenAI GPT models, which also get no default output limit ([#7108](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7108)) ([48d09fa](https://github.com/UKGovernmentBEIS/inspect_ai/commit/48d09fac6ae4541aed32edc03cf4dd19f0b75866))
* **openrouter:** native web_search() for OpenRouter models ([#6941](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6941)) ([c119a19](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c119a19f91a56d07fe3f6f2b63ad8330d839e10a))
* **scorer:** add min epoch reducer to match max ([#7011](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7011)) ([e2dc4b5](https://github.com/UKGovernmentBEIS/inspect_ai/commit/e2dc4b54d43e7bbd8dc0f83a03d655c80d90ed52))
* show --sentinel and --sentinel-arg in inspect eval and eval-set help ([#7060](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7060)) ([d98786d](https://github.com/UKGovernmentBEIS/inspect_ai/commit/d98786d1a4ef96fcf4d112dc6afc3b7bb70b55be))
* supply credentials again when retrying an eval ([#6876](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6876)) ([11c7b85](https://github.com/UKGovernmentBEIS/inspect_ai/commit/11c7b85f14807fec538fbaf7064947e02f511ea6))
* tamper-evident logs and inspect log tamper-check ([#6668](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6668)) ([5681313](https://github.com/UKGovernmentBEIS/inspect_ai/commit/56813132d7b9f03016ee5f5b05f40063608465e6))
* update Fireworks and Together model info ([#7119](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7119)) ([497d745](https://github.com/UKGovernmentBEIS/inspect_ai/commit/497d7452e8f96ee7c69c7f14556720e00fd75c3c))


### Bug Fixes

* --solver files must define a [@solver](https://github.com/solver) or [@agent](https://github.com/agent), so eval-retry runs only registered solvers and agents from a log ([#6983](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6983)) ([2b45297](https://github.com/UKGovernmentBEIS/inspect_ai/commit/2b4529784aa93173625fb9fe28713af66a7ca79f))
* `--extra-headers` and `--extra-body` errors no longer show any part of the value ([#7195](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7195)) ([b1f7324](https://github.com/UKGovernmentBEIS/inspect_ai/commit/b1f7324290fee9a8736c53138322e576dccfce7f))
* a cost limit fails model calls whose provider reports no usage ([#7097](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7097)) ([3ba013e](https://github.com/UKGovernmentBEIS/inspect_ai/commit/3ba013ef3a1936337f49d719f83dc40f2cd8e285))
* a limit reached by a sandbox-bridged agent is no longer lost behind another limit ([#7158](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7158)) ([59b51cb](https://github.com/UKGovernmentBEIS/inspect_ai/commit/59b51cb44b1bb401147015d7ca71b3bc15fc339f))
* a sample or run() limit reached inside a tool or handoff ends its owner instead of becoming a tool error ([#7101](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7101)) ([5002fbc](https://github.com/UKGovernmentBEIS/inspect_ai/commit/5002fbc0370b69ee1179480dd33a9585d3ee8e0f))
* a sentinel sidecar's busy refusal stands as a rate limit ([#7197](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7197)) ([761d591](https://github.com/UKGovernmentBEIS/inspect_ai/commit/761d59113a725754ab96952130595363504025a2))
* answer("line") no longer stalls on a run of whitespace after ANSWER: ([#6961](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6961)) ([a3f295c](https://github.com/UKGovernmentBEIS/inspect_ai/commit/a3f295c5949fc985cc99f6851ebf3de6869599f5))
* **anthropic:** Claude at xhigh or max effort no longer stops at a 64,000-token default on models that allow 128,000 ([#7178](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7178)) ([05c9202](https://github.com/UKGovernmentBEIS/inspect_ai/commit/05c92027bc677910734697a955d128c4e8e582e5))
* **anthropic:** code_execution() no longer fails with a 400 for Claude 5 on Bedrock, and Claude's server tools no longer depend on how the model name starts ([#7212](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7212)) ([05f47dc](https://github.com/UKGovernmentBEIS/inspect_ai/commit/05f47dca4adb3e2f18d7667b59644733100d93b9))
* **anthropic:** fallback_models no longer fails requests on Claude models that don't support it ([#6977](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6977)) ([0580e0c](https://github.com/UKGovernmentBEIS/inspect_ai/commit/0580e0c07c27ba4db7184e62a81c1d3c5faaf4fa))
* **anthropic:** keep usage a stream reported before a refusal or overflow error ([#6959](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6959)) ([b139aae](https://github.com/UKGovernmentBEIS/inspect_ai/commit/b139aae8da180145e90fbfed1862ff13eb8a3960))
* **anthropic:** the refusal hint suggests a fallback model the requested model permits ([#7001](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7001)) ([53e2ed5](https://github.com/UKGovernmentBEIS/inspect_ai/commit/53e2ed570b77fc548aad667375f11e24eb6218c6))
* **anthropic:** web_search no longer fails with a 400 on Bedrock ([#6978](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6978)) ([558d40d](https://github.com/UKGovernmentBEIS/inspect_ai/commit/558d40d77dcbb0d2f884e8e45943101982d79a39))
* basic_agent() no longer ends the sample on a submit() call that failed argument validation ([#7103](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7103)) ([0e7c3d5](https://github.com/UKGovernmentBEIS/inspect_ai/commit/0e7c3d504631778d75829e5d1591de86342bcd6d))
* batched Hugging Face samples report their own token usage instead of the padded batch's ([#7055](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7055)) ([d3af079](https://github.com/UKGovernmentBEIS/inspect_ai/commit/d3af0796e4f91254cad7ae7661bb4d4ee23dfd53))
* **bedrock:** Claude no longer stops at 2,048 output tokens ([#6946](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6946)) ([9a2ae81](https://github.com/UKGovernmentBEIS/inspect_ai/commit/9a2ae81b7b617cd567fc0937d6bec721267fed10))
* **bedrock:** GPT-OSS and other models no longer stop at a 2,048-token default or time out after 60 seconds ([#7161](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7161)) ([ccbbe03](https://github.com/UKGovernmentBEIS/inspect_ai/commit/ccbbe033bc30693e955b61e1f545adadcc04e7ed))
* **bedrock:** OpenAI GPT models no longer fail with a 400 when temperature, top_p, top_k or stop_seqs is set ([#7163](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7163)) ([4e631b2](https://github.com/UKGovernmentBEIS/inspect_ai/commit/4e631b224e4042d9b850e74ba4a17a44ccf72c0b))
* **bedrock:** OpenAI GPT-OSS models no longer fail with a 400 when stop_seqs is set ([#7177](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7177)) ([aef0501](https://github.com/UKGovernmentBEIS/inspect_ai/commit/aef05014886459e4dda6c3fa6facfd81f0abb217))
* **bedrock:** reasoning_effort now enables thinking on Claude 3.7 to 4.5 ([#6988](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6988)) ([2ee1c7f](https://github.com/UKGovernmentBEIS/inspect_ai/commit/2ee1c7fa2297cb3b26bad7a1ee4b81a09e04356a))
* **bedrock:** retry requests that fail with a dropped or timed-out connection ([#6992](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6992)) ([a208543](https://github.com/UKGovernmentBEIS/inspect_ai/commit/a20854340acc4bfa6d8cc908cdd5f657f0e3bafd))
* **bedrock:** warn when reasoning_effort is ignored for an unrecognized model family ([#6997](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6997)) ([fb3d8a1](https://github.com/UKGovernmentBEIS/inspect_ai/commit/fb3d8a13a6d4ed41d61bca299ec2e9ba2e3491df))
* **checkpoint:** restored turns stay inside their checkpoint restore span when a checkpoint fired inside a tool ([#7192](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7192)) ([61999b7](https://github.com/UKGovernmentBEIS/inspect_ai/commit/61999b7e1f6c3e847daddf72dd11422b9b569f9f))
* crash recovery no longer holds each flushed sample in memory ([#7204](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7204)) ([c05ee88](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c05ee88532f895460d00a1186db9ee67e06ad789))
* eval_set retries keep every attempt's token usage in the log ([#7057](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7057)) ([7d93264](https://github.com/UKGovernmentBEIS/inspect_ai/commit/7d93264e9920657ebaf2347bb4c367390f038088))
* eval() and --metadata values now override task metadata with the same key ([#7051](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7051)) ([7eae282](https://github.com/UKGovernmentBEIS/inspect_ai/commit/7eae282ca6d8dbf1cb9975cbbac3db17d08c587a))
* eval() logs stay in memory on Python 3.15 after the caller drops them ([#6920](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6920)) ([c1eae54](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c1eae5484f5a95ed12679040661df0452e231f6c))
* exec_remote kill and output races ([#6347](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6347)) ([e6f963d](https://github.com/UKGovernmentBEIS/inspect_ai/commit/e6f963d25770fe525566a0b5a692386ae80c6760))
* fail_on_error=0 no longer marks an eval with no sample errors as failed ([#7018](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7018)) ([f43761f](https://github.com/UKGovernmentBEIS/inspect_ai/commit/f43761f5f239acf4585df32d8e22d42fc881d5a3))
* **google:** Gemini web search citations point at the right text after non-ASCII characters ([#7041](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7041)) ([99e2ec9](https://github.com/UKGovernmentBEIS/inspect_ai/commit/99e2ec916d1d5ad47683031620b7d331309e6d6e))
* **google:** retries of dropped connections are now reported ([#6993](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6993)) ([9f08824](https://github.com/UKGovernmentBEIS/inspect_ai/commit/9f088241a68d0354dbda25393f7ff5b577428183))
* human approval panel no longer moves focus to Approve when another request arrives ([#7019](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7019)) ([316c8e2](https://github.com/UKGovernmentBEIS/inspect_ai/commit/316c8e22a2ee7279d335657b7e9e7d5559e6a8a4))
* inspect score on a bare log file name no longer suggests saving the scored log at the filesystem root ([#7025](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7025)) ([2bff83f](https://github.com/UKGovernmentBEIS/inspect_ai/commit/2bff83f683ecbfa46ddebd43dd90d249e3b347d9))
* list methods on the samples of a log returned by eval() see every sample ([#7058](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7058)) ([383ab98](https://github.com/UKGovernmentBEIS/inspect_ai/commit/383ab986b5562db8b3d8938a6b9aecd030e418ee))
* **litellm-proxy:** Claude aliases are read from the same table as the anthropic provider, so both agree on which models think adaptively ([#7200](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7200)) ([f3f713e](https://github.com/UKGovernmentBEIS/inspect_ai/commit/f3f713e03ff1db5eb8a70a2b91dcbe1cca2c11e7))
* **litellm-proxy:** Claude at xhigh or max effort no longer stops at a 64,000-token default on models that allow 128,000 ([#7216](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7216)) ([f8d0c77](https://github.com/UKGovernmentBEIS/inspect_ai/commit/f8d0c773d6e53b192fad69250e03ca23d9f348b0))
* **log:** allow converting a rescored tamper-evident log to JSON ([#7223](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7223)) ([6be3f3d](https://github.com/UKGovernmentBEIS/inspect_ai/commit/6be3f3d7bd714bf2abff863476882415e4ab2cf1))
* math() scores an output over the length limit INCORRECT instead of raising ([#7081](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7081)) ([05f522f](https://github.com/UKGovernmentBEIS/inspect_ai/commit/05f522f8939264685242d7e92490b2323a1fd7a1))
* messages_from_openai_responses raises on an OpenAI native compaction item ([#7210](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7210)) ([d93665f](https://github.com/UKGovernmentBEIS/inspect_ai/commit/d93665faffe9760316b504327656623e0ad22e4d))
* Mistral chat-completions path now sends stop_seqs, penalties and num_choices ([#7052](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7052)) ([d3f12ef](https://github.com/UKGovernmentBEIS/inspect_ai/commit/d3f12efb63d3d3583b8f1a61d6e5f90dc9e12174))
* native compaction calls now appear as model events in the transcript, with their token usage ([#6939](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6939)) ([ffbba06](https://github.com/UKGovernmentBEIS/inspect_ai/commit/ffbba06ad49df9103adfbd8494a3118d622f1c99))
* OpenAI and OpenAI-compatible providers keep stream usage after a usage-less chunk or a converted error ([#6958](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6958)) ([08a86ef](https://github.com/UKGovernmentBEIS/inspect_ai/commit/08a86ef28ceea95293fde8a0308156577944d204))
* **openai:** Chat Completions requests no longer fail with a 400 when top_p, logprobs or max reasoning effort is set on a reasoning model ([#7165](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7165)) ([28485d5](https://github.com/UKGovernmentBEIS/inspect_ai/commit/28485d51635aad230eb2e1b904e2d823ef59c6ef))
* **openai:** temperature is no longer dropped on Chat Completions for GPT-5.1 and later models when reasoning is off ([#7198](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7198)) ([7c4a68e](https://github.com/UKGovernmentBEIS/inspect_ai/commit/7c4a68e298a15390ea8c52af374992e0b2bada47))
* **openai:** xhigh and max reasoning effort no longer fail on GPT-5, GPT-5.1 and o-series models ([#7199](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7199)) ([61de201](https://github.com/UKGovernmentBEIS/inspect_ai/commit/61de20163d0b150cf7b7b90c677bf8c11c55b910))
* react and basic_agent attempts no longer fail with IndexError when the scorer returns None ([#7020](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7020)) ([8315bbf](https://github.com/UKGovernmentBEIS/inspect_ai/commit/8315bbf1e3d946f8ed21c0b2d0f58e840ac6543f))
* react and basic_agent score the submitted answer when the submit call reaches message_limit ([#7056](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7056)) ([c5f1b72](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c5f1b7238346719d85922d0561c7dde512d37497))
* retries of a shuffled, limited eval rerun the original samples ([#7174](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7174)) ([9c53b92](https://github.com/UKGovernmentBEIS/inspect_ai/commit/9c53b92189e86b40bae9a8ebd34921152a579e61))
* retry auth failures in seconds, not after the call's full backoff ([#7110](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7110)) ([4f802a2](https://github.com/UKGovernmentBEIS/inspect_ai/commit/4f802a2d6ddfcb98e94250354c74d4eef832ccd8))
* run() and samples record a limit that agent code caught, and run() returns limits entered inside its agent ([#6951](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6951)) ([c6be236](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c6be236c11598028d44874ed8253c73ea5dbf0bc))
* samples waiting on a sentinel sidecar's question to a person no longer block other samples' model calls ([#6994](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6994)) ([07c4084](https://github.com/UKGovernmentBEIS/inspect_ai/commit/07c4084469d1bdb264a70fc34911b5c1bb755150))
* sandbox tools build no longer pins vulnerable semver and setuptools ([#7132](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7132)) ([5dc7850](https://github.com/UKGovernmentBEIS/inspect_ai/commit/5dc7850a069b984a8be6fb758a5b5ebc811c546d))
* **sandbox-tools:** release wizard and docs match the CI-driven flow ([#6987](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6987)) ([90d7ef1](https://github.com/UKGovernmentBEIS/inspect_ai/commit/90d7ef1bad51a984fdecab5ec411bdfa6d50f974))
* **sandbox-tools:** upload releases without an object ACL ([#6986](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6986)) ([f3da388](https://github.com/UKGovernmentBEIS/inspect_ai/commit/f3da3888a91b633aef40b01b093da09e24ce7919))
* **sandbox:** self_check fails a provider whose exec leaves stdin open when no input is given ([#6929](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6929)) ([5268aad](https://github.com/UKGovernmentBEIS/inspect_ai/commit/5268aad8a3c88b261efde94c360a9b67138e7dd2))
* **score:** record grader token usage when rescoring logs ([#7185](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7185)) ([fb76ada](https://github.com/UKGovernmentBEIS/inspect_ai/commit/fb76ada3e4723fb6d4cd35d8726cda9eefaad537))
* **sentinel:** a sentinel failure that a scaffold or tool catches still fails the sample ([#6768](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6768)) ([622bda8](https://github.com/UKGovernmentBEIS/inspect_ai/commit/622bda8057ad098ff160b82c17c59c6a1be03e42))
* **sentinel:** fetch a provider error again when its body was cut off ([#7162](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7162)) ([9830d8d](https://github.com/UKGovernmentBEIS/inspect_ai/commit/9830d8d6786aee3e8cfff5ac8e6d2d633624eba1))
* **sglang:** register the server's max_model_len as the model context window ([#7026](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7026)) ([70e0d73](https://github.com/UKGovernmentBEIS/inspect_ai/commit/70e0d738a8f73f3362c6ab73e94142ce6ce3d0df))
* StoreModel Enum and datetime fields read back as their types when the store comes from a log ([#7054](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7054)) ([6033bf9](https://github.com/UKGovernmentBEIS/inspect_ai/commit/6033bf99e78ce8d1e60200fbd0aad3a40a8551fd))
* target_perplexity scores the right tokens when target merges with context ([#7078](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7078)) ([6d885ef](https://github.com/UKGovernmentBEIS/inspect_ai/commit/6d885efaade04a2d8ddd6101c0d060dd5cc1aad6))
* **transformer_lens:** ImportError with TransformerLens 4.0 (now requires 4.0+) ([#7040](https://github.com/UKGovernmentBEIS/inspect_ai/issues/7040)) ([34eb543](https://github.com/UKGovernmentBEIS/inspect_ai/commit/34eb543f3003ee5ffbd6340fb465ac6bed6967dd))
* **view:** log viewer no longer follows symlinks out of its log directory ([#6912](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6912)) ([99a60a6](https://github.com/UKGovernmentBEIS/inspect_ai/commit/99a60a64c48ef4fc969b6e74be773facad4947ab))

## [0.3.295](https://github.com/UKGovernmentBEIS/inspect_ai/compare/0.3.294...0.3.295) (2026-12-04)


### Breaking Changes

* `eval_retry()` refuses a log whose evaluated model, role model or eval config held a credential in a request header, a model arg or a base URL, because the log no longer records it. This includes a header set by the task's own `config`. Pass the values again when retrying, with `extra_headers`, `model_args` or `model_roles` (added in #6876); a log with a redacted base URL can't be retried.

### Features

* **analysis:** data frame columns for what a sentinel did ([#6893](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6893)) ([777debe](https://github.com/UKGovernmentBEIS/inspect_ai/commit/777debe197c6ea980c25c0e3f4c6371d1248abcd))
* let score() and score_async() name scores with a dict of scorers ([#5799](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5799)) ([a72f88a](https://github.com/UKGovernmentBEIS/inspect_ai/commit/a72f88af094ad9e02596fd8c945700e9b6f5074e))


### Bug Fixes

* a display set by one eval call, such as trace mode, no longer carries over to later evals in the process ([#6770](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6770)) ([163e619](https://github.com/UKGovernmentBEIS/inspect_ai/commit/163e619acf1bf3a23f86734bb34689e4c4bd81e8))
* a failed sandbox setup for a sample added to a running task fails that sample, not the task ([#6872](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6872)) ([2ff7a8c](https://github.com/UKGovernmentBEIS/inspect_ai/commit/2ff7a8c68ecfd6a2a440322c58ec8964bbc69b5b))
* agent bridge withholds ungranted MCP and other provider tools returned by Responses API tool search ([#6916](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6916)) ([d2d5154](https://github.com/UKGovernmentBEIS/inspect_ai/commit/d2d5154e9b6c23c15289ea265d603d66bb528b82))
* **anthropic:** retry a streamed response that ends with no events instead of failing the sample ([#6953](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6953)) ([a0c624c](https://github.com/UKGovernmentBEIS/inspect_ai/commit/a0c624ce07b64f5a1c4b77f79f5a8b33e9c36baa))
* avoid expired model credentials after retry backoff ([#6863](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6863)) ([a1057c1](https://github.com/UKGovernmentBEIS/inspect_ai/commit/a1057c1b3ade0a1ffe60b9f697da5fb5a4a20dc1))
* **bedrock:** Amazon Ergo no longer stops before answering with default settings ([#6919](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6919)) ([8c9acc4](https://github.com/UKGovernmentBEIS/inspect_ai/commit/8c9acc4c0cffe156eaffe91047bad2a7c85fa883))
* **bedrock:** structured output works for Amazon Ergo ([#6926](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6926)) ([ae7160a](https://github.com/UKGovernmentBEIS/inspect_ai/commit/ae7160aff24b034ea565ec1a9616c227bb439ef1))
* **bridge:** resolve Responses API item_reference inputs ([#6842](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6842)) ([b086ed0](https://github.com/UKGovernmentBEIS/inspect_ai/commit/b086ed021f1e62c594d8cf6e51d9d235012626a3))
* cost limits refuse calls to models with no cost data, and role models no longer need a price at start ([#6922](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6922)) ([00db196](https://github.com/UKGovernmentBEIS/inspect_ai/commit/00db196ec08dcd6e2842787d3c4c0aa10c98a978))
* count usage that Grok, Groq and Bedrock streams report before an error or a final chunk without usage ([#6956](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6956)) ([b80bbd9](https://github.com/UKGovernmentBEIS/inspect_ai/commit/b80bbd92fea8f0b016093f1446d0fd6e2c846d0f))
* download and sample file errors and retry logs no longer include URL credentials ([#6869](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6869)) ([d9fe108](https://github.com/UKGovernmentBEIS/inspect_ai/commit/d9fe108fb33c7bf46808b4ec600a33ae7e8dbace))
* **google:** converted errors report the usage billed before them ([#6955](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6955)) ([bcf93bf](https://github.com/UKGovernmentBEIS/inspect_ai/commit/bcf93bf4897c3974cb692d1df0d691ea5a4f3bd0))
* grouped and clustered metrics use the metadata a solver set, so a run, recompute, retry and log recovery report the same results ([#6838](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6838)) ([12d8b03](https://github.com/UKGovernmentBEIS/inspect_ai/commit/12d8b0398e0499c7f4916b86ff252c3f063a593e))
* hf_dataset() no longer returns a truncated dataset or fails while its cache is being written or after an interrupted save ([#6844](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6844)) ([e105050](https://github.com/UKGovernmentBEIS/inspect_ai/commit/e10505062962ee54966f554ecdffc4642f2fef1a))
* **hf:** avoid failures when a batched response ends early ([#6855](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6855)) ([870cc34](https://github.com/UKGovernmentBEIS/inspect_ai/commit/870cc3405cba36444b11d291578add43aae4616e))
* inspect score loads scorers without an inner return annotation ([#6851](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6851)) ([1af0141](https://github.com/UKGovernmentBEIS/inspect_ai/commit/1af0141fed0c554328a989c451de5f4bff674b15))
* keep credentials in model args and request headers out of eval logs ([#6875](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6875)) ([7351a20](https://github.com/UKGovernmentBEIS/inspect_ai/commit/7351a2091a910e0c593a8c7bb7810b5a712edfc9))
* limits one model call reaches are all raised, and turn_limit(N) allows N generations ([#6886](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6886)) ([5f2fe52](https://github.com/UKGovernmentBEIS/inspect_ai/commit/5f2fe52d574cc1195ac236f53f49ac5d50fab5fa))
* match(numeric=True) no longer scores "160%" correct against a "60%" target ([#6835](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6835)) ([0e1bb9a](https://github.com/UKGovernmentBEIS/inspect_ai/commit/0e1bb9a65683bf69c74de8ce8a5f8a8697dac6be))
* **openai:** map a content_filter error type with a numeric code to a refusal ([#6832](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6832)) ([155f8ce](https://github.com/UKGovernmentBEIS/inspect_ai/commit/155f8ce8d69c52bcd58f7694e1701bc61e34cea3))
* read and replay Anthropic advisor tool blocks; agent bridges refuse the advisor tool ([#6911](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6911)) ([1b9f02d](https://github.com/UKGovernmentBEIS/inspect_ai/commit/1b9f02dcfc116eafc7c53b48cd20349230df73f5))
* reading a zero-byte .eval log on S3 raises "EOCD not found" like an empty local file, not KeyError: 'ContentRange' ([#6867](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6867)) ([68c2069](https://github.com/UKGovernmentBEIS/inspect_ai/commit/68c206998daf8441d243356e0792d1e4cb40b45e))
* report invalid cache expiry before starting evaluations ([#6848](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6848)) ([e6d8aa3](https://github.com/UKGovernmentBEIS/inspect_ai/commit/e6d8aa3b9eaef158aabb24003812e1f9abdee1f1))
* require an explicit choice at the console approval prompt ([#6932](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6932)) ([c4e2fad](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c4e2fad7a55feac95c012812d441e90f3a62911c))
* sample start hook fires when a sample's first attempt fails during setup and a retry runs ([#6906](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6906)) ([ca8ec7d](https://github.com/UKGovernmentBEIS/inspect_ai/commit/ca8ec7d514b70ff71d39c6b979d9cbf106a67664))
* treat sample_shuffle=0 as a seed on both the eval and retry paths ([#6388](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6388)) ([0da86e2](https://github.com/UKGovernmentBEIS/inspect_ai/commit/0da86e273799ca8ed3bca738e8ad1768ed050a34))
* TypeError when importing every inspect_ai module ([#6917](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6917)) ([6d38509](https://github.com/UKGovernmentBEIS/inspect_ai/commit/6d38509f69ff304ec8ad35bf50788608f0847bf4))
* validate human approval decisions against the offered choices ([#6934](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6934)) ([c14748a](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c14748aab8fc0848e6eeb14b2376d0b6b825faf2))

## [0.3.294](https://github.com/UKGovernmentBEIS/inspect_ai/compare/0.3.293...0.3.294) (2026-12-01)


### Features

* **sentinel:** a sentinel inside Inspect records when each check ran and how long it took ([#6859](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6859)) ([327f1bb](https://github.com/UKGovernmentBEIS/inspect_ai/commit/327f1bb8d538f9c8738106cf09186c09067f4f18))
* **sentinel:** a sentinel sidecar's times, unjudged stages and totals are in the eval log ([#6881](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6881)) ([f1de9ca](https://github.com/UKGovernmentBEIS/inspect_ai/commit/f1de9cad954c3c84970fc0c08bede08d03953a58))


### Bug Fixes

* inspect ctl config --max-connections reaches models that start generating after the retune ([#6874](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6874)) ([2827765](https://github.com/UKGovernmentBEIS/inspect_ai/commit/2827765b65f13834647e5bf30fb3ebb7a03c2276))
* multi-epoch eval no longer aborts when a metric rejects partial epochs during progress or cancellation ([#6873](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6873)) ([696ee53](https://github.com/UKGovernmentBEIS/inspect_ai/commit/696ee53ba22437f08800f694cfdabd40e6295ac4))
* retry GitHub's HTTP 618 in download() ([#6883](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6883)) ([eb6fa8c](https://github.com/UKGovernmentBEIS/inspect_ai/commit/eb6fa8c14437b3ed01a3cd1c490ebcbc5c56531e))
* **sentinel:** show when sidecar approval requests expire ([#6845](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6845)) ([8fa0ab2](https://github.com/UKGovernmentBEIS/inspect_ai/commit/8fa0ab2d637a8b965a90e76a9e23130b0f1ed904))
* support inspect-scout 0.7.0's async-generator _scan_one in eval_set scanners ([#6888](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6888)) ([4932aec](https://github.com/UKGovernmentBEIS/inspect_ai/commit/4932aecd2b7fbca67da538f3c097ab9624181869))

## [0.3.293](https://github.com/UKGovernmentBEIS/inspect_ai/compare/0.3.292...0.3.293) (2026-12-01)


### Breaking Changes

* `score(action="append")` now raises `ValueError` when `epochs_reducer` differs in name or parameters from the reducers recorded for existing scores (mean if none was recorded). The order must also match. Omit `epochs_reducer` to use the log's reduction, or use `action="overwrite"` with all the scorers whose results you want to keep.
* a `None` value under a dictionary score key is no longer counted as `0` by per-key metrics (`metrics={"key": [...]}`) or by the `max`, `mode`, `majority` and `at_least` reducers. It is left out and counted in `unscored_samples`. To keep counting a missing value as `0`, use `aggregate("key", mean(), on_missing="zero")`, or return `0` from the scorer.

### Features

* inspect ctl lists, cancels and drains tasks that have not started ([#6731](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6731)) ([c4cd4cf](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c4cd4cf216675f89430dfe0ab7c151f1872f00ca))
* model cache entries use a JSON format; entries from earlier versions are not reused (`inspect cache prune` removes them) ([#6732](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6732)) ([83561de](https://github.com/UKGovernmentBEIS/inspect_ai/commit/83561dec9facc2074dbc051ced0ac0865e8b73a4))
* opt-in explicit prompt caching when a base URL is configured ([#6416](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6416)) ([d62f43f](https://github.com/UKGovernmentBEIS/inspect_ai/commit/d62f43f913aed9ac78e7539c6a2a86d80fede078))
* **sandbox:** optional Docker project name prefix that hides "inspect" and the task name ([#6868](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6868)) ([d705d4b](https://github.com/UKGovernmentBEIS/inspect_ai/commit/d705d4b16bcdc866b0e1c10bf92262993f497373))
* **sentinel:** a sentinel inside Inspect counts what it did over each sample and over the eval ([#6821](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6821)) ([b1bc902](https://github.com/UKGovernmentBEIS/inspect_ai/commit/b1bc9028f6fa469e8ce8d9dd6300db3f5f0eb607))
* **sentinel:** the log viewer shows what a sentinel did, in step cards and Sentinels tabs ([#6824](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6824)) ([9b689be](https://github.com/UKGovernmentBEIS/inspect_ai/commit/9b689be5e1b115bd26a9f7d90def24e187c111d4))
* **sentinel:** typed log fields for what a sentinel did, and eval retries keep sentinel_proxy ([#6741](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6741)) ([bb7f80c](https://github.com/UKGovernmentBEIS/inspect_ai/commit/bb7f80c83b39f7af6705477e553514f2af56f55e))
* track which tool results human decisions cover live and in replay ([#6792](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6792)) ([dae36e1](https://github.com/UKGovernmentBEIS/inspect_ai/commit/dae36e10eb60beb8489e77baca887bded3951a97))
* update Fireworks and Together model info ([#6858](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6858)) ([8bbe424](https://github.com/UKGovernmentBEIS/inspect_ai/commit/8bbe4243da6344e3278a25f99c95ca6ada1b2d7a))


### Bug Fixes

* `--env NAME=` sets an empty value instead of the string `None` ([#6830](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6830)) ([b889687](https://github.com/UKGovernmentBEIS/inspect_ai/commit/b8896876921fc0f0931423387c907fababd675c3))
* `inspect ctl --log-dir` treats only digit-named directories in a shards companion as shards and no longer lists logs below them ([#6739](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6739)) ([ef3e957](https://github.com/UKGovernmentBEIS/inspect_ai/commit/ef3e9577fac161823df0c63987a51924320f6071))
* a `<name>-recovered.eval` beside a shards directory is an ordinary log, not its merged log ([#6751](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6751)) ([a0694fa](https://github.com/UKGovernmentBEIS/inspect_ai/commit/a0694fadca4e1b5dd5944bd79c1aa79ca1beeefb))
* a None score value under a dictionary key is left out of reducers and per-key metrics instead of counted as 0 ([#6771](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6771)) ([201f804](https://github.com/UKGovernmentBEIS/inspect_ai/commit/201f804a4a7ab5b08efd18a4fbf03e4ce3f28309))
* a second sample cancel no longer changes how a running sample ends ([#6735](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6735)) ([1febfc6](https://github.com/UKGovernmentBEIS/inspect_ai/commit/1febfc6362e490f891e0b06739a4b98d63eec3c4))
* a shard merge that writes rebuilds from every shard, so it refuses any overlap and matches a fresh merge ([#6740](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6740)) ([75d47f3](https://github.com/UKGovernmentBEIS/inspect_ai/commit/75d47f3fa5b328b778f6f68e8cbc6afe8a00d7ad))
* **agent-bridge:** Gemini API clients that send snake_case fields, such as LiteLLM, get their tools ([#5893](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5893)) ([58405e1](https://github.com/UKGovernmentBEIS/inspect_ai/commit/58405e14889aa424bf830d3b4093af6ac70432c9))
* **anthropic:** compaction no longer fails with a 400 when a server tool result arrives the turn after its call ([#6514](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6514)) ([3d1dc93](https://github.com/UKGovernmentBEIS/inspect_ai/commit/3d1dc9344f081f507013b43ca446c9d04f7cc6b4))
* bridged sentinel no longer checks a tool result again after 1000 tool calls ([#6747](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6747)) ([8e5a177](https://github.com/UKGovernmentBEIS/inspect_ai/commit/8e5a177b37cc5e802bf5fffe2febbcbd7eb9a344))
* checkpoint resume no longer keeps file modes and extended attributes recorded in the host snapshot ([#6785](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6785)) ([9cca758](https://github.com/UKGovernmentBEIS/inspect_ai/commit/9cca7581ce1698b073275a2eff01dae498e20274))
* custom-instruction model grading no longer scores non-grade verdicts like "GRADE: Cannot determine" as correct ([#6834](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6834)) ([dd94731](https://github.com/UKGovernmentBEIS/inspect_ai/commit/dd9473188207d444f22b1be367519c5ec38587be))
* Docker service using image inspect-computer-tool no longer fails at startup with a build error ([#6743](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6743)) ([dc2f204](https://github.com/UKGovernmentBEIS/inspect_ai/commit/dc2f2044dc1c6b31bb0d4c02a842be68caa10e9f))
* eval_set() no longer leaves the run's active model, generate config and model roles in the caller's context ([#6769](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6769)) ([c8d346f](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c8d346f2a53665808ddaf510e40de853ee7653c6))
* eval() logs stay in memory after the caller drops them ([#6804](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6804)) ([b81fbb2](https://github.com/UKGovernmentBEIS/inspect_ai/commit/b81fbb23cb2d80a91169ce64985b05c833c31fef))
* **google:** convert inline image bytes to a base64 data URI ([#5906](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5906)) ([3c18c03](https://github.com/UKGovernmentBEIS/inspect_ai/commit/3c18c03db2ba08e2281c8e082198710d61ecfabc))
* grouped and frequency headlines stay consistent across sample orders and recomputation ([#6841](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6841)) ([26517dc](https://github.com/UKGovernmentBEIS/inspect_ai/commit/26517dc836b36b5bb2623874645aad0e784530e1))
* in-loop scorers' exec_remote() calls run as the sandbox default user, as exec() does ([#6722](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6722)) ([3028970](https://github.com/UKGovernmentBEIS/inspect_ai/commit/302897062b17a1537882002f37446c003d248e54))
* inspect ctl --log-dir no longer reports a rescored log's reduced sample count as its final total ([#6790](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6790)) ([1434d6b](https://github.com/UKGovernmentBEIS/inspect_ai/commit/1434d6b1df1fd814e580d52eaa66ae5a2f63d186))
* inspect ctl no longer suggests a command built from an argument that holds non-printable characters ([#6759](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6759)) ([01b89cc](https://github.com/UKGovernmentBEIS/inspect_ai/commit/01b89ccf0d00287997246a31b9ee03e35d5e43e3))
* JSON eval log read from a byte stream returns an empty location ([#6760](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6760)) ([f5b851f](https://github.com/UKGovernmentBEIS/inspect_ai/commit/f5b851faa6476fba93f4a18c5e75ce63da6d4f7d))
* keep shared live log writes inside the run buffer ([#6718](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6718)) ([cab2b87](https://github.com/UKGovernmentBEIS/inspect_ai/commit/cab2b874f5ac05937afc1e80b7316cb5873fad98))
* local sandbox read_file() applies the size limit to the bytes it reads ([#6823](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6823)) ([98095f6](https://github.com/UKGovernmentBEIS/inspect_ai/commit/98095f670cd9fa4f4e1759ec585d761c630a7b3d))
* model names that differ only in case no longer share cached responses ([#6839](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6839)) ([3e27864](https://github.com/UKGovernmentBEIS/inspect_ai/commit/3e27864acd4b23c5a3b40de28355c710b824b0aa))
* mypy errors with agent-client-protocol 1.1.0 tool-call content ([#6795](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6795)) ([a1175d9](https://github.com/UKGovernmentBEIS/inspect_ai/commit/a1175d932c8ddd95f5c59ba52f69edd6c079c354))
* **openai:** preserve hosted tool search results on replay ([#6837](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6837)) ([1fb2fd0](https://github.com/UKGovernmentBEIS/inspect_ai/commit/1fb2fd014a5f0a46c4586ebd477b6ef43656e977))
* preserve internal state across multiple assistant text blocks ([#5553](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5553)) ([62e3088](https://github.com/UKGovernmentBEIS/inspect_ai/commit/62e30883cc3c4379d226e4438bed295cf0610c5f))
* reading a Responses conversation no longer fails on a computer call without pending_safety_checks ([#6716](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6716)) ([5db659c](https://github.com/UKGovernmentBEIS/inspect_ai/commit/5db659ca23c33e5daceb014cbdf10fa75884c591))
* reject conflicting epoch reducers when appending scores ([#6840](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6840)) ([0d03d5d](https://github.com/UKGovernmentBEIS/inspect_ai/commit/0d03d5dcb79805f459a378cff4944703ffc8126b))
* S3 writes no longer check that the bucket exists first ([#6756](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6756)) ([4950318](https://github.com/UKGovernmentBEIS/inspect_ai/commit/4950318d7eedf91a8bdb8429cb2a36833015b316))
* **scorer:** preserve explicitly cleared score edit fields ([#6310](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6310)) ([ba79e97](https://github.com/UKGovernmentBEIS/inspect_ai/commit/ba79e97280aca125ee6ae1409ab988ed34480a64))
* secrets in a sentinel proxy's base URL query or fragment no longer reach sidecar errors ([#6793](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6793)) ([311744d](https://github.com/UKGovernmentBEIS/inspect_ai/commit/311744da09749d47efdea151787b9118b9e0448f))
* **sentinel:** a sample no longer waits on an approval prompt after its sidecar question has closed ([#6734](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6734)) ([c2aab5c](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c2aab5cc62f90460f0f48b0ed04bf9e21b2e6f19))
* **sentinel:** log each sentinel's file references from where it was created, relative to the launch directory ([#6736](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6736)) ([238c910](https://github.com/UKGovernmentBEIS/inspect_ai/commit/238c91045dc11f526d88b35d947927862658826e))
* subtask raises IndexError for *args functions ([#6828](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6828)) ([141d256](https://github.com/UKGovernmentBEIS/inspect_ai/commit/141d2564f01c1da897f3deb5aec88b7fdc6d7d6e))

## [0.3.292](https://github.com/UKGovernmentBEIS/inspect_ai/compare/0.3.291...0.3.292) (2026-11-23)


### Breaking Changes

* `exclude_samples()` and `zero_samples()` now return `None`, and `DispositionResult` is no longer exported. Read the affected samples and scores from the log instead of `result.applied` or `result.unchanged`. `inspect log exclude` and `inspect log zero` no longer accept `--json` and print a summary instead of per-sample lines; update scripts to read the log or the summary.
* sandbox providers' `task_init`, `task_init_environment` and `task_cleanup` now run in the launch directory instead of the task directory, and a provider other than Docker (or a Docker subclass) whose `task_init_environment` returns variables now fails setup with a `PrerequisiteError`. Put what `task_init` needs in the sandbox config and pass variables to its subprocesses with `subprocess(env=...)`.

### Features

* a Task can set its own max_samples ([#6642](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6642)) ([12e4744](https://github.com/UKGovernmentBEIS/inspect_ai/commit/12e474464770eaed5b031e86a1f523b2f320015f))
* delete a merged log's shards with `--delete-shards` once the merge is complete ([#6697](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6697)) ([1c60725](https://github.com/UKGovernmentBEIS/inspect_ai/commit/1c607250527fe0389ca39ae914169dd45f2d45d4))
* **google:** support Gemini 4 Neon ([#6654](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6654)) ([b392aec](https://github.com/UKGovernmentBEIS/inspect_ai/commit/b392aec2a33b535dff7fbe83ba75f4c889d8eaa6))
* logs record the tool call id a bridged agent received when the bridge gave a call a new id ([#6675](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6675)) ([cf72dbc](https://github.com/UKGovernmentBEIS/inspect_ai/commit/cf72dbc041f9311d12d8e4b0aeef9208bca276ef))
* **openai:** warn when GPT-6.2 discards replayed reasoning, such as after edit compaction ([#6638](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6638)) ([a195a5e](https://github.com/UKGovernmentBEIS/inspect_ai/commit/a195a5ea93c035d9a930a6d555df80104fce75d3))
* recover_eval_log can finalize crashed logs without a sample buffer, with a chosen status, completion time and log update ([#6652](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6652)) ([71723e9](https://github.com/UKGovernmentBEIS/inspect_ai/commit/71723e97743470b9981068fd95ba102ba0ae228f))
* **sentinel:** a sentinel sidecar can free a sample's facts once its runs end ([#6648](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6648)) ([91001dc](https://github.com/UKGovernmentBEIS/inspect_ai/commit/91001dca767b1571d4cab3d6c45d6872c400203c))
* **sentinel:** replay gives a tool call under a reused call id the model call that proposed it, and replays transcripts Scout imports ([#6446](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6446)) ([065db45](https://github.com/UKGovernmentBEIS/inspect_ai/commit/065db459b536dcd4adb8921e7df3408bda4285d4))
* **sentinel:** replay shows a bridged agent's tool calls and results as the model saw them ([#6624](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6624)) ([9eaf7b7](https://github.com/UKGovernmentBEIS/inspect_ai/commit/9eaf7b7ba884335bdeee119cf8943052ad2d9216))
* **sentinel:** tool steps carry the assistant message that made the call ([#6598](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6598)) ([9946095](https://github.com/UKGovernmentBEIS/inspect_ai/commit/994609574c100277a359ea5a79c0ce33de9bbb73))
* update Fireworks and Together model info ([#6710](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6710)) ([da25f0b](https://github.com/UKGovernmentBEIS/inspect_ai/commit/da25f0bf0ad0bd4a6efddb6065ffd33a38da3538))
* view_image() tool lets models see image files in the sandbox ([#6558](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6558)) ([c3b1469](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c3b14699e2748e41fc0af0fffd48ed1a4f9acff1))


### Bug Fixes

* a final retry that fails before it starts no longer leaves the task retry-pending, and an abandoned retry's display row is completed ([#6644](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6644)) ([f8fd975](https://github.com/UKGovernmentBEIS/inspect_ai/commit/f8fd97509eb5bad8076dad18265e0cf238cebcf4))
* a malformed hash in a shared-buffer manifest can no longer make log recovery open a file outside the buffer ([#6627](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6627)) ([7adfe8c](https://github.com/UKGovernmentBEIS/inspect_ai/commit/7adfe8c1806e1485e69a7bd2ed3f9f4342d1ec63))
* **anthropic:** add Claude Mythos 5.2 to the model database ([#6708](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6708)) ([7ce4393](https://github.com/UKGovernmentBEIS/inspect_ai/commit/7ce43938c47d7d4da5702764c6705743fd4a9242))
* **anthropic:** Claude Mythos 5.2 requests fail with a thinking block binding 400 after conversation history is edited ([#6684](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6684)) ([bc3a36d](https://github.com/UKGovernmentBEIS/inspect_ai/commit/bc3a36d27b00eb8b40542686c4b3bb3789511edf))
* approval views always show the full tool call ([#6661](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6661)) ([41e258c](https://github.com/UKGovernmentBEIS/inspect_ai/commit/41e258c8ad284c75d05c280111d00f032c8933ab))
* **bedrock:** Bedrock models named with a cross-region prefix (us., eu., global.) have no model info or context window ([#6709](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6709)) ([e37c3c9](https://github.com/UKGovernmentBEIS/inspect_ai/commit/e37c3c98492e8cbe67448eb63fe23c13caae4430))
* **bedrock:** send supported reasoning effort to Nova and gpt-oss ([#5943](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5943)) ([a226a2a](https://github.com/UKGovernmentBEIS/inspect_ai/commit/a226a2a7e9748f7225b35acc29944e2298a98bda))
* **bridge:** bridged Google agents keep each tool call's id without a sentinel ([#6635](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6635)) ([371c865](https://github.com/UKGovernmentBEIS/inspect_ai/commit/371c8650f372d35d6e949a5f032e443be84feaa0))
* classify sandbox timeouts so scorers can tell a command deadline from an unresponsive sandbox ([#6308](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6308)) ([5f2e27d](https://github.com/UKGovernmentBEIS/inspect_ai/commit/5f2e27da643a1fc55e70b3086c40eb4cbca08e9e))
* confine temporary attachment files during crashed-log recovery ([#6626](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6626)) ([23513f1](https://github.com/UKGovernmentBEIS/inspect_ai/commit/23513f11cc3cb72d4a97b5556bb0253c97761a0d))
* eval sets refuse a log directory that holds unmerged shards ([#6602](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6602)) ([2248258](https://github.com/UKGovernmentBEIS/inspect_ai/commit/224825826459127a37dface748a974a03df39d5a))
* exec_remote output cut short when a command exits with more than 100 MiB unread ([#6663](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6663)) ([d465ac6](https://github.com/UKGovernmentBEIS/inspect_ai/commit/d465ac69c510889099ac7447b7e344edcb9e34f2))
* **google:** `--seed` now applies to Gemini requests ([#6393](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6393)) ([469c37a](https://github.com/UKGovernmentBEIS/inspect_ai/commit/469c37ab36913321608fab3ea7edf7359fa95a2b))
* **google:** classify image safety stops as content filters ([#5945](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5945)) ([6e199b8](https://github.com/UKGovernmentBEIS/inspect_ai/commit/6e199b8a23a360f50710e818e9361872c17dd748))
* **google:** count tool prompt tokens as input ([#5944](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5944)) ([9f12871](https://github.com/UKGovernmentBEIS/inspect_ai/commit/9f128719d76a99ac0c9f8abcdc0074c596d175ad))
* Grok reasoning tokens missing from output_tokens, so output limits and cost undercount ([#6424](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6424)) ([91a27b3](https://github.com/UKGovernmentBEIS/inspect_ai/commit/91a27b3ca052c2693590d86b2baf15f632fc8cad))
* inspect view bundle and inspect log convert keep files inside the output directory ([#6690](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6690)) ([af1638e](https://github.com/UKGovernmentBEIS/inspect_ai/commit/af1638e6769b6ef1ae774ec2b42e0a93bfc890f4))
* install_skills() with no user inside a sandbox_identity() scope installs a relative skills directory under the scope's cwd ([#6694](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6694)) ([137cde4](https://github.com/UKGovernmentBEIS/inspect_ai/commit/137cde4578708bdca77d0d8a4e3e7492ea8312ee))
* live sample buffer, checkpoint resume and log recovery keep text that begins with attachment:// or tc:// as written ([#6670](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6670)) ([1d28d5b](https://github.com/UKGovernmentBEIS/inspect_ai/commit/1d28d5b0d69fa6233b6b91d82a24978efe3059f6))
* match sample ID globs against visible IDs ([#5929](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5929)) ([72c3084](https://github.com/UKGovernmentBEIS/inspect_ai/commit/72c30848ea2b8cace026fecbb012c2234b5915b3))
* missed sandbox cleanup and LookupError on E2B, Modal and Daytona with several sandbox configurations or an empty SampleSource seed ([#6633](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6633)) ([e131d7c](https://github.com/UKGovernmentBEIS/inspect_ai/commit/e131d7c977584387882bd94cc9a555e1785efc1b))
* model API call payloads in the log keep text that begins with attachment:// or tc:// as written ([#6613](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6613)) ([1bd4e7d](https://github.com/UKGovernmentBEIS/inspect_ai/commit/1bd4e7d4e47db3fe70835baaafa14d3cafce30b1))
* multiple_choice eval hang when a model answers with a long run of spaces ([#6616](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6616)) ([208d172](https://github.com/UKGovernmentBEIS/inspect_ai/commit/208d17273ba6f62ebacfd3bd84b17a620fc6ad6b))
* **openrouter:** cache conversation history for anthropic models accessed via openrouter ([#6283](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6283)) ([e20c28e](https://github.com/UKGovernmentBEIS/inspect_ai/commit/e20c28e994b49459e4404e509d1ff7e24715eb15))
* preserve reasoning in Google bridge text replies ([#6328](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6328)) ([1dd278a](https://github.com/UKGovernmentBEIS/inspect_ai/commit/1dd278a30a57daa79ace9cd158aabf361bbd00c2))
* reapply sample exclusions, remove disposition results and --json, and summarize log exclude and zero output ([#6631](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6631)) ([eb58676](https://github.com/UKGovernmentBEIS/inspect_ai/commit/eb58676cefa5d281348a76e360556b3620b0be64))
* replay Codex subagent messages that carry an id through the agent bridge ([#6518](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6518)) ([bb66e24](https://github.com/UKGovernmentBEIS/inspect_ai/commit/bb66e245f466df595cbda6769c9d8b87da255636))
* sandbox agent bridge's model proxy answers a failed request with an error instead of exiting, and bounds its buffered input and stderr ([#6620](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6620)) ([db05627](https://github.com/UKGovernmentBEIS/inspect_ai/commit/db05627cfc237274cc779ddc43be78584a169494))
* sandbox setup and samples use the task directory's config files without changing the process directory or environment ([#6634](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6634)) ([ac07a27](https://github.com/UKGovernmentBEIS/inspect_ai/commit/ac07a27f03c15543a790520b7ae5e49f83a5aafc))
* **sentinel:** replay pairs a bridged agent's tool calls by the ids the agent received ([#6705](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6705)) ([a161f00](https://github.com/UKGovernmentBEIS/inspect_ai/commit/a161f006649d0d9bc8efd02a52870ef9a86940a2))
* tasks added with enqueue_task() in eval-set selection workers run the real task, not an empty placeholder ([#6643](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6643)) ([ec5d110](https://github.com/UKGovernmentBEIS/inspect_ai/commit/ec5d110b1704a6eb31e2efedec59a12190df80e1))
* the live viewer shows text that begins with attachment:// or tc:// as written ([#6677](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6677)) ([c574b6b](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c574b6bf6674e6d5f6cbb0f95059d7427b23d54b))
* the log viewer no longer follows HTTP(S) redirects when reading logs ([#6689](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6689)) ([67e6a90](https://github.com/UKGovernmentBEIS/inspect_ai/commit/67e6a90005d05093d9e199ac83ec3beafc808fc7))
* tool_with() no longer drops viewer or model_input when combined with parallel ([#6588](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6588)) ([28d5c22](https://github.com/UKGovernmentBEIS/inspect_ai/commit/28d5c2202e1726429f90cd08e99daa5878d09c1a)), closes [#5896](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5896)

## [0.3.291](https://github.com/UKGovernmentBEIS/inspect_ai/compare/0.3.290...0.3.291) (2026-11-17)


### Features

* count samples of a finished log as failures with an empty-attempt run and inspect log zero ([#6579](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6579)) ([7e056a2](https://github.com/UKGovernmentBEIS/inspect_ai/commit/7e056a2ee8060b9a124051152a0f5a5dc8e92a69))
* eval-set selection workers can run their tasks with empty_attempt() for zero_samples() ([#6605](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6605)) ([2dada81](https://github.com/UKGovernmentBEIS/inspect_ai/commit/2dada8174ba768669ee0561e7c1f393fd3640bd8))
* exclude samples of a finished log from its metrics, from Python or inspect log exclude ([#6543](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6543)) ([dcb464f](https://github.com/UKGovernmentBEIS/inspect_ai/commit/dcb464f3b795bf68e530c34fc0ef0f8163b81539))
* **hf:** option to ignore a model repository's generation config, and record template and generation settings in the log ([#6610](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6610)) ([33308b0](https://github.com/UKGovernmentBEIS/inspect_ai/commit/33308b0794f3002814c364e0eb2085bd6dddae73))
* inspect log merge-shards merges a sharded run's logs from the command line ([#6581](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6581)) ([5387a26](https://github.com/UKGovernmentBEIS/inspect_ai/commit/5387a26f05c78ca3f927e521550f4eaaa00a6aee))
* **openai:** support GPT-6.2 Astra and GPT-6.2 Sol ([#6614](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6614)) ([25de466](https://github.com/UKGovernmentBEIS/inspect_ai/commit/25de4667cccd18753ac76b06698e0b7d9432d84d))
* **sentinel:** ask a person about a call when a sentinel sidecar escalates it ([#6519](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6519)) ([b181668](https://github.com/UKGovernmentBEIS/inspect_ai/commit/b1816681f4f4b7e6fb492c555befe1bb724706f0))
* **sentinel:** ask a person about a model's whole turn when a sentinel sidecar escalates it ([#6596](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6596)) ([d30a177](https://github.com/UKGovernmentBEIS/inspect_ai/commit/d30a1774f822dbd59ed8cff26421fb09cd7cc7ec))
* **sentinel:** ask a person about a request when a sentinel sidecar escalates it ([#6617](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6617)) ([bcc1d85](https://github.com/UKGovernmentBEIS/inspect_ai/commit/bcc1d85e6a9acdcff23b2ecb190d7fc5d6803752))
* **sentinel:** human() can ask a person about a request before the model is sent it ([#6615](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6615)) ([b1f6078](https://github.com/UKGovernmentBEIS/inspect_ai/commit/b1f60783be2a277ad6028e1cb2ad8ba2e126547c))
* **sentinel:** run sentinels for bridged agents ([#5765](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5765)) ([c7f96da](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c7f96dad0abc668b9bfc8d6c324984d17ea1ca8f))
* update Fireworks and Together model info ([#6426](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6426)) ([ca0ab01](https://github.com/UKGovernmentBEIS/inspect_ai/commit/ca0ab01e5ff4cefd34223a7463b6e245e2bd3808))


### Bug Fixes

* a bridged host tool answered with the agent's own timeout is no longer linked as its result ([#6523](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6523)) ([d59b5e2](https://github.com/UKGovernmentBEIS/inspect_ai/commit/d59b5e258ff932e6930b9aff9e600845d72f2999))
* ACP clients show the agent as still working after a turn ends on a limit or error ([#6553](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6553)) ([8c2e11f](https://github.com/UKGovernmentBEIS/inspect_ai/commit/8c2e11fc81e1aee489101645a91d549934bd0b7d))
* an MCP tool called while its local server is still connecting no longer runs ahead of the handshake or fails with it ([#6552](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6552)) ([cf2e2d7](https://github.com/UKGovernmentBEIS/inspect_ai/commit/cf2e2d766de42f6cbf1e440be7690073da73ad0a))
* Anthropic usage undercounted when a request compacts its context ([#6390](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6390)) ([998f93a](https://github.com/UKGovernmentBEIS/inspect_ai/commit/998f93ab4126d760cdbba16af40cde9d24f50dd4))
* exclude sentinel, approver and reviewer spend from cost limits; add suspend_cost_limit() and suspend_limits() ([#6517](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6517)) ([bf036e4](https://github.com/UKGovernmentBEIS/inspect_ai/commit/bf036e406781d6f17760629d586a88773e2afdc3))
* exec_remote start whose command closes stdin before reading its input always fails with "Connection lost" instead of sometimes starting with the input dropped ([#6540](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6540)) ([e5dee1c](https://github.com/UKGovernmentBEIS/inspect_ai/commit/e5dee1ceb5533b4811b481bf667ced15047f7983))
* Gemini computer-use calls lose Gemini's intent field and exact coordinates on replay ([#6589](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6589)) ([3f34c35](https://github.com/UKGovernmentBEIS/inspect_ai/commit/3f34c357fd15f8d861974fda47228bd9db509b7f))
* harden checkpoint snapshot IDs against option injection ([#6580](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6580)) ([b01cb66](https://github.com/UKGovernmentBEIS/inspect_ai/commit/b01cb66f237d66fa648f01097d7fdbea63a76408))
* install_skills() inside a sandbox identity scope fails for a skill with scripts when the image's working directory is closed to the scope's user ([#6583](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6583)) ([ce19dd3](https://github.com/UKGovernmentBEIS/inspect_ai/commit/ce19dd38e490120590c78cbeea0f5e3e8d3ba5f6))
* model completions in logs from before 0.3.123 read back as text instead of an attachment:// reference ([#6587](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6587)) ([3276a52](https://github.com/UKGovernmentBEIS/inspect_ai/commit/3276a5206c6fd044242fd5fc1ab5cacc8fb712b7))
* model text that begins with attachment:// or tc:// reads back from the log as written ([#6584](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6584)) ([ab2122c](https://github.com/UKGovernmentBEIS/inspect_ai/commit/ab2122c02c53b2bd1a5203597775ac0e25bb8e8f))
* OpenAI native compaction crashes when a user message contains an image or file ([#6436](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6436)) ([92fa034](https://github.com/UKGovernmentBEIS/inspect_ai/commit/92fa03413a6228b03388559e0a46499b7d743798))
* reduce probability of Docker sandbox project name collisions ([#6575](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6575)) ([386b487](https://github.com/UKGovernmentBEIS/inspect_ai/commit/386b4874c3397639c4df7a4b2d1206685f510e8b))
* remote MCP server credentials are no longer written to eval logs ([#6492](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6492)) ([8582920](https://github.com/UKGovernmentBEIS/inspect_ai/commit/85829201b7b40c9f06da145548b3f7f0318b8e84))
* replay pairs each tool call with its own approvals and sentinel checks when a call id repeats ([#6370](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6370)) ([db7be4e](https://github.com/UKGovernmentBEIS/inspect_ai/commit/db7be4ef6664d3081ae9779a5fccf251cc357126))
* S3 downloads keep extra chunks in memory on a busy machine ([#6586](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6586)) ([f442184](https://github.com/UKGovernmentBEIS/inspect_ai/commit/f442184d977da21da62d1888e6364e84b8bc06a1))
* samples_df no longer uses pandas' deprecated drop_duplicates(inplace=True) ([#6383](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6383)) ([a3b8090](https://github.com/UKGovernmentBEIS/inspect_ai/commit/a3b8090965f96f27f51dfdd00bf99d2c42cda5a6))
* sandbox calls inside a sandbox identity scope default to the scope's working directory ([#6539](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6539)) ([a2e99b2](https://github.com/UKGovernmentBEIS/inspect_ai/commit/a2e99b2a04fe2b99cf278257d9a33a40511dd0e2))
* tools with an `Enum`, `date` or `Path` parameter default failing every model call ([#6458](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6458)) ([f68c610](https://github.com/UKGovernmentBEIS/inspect_ai/commit/f68c610e99f04829045ab8ebe75b2b8bd71dc042))

## [0.3.290](https://github.com/UKGovernmentBEIS/inspect_ai/compare/0.3.289...0.3.290) (2026-11-13)


### Features

* active_model_event_id() returns the in-flight model call attempt's event id ([#6529](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6529)) ([c060c20](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c060c201c5681dd09dbe3edb5f01e5947218bfb9))
* each message keeps one id through the agent bridge and the log, and tool events record the message that proposed them ([#6143](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6143)) ([187d19f](https://github.com/UKGovernmentBEIS/inspect_ai/commit/187d19f65c82f3bc49c1b3d82726e2b4f67bb78f))
* excluded epochs are left out of epoch reduction, and score reasons gain excluded and zeroed ([#6528](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6528)) ([b4aa05b](https://github.com/UKGovernmentBEIS/inspect_ai/commit/b4aa05b85d3698fbae65eaa0beb14e2e8eb9cc2c))
* **google:** support Gemini 4 Carbon ([#6466](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6466)) ([8c6f22a](https://github.com/UKGovernmentBEIS/inspect_ai/commit/8c6f22ad8315fa7f9f8870369ba2e28c47d76886))
* **google:** support Gemini 4 Hydrogen ([#6547](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6547)) ([d0c2ae1](https://github.com/UKGovernmentBEIS/inspect_ai/commit/d0c2ae1697b3d2189660d5cbe522e9640d773d71))
* logs of errored or cancelled evals keep their total sample count ([#6476](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6476)) ([5a1654f](https://github.com/UKGovernmentBEIS/inspect_ai/commit/5a1654f60e8e96a7425574d395bcff73cf0aa40b))
* **meta:** support Muse Ember 1.0 and Muse Wonder 1.0 ([#6467](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6467)) ([e95b39b](https://github.com/UKGovernmentBEIS/inspect_ai/commit/e95b39b81a659707a321160b22c3f3d073153a22))
* **mistral:** support Mistral Large 4 ([#6531](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6531)) ([1ac1482](https://github.com/UKGovernmentBEIS/inspect_ai/commit/1ac148207dd8bd2e68691254e8d47b2c2a7d7971))
* sandbox agent bridge inside a sandbox identity scope serves only the scope's user ([#6270](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6270)) ([9a0b77e](https://github.com/UKGovernmentBEIS/inspect_ai/commit/9a0b77e912d464e604e6ea9ad7c7eb2bbcb8331c))
* **sentinel:** count a sentinel sidecar's judging time as waiting and its judge models' usage in the eval ([#6513](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6513)) ([0152514](https://github.com/UKGovernmentBEIS/inspect_ai/commit/0152514e8d814dad6f41cfc01f2c06f63448f60c))
* **sentinel:** sign calls to a sentinel sidecar instead of sending the eval's token ([#6444](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6444)) ([9961043](https://github.com/UKGovernmentBEIS/inspect_ai/commit/9961043a82527fac6bbc938a4397692b76f07c5d))


### Bug Fixes

* a bridged agent's host tools make no model call after a limit is reached ([#6500](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6500)) ([55e9344](https://github.com/UKGovernmentBEIS/inspect_ai/commit/55e93440737edeba60cfbacd267d0f697419d3bb))
* a bridged agent's queued requests and native compactions make no model call after a limit is reached ([#6434](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6434)) ([10dc86e](https://github.com/UKGovernmentBEIS/inspect_ai/commit/10dc86e4847f4413637bd3eb554a9430a54e69f4))
* a large denied sandbox bridge host tool call no longer uses extra memory to check for retries ([#6471](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6471)) ([6a1efac](https://github.com/UKGovernmentBEIS/inspect_ai/commit/6a1efac23e07446fb3cf83df459ac06b20572757))
* a retry chosen in the cancel dialog no longer re-runs a task cancelled with inspect ctl ([#6457](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6457)) ([40d60b8](https://github.com/UKGovernmentBEIS/inspect_ai/commit/40d60b8e2a75d9dae2f93f85235e7238607c3d8b))
* a second eval() in the same process ignores a changed display setting ([#6267](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6267)) ([674ac5e](https://github.com/UKGovernmentBEIS/inspect_ai/commit/674ac5e8233538850d1aaf96e6bf2f258a81cf15))
* ACP approval and ask_user requests stuck on a client that switched sample or rejected the request ([#6487](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6487)) ([acd87bb](https://github.com/UKGovernmentBEIS/inspect_ai/commit/acd87bb65173dd0c6c3a33c51f7dc19e63c0030a))
* agents wrapped with as_tool or as_solver fail when reused with limits ([#6387](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6387)) ([842a233](https://github.com/UKGovernmentBEIS/inspect_ai/commit/842a2334f6c3ffd03eef0b60e31e348044a16980))
* an operator cancel during scoring no longer hides a scorer error ([#6455](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6455)) ([4364a56](https://github.com/UKGovernmentBEIS/inspect_ai/commit/4364a566d5e9ae4feda7ae24128e82523fea0973))
* **anthropic:** long requests no longer retry forever on the 10 minute read timeout ([#6511](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6511)) ([fbb88c6](https://github.com/UKGovernmentBEIS/inspect_ai/commit/fbb88c6e834bd2c043ca4d2430472c340a196416))
* async fsspec reads block the event loop ([#6012](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6012)) ([099d83a](https://github.com/UKGovernmentBEIS/inspect_ai/commit/099d83a155ff055836951ddedfbe77f414284c39))
* **computer:** type action doesn't use Return for newlines ([#6490](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6490)) ([fba8be6](https://github.com/UKGovernmentBEIS/inspect_ai/commit/fba8be67ec1a10a204a536341b2f63fb250b6854))
* count a sample once toward `fail_on_error` when its `score_on_error` scoring also fails ([#6507](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6507)) ([36294bb](https://github.com/UKGovernmentBEIS/inspect_ai/commit/36294bba53f4d703f1048de2b84e8ee5334c68e9))
* eval() raises an error instead of silently running a different task registered under the same name ([#6231](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6231)) ([918246a](https://github.com/UKGovernmentBEIS/inspect_ai/commit/918246a85f113e1266e3517c9d1dbc50e8f320ca))
* keep a host's Rich progress context usable after an eval ([#6409](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6409)) ([95024b3](https://github.com/UKGovernmentBEIS/inspect_ai/commit/95024b3ff5d06f691708f14730911f6e001bcb39))
* keep the other batch results when one result row fails to parse ([#6217](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6217)) ([36eaa3e](https://github.com/UKGovernmentBEIS/inspect_ai/commit/36eaa3e68e0316ef775b9cf52e29d2cb45fc0cca))
* list_files() no longer runs a path starting with - as a find action ([#6489](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6489)) ([88eef6a](https://github.com/UKGovernmentBEIS/inspect_ai/commit/88eef6a234f8522dd7c0e5745c6a0e4f2486227e))
* math() timeouts no longer look like wrong answers in eval logs ([#6384](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6384)) ([16a39eb](https://github.com/UKGovernmentBEIS/inspect_ai/commit/16a39eb9ccfe118ecc945b7371b806c786a2be15))
* messages_df() keeps messages that several samples share ([#6389](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6389)) ([8abad63](https://github.com/UKGovernmentBEIS/inspect_ai/commit/8abad63fa05d9ceb894d56aee454f829eef1d5df))
* **moonshot:** honor low and high reasoning effort for Kimi K3 ([#5946](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5946)) ([bc9998c](https://github.com/UKGovernmentBEIS/inspect_ai/commit/bc9998ccac23456e206b67205d4e0ba043ebe769))
* **openai-responses:** preserve content_filter stop reason on partial tool calls ([#6227](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6227)) ([d08cf15](https://github.com/UKGovernmentBEIS/inspect_ai/commit/d08cf1575be01ba0a3e3a160708543d1aecbc8ac))
* **openai:** computer tool results with no screenshot no longer fail the next request with a 400 ([#6516](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6516)) ([35fa403](https://github.com/UKGovernmentBEIS/inspect_ai/commit/35fa4037047ea6ce5fd5e3d491759c838f33d23b))
* pick the JSON reader from the URL path, not the whole URL ([#6209](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6209)) ([3391d54](https://github.com/UKGovernmentBEIS/inspect_ai/commit/3391d54fa531ccab8f9cb7d7fa68e880815bc0a1))
* read digits before a Chinese unit as one number ([#6208](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6208)) ([c8c58d4](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c8c58d469ae99ccd87bda69b4ceab82aad493df1))
* recovered samples keep their store ([#6165](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6165)) ([13149f6](https://github.com/UKGovernmentBEIS/inspect_ai/commit/13149f62d05e0e1acb51ef5dc294541d8a0d7719))
* score numbers wrapped in full-width punctuation ([#6381](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6381)) ([a82e702](https://github.com/UKGovernmentBEIS/inspect_ai/commit/a82e7026adf766279a5658478c9258e8ca00361f))
* **sentinel:** a sidecar call that ends a sample on a token, cost or turn limit shows only the model's time ([#6542](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6542)) ([e4435ba](https://github.com/UKGovernmentBEIS/inspect_ai/commit/e4435baa530d05324358bedc3782609c952f9876))
* stop Hugging Face provider sending two BOS tokens for Gemma and Llama 3 ([#6385](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6385)) ([2ce28a3](https://github.com/UKGovernmentBEIS/inspect_ai/commit/2ce28a37c514d2d6188f3f8d4ed672663c3678f0))
* vLLM and SGLang server API keys are no longer written to logs or startup errors ([#6493](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6493)) ([793f79e](https://github.com/UKGovernmentBEIS/inspect_ai/commit/793f79eaaed4314069f0d14843c7c56ad0b21136))
* web_search() Google provider no longer logs the API key on connection retry ([#6491](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6491)) ([050c34f](https://github.com/UKGovernmentBEIS/inspect_ai/commit/050c34fd0e3c1c2d69dac96d59507ef9e4997aa7))


### Performance Improvements

* copy shard sample members into the merged log without recompressing them ([#6488](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6488)) ([26f6d05](https://github.com/UKGovernmentBEIS/inspect_ai/commit/26f6d05755a65b09164398ed42c8f0f489abdfe5))

## [0.3.289](https://github.com/UKGovernmentBEIS/inspect_ai/compare/0.3.288...0.3.289) (2026-11-10)


### Features

* **anthropic:** support Claude Fable 5.2 ([#6443](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6443)) ([cd2d730](https://github.com/UKGovernmentBEIS/inspect_ai/commit/cd2d730ec0fd59180094cec0dbfbd434d233890a))
* **sentinel:** act on a sentinel sidecar's decisions when model calls go through a proxy ([#6303](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6303)) ([a0ce5ab](https://github.com/UKGovernmentBEIS/inspect_ai/commit/a0ce5ab59f538252a635753afef0ba06d7c99cde))


### Bug Fixes

* ACP code no longer imports acp.helpers, which agent-client-protocol 1.0 removed ([#6422](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6422)) ([73db901](https://github.com/UKGovernmentBEIS/inspect_ai/commit/73db901191f357d5ed651fbcd7580fe2e613611d))
* **anthropic:** estimate tokens locally for Bedrock models ([#6175](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6175)) ([a5639be](https://github.com/UKGovernmentBEIS/inspect_ai/commit/a5639be80de28e9711b83fa4870a4a61c73060c9))
* **bedrock:** include cache tokens in streamed usage ([#5942](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5942)) ([3e9fc57](https://github.com/UKGovernmentBEIS/inspect_ai/commit/3e9fc574826ff0b71b340ab71d7fa282dff40334))
* checkpoint restore time is linear (not quadratic) in the number of restored events ([#6401](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6401)) ([319a319](https://github.com/UKGovernmentBEIS/inspect_ai/commit/319a319fc063388aa8ea8851383d724d80cc2c99))
* eval_set no longer re-runs or double-returns a task logged by separate runs ([#6428](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6428)) ([0fae2fe](https://github.com/UKGovernmentBEIS/inspect_ai/commit/0fae2fee49506f4522fdc55334731dd33b7634a4))
* evaluate missing samples when eval_set selection changes ([#6427](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6427)) ([2e0eff3](https://github.com/UKGovernmentBEIS/inspect_ai/commit/2e0eff396f7b62032b24953b3d4db1526a4803f3))
* f1 stop words not removed when separated by a newline or tab ([#5940](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5940)) ([e253d18](https://github.com/UKGovernmentBEIS/inspect_ai/commit/e253d18ea2c0a3ea1c7030c354aa442ab7268e8d))
* Gemini go_back, go_forward and search computer calls are replayed with the wrong arguments ([#6373](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6373)) ([63a724c](https://github.com/UKGovernmentBEIS/inspect_ai/commit/63a724c5895686f2b6dbacc9742b57d5998ea04f))
* **google:** computer use doesn't clear field before typing text ([#6145](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6145)) ([6088d4b](https://github.com/UKGovernmentBEIS/inspect_ai/commit/6088d4b3c2d1bd16afe81c9cbfa5f64892183053))
* inspect score --stream replacing its input log with a partial log ([#6174](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6174)) ([18982e3](https://github.com/UKGovernmentBEIS/inspect_ai/commit/18982e35a68d4aebfff7f351e2c029067014ed8c))
* **openrouter:** preserve max reasoning effort ([#6185](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6185)) ([4a7d219](https://github.com/UKGovernmentBEIS/inspect_ai/commit/4a7d219c642fa20c07fdd8c19b5fa3f9d19478cb))
* preserve eval samples containing lone surrogate messages ([#6386](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6386)) ([3113633](https://github.com/UKGovernmentBEIS/inspect_ai/commit/31136331885d1b84b4962eaac05138be2ddd49c9))
* preserve retry cost and dataset memory limits and accept model cost config ([#6429](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6429)) ([3643181](https://github.com/UKGovernmentBEIS/inspect_ai/commit/36431815fc0d1dcd5dbece3edc19347a964b730a))
* reject duplicate column names in csv_dataset ([#6057](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6057)) ([9838aeb](https://github.com/UKGovernmentBEIS/inspect_ai/commit/9838aeb9cb821e378773ba2ecee286ca89f70261))
* samples_df, messages_df and events_df raise on unreadable eval columns despite strict=False ([#6186](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6186)) ([395fa3f](https://github.com/UKGovernmentBEIS/inspect_ai/commit/395fa3fda324b378a0e8fd577ea5d213af5ff2ae))
* score compound Chinese large units such as 一万亿 correctly ([#6179](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6179)) ([d92ad2e](https://github.com/UKGovernmentBEIS/inspect_ai/commit/d92ad2edbba7565814fd433f760b6e14c773074d))
* tag blank completions with reason no_response in model_graded_qa and choice ([#5987](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5987)) ([7a168f5](https://github.com/UKGovernmentBEIS/inspect_ai/commit/7a168f5ff95496bcd8bb237247f56cbf9d366437))
* task listing and evaluation with absolute paths ([#5268](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5268)) ([da64cc6](https://github.com/UKGovernmentBEIS/inspect_ai/commit/da64cc6475734b3b4873de6c1957d727c86ba192))
* task retries no longer reuse one dynamic sample's result for another sample without an id ([#6314](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6314)) ([d7c0122](https://github.com/UKGovernmentBEIS/inspect_ai/commit/d7c01220c17947f53078141f1f2d299e837436e8))
* the sdist no longer includes the sandbox tools binaries; an install built from it downloads them at first use ([#6306](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6306)) ([033726e](https://github.com/UKGovernmentBEIS/inspect_ai/commit/033726e73482aa87fd65139fcc61c3a2fea0ce6d))
* Type sandboxenv and hooks so decorated classes keep their own type ([#6009](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6009)) ([b30ad16](https://github.com/UKGovernmentBEIS/inspect_ai/commit/b30ad16c2eaa7d6c7051759bd5ec253d2b0d09d5))

## [0.3.288](https://github.com/UKGovernmentBEIS/inspect_ai/compare/0.3.287...0.3.288) (2026-11-06)


### Breaking Changes

* environments with `google-genai` `2.x` fail the `validate_google_client` version check. Install `google-genai>=3.0.0`.
* Evaluations using the automatically generated Docker sandbox must provide an explicit image if they need the `nonroot` account, `pipx`, or Playwright browser dependencies.
* Replace calls to `web_browser()` or its `web_browser_tools()` alias with `web_search()` for retrieval, or `computer()` / sandbox MCP tools for browser interaction; see #5497 for migration options.

### Features

* a runtime can keep a react() or deepagent() loop going after it answers ([#6212](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6212)) ([cea079d](https://github.com/UKGovernmentBEIS/inspect_ai/commit/cea079d229b82a5c3b784abcb32d3e26a3391738))
* custom tools inside a sandbox identity scope run as the scope's user ([#6316](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6316)) ([572e288](https://github.com/UKGovernmentBEIS/inspect_ai/commit/572e288078027db90ce3c776774f2e1ee3e6c756))
* experimental transcript events for agent communication and agent swarm evidence ([#6164](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6164)) ([cba2b16](https://github.com/UKGovernmentBEIS/inspect_ai/commit/cba2b16fb411863ab381bc856567f635d0a29107))
* inspect ctl sample agent lists a sample's named agents and messages, pauses, resumes or stops them ([#6297](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6297)) ([0a56f69](https://github.com/UKGovernmentBEIS/inspect_ai/commit/0a56f693ba9132c43a1347180542376101f716d7))
* remove deprecated web browser tools ([#6264](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6264)) ([de4b309](https://github.com/UKGovernmentBEIS/inspect_ai/commit/de4b309791b2d4d49d3064f3c2760f37ba86cc92))
* run each agent's sandbox tools as its own user ([#6190](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6190)) ([f59945e](https://github.com/UKGovernmentBEIS/inspect_ai/commit/f59945e549850a88825ba0368b14ca3d9a699b32))
* **sentinel:** replay logs that do not record model-call origins, with turns inferred from the timeline ([#6098](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6098)) ([7cf09c9](https://github.com/UKGovernmentBEIS/inspect_ai/commit/7cf09c929b3ea9138762ca9e4d8d23f119554ee6))
* use the official Python image for default Docker sandboxes ([#6238](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6238)) ([cb7645f](https://github.com/UKGovernmentBEIS/inspect_ai/commit/cb7645ffe83bf6fee7778832f03610f50a5cd2e3))


### Bug Fixes

* `inspect view` no longer terminates an unrelated process that reused a crashed server's pid ([#6247](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6247)) ([689a92e](https://github.com/UKGovernmentBEIS/inspect_ai/commit/689a92e1ed94e35ed75a750808686d928d4f2f94))
* a bridged agent's retries after a limit no longer pay for a compaction each ([#6304](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6304)) ([3c75374](https://github.com/UKGovernmentBEIS/inspect_ai/commit/3c75374903e48d2d8e49eea9dcf01c1bf351867f))
* a sample limit reached by overlapping bridged generations ends the sample after an inner limit ([#6263](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6263)) ([642ee4b](https://github.com/UKGovernmentBEIS/inspect_ai/commit/642ee4bd00bf24a2b1f77e7237cebb75a8ad5ee2))
* aborting one task while a sample fails no longer stops the whole run ([#6272](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6272)) ([1ddc34d](https://github.com/UKGovernmentBEIS/inspect_ai/commit/1ddc34d5bc96f79c387459ddd046b6072a17b384))
* **agent-bridge:** Gemini tool calls through the chat completions bridge keep their thought signatures ([#5892](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5892)) ([00d9882](https://github.com/UKGovernmentBEIS/inspect_ai/commit/00d9882b6c1081071100ab448b4bfaa4606b1afa))
* an interrupted agent turn no longer breaks the conversation on Bedrock or Google, or leaves its tool calls pending in the log ([#6296](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6296)) ([c0f2e42](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c0f2e4275dcdbd2ca145616e473a8f70a82c0508))
* avoid tenacity 9.2.1 'initial' DeprecationWarning in retry backoff ([#6196](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6196)) ([9498a0a](https://github.com/UKGovernmentBEIS/inspect_ai/commit/9498a0aa426c24e9e02e05b6dab30b8103f21129)), closes [#5989](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5989)
* batch result send failure no longer crashes the eval ([#6233](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6233)) ([ae3af35](https://github.com/UKGovernmentBEIS/inspect_ai/commit/ae3af3549d20a2aa0244ec169529db5cfee0b113))
* **bedrock:** enable adaptive thinking on Claude 5 ([#5941](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5941)) ([bfc7c72](https://github.com/UKGovernmentBEIS/inspect_ai/commit/bfc7c72f11d009e62189c411d9a019a4f3923ae4))
* closing the task cancel dialog no longer clears a pending drain or cancel ([#6250](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6250)) ([242da5f](https://github.com/UKGovernmentBEIS/inspect_ai/commit/242da5feb0dd14ef1d3b9fa110719502bbf5b9eb))
* computer() keeps its latest screenshots when other tools have also run ([#6180](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6180)) ([3d31a1d](https://github.com/UKGovernmentBEIS/inspect_ai/commit/3d31a1ddbffa03da5b7d8ca92e4d4cca570f1415))
* cost limits now count calls that trip a token limit ([#6349](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6349)) ([829f1b9](https://github.com/UKGovernmentBEIS/inspect_ai/commit/829f1b93ad7eac13da659c50b6bf99d4d18ad7b6))
* dataframe column paths with [*] rejected under jsonpath-ng 1.16.0 ([#6318](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6318)) ([1a04094](https://github.com/UKGovernmentBEIS/inspect_ai/commit/1a0409407acaa5c421156f1e4eaddcfd90672585))
* Docker exec with a timeout returns a command's own exit 124 instead of raising TimeoutError ([#6183](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6183)) ([706b4c5](https://github.com/UKGovernmentBEIS/inspect_ai/commit/706b4c5d6a3af83150ae3fc66ddf84b6bc37f50f))
* don't score an earlier grade when the final verdict line can't be parsed ([#6198](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6198)) ([c7fa0d2](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c7fa0d25cdd5c6477cc25e7c5cc26eafab2296b6))
* evals_df() model_args column shows the model args instead of the ([7e0c5a0](https://github.com/UKGovernmentBEIS/inspect_ai/commit/7e0c5a0edfc6f72830bc82724d602103cf9a0a5a))
* evals_df() model_args column shows the model args instead of the base URL ([#6172](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6172)) ([7e0c5a0](https://github.com/UKGovernmentBEIS/inspect_ai/commit/7e0c5a0edfc6f72830bc82724d602103cf9a0a5a))
* exec_remote returns fast commands without a fixed 5 s poll wait ([#6313](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6313)) ([7b62abc](https://github.com/UKGovernmentBEIS/inspect_ai/commit/7b62abc5059f8bc50de4bf0d336f29fdfbce7e59))
* **google:** batch requests with thought signatures or inline media serialize to JSON ([#6242](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6242)) ([e08662f](https://github.com/UKGovernmentBEIS/inspect_ai/commit/e08662fde87fb18cb207902156165e6abad803a5)), closes [#6214](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6214)
* **google:** failed, cancelled or expired batch jobs no longer hang their samples ([#6234](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6234)) ([4499e04](https://github.com/UKGovernmentBEIS/inspect_ai/commit/4499e044d5e24e37759b8baa0c0a581e6e2b8f33))
* **google:** Gemini 3 400 error when replaying a web search and a parallel function call ([#6289](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6289)) ([e84896e](https://github.com/UKGovernmentBEIS/inspect_ai/commit/e84896ece8c78f4654ecb67daeb4c0aefbeb2324))
* **google:** streamed responses drop signed generated images ([#6241](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6241)) ([6ba3296](https://github.com/UKGovernmentBEIS/inspect_ai/commit/6ba32968711b1a7437ad6e9e71064a33b2de49a8))
* harden model-graded scorer prompts against fake data markers in the graded answer ([#6282](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6282)) ([e016fe2](https://github.com/UKGovernmentBEIS/inspect_ai/commit/e016fe2bd75d503da4ade67ebe77feda64174bfb))
* human approval cancelled as it is answered no longer fails with KeyError ([#6266](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6266)) ([87f5016](https://github.com/UKGovernmentBEIS/inspect_ai/commit/87f50167f72d031b382eb2fc1edb3a6afeb340ce))
* keep cached responses separate when model arguments change ([#6271](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6271)) ([d30b973](https://github.com/UKGovernmentBEIS/inspect_ai/commit/d30b97302b30379c45dcea2964134cf73adf5d7f))
* old logs read back with different message ids and working_start on every read ([#6103](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6103)) ([75692ec](https://github.com/UKGovernmentBEIS/inspect_ai/commit/75692ec4d555ff8d481b2cc44c76fa63d0e2801f))
* on_task_end hook not called when a task is cancelled or fails ([#6273](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6273)) ([c678272](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c6782725a79d9cd7e9be595b7c7a7ae47aaf4fb3))
* **openai:** cancelled or expired batches no longer hang their samples ([#6249](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6249)) ([bc4dda0](https://github.com/UKGovernmentBEIS/inspect_ai/commit/bc4dda083c39ca285b001591350f6fb1f77784e7))
* read ctl --file stdin with click.open_file ([#6336](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6336)) ([5f6910e](https://github.com/UKGovernmentBEIS/inspect_ai/commit/5f6910e7395db17bd6d3bdbe957ba1910628ad12))
* read_eval_log(exclude_fields={"events"}) no longer fails on samples ([8e0ae3e](https://github.com/UKGovernmentBEIS/inspect_ai/commit/8e0ae3e43323f812a897d5308ee62cc3d99e7b07))
* read_eval_log(exclude_fields={"events"}) no longer fails on samples with timelines ([#6173](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6173)) ([8e0ae3e](https://github.com/UKGovernmentBEIS/inspect_ai/commit/8e0ae3e43323f812a897d5308ee62cc3d99e7b07))
* report closed exec_remote stdin consistently ([#6343](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6343)) ([1a9fb3d](https://github.com/UKGovernmentBEIS/inspect_ai/commit/1a9fb3db0302499af394afabd10c754431a3a4a3))
* require google-genai&gt;=3.0.0, accept Gemini /v1/ on sandbox proxy, default Developer API to v1beta ([#6352](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6352)) ([39d40bc](https://github.com/UKGovernmentBEIS/inspect_ai/commit/39d40bc3b829ec6b11d1ef1235f648e7e8c8d095))
* retry sample buffer connect when a sibling removes its directory during mkdir ([#6305](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6305)) ([27f18ff](https://github.com/UKGovernmentBEIS/inspect_ai/commit/27f18ff7d5bd4b8d7752912c1e0cd28e2e912e88))
* sample event stream ownership and cancellation cleanup ([#5737](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5737)) ([cb9eae3](https://github.com/UKGovernmentBEIS/inspect_ai/commit/cb9eae36635a2ea2a3d6a0459b5667c712e6ebd2))
* sandbox exec_remote returns the command's exit code when it exits just before a kill ([#6251](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6251)) ([9619c27](https://github.com/UKGovernmentBEIS/inspect_ai/commit/9619c27d069f8b3625c26df58ee5911c958ada19))
* sandbox tools installed by another Inspect release are no longer reused ([#6302](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6302)) ([09f1ba3](https://github.com/UKGovernmentBEIS/inspect_ai/commit/09f1ba3bd8c7a9e6ccb9dcff25f8f9e220723b1f))
* show prerequisite errors when the display is disabled ([#6229](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6229)) ([14fd618](https://github.com/UKGovernmentBEIS/inspect_ai/commit/14fd61845184c432927dd87799b1085516c8826c))
* show the import error when a required hook's package fails to load, and keep checking on later calls ([#6257](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6257)) ([15c780b](https://github.com/UKGovernmentBEIS/inspect_ai/commit/15c780b8922232e93c4aab0915d2421d6e87b91d))
* throttled display updates stop firing after an error or a cancelled eval ([#6248](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6248)) ([a156049](https://github.com/UKGovernmentBEIS/inspect_ai/commit/a156049422bb4319aaf86c0b0c7f678338c6b26e))
* tool_with() keeps a tool's current name and descriptions unless they are passed, so renaming an MCP tool works ([#6181](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6181)) ([ae224b7](https://github.com/UKGovernmentBEIS/inspect_ai/commit/ae224b7ce37a05d1d3cb932b14bbd58ecc8e4955))
* tools in a sandbox identity scope get the scope user's HOME, not one the image sets ([#6276](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6276)) ([325942c](https://github.com/UKGovernmentBEIS/inspect_ai/commit/325942c556beeb7d57ece4f89632727a6a5d348f))
* verify every non-dev sandbox-tools binary before inject ([#6342](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6342)) ([2d902ba](https://github.com/UKGovernmentBEIS/inspect_ai/commit/2d902baee4edd72afcba524447dc7f2ac5bb4923))


### Performance Improvements

* share logged model-call messages across calls ([#6047](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6047)) ([c3360ce](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c3360cea51762b3b2411f0d471da33de418724ba))

## [0.3.287](https://github.com/UKGovernmentBEIS/inspect_ai/compare/0.3.286...0.3.287) (2026-10-31)


### Features

* a runtime can hold and rewrite a react() conversation at turn boundaries, and compaction handlers gain reset() ([#6201](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6201)) ([7340817](https://github.com/UKGovernmentBEIS/inspect_ai/commit/7340817a6fb5eb20c14520d13ce8c146d2d893c8))
* reserve the range_goal registry type for inspect_ranges goal types ([#6224](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6224)) ([3dcbf00](https://github.com/UKGovernmentBEIS/inspect_ai/commit/3dcbf005c0763cd91ea5e2da87551e57c04c61c1))
* **sentinel:** the sentinel host gives the input budget and the token count of a monitor model ([#6132](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6132)) ([f1074f9](https://github.com/UKGovernmentBEIS/inspect_ai/commit/f1074f913b1f9adf31482271b7eaa91545652f9c))


### Bug Fixes

* an agent limit reached by a sandbox-bridged agent ends that agent, not the sample ([#6123](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6123)) ([c0b94c3](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c0b94c3a4403ab59232f53ae3736f4decafe560e))
* **anthropic:** unrecognised Claude models fail with "Invalid signature in thinking block" when an agent's tools change ([#6206](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6206)) ([18216c3](https://github.com/UKGovernmentBEIS/inspect_ai/commit/18216c31acfeb6c56cdb35bb61f6328c6c75665b))
* **bridge:** a limit raised in a bridged host tool no longer ends the sample ([#6129](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6129)) ([3896cba](https://github.com/UKGovernmentBEIS/inspect_ai/commit/3896cba0840703f5500800dc022a96f143842149))
* **bridge:** approval policies now see a bridged tool call under the tool it runs, whatever name the agent declared ([#6192](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6192)) ([7937b03](https://github.com/UKGovernmentBEIS/inspect_ai/commit/7937b03919bf45515651fbe4cc5e735a02fbef70))
* Docker file operations report unknown users as unsupported on Docker Engine 28 ([#6152](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6152)) ([c300b90](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c300b90fa0d043a4e720bc2255be3e673a5a3e03))
* exclude dataclass non-init fields from tool parameters ([#5283](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5283)) ([f862a6c](https://github.com/UKGovernmentBEIS/inspect_ai/commit/f862a6c176ac93509a861e4c4dfddb3521f01453))
* exec_remote keeps all command output, and a change to any sandbox-tools build input needs a version bump (v37) ([#6157](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6157)) ([19a1177](https://github.com/UKGovernmentBEIS/inspect_ai/commit/19a11770f1557246402df69cb7cac253f4036848))
* **google:** Gemini long decode responses no longer stop at the per-request output cap ([#6205](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6205)) ([aee6aaa](https://github.com/UKGovernmentBEIS/inspect_ai/commit/aee6aaae3b915f48e9227007eb3a6c27824982ba))
* inspect score no longer imports a file a log names as a scorer, and prints what it loads from the log ([#6085](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6085)) ([c07fcbf](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c07fcbf01fbd83e5b61c90c0e3b6288b98a8c303))
* model_info() no longer constructs a model provider for a model named in a log ([#6084](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6084)) ([96fc9a4](https://github.com/UKGovernmentBEIS/inspect_ai/commit/96fc9a4bd03ebfba5aa62731b6f351efb7789f9c))
* parse HTTP(S) URL path when selecting reader in precomputed_scores ([#6078](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6078)) ([19d120f](https://github.com/UKGovernmentBEIS/inspect_ai/commit/19d120f4219e4efc99548d99c2d39eaec9079f5e))
* reject blank choices that shift answer letters ([#5766](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5766)) ([2f78dcb](https://github.com/UKGovernmentBEIS/inspect_ai/commit/2f78dcb29eb02830b4536050f61fd1a0f7665523))
* restic checkpoint resume breaking on large repos in the k8s sandbox ([#6040](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6040)) ([6cccb6e](https://github.com/UKGovernmentBEIS/inspect_ai/commit/6cccb6ef7aa7f0e5b47ad4cfc7150b7c11e9a4a7))
* resume sample error retries from the latest checkpoint ([#5963](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5963)) ([45f55a0](https://github.com/UKGovernmentBEIS/inspect_ai/commit/45f55a050103a8053acf7d556e02a52c337c61c2))
* strict pyright reports eval's sentinel parameter as partially unknown without inspect_sentinel ([#6151](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6151)) ([c7138a6](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c7138a6089c7a294a78c40716aaa5c805190077f))
* viewer log list receives NaN and Infinity in eval metadata and dict scores as null ([#6167](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6167)) ([4580ef1](https://github.com/UKGovernmentBEIS/inspect_ai/commit/4580ef1a788c9aedab983f5c6703850766f36e53))

## [0.3.286](https://github.com/UKGovernmentBEIS/inspect_ai/compare/0.3.285...0.3.286) (2026-10-28)


### Breaking Changes

* Docker read_file() now uses the container's default execution user instead of Docker's privileged copy API. Callers needing privileged reads must request user="root"; callers acting for a different sandbox user must pass that user. Docker reads require tar with --no-recursion, /bin/sh and /usr/bin/timeout, and no longer retry the former compose-cp host-timeout path. Sandbox providers must update read_file()/write_file() override signatures; explicit-user calls are rejected until supported. In particular, human_cli(user=...) cannot collect terminal recordings on older providers, including Kubernetes: collection warns and omits those logs. Set record_session=False until support is added, or use the sandbox's default identity if appropriate. This is deliberate security tightening: dropping an explicit user could read a protected file through a sandbox-controlled log symlink with the reader's greater privileges.
* recomputing, editing or recovering a log no longer imports files or builds models it names ([#6007](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6007))

### Features

* **openai:** support GPT-6.1 Terra ([#6100](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6100)) ([f7f3681](https://github.com/UKGovernmentBEIS/inspect_ai/commit/f7f36818b2340d0fd3e9386d1fa48fbddfd451b9))
* **sentinel:** a live sentinel follows the span a bridged agent's event sink gives each generate ([#6004](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6004)) ([1692fd8](https://github.com/UKGovernmentBEIS/inspect_ai/commit/1692fd8d736449ed17494d6e202a16f9a2be28d7))
* **sentinel:** rebuild a sample's sentinel steps from its log, with one step builder for live and replay ([#5991](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5991)) ([5d8cc44](https://github.com/UKGovernmentBEIS/inspect_ai/commit/5d8cc4404c6017e1573dd6ebea50b03b324985f2))
* **sentinel:** the log records where each model call was made, and generate steps keep their ids in replay ([#5990](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5990)) ([397d6b8](https://github.com/UKGovernmentBEIS/inspect_ai/commit/397d6b87e405b7fdd6873b1607c6fcfaf2424154))
* Terminals tab shows all of a sample's terminals together on one shared clock ([#6149](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6149)) ([89d8bba](https://github.com/UKGovernmentBEIS/inspect_ai/commit/89d8bba35fc152b9209b1ab2c9e59947f88924c6))


### Bug Fixes

* caches set never to expire no longer read back from logs as expiring after a week ([#6088](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6088)) ([05fc2c6](https://github.com/UKGovernmentBEIS/inspect_ai/commit/05fc2c610c560509105bba3b59d81f70985bcaa9))
* enforce user permissions for sandbox file reads and writes ([#6107](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6107)) ([c136d29](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c136d291f423b88ba944fb8dbda4ed7b2a71398c))
* eval-set cache overrides set never to expire no longer run with a one-week expiry ([#6097](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6097)) ([eaeeab4](https://github.com/UKGovernmentBEIS/inspect_ai/commit/eaeeab4dd71044cab6f3388fb7a1b6c8f2e2ed8f))
* prevent agent commands from bypassing transcript recording and output checks ([#6148](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6148)) ([ba0748f](https://github.com/UKGovernmentBEIS/inspect_ai/commit/ba0748fdc76a6485c9a0ba9942fc1908b566b75e))
* read_eval_log_samples() missing samples added at runtime by a SampleSource ([#6076](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6076)) ([71e00d2](https://github.com/UKGovernmentBEIS/inspect_ai/commit/71e00d28fc675a752891f559081926aaed4b0c80))
* recomputing, editing or recovering a log no longer imports files or builds models it names ([#6007](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6007)) ([eabac22](https://github.com/UKGovernmentBEIS/inspect_ai/commit/eabac22136d8d06dca10eb423c624bc565ce38ab))
* reject relative host paths in a Docker ComposeConfig instead of resolving them into Inspect's config directory ([#6110](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6110)) ([0e0593e](https://github.com/UKGovernmentBEIS/inspect_ai/commit/0e0593e375c17afdb7dc4983184bde55ff1d45da))
* Responses streaming through the sandbox model proxy fails with openai-python 3.31+ ([#6058](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6058)) ([b0b294b](https://github.com/UKGovernmentBEIS/inspect_ai/commit/b0b294b62c258ef561b8a64f7b4e57329a4b5dc3))
* samples_df and evals_df keep integers beyond int64 as exact strings instead of raising OverflowError ([#6090](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6090)) ([8a9dc46](https://github.com/UKGovernmentBEIS/inspect_ai/commit/8a9dc46d39c398a8683ce88bbd563715e75aa751))
* sandbox events from other tasks no longer dropped while one task suppresses its own ([#6044](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6044)) ([3e3994f](https://github.com/UKGovernmentBEIS/inspect_ai/commit/3e3994f055bc6194c78c3517e506e5e473189c35))
* score CLI test uses a scorer name no other test registers ([#6125](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6125)) ([758cc7c](https://github.com/UKGovernmentBEIS/inspect_ai/commit/758cc7c36dd0636df4c1760ebe6aa8c582fd9ec6))
* score edits that clear a field to None no longer read back as "UNCHANGED" ([#6063](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6063)) ([c91bc27](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c91bc27d550bdd4980892e763aa16f55f70ade87))
* **sentinel:** require inspect_sentinel 0.3.0, checked when a sentinel is configured ([#5886](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5886)) ([f0d0971](https://github.com/UKGovernmentBEIS/inspect_ai/commit/f0d0971d886e2c4de91b62a5d1229cac467a8d34))
* streamed log convert and score drop reductions from .json logs ([#6075](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6075)) ([571fc47](https://github.com/UKGovernmentBEIS/inspect_ai/commit/571fc4724a489054f3a6f8091449ae6c694bc8b9))
* task and sample errors lose the exception they were raised while handling ([#6023](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6023)) ([c2d5566](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c2d55669484a4e6b1debfaae44fa1a4eb9e91972))
* tool approval seeing unvalidated or differently converted arguments ([#5652](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5652)) ([4f00890](https://github.com/UKGovernmentBEIS/inspect_ai/commit/4f008905c9a203ef1dfab0ce99c7beb77ec07e7b))
* **tools:** an exception group can't hide a fatal tool error or limit ([#5901](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5901)) ([c371147](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c3711474774d8fed6e869fe9fa607cdd455d1573))
* truncated logs that read as empty now raise an error ([#6086](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6086)) ([ace82fe](https://github.com/UKGovernmentBEIS/inspect_ai/commit/ace82fe881919f61797b4068ea921ddd60a45caa))


### Performance Improvements

* log flushes to S3 upload only the samples written since the last flush, not the whole `.eval` file ([#6025](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6025)) ([6e61a68](https://github.com/UKGovernmentBEIS/inspect_ai/commit/6e61a683d31373a3ecaecd52eefc059681f4d14e))
* reduce memory spikes and stalls when finalizing long samples ([#4879](https://github.com/UKGovernmentBEIS/inspect_ai/issues/4879)) ([9c68f8f](https://github.com/UKGovernmentBEIS/inspect_ai/commit/9c68f8fb493d93ac9c77b22c4829c4e393fef185))

## [0.3.285](https://github.com/UKGovernmentBEIS/inspect_ai/compare/0.3.284...0.3.285) (2026-10-25)


### Features

* viewer Terminals tab for recorded terminal sessions and a merged Info tab ([#6079](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6079)) ([e37ce2f](https://github.com/UKGovernmentBEIS/inspect_ai/commit/e37ce2fd3533ba53221d751e4e4eced74d4869b3))


### Bug Fixes

* .eval reads with exclude_fields failing on large float literals ([#6045](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6045)) ([641b871](https://github.com/UKGovernmentBEIS/inspect_ai/commit/641b8712f7d4e18c4813c261068e2a88022fb553))
* agent bridge returns non-beta Anthropic usage to beta.messages calls with anthropic 2.3 ([#6061](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6061)) ([3dcd2de](https://github.com/UKGovernmentBEIS/inspect_ai/commit/3dcd2ded36085d7c068d966a8d3118563296916e))

## [0.3.284](https://github.com/UKGovernmentBEIS/inspect_ai/compare/0.3.283...0.3.284) (2026-10-25)


### Features

* **moonshot:** support Kimi K3.1 Pro and K3.1 Pro Highspeed ([#6072](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6072)) ([eade928](https://github.com/UKGovernmentBEIS/inspect_ai/commit/eade928ea4119e0f0eddfe58617d9993ba9d710a))
* **sentinel:** step.agent_messages is the running agent's own message list at every stage ([#5986](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5986)) ([4744d5f](https://github.com/UKGovernmentBEIS/inspect_ai/commit/4744d5fdd8077ec28231d0a0f0a7289628a9b2b6))
* update fireworks and together model info ([d6bbd08](https://github.com/UKGovernmentBEIS/inspect_ai/commit/d6bbd08ef68093da291e78a80b4e0893d4f9d595))
* viewer plays asciicasts stored in the sample store under asciinema:* keys ([#6069](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6069)) ([473fac0](https://github.com/UKGovernmentBEIS/inspect_ai/commit/473fac0ad0e65ef5a558c977203b401e9fe2c319))


### Bug Fixes

* collect() drops the cause of a task's error ([#6000](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6000)) ([2521656](https://github.com/UKGovernmentBEIS/inspect_ai/commit/2521656e345f995e37b1bea09d3f212e4819bd18))
* **computer:** reject out-of-bounds click coordinates instead of clicking at the screen edge ([#5927](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5927)) ([1529d0d](https://github.com/UKGovernmentBEIS/inspect_ai/commit/1529d0dc3c3937770b036a646f78bc59ea96c994))
* concurrent download() calls for the same file no longer fail ([#5825](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5825)) ([db24cde](https://github.com/UKGovernmentBEIS/inspect_ai/commit/db24cde1562706c4501c0ebd2cdd579fdf4a83f4))
* content_only no longer modifies the messages it filters ([#6024](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6024)) ([ef3bc31](https://github.com/UKGovernmentBEIS/inspect_ai/commit/ef3bc31473c346bdb2c113080a6dc1c50563f04b))
* dataclass tool parameters losing their types under `from __future__ import annotations` ([#5746](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5746)) ([7c2dccc](https://github.com/UKGovernmentBEIS/inspect_ai/commit/7c2dcccbebc6747f310a70eeba1fa4063fe060db))
* duplicated task prompt when using CompactionAuto with native compaction ([#4804](https://github.com/UKGovernmentBEIS/inspect_ai/issues/4804)) ([1de26ac](https://github.com/UKGovernmentBEIS/inspect_ai/commit/1de26acfcbaa8e2c8258cec8b92bd774ffc309a8))
* fail samples on unexpected background subagent errors ([#5962](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5962)) ([13cfcad](https://github.com/UKGovernmentBEIS/inspect_ai/commit/13cfcad88ab2039d365933e503ceaf6e510049c0))
* floats in .json log headers saved as strings after tag edits or streaming convert and score ([#6034](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6034)) ([b6f7af7](https://github.com/UKGovernmentBEIS/inspect_ai/commit/b6f7af751ca62961fce68cf636eb00c071dd4318))
* keep timezone-less dataframe timestamps on the UTC clock ([#5767](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5767)) ([d7c8e2a](https://github.com/UKGovernmentBEIS/inspect_ai/commit/d7c8e2ad66b67f49c7ca81ce4831d16de87ee5e4))
* legacy bridge filters with postponed annotations ([#5734](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5734)) ([35565c3](https://github.com/UKGovernmentBEIS/inspect_ai/commit/35565c32d3e4d60ee2c36e16fb560bd36a262cbe))
* local_path no longer drops the Windows drive from file:// URIs ([#6035](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6035)) ([901bc92](https://github.com/UKGovernmentBEIS/inspect_ai/commit/901bc92554d59dde00b6c1d9b9a13203c7a999ef))
* logged model inputs and outputs no longer change when an agent later edits a message in place ([#5883](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5883)) ([ae59272](https://github.com/UKGovernmentBEIS/inspect_ai/commit/ae59272ed3d66499e2d25b6e31b9d59f5b325217))
* **memory:** refuse rename onto an existing destination ([#5975](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5975)) ([5253ae5](https://github.com/UKGovernmentBEIS/inspect_ai/commit/5253ae533dd2d52ebe1e9afaba9d7a427885a042))
* preserve model role attribution in scout workers ([#5684](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5684)) ([116340a](https://github.com/UKGovernmentBEIS/inspect_ai/commit/116340aa5cd29546ca4137edbb260d2757883d86))
* recovered samples keep full input, target and scores ([#6032](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6032)) ([b8d81ea](https://github.com/UKGovernmentBEIS/inspect_ai/commit/b8d81eafb9448e269e82fba32289333a104092ce))
* recovered samples keep output and message text inline instead of attachment refs ([#6043](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6043)) ([2845d9c](https://github.com/UKGovernmentBEIS/inspect_ai/commit/2845d9ce43748fc327f488683905cf267d71c6ff))
* score_to_float() returns double[pyarrow] with pd.NA instead of float64 on pandas 3.1 ([#6027](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6027)) ([a8f5015](https://github.com/UKGovernmentBEIS/inspect_ai/commit/a8f5015d4d8cbde4d5a14a1d6ecc5fd685f7a45c))
* skills read on Windows install subdirectory files at nested sandbox paths ([#5909](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5909)) ([39f0b44](https://github.com/UKGovernmentBEIS/inspect_ai/commit/39f0b447b83d7c764f2c3296f449b4ec61d64e36)), closes [#5786](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5786)
* **solver:** accept any sequence of solvers consistently ([#5090](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5090)) ([02b8697](https://github.com/UKGovernmentBEIS/inspect_ai/commit/02b8697852343da02ac74eba539f4efd2db48f03))
* some valid .eval logs fail to open with struct.error or "Corrupt ZIP64 structure" ([#6033](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6033)) ([7f4e424](https://github.com/UKGovernmentBEIS/inspect_ai/commit/7f4e4246a706f2fa71e0b4a655c463286b603423))
* **tests:** make test_deployment_name_normalization able to fail ([#5908](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5908)) ([48c53eb](https://github.com/UKGovernmentBEIS/inspect_ai/commit/48c53ebd3aab232e4fcc75730818b18593b4a38f)), closes [#5615](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5615)


### Performance Improvements

* retrying an eval whose logs are on S3 no longer re-uploads the prior attempt's log before the retry starts ([#5899](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5899)) ([1031b57](https://github.com/UKGovernmentBEIS/inspect_ai/commit/1031b575f9dad158860faa0f9dba0025864b0e68))

## [0.3.283](https://github.com/UKGovernmentBEIS/inspect_ai/compare/0.3.282...0.3.283) (2026-10-21)


### Breaking Changes

* dataset loaders now read a top-level `checkpoint` field as the sample's checkpoint configuration and raise when it isn't a valid one. Datasets that use `checkpoint` for unrelated data should pass `FieldSpec(checkpoint=None)` to skip the field, or `FieldSpec(checkpoint="<column>")` to read checkpoint settings from another column. Dataset records also can't set the checkpoint `trigger`; set it with `Task(checkpoint=CheckpointConfig(trigger=...))` or `eval(checkpoint=...)` instead.
* Perplexity requests failing after Sonar moved to the Agent API ([#5703](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5703))

### Features

* **meta:** send prompt cache key and request 24 hour cache retention ([#6005](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6005)) ([17d4403](https://github.com/UKGovernmentBEIS/inspect_ai/commit/17d440355b9b4a718ba7ec0e6b203f39489c409d))
* pass arguments to a registered sentinel with --sentinel-arg ([#5877](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5877)) ([b9f2574](https://github.com/UKGovernmentBEIS/inspect_ai/commit/b9f257419ad32c88cb49eff1edf2800170093ddd))
* record a task's trust_content with in-eval scan results so Scout shows them as plain text ([#5788](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5788)) ([bc9012c](https://github.com/UKGovernmentBEIS/inspect_ai/commit/bc9012c28511295db92e382620c723fa8c17fbbc))
* record bridged host tool calls as tool events in the transcript ([#5741](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5741)) ([d90a8a0](https://github.com/UKGovernmentBEIS/inspect_ai/commit/d90a8a0d335a7821abeff5f1b61e9f43f5120c06))
* **sentinel:** tool steps carry the id of the message that made the call and its request's tool choice ([#5964](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5964)) ([c90c3a1](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c90c3a1bf0be223393dcd0732e5ebc9e4c4222df))


### Bug Fixes

* a span that raises or is cancelled logs its own store changes ([#5961](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5961)) ([5603856](https://github.com/UKGovernmentBEIS/inspect_ai/commit/560385640e12a59b417275e660f1ce40f4f2a783))
* **anthropic:** Anthropic provider fails on anthropic 2.0 with 'Cannot instantiate typing.Union' ([#6003](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6003)) ([f35c925](https://github.com/UKGovernmentBEIS/inspect_ai/commit/f35c925bbc89a1aa7dd0268385064c1505334228))
* charge working time for model calls, sandbox commands and tool calls that run while another task waits ([#5880](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5880)) ([1579809](https://github.com/UKGovernmentBEIS/inspect_ai/commit/157980923b2993d2496a8d150c81f32465f15991))
* Ctrl-C during eval() on the trio backend raises KeyboardInterrupt and logs the cancelled eval ([#5870](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5870)) ([9868e10](https://github.com/UKGovernmentBEIS/inspect_ai/commit/9868e105fa6eb371395a909b9709423c92a88512))
* eval-set resume runs in the task's sandbox instead of the one the previous log names ([#6006](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6006)) ([27f034c](https://github.com/UKGovernmentBEIS/inspect_ai/commit/27f034ca4e06d6fadb93825ad9fea237cc46b6b9))
* Groq and Mistral send a tool error to the model ([#5882](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5882)) ([eda5bcb](https://github.com/UKGovernmentBEIS/inspect_ai/commit/eda5bcbaeadbf14deb9bfc977fec2df4367ac223))
* Perplexity requests failing after Sonar moved to the Agent API ([#5703](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5703)) ([4a4f7ea](https://github.com/UKGovernmentBEIS/inspect_ai/commit/4a4f7ea76fd695dbdd0824cd22ffd002b8cbe45a))
* preserve sample checkpoint settings when loading datasets ([#5411](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5411)) ([7a83ea9](https://github.com/UKGovernmentBEIS/inspect_ai/commit/7a83ea99eedbf2effaca3f68a21d753b2fd41bdc))
* share tool-execution classification between model and human agent paths ([#4993](https://github.com/UKGovernmentBEIS/inspect_ai/issues/4993)) ([63e45cc](https://github.com/UKGovernmentBEIS/inspect_ai/commit/63e45cc52d39b873b944124613da21fdad6f6dcc))
* viewer update keeps a bridged agent's own tool calls visible in focus mode ([#5998](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5998)) ([5e06ec2](https://github.com/UKGovernmentBEIS/inspect_ai/commit/5e06ec2d8ba569c4ec867bfd48a7d66cda53c370))
* warn when a sample or task sandbox config is not used ([#5736](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5736)) ([6bfa187](https://github.com/UKGovernmentBEIS/inspect_ai/commit/6bfa187cd4e9909222bdb1d9e67549b30f9b89dc))
* write checkpoint attachments.json in insertion order so restic can deduplicate it ([#5967](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5967)) ([22141c9](https://github.com/UKGovernmentBEIS/inspect_ai/commit/22141c91d80528e729123f6aac287566334367a9))


### Performance Improvements

* make repeated inspect ctl --log-dir polls read only the logs that changed ([#5776](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5776)) ([973cf79](https://github.com/UKGovernmentBEIS/inspect_ai/commit/973cf7925abefd248c86f4638fad0ddd5d9b97d7))

## [0.3.282](https://github.com/UKGovernmentBEIS/inspect_ai/compare/0.3.281...0.3.282) (2026-10-19)


### Breaking Changes

* tool state scopes so agents running concurrently in one sample keep separate tool state ([#5861](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5861))

### Features

* **sharding:** conditional S3 writes and a local lock helper ([#5775](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5775)) ([5384f73](https://github.com/UKGovernmentBEIS/inspect_ai/commit/5384f7393564f76b040be5d5e06cb2767e96037d))
* show a sharded run as one task in inspect ctl --log-dir ([#5774](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5774)) ([c0e60d0](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c0e60d046796cb741ecaafc3184c1d027521e119))
* tool state scopes so agents running concurrently in one sample keep separate tool state ([#5861](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5861)) ([c03cd92](https://github.com/UKGovernmentBEIS/inspect_ai/commit/c03cd9274352a3b9d5d3466774aae778a23f20f2))


### Bug Fixes

* cancelled trio eval with the rich display fails instead of returning its log ([#5872](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5872)) ([f99c61d](https://github.com/UKGovernmentBEIS/inspect_ai/commit/f99c61d02d4205c4caf740c456633d901dfb4d19))
* gemini-2.5-pro repeating tool calls after a tool result ([#5753](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5753)) ([8181840](https://github.com/UKGovernmentBEIS/inspect_ai/commit/8181840c18f1c004c1be851f83919d73f67d0f82))
* stop installing brotli with Inspect ([#5900](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5900)) ([a699376](https://github.com/UKGovernmentBEIS/inspect_ai/commit/a699376315c95b6410f5aec01af37c8dec452aea))
* usage undercounted when a provider call sends several billed requests ([#5643](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5643)) ([9ac4412](https://github.com/UKGovernmentBEIS/inspect_ai/commit/9ac4412952ae391a179f744907a7edad0a5e6bac))
* **view:** enforce the log viewer's Content-Security-Policy in inspect view and view bundle ([#5552](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5552)) ([7afcb24](https://github.com/UKGovernmentBEIS/inspect_ai/commit/7afcb2411d3459250bbab3246b454cef69a34d62))


### Performance Improvements

* faster events_df() on long agent transcripts ([#5819](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5819)) ([21ea635](https://github.com/UKGovernmentBEIS/inspect_ai/commit/21ea6355860798307785592f05aa41bb6c3d47fe))

## [0.3.281](https://github.com/UKGovernmentBEIS/inspect_ai/compare/0.3.280...0.3.281) (2026-10-15)


### Breaking Changes

* require Python 3.11 and test on Python 3.14 ([#5862](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5862))

### Features

* add swarm_controller and swarm_channel registry types ([#5860](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5860)) ([a11afc9](https://github.com/UKGovernmentBEIS/inspect_ai/commit/a11afc94322a431782f57c0f48a3d6b7666413c3))
* **agent-bridge:** forward allowed Anthropic betas, Accept-Encoding and Responses reasoning context ([#5708](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5708)) ([be4fd1f](https://github.com/UKGovernmentBEIS/inspect_ai/commit/be4fd1fba7bd6c31bf5f708a4d90f3fca969ae07))
* let agent bridges transform model responses with `response_filter` ([#5715](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5715)) ([19f9349](https://github.com/UKGovernmentBEIS/inspect_ai/commit/19f9349d2a21572333854f987a46c02327754ef1))
* require Python 3.11 and test on Python 3.14 ([#5862](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5862)) ([f612192](https://github.com/UKGovernmentBEIS/inspect_ai/commit/f612192808ddcb2575a205df16469c28a3bf7716))
* sentinel monitors can call context.host.score ([#5865](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5865)) ([b0a5cd1](https://github.com/UKGovernmentBEIS/inspect_ai/commit/b0a5cd1d3b0c5f240df3ba696d3edd1d15e78bb1))


### Bug Fixes

* Antigravity host tool calls being denied as unproposed by the sandbox agent bridge ([#5717](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5717)) ([46e79a4](https://github.com/UKGovernmentBEIS/inspect_ai/commit/46e79a4f46f288cbbd67a43842dde684d598a469))
* count overlapping waits once in working time and add suspend_working_limit() ([#5758](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5758)) ([974c17d](https://github.com/UKGovernmentBEIS/inspect_ai/commit/974c17d43738702adde22f404293d07c316242af))
* **litellm-proxy:** Grok models keep reasoning across turns, accept every reasoning effort, and report refusals ([#5874](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5874)) ([7158198](https://github.com/UKGovernmentBEIS/inspect_ai/commit/71581988aaabd7a7c44c31fe25fe907a01e81680))
* **litellm-proxy:** Meta Muse models keep reasoning across turns, accept unsupported parameters, and report refusals ([#5878](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5878)) ([08f8600](https://github.com/UKGovernmentBEIS/inspect_ai/commit/08f8600926ee7383c0b582faada2640c6c6f0740))
* **litellm:** stop the function-calling hint making Gemini loop on tool calls ([#5761](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5761)) ([0c3b3e4](https://github.com/UKGovernmentBEIS/inspect_ai/commit/0c3b3e46ee76afd2115c2aae09a719c01900f1c5))
* prevent StoreModel validation leaks and make store and instance read-only ([#5748](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5748)) ([aaad90c](https://github.com/UKGovernmentBEIS/inspect_ai/commit/aaad90c850d82f302c5a8750f6f5c9775bfe3eaf))
* reject unknown sandbox names even when only one environment exists ([#5723](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5723)) ([3f9c2e3](https://github.com/UKGovernmentBEIS/inspect_ai/commit/3f9c2e3fb4cc4799577971f61d29a5c8cd381ed4))
* **sandbox:** Docker `read_file()` no longer unpacks agent-controlled archives on the host or fills its disk ([#5829](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5829)) ([86c1157](https://github.com/UKGovernmentBEIS/inspect_ai/commit/86c1157328b8d83ce02bf830484bba45afae053c))

## [0.3.280](https://github.com/UKGovernmentBEIS/inspect_ai/compare/0.3.279...0.3.280) (2026-10-14)


### Features

* **agent-bridge:** filters can now tell which agent a bridged model request belongs to ([#4791](https://github.com/UKGovernmentBEIS/inspect_ai/issues/4791)) ([1b78969](https://github.com/UKGovernmentBEIS/inspect_ai/commit/1b78969d6350bd8ce84bba84a92cbaddf8b175d6))
* **google:** support Gemini 4 Argon ([#5843](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5843)) ([76e69f9](https://github.com/UKGovernmentBEIS/inspect_ai/commit/76e69f92b9e4f84fda6214d69c15842f8e20dd49))
* keep the response headers of a model call ([#5795](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5795)) ([1b16791](https://github.com/UKGovernmentBEIS/inspect_ai/commit/1b167913bce1c6bb9dbf85bd67edbc02015b706c))


### Bug Fixes

* Behavior change: Docker sandboxes now block writable host mounts by default; use read-only mounts, Sample.files or Docker-managed volumes, or the unsafe opt-in ([#5830](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5830)) ([d7495e8](https://github.com/UKGovernmentBEIS/inspect_ai/commit/d7495e8020d362f22aa7ac8ae238c3c9c6ca5602))
* Groq and OpenAI on Bedrock requests failing during credential refresh ([#5707](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5707)) ([618d6f0](https://github.com/UKGovernmentBEIS/inspect_ai/commit/618d6f0a49c9b6d969e1244717f78cc081400879))
* remove duplicated type: ignore comments that ast-serialize 0.13 rejects ([#5835](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5835)) ([81c1668](https://github.com/UKGovernmentBEIS/inspect_ai/commit/81c1668d31030eebf7ff55e8376c2650b4f811ed))
* slow reads of local .eval logs ([#5783](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5783)) ([bf37243](https://github.com/UKGovernmentBEIS/inspect_ai/commit/bf3724303c4fbb8c8842a6fe1d15aba6aba8d1eb))
* store and state changes crashing, replaying wrong, or logging unchanged NaNs ([#5751](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5751)) ([31a5661](https://github.com/UKGovernmentBEIS/inspect_ai/commit/31a5661544bc1c49dba9af8c5fed00087ef3fe9f))


### Reverts

* remove the short-lived inspect_ai.core package added in 0.3.277; core data types stay at their original import paths ([#5828](https://github.com/UKGovernmentBEIS/inspect_ai/issues/5828)) ([295daba](https://github.com/UKGovernmentBEIS/inspect_ai/commit/295dabaaba23ffc8dc0480b9506344054e73fcc1))

## [0.3.279](https://github.com/UKGovernmentBEIS/inspect_ai/compare/0.3.278...0.3.279) (2026-10-12)

### Bug Fixes

* Internal improvements.

## 0.3.278 (09 October 2026)

- Tasks and samples can carry a `description` of what they ask of the agent, recorded in the eval log and in `evals_df()` and `samples_df()`.
- Tool review now also reviews `handoff()` calls, as approval does.
- Compaction: Fixed compaction triggering early and reporting inflated token counts on OpenAI reasoning models, which counted replayed reasoning twice.
- Compaction: Removed `ModelAPI.apply_redacted_reasoning_tokens_to_input()` and stopped adding `redacted_reasoning_tokens` to assistant message metadata.
- Compaction: Overflow recovery in `react()` no longer forces compaction again when the retry after a forced compaction also overflows, which could resend the same request indefinitely.
- Grok: Fixed batch mode failing after a credential refresh (e.g. on an expired API key), including batches already in progress.
- Models: Setting `text` on a `ChatMessage` with a list of content now replaces the existing text in place instead of moving it after images and other media; a message with no text still gets the new text appended. `prompt_template()`, `chain_of_thought()` and `multiple_choice()` set `text`, so multimodal evals that put text before media now send the prompt in the order they wrote it, and their baselines may shift on rerun. (#4770)
- Solver: `TaskState.input_text` no longer raises when the last user message has no text; image-only and other non-text messages return placeholders such as `[image]`, and an empty message returns `""`.
- Bugfix: Hugging Face task loading reads the Hub-delivered `eval.yaml` in UTF-8 rather than the locale default, so task configs with non-ASCII characters no longer crash or silently corrupt on Windows with a non-UTF-8 code page (or on a C-locale system).
- Anthropic: Support for Claude Haiku 5.5 (`claude-haiku-5-5`): `reasoning_effort="none"` disables thinking, computer use uses the computer toolset on the Claude API and Vertex, and `fallback_models` is ignored with a warning.
- Anthropic: With `reasoning_effort` on Claude 4.6+, forced tool choice (except on Fable/Mythos 5.1, Opus 5.5, Sonnet 5.5), `tool_choice="none"` and `parallel_tool_calls=False` are now honored; forced turns skip thinking.
- Bugfix: `inspect log convert --stream` (and `convert_eval_logs(stream=...)`) no longer drops the error message and traceback from logs of failed evals.
- Fixed `StoreModel` skipping field validation when constructed with an empty `instance` string.
- Fixed the human reviewer filling in tool arguments inside tool output that contains `{{{...}}}` (three or more braces).
- Tools: Tools with `*args` or `**kwargs` no longer advertise required `args`/`kwargs` parameters to models; declare model-chosen arguments with an explicit `ToolParams` schema instead.
- Control Channel: `inspect ctl model throughput` now reports each model's input, output and cache read/write tokens per minute, in the table and in `--json` output; the table's output column is now per minute instead of per second.
- Bugfix: An approver's `modify` decision with no modified call now rejects the tool call instead of running the original, and the human approver no longer offers Modify.
- Deep Agent: `deepagent(background=True)` run from a scorer can now dispatch background subagents instead of failing.
- Anthropic: Forced web searches now work on Claude 4.6+, and `web_search()` now honors `allowed_callers` and `type` in its `anthropic` options.
- Agent Bridge: Web search from a bridged Anthropic client, such as Claude Code's WebSearch, now uses the tool version the client declared unless the eval sets one.
- Agent Bridge: A provider error delivered during a streamed response now reaches the bridged agent as an error instead of a malformed HTTP 200 success.
- Agent Bridge: A bridged Anthropic client now sees conflict, timeout, and billing errors as such instead of as generic server errors.
- Agent Bridge: Sandboxed agents now receive exhausted provider errors with their original status and error details.
- Dependencies: Require `nest_asyncio2` >= 1.7.4, fixing cancel scope errors (e.g. from Mistral streaming) after Inspect is called synchronously from a notebook or another running event loop.

## 0.3.277 (06 October 2026)

- Fixed trace logs growing to many gigabytes when model output caching is enabled.
- Fixed model calls and token counting in multiprocess Scout scans using the default model configuration.
- Bugfix: Interrupting after scoring no longer drops the scored sample from a cancelled evaluation log while its sandbox is being cleaned up.
- Bugfix: Overflow recovery no longer drops the sample's input from the recorded conversation, so scorers and the viewer still see the task after a forced compaction.
- Sample sources: `enqueue_sample(samples, epoch=N)` runs each sample once as epoch `N`, so a source can run one sample repeatedly under its own id.
- Run config: `eval_config.token_limit_type` from an exported or handwritten run config is applied as the token-limit metering type instead of being rejected as an unknown generate option.
- Fixed model calls failing before the first sample on Windows systems with a CJK ANSI code page (cp932/936/949/950).
- Realtime logging: Fixed live sample reads occasionally showing model calls with empty inputs when the sample finished while being read.
- Meta: Muse models not yet in the model database (new versions or codenames) now use the current frontier model's context window and `max` reasoning effort support.
- Bedrock: Unsupported Amazon Nova models now ignore reasoning effort with a warning instead of failing every request.
- Timestamps and times ending in a lowercase `z` are now parsed as UTC on Python 3.11 and later, as they already were on Python 3.10.
- Model API: Model events log provider request ids (including for retried requests) and response ids, even when raw model API calls are not logged.
- Datasets: `shuffle` on `csv_dataset()`, `json_dataset()`, `file_dataset()` and `hf_dataset()` now treats an integer as a seed, so `shuffle=0` shuffles with seed 0.
- Fixed `exact()` and `f1()` scorers awarding a perfect score when a target normalizes to an empty string.
- Security: Text-editor undo history uses non-executable data stored privately per OS account; old pickle history is ignored.
- Sandbox tools: killing an `exec_remote` job that has already exited now guards against signalling unrelated processes that reused its PID.
- Sandbox: `exec_remote()` and `sandbox_agent_bridge()` take a new opt-in `poll_timeout_recovery` that keeps polling a running command through a temporary sandbox stall instead of failing.
- Docker: Sandboxes with healthchecks now allow 60 s of startup beyond the healthcheck estimate; a start that hangs, or a service still starting after that, can take up to about 150 s longer to fail (more on a loaded host).
- Docker: `--no-sandbox-cleanup` now lists each environment's cleanup command, and `inspect sandbox cleanup docker <project>` now removes custom networks declared in a `ComposeConfig`.
- Eval Set: `retry_cleanup` now also removes the older interrupted (`started`) logs its own attempts left behind, and their sample buffers, once those buffers have shut down.
- Images in tool results recorded in the transcript now follow `log_images` like images in messages: stored as attachments when enabled, removed when disabled.
- Eval Logs: Fewer redundant log writes when samples complete during a slow log flush.
- Model providers: Failed and cancelled requests no longer leave tracking entries that grow memory use over a long evaluation.
- Google: Fixed audio, video and document content being sent with the MIME type of an earlier upload of the same bytes; uploads are now reused only for the same MIME type and account.
- Limits: A model call is now refused before it is sent when a token or cost limit is already reached, including when usage exactly equals the limit.
- Core data types (`ChatMessage`, `ModelOutput`, `ToolInfo`, `GenerateConfig` and the types they use) moved to the new `inspect_ai.core` package; existing import paths still work.
- `ModelOutput.from_message()` takes an optional `model` argument.
- Bugfix: Cost tracking and `cost_limit` now price a request at the rates of the model that served it (refusal fallbacks, Azure deployments, and routers on OpenRouter, Bedrock, Fireworks and LiteLLM proxies); providers report it with the new `ModelAPI.served_model_usage()`.
- Batch mode: Requests with different HTTP headers, such as `extra_headers` or Anthropic beta headers, are now sent in separate batches, so one request's headers no longer apply to others.
- Mistral: Image URLs in model output are no longer downloaded from any host; they are recorded as text with the URL. Inline images are unchanged.
- Bugfix: The model output cache no longer reads, writes or deletes files outside the cache directory; unsafe model names are not cached, and `cache_path(model)` rejects them with `ValueError`.
- Bugfix: Remote MCP servers are now refused while an approval policy is active, rather than having their tools run by the model provider without approval.
- Bugfix: Results of `sandbox_agent_bridge()` bridged tools are now truncated at `max_tool_output` (or the tool's `max_output`), as other tool results are.
- Eval Set: Fixed logging with S3 credentials restricted to the log directory's prefix, and reading and writing `eval-set.json` for Azure log directories with a trailing slash or an account in the URL.
- Analysis: Type checkers now accept column extract functions that take a specific event, message or sample type, or return a precise JSON type such as `list[dict[str, int]]`.
- Hugging Face: Concurrent requests for different models or generation settings are now generated with their own model and settings, not the first request's.
- OpenAI and Anthropic: Fixed concurrent requests failing or restarting when another sample's request triggers a credential refresh (e.g. on an expired API key).
- OpenAI: OpenAI: The OpenAI providers, message and output converters, and agent bridge now require openai >= 3.4.0.
- Bugfix: Tool events now record the arguments an approver's `modify` decision substituted, and a `modify` that changes the function now fails the sample instead of running the wrong call.
- Agent Bridge: `sandbox_agent_bridge()` now serves a request for an unknown model name with the eval's model and logs a warning; add the name to `model_aliases` to send it to another model.
- Agent Bridge: Fixed a bridge `filter` sometimes receiving the model name instead of a `Model` (or the reverse) when filters of both signatures were used in one process.
- Perplexity: Each response now gets only its own citations and usage when one model handles concurrent requests, and a failed request no longer reuses an earlier response's.
- Agent Bridge: For both `agent_bridge()` and `sandbox_agent_bridge()`, the eval's configuration now governs `service_tier`, `store`, `truncation` and provider tool options such as web search domains, which the agent's requests no longer override; requests with `previous_response_id` are refused.

## 0.3.276 (02 October 2026)

- LiteLLM Proxy: Gemini tool results that are JSON objects are sent under `content`, as the `google` provider sends them; LiteLLM otherwise passed the object as the function response itself and Vertex rejected documents with `$ref` keys (an OpenAPI spec read with `curl`) with a 400.

## 0.3.275 (01 October 2026)

- LiteLLM Proxy: Gemini models accept any `reasoning_effort`, mapped to the levels or thinking budgets the native Google provider uses.
- LiteLLM Proxy: Gemini tool calls replayed through the proxy keep their thought signatures when the proxy's `model_name` does not contain "gemini" (LiteLLM otherwise replaced them with a placeholder); requests with tools carry the function-calling hint; and a turn returned as a malformed function call (no text or tool call, or a call written as code) is retried with a corrective exchange, as with the `google` provider.

## 0.3.274 (01 October 2026)

- Sandbox tools: the root check now runs once at sample start, before solver/agent execution begins; an inconclusive check warns before falling back to the sandbox's default user, and a check that could not run, or a later root failure, is an error.
- Local sandbox: `exec(user=...)` now rejects unsupported users instead of ignoring them; the current effective user's name or UID is accepted on POSIX.
- Control Channel: `inspect ctl ... --log-dir` now shows running and completed-but-unflushed samples, with current counts and their events, for evals run with `--log-shared`.
- OpenAI Compatible: Fixed concurrent sample failures during credential refresh, including OpenRouter evaluations on Hawk, and added an overridable `ModelAPI.refresh_credentials()` for model API extensions.
- OpenAI: Biological-risk policy responses now produce content-filter stops instead of failing samples.
- Log viewer: Tasks can set `ViewerConfig(trust_content=False)` to have the viewer show all of a log's content as plain text, with no markdown, media, or clickable links.
- Log viewer: `inspect view --no-trust-content` (or `INSPECT_VIEW_TRUST_CONTENT=false`) shows every log's content as plain text.

## 0.3.273 (29 September 2026)

- Anthropic: Prompts can mark a stable prefix for caching while allowing the remaining text to change.
- OpenAI: GPT-5.6 and later support explicit prompt-cache boundaries; other models retain automatic caching.
- OpenAI: Support for GPT-6.1 Sol (`gpt-6.1-sol`), including its context window and output limits.
- Mistral: Support for mistralai 3.0, which is now the minimum required version.
- Logs: Reading samples with `resolve_attachments` is much faster for long conversations; in full mode, deeply nested model API call content may keep two more nesting levels.
- Bugfix: `self_critique()`, and `model_graded_qa()`/`model_graded_fact()` with `model_role=None`, now critique or grade with the correct model when one task is evaluated against several models.
- Reading a remote `.eval` log from a non-S3 filesystem (e.g. `gs://`, `az://`) no longer stalls other running work for the whole download.
- S3: Streaming uploads now read each multipart part from the source file in a single worker-thread call rather than 32 chunked calls, reducing event-loop wakeups during log flushes.
- Recording an eval or model error no longer spends seconds syntax highlighting its traceback: the stored ANSI traceback keeps its frames and source snippets, without syntax colouring.
- Bugfix: `subprocess()` and Docker sandbox `exec()` no longer intermittently fail with `BrokenPipeError` when the command exits before reading its input.

## 0.3.272 (28 September 2026)

- Anthropic: Support for Claude Sonnet 5.5 (`claude-sonnet-5-5`): `reasoning_effort="none"` turns off up-front thinking, forced tool choice degrades to auto, and computer use uses the computer toolset on the Claude API and Vertex.
- Tools: `web_browser()` is deprecated, logs a warning when called, and will be removed in a future release.
- Inspect View: Shard logs under `<name>.shards/` are hidden once a successful merged log covers them (`inspect view --show-shards` to list them); bundles leave them out.
- Computer tool: click actions called without a `coordinate` now click at the current cursor position instead of failing, and the tool description states which actions require one.
- Computer tool: `back_click` and `forward_click` now work (with a rebuilt `aisiuk/inspect-computer-tool` image); previously they failed inside the container regardless of arguments.

## 0.3.271 (26 September 2026)

- CLI: New `--extra-headers` and `--extra-body` options for `inspect eval` and `inspect eval-set`, taking an inline JSON or YAML mapping.
- Google: Token counting falls back to a local estimate, with a warning, when the countTokens endpoint is unavailable or rejects the request.

## 0.3.270 (25 September 2026)

- `eval_set`: a task whose dataset GREW since its last run (a strict superset, with stable sample ids) is now topped up in place — the prior samples are reused and only the newly added samples run — instead of re-running the whole dataset. A shrunk dataset, or growth without stable ids, still triggers a full re-run.
- LiteLLM Proxy: GPT-5 and later, o-series and Codex models served by OpenAI use the Responses API by default, streamed, carrying reasoning between turns (`-M responses_api=false` to opt out).
- LiteLLM Proxy: Key and team aliases resolve to the model they route to, instead of failing for lack of model info.
- LiteLLM Proxy: Claude 4.7 and later models with a reasoning effort record summarized thinking in the log, including through older LiteLLM versions, which returned none (`-M thinking_display=omitted` to opt out).
- LiteLLM Proxy: Claude codename deployments that LiteLLM sends extended thinking fail with an error naming the proxy `model_info` flags that enable adaptive thinking.
- LiteLLM Proxy: `web_search()` without a search provider usable through the proxy fails when the model is first called, with an error naming the fix.
- Checkpointing: after a resume, restored events reach hooks, the live viewer, ACP clients and transcript readers with long text and images inline instead of as `attachment://` references; raw model API calls stay condensed until the sample completes.
- Bugfix: `f1()` now counts repeated tokens (multiset overlap, matching SQuAD F1); scores can rise or fall for answers or targets containing repeated words.
- Bugfix: A sample retried or requeued in a shared log directory no longer shows the previous attempt's events alongside its own while it runs.

## 0.3.269 (25 September 2026)

- LiteLLM Proxy: New `litellm-proxy` provider for models served by a LiteLLM proxy, which reads each model's upstream model for context window, cost, reasoning and Claude prompt caching.
- CLI: Quoted YAML and JSON strings in `--env` arguments preserve commas as literal text (such as `--env 'NO_PROXY="localhost,127.0.0.1"'`) instead of being coerced into lists. (#5368)
- DeepSeek: Support for DeepSeek-V4.1-Flash (`deepseek-flash`), including image input; model info notes that the retired `deepseek-v4-flash` and `deepseek-v4-flash-vision-exp` names are now served by V4.1 Flash.
- Sandbox agent bridge: host tools exposed with `bridged_tools` are again denied unless the model proposed the call in a bridged generation, once per proposal, with or without an approval policy (0.3.265 ran them regardless as a stopgap); `BridgedToolsSpec(require_proposal=False)` opts a server out.
- Bugfix: Docker sandboxes for samples a `SampleSource` adds (including an empty-seed task with `sandbox="docker"`) no longer fail with a `LookupError`, and their containers and generated compose files are cleaned up at the end of the run.
- Bedrock: Models that return encrypted reasoning (OpenAI's GPT-5.6 family) no longer fail every request, and their reasoning is now carried across turns so multi-turn and tool-calling evals work, streamed or not.
- Scoring: `match()`, `includes()`, `exact()`, `f1()`, `pattern()` and `answer()` now record `reason="no_response"` when the raw model completion is empty or whitespace only, so a model that returned nothing is distinguishable from one that answered wrong. Score values are unchanged. (#5376)
- Grok: Non-streaming requests cut off by `attempt_timeout` are now retried, and ones cut off by a sample `time_limit` are recorded as that limit, instead of failing with a bare cancellation.
- Grok: Safety refusals that report "I can't help with that request" now produce a content-filter response instead of failing the sample.
- Bugfix: Samples whose solver is cut off by a cancellation that inspect did not issue are now recorded as sample errors instead of being scored as completed.
- Control Channel: `inspect ctl task list` and the `inspect ctl sample` reads take `--log-dir <dir>` to read task and sample status, events, messages and store from the `.eval` logs in a local or S3 directory, without a live eval process.

## 0.3.268 (22 September 2026)

- Agent Bridge: Bridged Anthropic requests no longer fail under anthropic SDK 1.8.0 or later, including requests with iterator, file-path or pydantic inputs.

## 0.3.267 (22 September 2026)

- Anthropic: Computer use now works on Claude Opus 5.5, Fable 5/5.1 and Mythos 5/5.1 via Anthropic's `computer_toolset_20260801` toolset; pass `-M computer_toolset=true` to use the toolset on Claude Opus 4.8, Sonnet 5 and Opus 5.
- Computer Use: the `key` action now honors `repeat`.
- Checkpointing: A pre-existing entry planted at the in-sandbox work area (`/root/.cache/inspect`), or a parent `/root/.cache` that other users could modify, now fails checkpoint setup and restore with a clear error instead of being reused.
- Agent Bridge: Approval policies now match bridged host tools that a sandboxed agent calls through a single MCP dispatcher function (Antigravity's `call_mcp_tool`) by the tool's own name, and approvers see and modify the tool's own arguments.
- Sample and Task Sources: a new `sample_abandoned()` hook reports a sample cancelled before anything was logged (cancelled while queued, or before its `retry_on_error` re-run), so a source waiting on it no longer stalls.
- Faster `inspect` CLI startup and `import inspect_ai`; `InputRequest` and `request_input` now annotate `schema` by name only, so `typing.get_type_hints` and pydantic schema generation for `InputRequest` are unsupported.
- Bugfix: Approval policies in run-config files now load correctly instead of failing evaluation startup with an `AttributeError`.
- Added `read_eval_log_sample_summaries_async` and three other async log readers to the public `inspect_ai.log` exports.
- Meta: New `meta` provider for Muse Spark models on the Meta Model API, which streams by default, preserves model reasoning across turns, and reports policy-blocked prompts as content filter stops.
- OpenAI: Support for GPT-6 Sol (`gpt-6-sol`) and GPT-6 Luna (`gpt-6-luna`), including `reasoning_effort="none"`, which these models accept (GPT-6 Astra does not).
- OpenAI: Responses API requests no longer fail validation when a compatible service omits `model` from its response.
- Agent Bridge: An unexpected exception from a host tool called through `sandbox_agent_bridge(bridged_tools=...)` now fails the sample as a native tool exception does, and malformed arguments are reported to the model as a parsing error.
- Grok: Support for Grok 4.7.
- Bugfix: `bash_session` no longer sends the literal string "None" to the shell when `type_submit` is called without `input`.
- Sandbox tools: A sandbox user can no longer make the tools read another file in place of a large (chunked) tool response.
- Sandbox tools: The text editor's directory view no longer interprets shell syntax in paths and runs `find` only from `/usr/sbin:/usr/bin:/sbin:/bin`, not the image `PATH`.
- Anthropic: Fixed model construction failing with a `default_headers` TypeError when `ANTHROPIC_AUTH_TOKEN` is set and the caller supplies its own default headers.
- Bugfix: Cancelling a sample while its sandbox files are being copied or its setup script is running no longer skips the sandbox provider's `sample_cleanup()`, which could leak sandboxes on certain providers.
- Grok: Calls to a client-side `code_execution()` tool (native execution disabled) are now executed instead of being silently dropped when xAI reports them as its built-in tool.
- Anthropic: Support for Claude Opus 5.5 (`claude-opus-5-5`): thinking can't be disabled, forced tool choice degrades to auto, and computer use is not yet supported on the Claude API and Vertex.

## 0.3.266 (19 September 2026)

- Bugfix: `inspect score --scorer pkg/name` now resolves `@scanner` functions from installed packages (e.g. `inspect_petri/audit_judge`) instead of failing with `LookupError`; unknown names now report the "scorer couldn't be loaded" guidance rather than a raw traceback.
- Control channel: the `inspect ctl task score` interim-metrics payload now reports each entry's originating scorer under `scorer` and the score's name under `name` (previously `scorer` held the score name). This lets consumers disambiguate scores from dict-valued scorers — where several scorers can share a score name — and reconstruct the `EvalScore` needed to resolve a task's headline metric. Breaking for clients that read the old `scorer` field as the score name.

## 0.3.265 (17 September 2026)

- Agent Bridge: Bridged host tools are no longer denied under an approval policy when the sandboxed agent presents them to its model under a different name.

## 0.3.264 (16 September 2026)

- Agent Bridge: Sandboxed agents using the Responses API no longer stall after a single model turn when the model calls a tool; `function_call` and `custom_tool_call` output items now carry a non-null item id, and streamed custom tool calls now report `completed` status so client SDKs dispatch them.
- Bugfix: Closing cached S3 sessions after an eval no longer leaves s3fs to close them again at garbage collection, which raised a stray `AssertionError: Session was never entered` in unrelated code.
- Bugfix: Task failures no longer report an internal "no running event loop" error in place of the original exception.
- Anthropic: `cache_ttl` now defaults to "auto", which switches a sample's prompt-cache TTL from 5 minutes to 1 hour after a >5 minute gap between its requests; pass "5m" or "1h" to pin.
- Hugging Face `literal:` task targets now keep the rest of the value when it contains additional colons.
- Review: `human_reviewer()` lets an operator review a tool call together with its result and continue or terminate the sample, on the same surfaces as the human approver.
- Agents: `react()` accepts `review` policies, which apply to the agent's tool calls in place of any eval-level or task-level reviewers, as `approval` does for approvers.
- OpenAI-compatible token-counting and compaction endpoints that return 405 are now handled the same as those that return 404.
- Bedrock and SageMaker now require `aiobotocore` instead of `aioboto3`, which is no longer installed, and Inspect no longer holds `botocore` back to an old release.
- Bugfix: `eval_retry` now reuses the model roles recorded in the original log, including roles the task set itself in `Task(...)`.
- Review: New `Reviewer` protocol and `review` policies (`Task(review=)`, `eval(review=)`, `--review`) run after a tool call executes and before the model sees its result, and can `continue`, `terminate`, or `escalate`; each decision is recorded as a `ReviewEvent`.
- Cancelling an unfinished tool result review stops the sample and preserves the completed tool output in the transcript.
- Tool result reviewers now inspect parsing and approval errors raised by tools that executed.
- OpenRouter: Gemini reasoning now replays as structured reasoning details (keeping the encrypted thought signature for multi-turn tool use) instead of a `<think>` tag, so reasoning no longer leaks into assistant output text. As in OpenRouter's own SDK, only signed text and encrypted entries are replayed: Gemini no longer sees its own readable prior thinking on later turns, only the thought signature. Reasoning replayed from another provider (no OpenRouter details) now goes into the `<think>` tag as readable text only, and is omitted entirely when it has none (e.g. a redacted block with no summary), so no signature or opaque payload enters the assistant text channel for any model family.
- OpenRouter: Gemini thoughts returned only as a signature (no readable text) no longer log a warning or surface raw JSON as the reasoning content.
- Fixed Linux evaluations slowing down as model clients open more HTTPS connections.
- Fixed `RuntimeError: Event loop is closed` when a memoized model is used across multiple `eval()` calls or event loops.
- Bugfix: The OpenAI Responses provider no longer raises `ValueError("Unexpected output type: ResponseToolSearchOutputItem")` when an agent uses native OpenAI deferred tool search; the response-item handler now recognises the `tool_search_output` item without overwriting the cached `tool_search_call`. (#4968)
- Sample selection: `--sample-id` now accepts ids containing colons (e.g. `user:cybergym/arvo_6008`); a `task:` prefix is stripped only when it names a task in the run.
- Multiple choice: A dataset target of `0` now raises an error instead of being interpreted as option Z on tasks with 26 or more choices.
- Agent Bridge: Bare model names now resolve using the provider of the bridge endpoint, so clients can send names without a provider prefix.
- Agent Bridge: Web search and code execution items from Google and Mistral models now reach Responses API clients with a unique item id instead of an empty one.
- Agent Bridge: Custom tool calls returned to Responses API clients now preserve their registered namespace.
- Scoring: `multiple_choice()` now recognizes answer letters wrapped in LaTeX or markdown (`$B$`, `**B**`, `(B)`), which previously scored INCORRECT.
- Scoring: `perplexity()` and `target_perplexity()` now record infinite perplexity for a sample whose NLL is too large to exponentiate instead of losing the sample to an `OverflowError`.
- Datasets: `csv_dataset()` now honors the dialect's delimiter when no explicit delimiter is supplied, including tab-separated and registered custom dialects.
- Datasets: `csv_dataset()` now loads UTF-8 files with a byte-order mark, including Excel CSV exports, without requiring an explicit encoding.
- Datasets: `file_dataset()` now reads `.tsv` and `.tab` files as tab-delimited instead of rejecting them.
- Documents: Data URIs without parameters now retain their declared media type and receive the corresponding default filename.
- Elicitation: long lines in `ask_user` prompts are no longer hard-wrapped by the console, so long commands copy out of the terminal intact.
- Compaction: summary compaction now produces a more detailed, structured summary that preserves code snippets, user messages, and any security-relevant constraints stated earlier in the conversation.
- Control Channel: `inspect ctl sample cancel` now works on a sample that is still initializing (e.g. waiting on sandbox provisioning) — the cancel applies the moment the sample starts, and `inspect ctl sample list` marks the pending cancel.
- Control Channel: Starting and stopping the control server no longer adds ~200ms to every `eval()`, which dominated the wall time of very small evals during tests.
- Control Channel: `INSPECT_EVAL_CTL_SERVER` is now honored by `eval()` and `eval_set()` called from Python, not only by the CLI.
- Sample and Task Sources: `sample_complete()` now fires for a running sample cancelled individually, so a source waiting on that sample no longer stalls; a blocking callback can no longer hang a task cancel.
- Agent Bridge: Google clients now receive token log probabilities and top candidates returned by the host model.
- Google: OAuth/ADC requests to the Gemini Developer API no longer send the placeholder API-key header alongside bearer authentication.
- Scoring: `math()` now records `reason="invalid_response_format"` when no answer can be extracted, so format failures are distinguishable from wrong answers.
- Scoring: `math()` now gives a symbolic answer the same verdict whether it and the target are written in LaTeX or plain notation (e.g. `\frac{x}{2}` vs `x/2`), plain-notation symbols match case-insensitively like LaTeX ones, and an answer is parsed under its target's symbol assumptions so cancelling imaginary terms (e.g. `x+i-i` vs `x`) still match.
- Scoring: `choice()` now tags empty completions as `NOANSWER` with `reason="no_response"` and records `reason="invalid_response_format"` when no choice can be parsed, so format failures are distinguishable from wrong answers.
- Scorer: metrics that own a degenerate shape (e.g. `grouped()`) now report it on an all-unscored run instead of collapsing to a synthesized flat NaN, on both the list and dict metric paths; metrics that raise on empty input still report NaN, with a one-time warning. (#5150)
- Approval: Policy files given as percent-encoded `file://` URIs (e.g. paths with spaces, as `Path.as_uri()` produces) are now accepted by `eval()`, `Task()`, and `--approval`.
- Checkpoints: Invalidating a sample now re-runs it from scratch on retry (its checkpoints are discarded) instead of resuming from its last checkpoint.
- Bugfix: Interrupting a checkpointed eval's retry (Ctrl-C, crash, OOM) no longer loses checkpointed progress, including for samples the retry never reached.
- Checkpointing: Resuming from a checkpoint now rejects a host-context snapshot containing symlinks or other non-regular files instead of following them into host files.
- Checkpointing: Resuming into a context directory left by an interrupted attempt no longer keeps files newer than the committed checkpoint alongside the restored ones.
- Checkpointing: Resuming a sandbox now restores only its captured paths and refuses a snapshot that reaches outside them, contains device, fifo or socket nodes, or holds setuid/setgid/sticky files, instead of restoring it unchecked as root at `/`.
- Checkpointing: A relative or `/` `sandbox_paths` entry now fails when the sample starts instead of after its checkpoints have been taken and cannot be restored.
- Checkpointing: Resuming a sandbox no longer writes through symbolic links the image ships under a captured path; they are replaced by what the snapshot holds there.
- Security: Checkpoint resume refuses checkpoint-source entries that would write outside the checkpoints directory; sample ids containing `/`, `\`, `~` or NUL, or longer than 200 bytes, get a hashed checkpoint directory name and no longer resume checkpoints from earlier versions.
- Groq: An over-capacity, server, or rate-limit error delivered inside a streamed response is now retried instead of failing the sample, and a streamed context-length rejection yields `model_length` output.
- Bedrock, Groq, Mistral, Azure AI: Transient errors delivered mid-stream (throttling, capacity, dropped connections) are now retried instead of failing the sample or returning a truncated output.
- Agent bridge: Bridged OpenAI and Google requests with a malformed `tool_choice`/`toolConfig` now return a 400 naming the bad field instead of a status-less error, and a non-string tool name no longer poisons the sample transcript.
- Agent bridge: The sandbox agent bridge model proxy no longer advertises cross-origin access, so browser-origin clients of the proxy are not accepted.
- Eval Set: A retry attempt that itself errors or is interrupted no longer causes the next attempt to re-run (or, with `retry_cleanup`, lose) samples an earlier attempt completed.
- Eval Log: Reading a sample from a `.json` log by id now matches the id's string form exactly, as `.eval` logs always have (`1` finds `"1"`), instead of also matching zero-padded numeric forms such as `"001"`.
- Eval Log: A sample still running when an eval crashed now records when it started in the recovered log and the realtime sample view.
- Eval Set: A retry attempt's live samples now start after the prior attempt's completed samples have been carried into its log, rather than alongside that copy.
- Eval Set: Retrying with `log_images=False` keeps the images already recorded in the prior attempt's reused samples.
- Eval Set: A retry attempt whose log write failed no longer keeps its unfinished log and realtime buffer open for the rest of the run.
- Checkpointing: Sandbox transfers are size-limited, cannot overwrite existing repository files, and resume uses the recorded snapshot when available.
- Checkpointing: Oversized sandbox archive headers are rejected before they can cause large host memory allocations.
- Sandboxes: Compose files using long syntax volume mounts, `pids_limit`, `read_only`, `cgroup`, `stop_grace_period`, `build.no_cache`, or `build.pull` no longer fail validation when starting an eval.
- Sandbox Tools: The in-sandbox tool server's socket and control files now live inside the injected tools tree, out of reach of other users in the container.
- Sandbox tools: `bash_session()`, `text_editor()`, `exec_remote()` and sandboxed MCP servers now run as the sandbox's default user instead of always as root; the three tools accept `user="root"` to restore the old behavior.
- Sandbox Tools: Binaries downloaded from S3 that fail SHA256 verification or lack a pinned digest are now rejected instead of run with a warning; `INSPECT_SANDBOX_TOOLS_STRICT_DIGESTS` has been removed.
- Sandbox tools: Fixed a race during injection that let a non-root sandbox user replace the tools archive before root unpacked it.
- Docker: Timed commands no longer run an agent-planted timeout executable from the sandbox's PATH with elevated privileges.
- Sandboxes: A sandbox user can no longer make Inspect's own commands run a program it planted on the image `PATH`; images must provide `/bin/sh` and the coreutils Inspect uses (including `zstd` for existing `.tar.zst` checkpoints) in the system `bin`/`sbin` directories, not `/usr/local`.
- Inspect View: Requests for unreadable log headers now return 403 instead of 500.
- Eval Set: Tasks that set a non-mean epochs reducer now reuse their completed log on subsequent `eval_set()` calls instead of being re-run every time.
- Subprocess: Commands given `input` that exit without reading stdin now return their exit status and stderr instead of raising, and commands that fill stdout before reading stdin no longer hang.
- Human Agent: Sandbox installation of the `task` CLI now refuses a pre-planted or non-root-owned `/opt/human_agent`, errors instead of silently skipping when it cannot be created, and no longer runs a staged install script.
- Human Agent: The `task` shell hook is now appended to the login user's `.bashrc` as that user, so a `.bashrc` that user cannot write (e.g. root-owned) or that is a symlink fails installation instead of being written by the sandbox default user (root in most images).
- Bugfix: MockLLM callable `custom_outputs` now populate default token usage when the returned `ModelOutput` omits `usage`, matching iterable/generator behavior.
- Bugfix: `eval_retry` now reuses the model roles recorded in the original log, including roles the task set itself in `Task(...)`.
- Eval Log: Reading zstd-compressed `.eval` files no longer fails with `AttributeError: ... '_needs_input'` on Python builds that include CPython's gh-156002 zipfile change.
- Inspect View: Cancelling or failing an S3 log download no longer eventually stops the view server from serving any S3 logs.
- Inspect View: Downloading a log whose name contains non-Latin-1 characters no longer fails.
- Timelines: Filtering now removes matching excluded spans from branches as well as main timeline content.
- Logging: `--log-level info` no longer prints a line for every OpenAI and Anthropic HTTP request.
- Scoring: `math()` now raises an error when no reference answer can be parsed instead of silently excluding the sample from metrics.
- Scoring: `choice()` now raises an error for samples without answer options instead of silently scoring them incorrect.
- Bugfix: Anthropic prompt caching no longer fails every request after a turn served by a fallback model (`fallback_models`) with a 400 error.
- S3: Streaming uploads of eval logs and checkpoint files no longer block the event loop while reading the source file, so other samples keep running during slow disk reads.
- Model refusals: New `fail_on_refusal` generate config option (`--fail-on-refusal`) fails a sample with a `ModelRefusalError` when a model refuses a request, settable eval-wide, per task, per model, per model role, or per call.
- Sandbox Services: Service directories are now private to the service user, and a service refuses to start if its directory or the shared `/var/tmp/sandbox-services` parent already exists with the wrong owner, mode, or type.
- Sandboxes: The standard tool-support image now offers an opt-in non-root `nonroot` account (UID/GID 65532; default user unchanged) and installs the web browser's Playwright browsers to a shared path so the browser tool works under a non-root user.

## 0.3.263 (03 September 2026)

- OpenAI: Added support for GPT-6 Astra (`gpt-6-astra`).
- OpenAI: Fixed `temperature`, `top_p`, and `logprobs` causing a 400 error on GPT-5.5+ models when no `reasoning_effort` is set (they are now dropped with a warning).
- Grok: Oversized prompts now return `stop_reason="model_length"` instead of failing with a generation error under xAI's current context-overflow wording.
- Eval Log: Sample summaries now keep `Score.reason`, so an explicit reason is no longer dropped (and a stale `metadata["unscored_reason"]` cannot replace it).
- Agent bridge: A Chat Completions response truncated by the output-token limit now reports `finish_reason="length"` instead of `"stop"`.
- Google: Batched evaluations with a system message now serialize `system_instruction` as REST `Content` instead of a bare JSON array, fixing batch submission failures; batch results are now parsed through the SDK converter so unknown REST fields (e.g. `usageMetadata.serviceTier`) no longer fail the whole batch. (#5100)
- Google/Gemini: Faster client setup under high sandbox concurrency, with custom CA bundles now preserved on both sync and async requests.
- Solver: `chain_of_thought()` now uses `format_template()` for prompt interpolation, matching the other prompt solvers: custom templates with extra `{name}` placeholders no longer raise `KeyError` (unknown placeholders pass through unchanged; JSON-style braces still need `{{ }}` escaping). (#5166)
- Model Info: Explicit model info database entries for GLM 5.2 and 5.3.
- Model Info: `claude-mythos-preview` now reports its release date, context window and output limit instead of resolving to no model info.
- Util: Support datetime instances in UtcDatetimeStr. (#5157)
- Control Channel: New `inspect ctl task drain` command stops dispatching a task's queued samples while in-flight samples finish naturally, completing the task with an ordinary log whose abandoned remainder a later `inspect eval-set` re-invocation or `inspect eval-retry` still runs.
- Control Channel: A later `inspect eval-set` re-invocation now re-runs samples left queued (never dispatched) when a task was ended with `inspect ctl task cancel --action score|error`; previously the cancelled task's log read as complete and was reused, so those samples never ran.
- Eval Log: `EvalResults` gains an optional `logged_samples` field, set on logs finished by a graceful `inspect ctl task cancel` or `inspect ctl task drain`, recording how many samples the log actually resolved.
- Control Channel: `inspect ctl task cancel` of a task between retry attempts (including one still writing its errored attempt's final log) now abandons the queued retry (the task ends with its last attempt's error log) instead of asking to re-issue once the retry starts.
- Control Channel: `inspect ctl task list` rows now report a pending graceful resolution (`resolving`: drain/score/error), and cancelled samples of a task whose retry was suppressed or abandoned no longer render as `pending`.
- Bugfix: Changing `attempt_timeout` or `cache_prompt` no longer misses the model cache, since neither changes what the provider returns.
- Bugfix: Transcript markdown now reliably escapes HTML outside code blocks, so unusual code fences or line separators can no longer inject raw HTML into the rendered transcript.
- Bugfix: Hugging Face and nnterp providers now record `hidden_states` (from `-M hidden_states`) as JSON-serializable nested lists instead of silently dropping them to `None` in the log; the batched Hugging Face path now records each sample's own activations rather than the whole batch's. Note: code reading `ModelOutput.metadata["hidden_states"]` live (in a solver or scorer) now receives nested lists rather than tensors — wrap with `torch.tensor(...)` if tensor operations are needed. (#2860)
- Sandbox Tools: Injection now fails with a clear error when the tools directory already exists but is not a private directory owned by the tools user (an earlier rootless install is tightened to 0700 and reused).

## 0.3.262 (02 September 2026)

- Scorer (breaking): Model-graded scorers with a panel of graders now require a strict majority: samples with no majority grade (even-split ties, three-way splits, or ties after a grader returns no parseable grade) come back unscored and leave the metric denominator, rather than the most common grade winning with ties broken by grader order. Pass `reducer="mode"` to `model_graded_qa()`/`model_graded_fact()` to restore the previous behavior. (#4721)
- Scorer: `pattern()` now falls back to the full regex match when the pattern contains no explicit capture groups (previously such patterns always scored INCORRECT). (#4828)
- Bugfix: Bump the `fsspec` upper bound from `<=2025.9.0` to `<=2026.6.0` to align with the current `huggingface/datasets` cap. (#4761)
- Concurrency: `max_sandboxes` and `max_subprocesses` now default off the processors the eval may actually use, so an eval in a CPU-limited container no longer oversubscribes its quota.
- Tools: The `grep` tool now supports extended regex via a new `extended_regexp` option (patterns remain basic regex by default).
- Tools: Tool call arguments nested deeper than 100 levels are now rejected with a parse error echoed back to the model (previously depths up to ~254 executed and deeper crashed eval logging, aborting the whole run).
- Agent Bridge: Bridged Anthropic requests now preserve `system` block boundaries, so instruction blocks are no longer silently discarded by the API.
- Anthropic: A single assistant turn that interleaves thinking with client tool calls now replays in its original order, so subsequent requests no longer fail with "thinking ... blocks in the latest assistant message cannot be modified".
- Anthropic: Support for Claude Fable 5.1 and Mythos 5.1 — forced tool choice degrades to auto on both, and history edits no longer fail Fable 5.1's replayed thinking blocks (first-party API).
- Google: Added model info for Gemini 3.8 Flash and Gemini 3.7 Flash; `reasoning_effort="minimal"` now maps to `low` (with a warning) on models that reject minimal thinking rather than failing the request.
- OpenAI: Chat Completions usage now preserves prompt-cache read and write tokens for accurate cache-aware costing.
- Scoring: `model_graded_qa`/`model_graded_fact` no longer score a malformed multi-character verdict such as `GRADE: CI` as correct; such verdicts now leave the sample unscored with `grade_parse_failure` recorded.
- OpenAI: Fixed background responses failing on transient connection and timeout errors.
- Eval Log: `local_path()` now percent-decodes `file://` URLs, restoring the `to_uri()` round trip for paths with spaces or other encoded characters (affects every consumer of file URLs: log recorders, control-channel state, checkpoint restore, approval policy files). (#5025)
- Bugfix: Sample `files` values that are empty strings now create empty files in the sandbox rather than recursively copying the runner's working directory (or the dataset's directory) into it.
- Scoring: Support tuples and non-list sequences in Target. (#5039)
- Analysis: Fixed `task_info()` and `log_viewer()` raising `ValueError` when applied to an empty DataFrame. (#4826)
- Eval Set: `eval_set()` now defaults `log_dir` to `INSPECT_LOG_DIR` or `./logs`, as `eval()` does, rather than requiring it.
- Eval Set: An external runner driving `eval_set()` can now override any argument that does not change task identity, rather than only five.
- Eval Set: An eval set driven by an external runner now honors the `INSPECT_EVAL_*` environment variables with the same meanings `inspect eval-set` gives them.
- Eval Set: Eval set selections now support specifying scanners.
- Control Channel: `inspect ctl config --max-samples` now works for tasks using adaptive connections — an integer pins sample concurrency, and `clear` resumes adaptive tracking.
- Eval logs: Header-only `.eval` log uploads to S3 now appear in `inspect trace` output.
- MCP: A shared `ToolSource` no longer serves one sample's tools to another; tools are now resolved fresh through the server on every call rather than cached. Sessions are scoped per async task rather than per sample, so a handoff or other subagent's turn (which runs in its own task) now gets its own connection to a local MCP server rather than reusing its parent's live session.
- Bugfix: Sustained rate limiting no longer pins the adaptive connection limit after a single reduction; it keeps adapting up and down as conditions change.
- Eval Log: Resolving a log's attachments no longer discards model call payloads, which previously became unreadable when attachments were resolved.
- Eval Log: Fixed trio evals crashing with `ValueError: seek of closed file` when writing a `.eval` log smaller than 8MB to S3.
- Eval Log: Writing a sample whose content cannot be serialized (e.g. score metadata nested beyond pydantic's depth limit) no longer aborts the eval at flush or finish; the sample is logged with the offending content removed and the removal recorded in its error.
- Eval Log: JSON values in logged events nested deeper than 240 levels are now truncated with a placeholder marker (previously depths up to ~254 were preserved and deeper crashed the eval).
- Inspect CTL: New `inspect ctl sample score` interim-scores a single running sample's work-so-far on demand (briefly held while scored; the sample keeps running).
- Score: `inspect score` now reports samples that errored or were stopped early, so a re-scored partial run is no longer displayed as if it were complete.
- Scorers: New `cascade()` scorer runs scorers in order and reports the first that settles a sample, so an expensive grader only runs on samples cheaper scorers left unsettled.
- Agent bridge: Anthropic responses now report thinking tokens in `usage.output_tokens_details`, so bridged clients can distinguish a reasoning response from a plain one.
- Agent bridge: A bridged request asking for Anthropic `output_config.format`, OpenAI `text.verbosity`, or any of Gemini's `thinkingConfig.thinkingBudget`, `presencePenalty`, `frequencyPenalty`, `responseLogprobs` and `logprobs` now gets it, instead of silently receiving the model default.
- Agent bridge: A bridged Gemini response now reports `thoughtsTokenCount`, so a client can see how many thinking tokens a request used.
- Agent bridge: An invalid generation parameter in a bridged request (e.g. `stop_sequences: 5`) is now rejected with a 400 instead of being recorded into an event that cannot be read back, which made the whole sample transcript unreadable.
- Agent bridge: A bridged Gemini response's `candidatesTokenCount` no longer double-counts thinking tokens alongside `thoughtsTokenCount`.
- Agent bridge: A bridged structured-output request whose JSON Schema uses keywords Inspect does not model (e.g. `$ref`) now warns, instead of silently constraining the model more weakly than asked.
- Agent bridge: An invalid response schema or mistyped request field in a bridged OpenAI, Anthropic, or Google request is now rejected with a 400 instead of escaping as a status-less internal error.
- Eval Log: Buffer manifest segment entries are now `TypedDict`s rather than pydantic models, cutting manifest parse time and GC pressure on the sync thread for runs with many segments.
- Eval Log: Buffer manifests are no longer written with indentation, which accounted for ~41% of their bytes on every `log_shared` sync.
- Agent bridge: Fixed a tool-approval bypass where a sandboxed agent could run approval-gated `bridged_tools` by calling the bridge service directly; unapproved host tool calls are now denied.
- Bugfix: Approval policies set on a `Task` are now recorded in the eval log.
- OpenAI: Responses API requests now omit the `id` key on synthesized message and reasoning items rather than sending an explicit null, which backends like vLLM reject.
- Hooks: Fixed hooks published by extension packages silently not loading when another hook was already registered at startup.
- Bugfix: Model calls no longer time out during long samples with realtime logging or bounded transcripts enabled.
- Control Channel: `inspect ctl sample cancel --action cancel` now works on samples that haven't started — cancelling a never-started sample before it runs and withdrawing (un-requeuing) a queued re-run so its prior outcome stands.
- Crash Recovery: `inspect log recover`, `eval-retry`, and `eval_set` gain `--incomplete-action error` (with an `--incomplete-max` guard) to resolve samples that were in progress at a crash as errors and finalize the eval as `success` instead of endlessly re-running hung samples.
- Crash Recovery: `inspect log recover --list` now reports `total_samples` for evals run with `--limit` or `--sample-id` as the selected samples times epochs, rather than the full dataset size.
- Metrics: Add `ci_wilson()` metric reporting the Wilson score confidence interval for the mean of binary scores (as `{"lower", "upper"}`), with bounds always within [0, 1]; `cluster=` computes an effective-sample-size interval accounting for within-cluster correlation.
- Agent Bridge: Image tool results now reach sandboxed agents as MCP image content instead of being flattened to text.
- Scoring: `inspect_ai.scorer` now exports `Reference`, the model for the message/event references that scanner scores store in metadata (previously importable only from Inspect Scout).
- Moonshot: Sampling parameters (`temperature`, `top_p`, penalties) set on Kimi models with thinking disabled are now warned about and ignored instead of causing a 400 error.
- Model API: New `stream_idle_timeout` option (also retunable live via `inspect ctl config`) abandons and retries a model call whose streaming response stalls, instead of waiting out the whole-attempt timeout.
- Together: Logprobs requests no longer fail with a 400 on newer models, and `top_logprobs` is now honored instead of being silently capped at 1.
- Models: `on_stream` now delivers stream events from the Bedrock, Groq, Mistral (completions API), and Azure AI providers.
- Moonshot: Forcing a tool (or `tool_choice="any"`) on Kimi models other than K3 no longer fails with a 400 — the request falls back to `"auto"` with a warning.
- OpenRouter: Requests now carry a per-sample session id, so sticky routing keeps a sample on the provider holding its warm prompt cache.
- Cloudflare: Requests now carry Cloudflare's session affinity header, which improves prompt cache hit rates for multi-turn samples.
- Mistral: Requests now carry a per-sample prompt cache key, which improves prompt cache hit rates for multi-turn samples (chat completions only; the conversations API does not accept one).
- Scoring: `value_to_float()` now maps numeric custom `correct`/`incorrect`/`partial`/`noanswer` values to 1/0/0.5/0 as documented, instead of silently passing them through (e.g. a custom `incorrect=-1` no longer produces negative accuracy). Default string sentinels and non-finite values are unaffected. (#4928)
- Scoring: `value_to_float()` matches sentinels with `==`, so custom numeric sentinels also map equal bools (`True == 1.0`) and equal elements of list/dict values in score reducers — the same reach the default string sentinels already had; this is now documented. Mapped values are also always returned as floats (the `incorrect`/`noanswer` branch previously returned an `int`). (#4928)
- Fixed a sandbox service (including the sandbox agent bridge) permanently ceasing to answer requests after one slow request, which previously required destroying the sandbox to recover.

## 0.3.261 (30 August 2026)

- Bedrock: Converse requests now reuse cached prompt prefixes across turns and samples, cutting input token cost, and report cache read and write tokens in usage.
- Scorers: `match(numeric=True)` now parses numbers with attached sentence or enclosing punctuation (e.g. "42!", "(42)"); operator prefixes (`<42`, `~42`) still do not match, and `location="exact"` remains strict. (#4742)
- Multiple choice: The choice scorer now handles multi-digit labels when tasks have 36 or more options, and raises a clear error when a target references a position beyond the task's choices (samples without choices always score incorrect rather than raising). (#4590)
- Approval: Support comma-separated tool patterns in approval policy configs, matching the documented `tools: web_browser*, bash` syntax; policy file paths given as `file://` URLs are normalized to local paths. (#5025)
- Solver: Preserve Choice original_position across multiple shuffles in Choices.shuffle(). (#5010)
- Eval logs: An Azure storage authentication failure while listing a remote log directory now raises `AzureAuthError` with remediation guidance instead of being downgraded to a warning and an empty listing, matching how S3 surfaces auth failures. (#4914)
- Human Agent: End-of-input (e.g. Ctrl+D) at the `task submit`/`task quit` confirmation prompt now declines cleanly instead of raising an `EOFError` traceback.
- Agents: Long subagent reports and submitted answers are no longer clipped at the maximum tool output size (they were previously truncated, subagent reports twice over).
- Agents: An agent used as a tool via `as_tool()` returns its full response rather than one clipped at the maximum tool output size.
- Deep Agent: `agent_list()` now reports one line per background agent instead of embedding every completed agent's full report.
- Tools: Tools can declare their own output limit with `@tool(max_output=...)`, overriding `max_tool_output` (`0` disables truncation for that tool).
- Model streaming: stream-event handling — including live partial-output snapshots in inspect view — now runs only when `on_stream` is passed, so it can no longer fail model calls that stream without a callback.
- Eval logs: Users can chain conditional S3 writes using the ETag returned by `write_eval_log()` and `write_eval_log_async()`.
- Breaking (tests only) Sandboxes: `inspect_ai.util._sandbox.self_check` is now a collection of plain pytest tests. See docstring for migration instructions.
- Eval Set: A worker running a selection now binds an ACP server, so a human approval or `ask_user()` in a detached worker parks for someone to attach (`inspect acp --server <socket>`) rather than erroring on a console that isn't there.
- Control Channel: A sample waiting on a person now reports an `activity` of `approval` (naming the tool being decided) or `question`, where it previously showed nothing at all — an approval is awaited before its tool call is recorded, so the wait left no trace and the sample read as idle.
- ACP: The default socket path is keyed on the server's pid rather than the eval id — 31 bytes shorter, clear of the `sun_path` limit a long home directory could otherwise push the old default past.
- Eval Set: A worker running a selection now skips the tasks it was not selected to run, so a large eval set need not cost every worker its full startup memory.
- Eval Set: A selection document's operational overrides gain a dataset `limit` and `max_sandboxes`.
- Grok: Requests now carry xAI's conversation id header, which improves prompt cache hit rates for multi-turn samples.
- Fireworks: Requests now carry Fireworks' session affinity header, which substantially improves prompt cache hit rates for multi-turn samples.
- OpenAI: Function call outputs without a `call_id` (optional as of openai 3.5.0) no longer error in the agent bridge or token-count padding.
- Model streaming: Transient errors delivered mid-stream after HTTP 200 (provider stream error events, and streams that end with no data) are now retried instead of failing the sample.
- OpenAI: Transient server errors and rate limits delivered mid-stream on chat-completions streaming are now retried instead of failing the sample.
- OpenAI: Safeguard/content-policy blocks emitted mid-stream or as terminal response errors are now reported as `content_filter` stop reasons instead of failing the sample.
- Scoring: Skip Score.unscored() / NaN-at-root sentinels in aggregate() metric. (#5008)
- Scoring: Return inf on OverflowError in perplexity_per_token() and perplexity_per_seq() metrics. (#5028)
- Analysis: Ensure ColumnError.path is a string rather than a JSONPath object on record import errors. (#5006)
- Eval Set: Protocol for running a selection of an eval set's tasks (`INSPECT_EVAL_SET_SELECTION`), so an external runner can execute one task per process into a shared log directory while owning the eval-set metadata itself. Selected tasks run through the ordinary `eval()` path with no eval-set orchestration; because the runner owns completion decisions, workers neither fail a task on sample errors nor retry a task in-process.
- Scoring: New machine-readable `Score.reason` field records why a score has an abnormal value (e.g. `invalid_response_format`, `grader_failed`), is preserved across score edits, and appears as `score_<name>_reason` dataframe columns. (#4567)
- Scoring: `pattern()` and `answer()` now score unmatched output as `INCORRECT` with `reason="invalid_response_format"` instead of `NOANSWER`. Default metrics are unchanged (the default `value_to_float` already maps `NOANSWER` to 0); analyses that filter on `value == "N"`, and custom `value_to_float` mappings that treat noanswer differently, should key on `reason` instead. (#4567)
- Scoring: `perplexity()` and `target_perplexity()` now return `Score.unscored()` with a `reason` instead of a raw NaN value when logprobs are unavailable. All unscorable states (including an empty completion, which earlier revisions labeled `no_response`) carry `reason="scoring_failed"`: the sample is excluded from metrics, so the reason reports the instrument declining to run — the empty-completion detail remains in `explanation`. (#4567)
- Inspect CTL: New `inspect ctl task score` scores a running eval's in-flight samples (each briefly held while scored) and reports interim metrics that fold in completed samples' final scores, without ending any sample.
- Eval Log: Reading a sample from a `.json` log now reports the requested uuid when the sample is missing, and raises a clear error when neither id nor uuid is provided.
- vLLM: The server's `max_model_len` is now registered as the model's context window, so compaction and context-length handling reflect the served configuration (including LoRA adapters via their parent model). (#4215)
- Eval Set: Protocol for running a selection of an eval set's tasks (`INSPECT_EVAL_SET_SELECTION`), so an external runner can execute one task per process into a shared log directory while owning the eval-set metadata itself.
- Per-model throughput during HTTP retries: `inspect ctl model throughput` (and `GET /models/throughput`) reports each model's recent output tokens/sec, retries/min, and backoff across the run; trace retry lines and the display footer now carry the current rate.
- Eval Log: Samples halted by a limit now record why it fired (`EvalSampleLimit.reason`, `limit_reason` on sample summaries and `samples_df()`), so operator-terminated samples can be told apart without reading transcript events.
- Eval Log: Each logged sample now records the effective per-sample limits it ran under (new `message_limit` / `time_limit` fields alongside the existing `token_limit`), including mid-run `inspect ctl config` retunes.
- Sandbox: Sandbox-tools binaries downloaded from S3 are now verified against SHA256 digests pinned in the package; failures warn by default, or fail when `INSPECT_SANDBOX_TOOLS_STRICT_DIGESTS` is set.
- Sandbox: `bash_session` no longer stops returning output for the rest of the session when multibyte output happens to be split mid-character across reads.
- Sandbox: MCP sessions in sandboxes now work regardless of installed mcp version; the injected sandbox-tools binary is smaller and tool calls start faster.
- Docker Sandbox: New `--sandbox-prebuilt` option (`sandbox_prebuilt` on `eval()`) skips image builds and fails fast at task startup when a prebuilt image is missing.
- Docker Sandbox: `x-local: false` on a compose service is now treated the same as omitting `x-local` (the image is pulled) rather than marking the image as local.
- Control Channel: New `inspect ctl sample store` command reads a running or just-finished sample's current store directly (with server-side `--key` exact/prefix filtering).
- Control Channel: New `inspect ctl sample cancel-tool-call` cancels one hung tool call (the model sees an ordinary tool timeout and the sample continues), with pending tool calls now visible in `inspect ctl sample list --json`.
- Metrics: Tasks can now declare a `headline_metric` naming which scorer and metric summarise the eval, honored by the log listing, the progress display, and `evals_df()`.
- Models: `Model.generate()` and `Model.generate_loop()` accept an optional `on_stream` callback that by itself enables provider streaming and receives incremental events (text/reasoning/tool-call deltas and retry boundaries), with streamed progress now also visible on `inspect ctl sample list`.
- Models: `on_stream` now delivers stream events from the OpenAI, OpenAI-compatible (Together, Fireworks, etc.), Grok, and SageMaker providers, in addition to Anthropic and Google.
- Models: Streamed OpenAI-compatible responses stopped by a content filter now return `stop_reason="content_filter"` (as non-streamed ones do) instead of failing the call.
- Models: Streamed OpenAI-compatible completions now report token usage, and explicit `stream=true` with non-strict tools no longer fails before the request is sent.
- Models: The `stream`/`streaming` model args now accept `auto` uniformly across providers, and unrecognized values raise an error instead of silently enabling or disabling streaming.
- Anthropic: Fixed a crash (`ValidationError` failing the sample) when native compaction ran with streaming enabled.
- Control Channel: `inspect ctl config --json` refusals against an older eval process now emit the structured `{"error": ...}` envelope instead of only stderr prose.
- Refactor: Consolidated the per-sample lifecycle in the task runner; samples now reach terminal state before metrics/early-stopping hooks run, so a raising or suspended hook cannot leave a sample uncounted or a finished task accepting requeue/cancel.
- Control Channel: `inspect ctl config --max-tasks` retunes a running eval's task concurrency mid-flight — raising it starts pending tasks immediately (pass `clear` to restore launch config).
- Control Channel: A runaway polling client can no longer starve the eval by piling up queued requests — excess concurrent connections are rejected as busy, and `inspect ctl` retries them shortly.
- Control Channel: Read requests whose client has already hung up (timed out or killed mid-request) are no longer served, so stale queued polls stop stealing time from running samples.
- Control Channel: Task-selecting `inspect ctl` commands now take a `--model` disambiguator, so one task run against several models can be selected by name (e.g. `inspect ctl task cancel my_task --model gpt-5`).
- Model roles can now be bound to a list of models (e.g. `model_roles={"grader": [...]}`), with model-graded scorers grading by majority vote across the list.
- Checkpointing: Sandbox snapshots now support selectable strategies (per sandbox, settable at the sample, task, or eval layer) — incremental restic (default) or self-contained per-checkpoint archives captured with in-image tools only.
- Bugfix: Resuming a sample from a checkpoint no longer restarts its token, cost, turn, time, and working budgets from zero.
- Models: Provider HTTP connection settings are now tunable with `INSPECT_HTTP_*` environment variables, and connection setup gets 60s rather than the SDKs' 5s.
- Mistral: Requests are no longer capped at the SDK's flat 5s timeout, which cut off generations that took longer.
- Hugging Face: Chat templates that use dict methods (e.g. Gemma's `message.get(...)`) no longer fail with a Jinja `UndefinedError`.
- Sandbox: When remote exec polling exhausts its retries, the error now names the sandbox's actual failure instead of an opaque tenacity RetryError.

## 0.3.260 (21 August 2026)

- Metrics: Add `ci()` metric reporting a confidence interval for the mean (as `{"lower", "upper"}`). Defaults to `mean ± t · stderr` with a Student-t critical value (`n - 1` degrees of freedom; `clusters - 1` when `cluster=` is set) so small samples get honest widths; `method="bootstrap"` gives a percentile (cluster) bootstrap interval. (#4160)
- Anthropic: Compatibility with anthropic SDK 1.0.0, which is now the minimum supported version (`temperature`/`top_p`/`top_k` continue to work on models that support them; browser state tool results and file-based image/document sources no longer fail type checking).
- OpenAI: Responses API usage now records `cache_write_tokens` as `ModelUsage.input_tokens_cache_write` and excludes it from full-rate `input_tokens` (generate and compaction responses); compaction usage also now excludes cache reads and records reasoning tokens. (#4855)
- Sandbox: Editable installs now avoid spurious `-dev` sandbox-tools binaries when local main refs are missing, stale, or unavailable.
- Eval Log: Log directory manifests now strip Windows-style directory prefixes before normalizing paths, avoiding parent directories in bundled listings.
- Bugfix: Eval-level limits and retry/error options no longer persist on reused `Task` objects, preventing later evals from inheriting prior overrides.
- Sandboxes: The HTTP proxy example now disables container network egress, preventing agents from bypassing mitmproxy by ignoring proxy environment variables.
- Sandboxes: The evals-in-eval example now uses rootless Docker-in-Docker and warns that its privileged sidecar is unsuitable for adversarial agents.
- Sandbox: Recognized Docker failures to run a command (stopped container; missing or unlaunchable timeout wrapper) now surface as tool errors of type `sandbox_unavailable` rather than as command output; non-tool callers (e.g. scorers) get a `SandboxUnavailableError` or `PermissionError` raise. (#4709)
- Sandbox: When a Docker sandbox container is found not running, container state, exit detail (including OOM-killed), and recent logs are now captured in a log warning; containers that die mid-command are now detected as sandbox failures.
- Scoring: Treat numeric string metric return values as scalar values rather than sequences in eval results. (#4903)
- Multiple Choice: A single-choice answer carrying a stray trailing comma (e.g. `ANSWER: A,`) is now scored instead of rejected as no answer.
- Model-graded scorers now warn once when an explicit model bypasses a required model role.
- Dataset: Choices fields read from CSV or JSON no longer produce an empty-string choice from trailing or doubled commas.
- Control Channel: `inspect ctl sample requeue` can now sweep every currently-errored sample in one command (`--errored`) or requeue several `SAMPLE_ID EPOCH` pairs, reporting each sample's result individually.
- Breaking: Removed the deprecated hidden flat `inspect ctl` spellings (e.g. `ctl tasks`, `ctl limits`); use the noun-group commands (`ctl task list`, `ctl config`, ...) instead.
- Control Channel: `inspect ctl config` can now retune a running task's per-sample time/token/message limits mid-flight (`--time-limit` / `--token-limit` / `--message-limit`), reaching in-flight samples as well as ones not yet started.
- Eval Set: Protocol for capturing eval set inputs rather than executing the eval set.
- Eval Log: Flushing buffered samples to an `.eval` log now yields between samples, so a large flush no longer stalls in-flight samples and control-channel requests for the whole batch.
- ACP: Emit an `inspect/turn_state` extension notification (`started` / `ended` / `cancelled`) from the agent turn boundary so ACP clients have an exact "agent working" signal.
- Inspect CTL: Terminal escape sequences and control characters in agent-generated text are now sanitized in `inspect ctl` human-readable output, preventing spoofing of the operator's terminal.
- DeepSeek: structured output (`response_schema`) no longer fails with a 400 — it now uses DeepSeek's JSON mode, warning that the schema must be described in the prompt.
- Control Channel: New `--now` flag on `inspect ctl task|model|process pause` additionally holds in-flight samples at their next model call until resume, with held-sample counts reported in `inspect ctl task list`.
- Control Channel: `inspect ctl config` no longer version-gates individual knobs — current eval processes reject unsupported knobs atomically server-side, and only processes predating strict config validation are refused as a whole.
- Fixed sandbox tools (`text_editor`, `bash_session`) failing to install in non-root sandboxes (e.g. Kubernetes pods with `runAsNonRoot`).
- Bugfix: Model outputs stopped by a provider content filter are no longer cached, so `retry_refusals` gets a fresh model attempt instead of a replayed cached refusal.
- Docker Sandbox: Prerequisite checks now validate the daemon version rather than the CLI version and explain when daemon metadata is unavailable.
- Bugfix: `web_search("exa")` no longer fails with a validation error, and Exa citations now include page text by default.
- Bugfix: Tool calls whose arguments arrive with stray trailing quotes, which some models emit for a tool with an empty or all-optional schema, now parse instead of failing back to the model as a parse error. (#4822)
- Breaking: Runtime media paths and URLs now require `materialize_media()` before model use; fixed selected-dataset media remains automatic, while sandbox bridges require inline data URIs.
- Fixed sandbox agent bridge forwarding file inputs that are not inline `data:` URIs (e.g. host paths or URLs); such requests are now rejected.
- Mistral: Provider-generated images remain available when replayed in subsequent conversation turns.
- Eval Log: A retry attempt killed before it finishes reusing the prior log's completed samples no longer causes the next retry to re-run (and eventually lose) those samples.
- Docs: Clarify that the sandbox `exec()` output limit is enforced by front-truncating the output streams rather than by raising `OutputLimitExceededError` (which remains the behaviour for `read_file()`). (#4778)

## 0.3.259 (16 August 2026)


- Inspect View: The Messages tab now paginates chunked evals, loading further pages as you scroll instead of the entire sample up front, so huge samples open quickly (non-chunked evals still load in full). (#498)
- Inspect View: Image-heavy info events now show their "more…" toggle — previously the clipped content was unexpandable. (#529)
- Inspect View: A sample's restored scroll position no longer drifts when rows finish measuring after the restore. (#523)
- Inspect View: Human baseline Terminal Session thumbnails now open only their own lightbox instead of stacking a player in every Store Updated panel. (#520)
- Inspect View: Re-activating the same log directory no longer trips the live-update engine's supersede fence, and a store write during render was eliminated. (#508)
- Inspect View: Single-file sessions (e.g. VS Code) start without spurious "No database initialized" console errors. (#521)
- Inspect View: Tool calls whose arguments are too long for the header line now show them in an expandable input zone instead of a single truncated line. (#531)
- Scoring: New `precomputed_scores()` scorer applies scores computed outside of Inspect (e.g. human ratings) from a JSON or JSON Lines file, matched to samples by id and epoch.
- Bugfix: `file_dataset()` now recognizes JSON and CSV URLs with query parameters while preserving the complete URL passed to the selected dataset reader.
- Scoring: `model_graded_qa`/`model_graded_fact` now leave a sample unscored when the default grader's final `GRADE:` verdict is a letter the instructions never offered, instead of scoring a grade mentioned earlier in its reasoning. Note: re-scoring existing logs may shift metrics and sample counts — samples whose grader verdict was off-menu (including `P` grades when `partial_credit` is disabled) were previously scored from an earlier on-menu mention and are now unscored with `grade_parse_failure` recorded.
- Anthropic: models returning omitted (empty) thinking summaries no longer misreport `usage.reasoning_tokens` and log a token-counting warning on every generate.
- Grok: Support for Grok 4.6, including its new `xhigh` reasoning effort and a `service_tier` model argument for Priority Processing.
- Security: Computer Tool bundled examples now bind dynamically assigned VNC and noVNC ports to loopback instead of all host interfaces.
- Security: Control channel sample reads (`inspect ctl sample events` / `messages` / `show` / `errors`) now return metadata only by default, so monitors that never pass `--content` cannot be prompt-injected by the evaluated agent's output.
- Sandbox: Local samples now isolate and stop sandbox-tools servers during cleanup, preventing stale working directories and orphaned tool processes across samples.
- Control Channel: `inspect ctl` mutations with piped or captured output now print one outcome line each instead of repeating the full task header (`--terse/--no-terse` to override).
- Control Channel: Every `inspect ctl` command's `--help` now sketches its `--json` payload's top-level keys.
- OpenAI: the OpenAI providers and agent bridge now require openai >= 3.1.0, which verifies TLS against the OS trust store instead of certifi's bundle.
- OpenAI: erroring MCP tool calls no longer raise a `ValidationError` with openai >= 3.1.0, which reports MCP call errors as structured objects rather than strings.
- Scoring: Model-graded scorers can require their grader model role, preventing unintended fallback to the model being evaluated. (#4695)
- Datasets (breaking): A ragged CSV row now raises `ValueError` naming the file and line, instead of `AttributeError` or a silent load. (#4546)
- Multiple Choice: Answers listing choices with an Oxford or trailing comma (e.g. `ANSWER: A, B, and C`) are now scored correctly instead of as no answer.
- Bugfix: MCP sandbox sessions are now cached per tool-source instance and cleared on close, so one instance's sessions and tool lists no longer leak into another's.
- Agent Bridge: The OpenAI Agents SDK, LangChain, and pydantic-ai examples now run as documented against OpenAI, Anthropic, and Google models.
- Agent Bridge: Anthropic beta endpoint requests now return beta usage, so clients reading beta-only usage fields (e.g. pydantic-ai) no longer fail with `AttributeError`.
- Bugfix: Recovered eval logs now report reasoning tokens and total cost in their top-level usage summary, which previously showed both as null.

## 0.3.258 (11 August 2026)

- Control Channel: `inspect ctl sample` and other unscoped commands no longer appear to hang on eval sets with many running tasks. (#4789)
- Inspect View: `bundle_log_dir()` allows `output_dir` starting with `hf/` when `log_dir` is current directory or parent directory.
- Utilities: `data_uri_to_base64()` strips `data:` headers from URIs with empty media types.
- Datasets: `hf_dataset(..., auto_id=True, shuffle=True)` now attaches each auto id to its record (matching csv/json) instead of the shuffled position, so a record keeps the same id across seeds and limited slices. (#4459) Note: ids for affected datasets will change once on upgrade (row order for a given seed is unchanged) — avoid retrying an in-flight `eval_set` across this boundary. Previously, unseeded shuffles assigned irreproducible ids, which silently corrupted `eval_set` retries on affected datasets; those workflows are now correct.
- Scoring: New `aggregate(key, agg=...)` metric factory applying any standard metric (`mean`, `stderr`, `accuracy`, …) to a single key of a dict-valued `Score.value`.
- Scoring: Add `krippendorff_alpha()` metric for inter-rater agreement across multiple judges, with nominal / ordinal / interval measurement scales.
- Scoring: Add `collect` score reducer that preserves each scorer's value as a list instead of aggregating.
- Agent Bridge: The final agent state now surfaces the real conversation instead of a side call (e.g. opencode's session title) when the scaffold decorates the task prompt, such as opencode quote-wrapping it. (#4768)
- Inspect View: Logs inside the configured directory now open on Windows when listings identify them with canonical file URIs. (#4765)
- Bugfix: Dataset fields holding float `NaN` (as produced by Pandas, Hugging Face, CSV, and PyArrow sources for missing values) are now treated as missing for `input`, `choices`, `setup`, `sandbox`, `files`, and `metadata`, matching the existing `target` behavior. (#4626)
- Bugfix: OpenAI and OpenAI-compatible providers no longer fail every request with `APIConnectionError: Connection error.` when openai 3.x is installed.
- Reasoning: Unsupported extended `reasoning_effort` values are now mapped to valid provider/model tiers for Together, SambaNova, Perplexity, and Fireworks.
- Models: New `--model-spec` option runs several models in one `inspect eval` or `inspect eval-set` command, each with its own generation config, model args, and base url.

## 0.3.257 (11 August 2026)

- Extend model database to include Fireworks models.
- Scorer: `stderr(cluster=...)` avoids quadratic time and memory in cluster size; results and warnings can differ for extreme scores.
- Docker Sandbox: `read_file` now raises `FileNotFoundError` when the container reports "no such file or directory". (#4686)
- Web Browser: headful macOS scale-factor detection falls back to 1 instead of crashing when `pyobjc-framework-AppKit` is missing or no display is attached.
- SageMaker: Transient connection failures (endpoint connection errors, dropped connections, connect/read timeouts) are now retried instead of failing the sample.
- `list_eval_logs_async()` now lists remote log directories (S3/GCS/Azure) without blocking the event loop, treats a missing S3 bucket as an empty listing, and downgrades Azure auth errors to a warning.
- Control Channel: Sample listings for finished and reused evals now read the log once and serve later requests from memory, instead of re-reading it (possibly from S3) on every poll.

## 0.3.256 (11 August 2026)

- Security: Parse `math()` scorer answers with a non-evaluating grammar under a bounded worker thread, preventing model output from executing Python on the evaluator host.
- Hooks: `on_task_start` now receives the resolved solver plan as `data.plan`, including any `Task.setup` solvers.

## 0.3.255 (09 August 2026)

- Sandbox Agent Bridge: Agents can no longer reach the web via provider web search, code execution, or remote MCP unless the eval grants it.
- Sandbox Agent Bridge: Agents can no longer make Inspect fetch a URL or read a host file by putting it in image or document content.
- Control Channel: `inspect ctl task list` now reports per-eval `refusals` and `http_retries`.

## 0.3.254 (08 August 2026)

- Approval policies now apply to tool calls made by bridged agents; a rejected call is never run and the model is told to try something else.
- Deepagent: Remove the `subagent_type` parameter from the `agent()` tool when there is only one subagent type.

## 0.3.253 (08 August 2026)

- Agent Bridge: Codex agents on Multi-Agent V2 models can now spawn subagents through the bridge instead of failing the sample. (#4762)
- Sandbox: `ComposeService` now accepts the standard compose keys `restart`, `stdin_open`, and `tty` (previously rejected as unknown fields).
- Bugfix: Model info lookup no longer sends its internal placeholder API key to the Hugging Face Hub when canonicalizing model names. (#4600)
- Scorer: NaN score values (scalar, dict key, or list element) now survive eval logs and realtime views instead of becoming null, being miscounted as 0.0 on `eval_set` retry, or failing log validation.
- Eval: Multi-task runs without `task_retry_attempts` now use the same task dispatcher as runs with retries (the separate no-retry dispatcher was removed).
- Control Channel: `inspect ctl sample events --full` now pretty-prints the raw events instead of rendering a mostly-empty summary table.
- Control Channel: New `inspect ctl sample messages TASK SID [EPOCH]` reads a running (or buffered-but-unlogged) sample's current conversation as a snapshot, with `--tail`/`--all`/`--full`.
- Control Channel: New `inspect ctl task pause|resume` and `inspect ctl process pause|resume` commands pause a running eval or eval-set (in-flight samples finish; nothing new starts) and resume it in place, with `paused`/`quiesced` reported by `inspect ctl task list`.
- Scoring: `f1()` and `exact()` now match decimal-number answers wrapped in punctuation (e.g. "(3.14)" or a trailing period) against bare-number targets. (#4620)- DeepSeek: New native `deepseek` provider with support for DeepSeek V4 models (`deepseek/deepseek-v4-pro` and `deepseek/deepseek-v4-flash`), including thinking control via `--reasoning-effort`.
- Mistral: `--reasoning-effort` now controls thinking on current Mistral reasoning models (Mistral Medium 3.5 and Mistral Small 4), which replace the retired always-thinking Magistral models.
- Bugfix: `exact()` now requires word order and word counts to match (previously it compared unordered word sets, so e.g. "world hello" scored as an exact match for "hello world"). Note: `exact()` scores may decrease on existing evals where answers matched only via word reordering or duplicate collapse; use `f1()` for order-insensitive scoring.
- Bugfix: `match(numeric=True)` now recognizes LaTeX-escaped currency and formatting symbols (e.g. `\$20`, `\€20`, `1\,000`), which previously failed numeric extraction and could silently match a different number in the output. Scores may shift on affected samples (mostly upward; the previously ignored number is now the one matched).
- Bedrock: Claude 4.6+ now honours `reasoning_effort` and `effort` via adaptive thinking, alongside `response_schema`; `reasoning_tokens` is promoted to adaptive on Claude 4.7+. (#3765)
- Scorers: `stderr(cluster=...)` and `grouped(all="groups")` now return 0.0 for empty score lists without emitting NumPy runtime warnings. (#4718)
- Model: `total_cost` now bills Anthropic 1-hour prompt-cache writes at 2x the base input price rather than the 5-minute rate, so runs using `-M cache_ttl=1h` are no longer understated. (#4703)
- Logging: Model calls in running samples now show an end time and non-zero working time in the viewer, instead of an empty completion time and 0 seconds. (#4226)
- Bugfix: Model-graded scorers with `include_history=True` no longer present an empty history for samples without an assistant turn; such samples may now receive parseable grades and enter the metric denominator. (#4722)
- Hugging Face: Model info lookups now use your `HF_TOKEN` or cached `huggingface-cli login` credentials instead of authenticating with a placeholder and being rate limited as anonymous. (#4600)
- Inspect View: New Timeline tab in the log viewer — a time-axis chart of run activity combined with a filterable event history. (#453)
- Inspect View: Images embedded in message content as markdown render again (safe `data:`/`file:` sources only, gated by the sanitizer and capped to the transcript column width); raw HTML in message content remains escaped as before. Thanks @rasmusfaber. (#505)
- Inspect View: Codex Multi-Agent V2 sub-agent model events now show the inter-agent handoff as the turn boundary instead of displaying the entire forked parent context as recent messages. (#504)
- Inspect View: Codex Code Mode `exec` calls render their JavaScript source as a highlighted, expandable input body instead of a truncated single-line header summary; header-only tool blocks no longer sit flush against their bottom edge. (#504)
- Inspect View: Live sample summaries read from in-progress logs are deduplicated by id and epoch, so requeued samples no longer appear twice. (#476)
- Inspect View: Fixed a leaked keyup listener in the image lightbox. (#479)
- Inspect View: Accessibility improvements across viewer components (jsx-a11y recommended ruleset). (#484)

## 0.3.252 (04 August 2026)

- Grok: Unknown (predeployment) model names are now treated as the latest Grok model for context window (compaction) and capability detection.
- Analysis: string values for `bool`-typed columns now coerce via YAML, so `"false"`/`"0"`/`"no"`/`"off"` parse to `False` instead of every non-empty string becoming `True`.
- Sandbox: Large sandbox-tool responses are transferred intact instead of corrupting JSON-RPC frames when they exceed the sandbox exec output limit.
- Sandbox: Service method errors no longer include the host-side traceback in the response delivered into the sandbox; the traceback is logged host-side instead. (#4673)
- Agent Bridge: Fix for `message_limit`/`token_limit`/`cost_limit` errors not being properly raised when running in a sandbox.
- Approval: Model inference performed inside a tool approver no longer counts against active token and turn limits.
- Bugfix: Reading eval logs with field exclusion (e.g. header-only reads) no longer crashes under a trio event loop; the pure-Python ijson backend is now selected when the C backend's asyncio-only async parser is unavailable. (#4589)
- Logging: Reading `.eval` logs with `exclude_fields` no longer fails with "integer overflow" when a sample contains a JSON integer larger than 2⁶³−1.
- Control Channel: `inspect ctl sample list`/`show` now report a running sample's in-flight activity (`generating 7:12`, `bash 0:41`, `retrying in 0:45`), and `sample events` renders pending events, so long model calls and retry backoffs no longer read as silent idle.
- Retry: Samples reused from a prior attempt no longer stay resident in memory awaiting a flush, and are written to the new attempt's log (readable by `inspect ctl` and viewers) as soon as the reuse sweep completes.
- Control Channel: Paginating or polling a finished sample's events or messages no longer re-parses the whole sample per request (resolved terminal sources are briefly cached).
- Control Channel: A cancel arriving just after a sample errored with retries remaining now resolves the sample as cancelled, instead of counting it errored without logging it.
- Control Channel: The control server now rejects socket connections from other users (SO_PEERCRED / LOCAL_PEERCRED peer-UID check), as defence-in-depth alongside the socket file permissions.
- Control Channel: `inspect ctl sample events --tail` (including the default first page) now counts events matching the `--type` filter, so default reads show a useful recent window instead of a near-empty page. (meridianlabs-ai/inspect_ai#162)
- Control Channel: Where the CLI already shows a stall — a long-idle running sample in `inspect ctl sample list`, or a busy-skipped process — it now points at `inspect ctl process anomalies` as the escalation.
- Control Channel: `inspect eval` now prints a one-line pointer to `inspect ctl` monitoring at launch, eval/ctl help text cross-links the two surfaces, and `inspect ctl task list` flags errored samples.
- Registry: `@task`, `@solver`, and `@agent` decorators now retain their return annotation on Python 3.14 even when re-wrapped by user decorators, so registry_create() and signature introspection keep working. (#4554)
- Registry: registry_create() can now create `@scorer` and `@tool` objects whose decorated function omits its return annotation (previously this silently failed). (#4554)
- Bugfix: Async APIs (`eval_async`, `recover_eval_log_async`, recoverable-log discovery, and accessing `EvalLog.samples` from their results) no longer raise "read_eval_log cannot be called from a trio async context" under a trio event loop.
- Bugfix: Filestore sample buffer directories are now cleaned up after evals run under a trio event loop (cleanup previously failed with a warning).
- Bugfix: Eval logs containing a `sample_init` event with a null state can now be re-read (the null was previously dropped on write and failed validation on read).
- Added `list_eval_logs_async()`, an async equivalent of `list_eval_logs()` that is safe to call from any async context (including trio); calling `list_eval_logs()` with a `filter` under trio now raises an error directing to it.
- Bugfix: The `google` web search provider now returns results in search rank order rather than page-fetch completion order.
- ACP: The transport now exposes `has_client` and `wait_for_client()`, letting agents check for or wait until a fully bound ACP client is attached.
- Bugfix: `EvalResults.completed_samples` now counts samples that completed without error rather than scored samples, so score-on-error samples no longer inflate it. (#4602)
- Bugfix: Solvers, tasks, scorers, and metrics that declare `**kwargs` now survive replay from logs (e.g. `eval_retry`, `inspect score`), including keyword arguments named `name`. (#4375)
- Bugfix: Registry objects (`@solver`, `@agent`, `@tool`, …) that declare `**kwargs` no longer crash at registration when a keyword argument is named `type`, `o`, or `info`, and approval-policy params named `type`/`name` no longer collide on creation. (#4504)
- Bugfix: Safe JSON serialization now preserves field exclusions when escaping invalid Unicode surrogates.
- Analysis: `frontier()` no longer errors when a model release date group has only missing (NA) headline scores; those rows are now skipped instead of crashing `idxmax()`.
- Models: bounded `count_tokens()` concurrency (adaptive, like `generate()`) so large token-count fan-outs no longer overwhelm the provider connection pool.
- Model: `generate()` now retries the anyio transport-close race (`AttributeError: 'NoneType' object has no attribute 'call_soon'` during response cleanup) instead of failing the sample.
- Inspect View: Improved log parsing performance; added real-payload benchmarks. (#384)
- Inspect View: Fixed timeline discarding a solver span containing a single agent span child when it also contains other displayed events. (#443)
- Inspect View: Timeline now requires a tool-calling loop for utility-agent classification and surfaces the hidden event count. (#425)
- Inspect View: Added connection limit history display to the Stats tab. (#447)
- Inspect View: Fixed viewer to show the Action tab first for annotated browser actions. (#429)
- Inspect View: Downloads of large local log files no longer fail, and the view server stays responsive while reading or listing large local logs.
- MCP: Support the mcp 2.0 package (in addition to mcp 1.x), whose breaking API redesign previously made all `mcp_server_*()` tools fail. (meridianlabs-ai/inspect_ai#170)
- MCP: `mcp_server_http()` no longer ignores its `name` argument (the server was always named after the URL).
- OpenAI: Web search `find`/`find_in_page` actions missing a `url` or `pattern` now degrade to a search action instead of crashing the sample with a validation error. (#4119)
- Performance: Message preparation for providers that extract tool-result media into user messages now scales linearly with conversation length rather than quadratically.
- Smaller downloads: the wheel no longer includes the accidentally-bundled log viewer TypeScript source, and the sdist no longer includes tests, docs, or lockfiles.
- Bugfix: OpenAI: A tool call with an oversized arguments string no longer poisons the conversation, which previously failed every subsequent request with a 400 "string too long" error. (#4682)
- Control Channel: New `inspect ctl model pause|resume` commands pause one model's dispatch (including not-yet-started eval-set tasks) while the rest of the run continues.
- Control Channel: `inspect ctl task list` now suggests only the resume commands for latches actually holding a paused task, instead of always listing all three.
- Control Channel: Added `inspect ctl sample requeue` to re-run one errored/cancelled sample inside the still-running eval.
- Control Channel: Samples resolved via `--action error` now log the error message `Sample errored: interrupted by operator` and report status `error` (previously the raw cancellation message, misreported as `cancelled`).
- Bugfix: `text_editor()` paths containing a null byte now return a tool error to the model instead of crashing the tool. (#4659)
- Bugfix: Anthropic: `count_tokens()` now sends `extra_headers` from the generate config (including any `anthropic-beta` values), matching `generate()`. (#4606)
- Bugfix: Compaction: Fix `CompactionEdit` clearing server-side tool uses at stale message indices when `keep_tool_inputs=False` removes client-side tool messages, which raised `IndexError` or wrote a tool use into an unrelated message. (#4528)
- Bugfix: UTF-8 output truncation now preserves character boundaries and respects configured byte limits instead of inserting replacement characters that can exceed the limit. (#4656)
- Bugfix: Docker sandbox startup no longer times out during a healthcheck's `start_period`, so services with a long startup grace period now start reliably. (#4698)
- Bugfix: Fractional healthcheck durations (e.g. `1.5s`) in Docker compose files now produce the correct startup timeout instead of a silently wrong one. (#4698)
- Dependencies: Require `agent-client-protocol` >= 0.12 (adapts to its renamed multi-select schema types and new catch-all property type).

## 0.3.251 (29 July 2026)

- Hooks: `on_model_retry` now reports the retry cause via `exception_type` and `status_code` on `ModelRetry`, so hooks can distinguish e.g. timeouts from 429s and 5xxs.
- Agent Bridge: Forward Codex `additional_tools` declarations (used by newer OpenAI models to declare tools via input items rather than the top-level `tools` array) through the bridge as real tools, preserving each tool's original schema verbatim. Previously these declarations were dropped, so the model received no tools; reconstructing them was also lossy and broke reserved-schema tools such as codex's `collaboration.*`. (#4556)

## 0.3.250 (28 July 2026)

- Sample Sources: Generate a task's samples dynamically while it runs by passing a `SampleSource` as the task's `dataset` (with `enqueue_sample()` for imperative additions) — the sample-level mirror of `TaskSource`, for RL loops and adaptive evals.
- Eval: Multi-task runs without `task_retry_attempts` now use the same task dispatcher as runs with retries (the separate no-retry dispatcher was removed).
- Control Channel: New `inspect ctl task pause|resume` and `inspect ctl process pause|resume` commands pause a running eval or eval-set (in-flight samples finish; nothing new starts) and resume it in place, with `paused`/`quiesced` reported by `inspect ctl task list`.
- Control Channel: New `inspect ctl sample messages TASK SID [EPOCH]` reads a running (or buffered-but-unlogged) sample's current conversation as a snapshot, with `--tail`/`--all`/`--full`.
- Control Channel: New `inspect ctl process anomalies [PID]` shows a running process's in-flight and anomalous trace actions by reading its trace file directly, so it works against busy, hung, or even exited processes.
- Control Channel: `inspect ctl config` changes are now recorded in each affected eval log (`EvalLog.config_updates`, with author, timestamp, optional `--reason`, and old → new values); `effective_eval_config()`/`effective_generate_config()` fold them over the launch config.
- Control Channel: `inspect ctl sample events --full` now pretty-prints the raw events instead of rendering a mostly-empty summary table.
- Control Channel: The control server now starts under fastapi 0.140.7+, which had silently disabled it by removing an internal helper. (meridianlabs-ai/inspect_ai#163)
- Anthropic: Support for Claude Opus 5 (released 2026-07-24), including model info, computer use, code execution, and disabling thinking via `reasoning_effort="none"`.
- Anthropic: Support enabling model-generated citations for provided `ContentDocument` inputs.
- Google: Added model info for Gemini 3.6 Flash and Gemini 3.5 Flash-Lite (released 2026-07-21).
- OpenAI Compatible: A length-truncated streaming response (e.g. `-M stream=true` hitting `max_tokens`) now degrades gracefully to a `max_tokens` stop reason instead of raising `LengthFinishReasonError` and aborting the eval. (#4552)
- OpenRouter: Reasoning history replayed to Gemini models now contains only readable `<think>` text, rather than HTML-escaped signature JSON and encrypted payloads. (#4320)
- Agent Bridge: Support Anthropic clients that consume responses via `with_raw_response`, which previously failed with `'Message' object has no attribute 'parse'`.
- Agent Bridge: Side model calls (e.g. opencode's session title generation) can no longer replace the agent's real conversation in the tracked agent state. (meridianlabs-ai/inspect_ai#140)
- Agent Bridge: Gemini tool results delivered as `functionResponse` parts in model-role turns are now converted to tool messages instead of dropped (fixes 400 "Requests ending with a model turn are not supported").
- Agent Bridge: Google streaming requests targeting an inspect model now raise the intended streaming-unsupported error instead of being sent to the real Google API.
- Sandbox: `Sandbox.exec` failure errors now include stdout as a fallback when stderr is empty, so commands that report diagnostics on stdout still produce a useful error message.
- Memory tool: Canonicalize `/memories` paths so equivalent spellings map to one file rather than several, and add an `instance` parameter to `memory()` for independent per-instance memory stores.
- Approval: Load policy configuration files from `file://` URIs as well as plain local paths.
- Registry: Add a `validation_predicate` type for Scout extensions.
- Logging: Realtime streaming sample writes now normalize unserializable store values the same way as the standard log write path, instead of raising during serialization. (#4120)
- Tracing: trace-file reads (`inspect trace` commands and `inspect ctl process anomalies`) now skip truncated, corrupt, or unrecognized records — e.g. from a hard-killed process or a newer inspect version — instead of failing entirely.
- Windows: process liveness checks (used by `inspect ctl` discovery and pid targeting) no longer risk sending a console Ctrl+C to the probed process or misreporting live processes as dead.
- Inspect View: Added transcript event navigation — keyboard-driven turn and agent navigation with a focus view for drilling into agent subtrees (#354).
- Inspect View: Added connection limit history display to the Stats tab. (#447)
- Inspect View: Improved log parsing performance; added real-payload benchmarks. (#384)
- Inspect View: Timeline now requires a tool-calling loop for utility-agent classification and surfaces the hidden event count. (#425)
- Inspect View: Fixed timeline discarding a solver span containing a single agent span child when it also contains other displayed events. (#443)
- Inspect View: Fixed viewer to show the Action tab first for annotated browser actions. (#429)
- Inspect View: Fixed sanitization of state diff HTML, added alt text to images, and cleaned up leaked timers and scroll-to-top behavior (#428).
- Bugfix: Resolve file paths and resources passed to the `chain_of_thought` solver. (#4631)
- Bugfix: `is_data_uri()` now recognizes base64 data URIs that carry media-type parameters (e.g. `;charset=utf-8`) or an empty media type (`data:;base64,...`), which were previously misclassified as non-data URIs.
- Bugfix: Crash recovery now preserves full sample metadata in resumed logs and score metrics instead of persisting summary-thinned placeholders.
- Bugfix: `file_dataset()` now recognizes JSON and CSV URLs with query parameters while preserving the complete URL passed to the selected dataset reader.
- Bugfix: Transcript timelines no longer hide workflow `generate()` calls with differing system prompts as utility agents; utility classification now requires a tool-calling agent loop.
- Bugfix: JSON, CSV, and Hugging Face dataset loaders now return an empty dataset when passed `limit=0` instead of returning all samples.
- Bugfix: Parameterized score reducers (e.g. `at_least(2)`, `pass_at(2)`, `pass_k(2)`) now round-trip through the registry instead of raising `LookupError` when restored from a log.
- Bugfix: Fixed a memory leak where the result of any synchronous API call made from a context with no running event loop (e.g. each sample yielded by `read_eval_log_samples()`) was retained in memory forever after the caller released it.
- Bugfix: Cache traceback rendering so repeated identical errors no longer stall the event loop re-formatting the same traceback. (#4316)
- Bugfix: Anthropic requests no longer fail with 400 `container_id is required` when a turn mixes code-execution-backed server tools (e.g. web search with dynamic filtering) with client tool calls.

## 0.3.249 (20 July 2026)

- Model API: New `moonshot` provider for Moonshot AI Kimi models (e.g. `moonshot/kimi-k3`), with built-in model info for Kimi K3 and detection of `kimi-*` model names on hosting providers.
- CloudFlare/Moonshot: Automatically populate empty assistant messages with "(no content)" (these APIs reject replay of assistant messages with empty content).
- CloudFlare/Moonshot: Retry requests that fail with HTTP status 503 (service overloaded) as rate limits, scaling down adaptive concurrency.
- Control Channel: `inspect ctl sample list` no longer recomputes sample summaries on every request, so polling an eval buffering many large samples (e.g. a retry's carried transcripts) can no longer stall the eval process.
- Control Channel: paged event reads served from the realtime sample buffer now load only the message/call pool entries and attachments the page references, instead of the sample's full pools and every attachment body.
- Logging: Building a sample summary no longer serializes large structured metadata values just to exclude them, avoiding stalls when sample metadata embeds large data.
- Agent Bridge: Support OpenAI clients that consume responses via `with_raw_response` (e.g. langchain-openai), which previously failed with `'ChatCompletion' object has no attribute 'parse'`. (#4341)

## 0.3.248 (17 July 2026)

- Logging: Local eval (`.eval`) and JSON (`.json`) log files are now written atomically (temp file + `fsync` + rename), preventing corruption from interrupted writes such as disk-full or process crash. (#2949)
- Checkpointing: In-sandbox restic artifacts moved from the world-listable `/opt/inspect-restic` to root-only `/root/.cache/inspect`, and egress scratch files no longer land in `/tmp`, so agents no longer see evidence of checkpointing.
- Eval: `EvalSample` and `EvalSampleSummary` now record `turn_count` and the sample's token limit (`token_limit`, `token_limit_type`, and metered `token_limit_usage`).
- Analysis: `samples_df` gains default `turn_count` and `token_limit_usage` columns, and `evals_df` configuration columns gain `token_limit_type`.
- CloudFlare (breaking): Provider is now `cloudflare` (was `cf`) and model names are passed verbatim from CloudFlare's catalog (e.g. `cloudflare/@cf/meta/llama-3.1-8b-instruct` or `cloudflare/moonshotai/kimi-k3`).
- CloudFlare: Context window overflow (now signalled via HTTP 413) is again reported as a `model_length` stop reason rather than raising an error.
- Model Info: Update to latest models in TogetherAI model database.
- Model Info: Added Moonshot AI Kimi K3 to the model database (1M token context window).
- Control Channel: `inspect ctl sample list` now shows per-sample turn count and, when a token limit is configured, its computed usage and configured ceiling.
- Control Channel: `inspect ctl task cancel` and `inspect ctl sample cancel` gain an `--action` option (`score`/`error`/`cancel`) selecting how samples are resolved, so a cancelled eval can still complete (replaces `inspect ctl sample cancel --error`).
- Control Channel: `inspect ctl sample errors` now filters errored/retried samples server-side, so triage polls of large evals no longer build and ship the full sample listing.
- Control Channel: `inspect ctl` sample commands given an exact full task id now stop discovery at the process hosting it, skipping busy-retry delays from older sibling processes.
- Control Channel: `inspect ctl config --key NAME LIMIT` retunes any named `concurrency()` limit mid-flight, without the registering code opting in; the config view lists the registered keys.
- Control Channel: `inspect ctl config` can now retune `--timeout`, `--attempt-timeout` and `--max-retries` mid-flight, reaching even generate calls already retrying (pass `clear` to restore launch config).
- Control Channel: `inspect ctl sample list` now caps its listing at the 100 most relevant rows by default (`--limit`/`--all` to adjust, `--status` to filter) and reports a complete status histogram plus a `truncated` flag in its envelope.
- Control Channel: `inspect ctl sample events` now shows the data payload of `transcript().info()` events in its default compact output (previously only the source was shown).
- Control Channel: `inspect ctl sample events` now accepts `--type all` (shell-safe spelling of `--type '*'`) and `--from-start` to read the full backlog from the first event.
- Control Channel: `inspect ctl sample events` gains `--limit N` to cap the events returned per page (combinable with `--from-start`, `--tail`, or a cursor).
- Control Channel: New `--json` flag for `inspect eval`, `inspect eval-set`, and `inspect eval-retry` emits machine-readable launch-handoff and `done` JSON lines on stdout, so agents can use `inspect ctl` immediately after launch instead of sleep-and-retrying.
- Control Channel: New `--detach` flag for `inspect eval`, `inspect eval-set`, and `inspect eval-retry` runs the eval in the background — the command prints the launch record and returns once the control endpoint is bound, leaving the eval running detached from the terminal (monitor with `inspect ctl task list`).
- CLI: `inspect trace anomalies` and `inspect trace http` gain a `--json` flag emitting machine-readable output for agents and shell pipelines; the JSON always includes error/timeout buckets (no `--all` needed).
- CLI: `inspect trace anomalies` no longer errors when `--filter` matches an action's completion record but not its start record.
- CLI: `--debug` attach diagnostics ("Waiting for debugger attach") now print to stderr, keeping stdout clean for machine-readable output such as `--json`.
- Control Channel: `inspect ctl sample show` now reads the sample's summary and error detail in one atomic request, so its output can no longer mix data from different attempts.
- Control Channel: `inspect ctl sample show` now reports a cancelled sample as `cancelled`/`pending` (matching `sample list`) instead of `error` with the cancellation as its error.
- Control Channel: The control server's mutation endpoints (config PATCH, keep/release, log-flush) now reject unknown query parameters with a 400 error before applying anything, instead of silently ignoring them.
- Control Channel: Added `inspect ctl task cancel` and `inspect ctl sample cancel` to cancel a running task or one running sample (idempotent, with `--dry-run`).
- Model API: Fixed `max_retries` to permit N retries (N+1 total attempts); previously it counted total attempts, so e.g. `max_retries=1` never actually retried.
- Performance: Transcript events are now validated through a pydantic discriminator when reading logs (`read_eval_log`, `eval-retry`, `events_df`/`messages_df`), a single keyed lookup instead of trying all 23 `Event` union members in turn; ~6.4x faster per-event validation on large logs, with no change to the log format. (#4445)
- Bedrock: Assistant text and reasoning are now preserved alongside tool calls in the same turn instead of being dropped. (#4457)
- Bugfix: With checkpoints stored on S3, a resumed sample can now itself be resumed — previously a crash after resume lost the checkpoint chain and the next retry restarted the sample from scratch.
- Bugfix: Crash recovery now reconstructs `sample.messages` from the first model role's conversation when a solver runs multiple agents concurrently, instead of returning whichever agent's model call happened to fire last. (#4414)
- Bugfix: Errored samples that were scored (e.g. via `score_on_error`) now contribute their scores to metrics and `scored_samples`, matching what the sample log shows. (#4412)
- Bugfix: Several raised errors (unexpected Anthropic input block, unsupported image data type, missing sample-buffer database) now interpolate the offending value into the message instead of showing the literal placeholder text.
- Bugfix: Native compaction now truncates an oversized tool output before summarizing instead of crashing or silently summarizing an error when it would exceed the model's context window. (#3600)
- Bugfix: React agent compaction now works after a checkpoint resume — the restored conversation is no longer treated as an always-preserved prefix, so compaction shrinks the context again.
- Bugfix: Nested `score_reducer` and `task_source` values in serialized task args now restore as instances rather than their registered factories. (#4374)
- Bugfix: Properly resolve relative sample file paths and file URIs on windows (#4502)
- Viewer: log listing responses include the log dir's canonical URI (`log_dir_uri`) so the viewer can reliably scope its local cache to the directory.
- Inspect View: Reuse one warm async S3 client and connection pool across requests — for both log reads and directory listings — instead of creating one per operation, eliminating the per-request credential/connection cold-start (e.g. `/log-headers` ~3s -> ~0.3s, `/logs` ~1.5s -> ~0.06s).
- Model Roles: `resolve_model_roles` now copies a `Model` passed by object (e.g. via `eval(model_roles=...)`) before stamping its role, so roles supplied through the Python API — not just `--model-role` — get a distinct instance and are not misattributed. (#4464)

## 0.3.247 (16 July 2026)

- Google: The Gemini Developer API endpoint now supports OAuth/ADC authentication (`-M use_adc=true` or `GOOGLE_USE_ADC=true`) with automatic token refresh, for deployments reachable without an API key.
- Google: Unknown (predeployment) model names are now treated as the latest Gemini model for context window (compaction) and capability detection.

## 0.3.246 (10 July 2026)

- Grok: Support for Grok 4.5 (model info database entry; accepts `reasoning_effort` with a documented default of `high`).
- OpenAI: Support for GPT-5.6 (Sol, Terra, and Luna) — model info database entries and codename frontier aliasing now target `gpt-5.6`.
- OpenAI: `reasoning_effort="max"` is now passed through natively for GPT-5.6+ models rather than being clamped to `xhigh`.
- OpenAI: Compatibility with openai >= 2.45.0, which is now the minimum required version (usage conversion now populates the new required `cache_write_tokens` field).
- Model API: New `reasoning_mode` generation option (`--reasoning-mode`) for GPT-5.6 pro mode; requesting "pro" defaults to background processing like the gpt-5-pro model line.
- Checkpointing: `Task(checkpoint=False)` now vetoes checkpointing for that task, overriding an eval-set/CLI enable (previously a no-op).
- Control Channel: Reorganized the `inspect ctl` CLI into resource-noun groups (`ctl task`, `ctl sample`, `ctl config`, `ctl process`); the old flat spellings remain as hidden deprecated aliases, except `ctl sample` which is now the group (use `ctl sample show`).
- Control Channel: `inspect ctl` sample commands now warn and skip an eval that stays busy through the retries instead of failing outright, with stderr caveats (and an honest non-zero exit when no tasks remain visible) wherever the skip could mislead.
- Control Channel: `inspect ctl sample show`/`sample events` payload reads and `process keep`/`release` now retry a busy eval with narrated attempts instead of failing after a single short attempt.
- Control Channel: `inspect ctl config` now errors when the target process runs an inspect version too old to support a requested knob, instead of silently ignoring it.
- Control Channel: Failed `inspect ctl` `--json` invocations now emit a structured `{"error": {kind, exception, message, status}}` envelope on stdout (exit code still non-zero) instead of only stderr prose or a raw traceback; human output is unchanged.
- Control Channel: `max_subprocesses` is now retunable mid-flight via `inspect ctl config --max-subprocesses` and the `PATCH /config` endpoints, alongside the other concurrency knobs.
- Limits: Token limits can now meter a weighted mix of token types via an arithmetic formula in `type`.
- Eval: Task retries no longer fail when the prior attempt errored before writing its log file (e.g. a failed log start on unreachable storage).
- Model Roles: `--model-role` roles that share the same model and config now report their token usage separately in `role_usage` instead of collapsing onto one role. (#4450)

## 0.3.245 (08 July 2026)

- Model API: New `openai-api-completions` provider for the legacy `/v1/completions` endpoint of any OpenAI-compatible server (raw prompts, no chat template); shares its implementation with `vllm-completions`.
- Model API: `openai-api-completions` and `vllm-completions` accept pre-tokenized prompts via `ChatMessage.metadata["prompt_token_ids"]`.
- Anthropic: Neutralize thinking blocks before `count_tokens` so compaction no longer hits 400 errors (thinking blocks "cannot be modified" / "each thinking block must contain thinking") when counting message subsets whose assistant turns contain reasoning blocks.
- Agent Bridge: Sandbox model proxy now returns an HTTP 400 error for malformed requests (missing/empty `model`, missing `messages`/`input`, or a non-object body) instead of crashing the sample. (#4187)
- Agent Bridge: Sandbox model proxy now streams Anthropic `compaction` and `fallback` content blocks (this handling was present only in the in-repo copy and missing from the injected proxy build).
- Agent Bridge: Sandbox model proxy now forwards a failed generation to the proxied agent as a provider-dialect error response (preserving the original HTTP status where available).
- Checkpointing: tasks can register `on_checkpoint`/`on_resume` callbacks; `on_resume` may return a `ResumeReport` surfaced to agents via `checkpointer().restored`.
- Checkpointing: The restic binary download now retries transient network failures and verifies the binary against vendored checksums instead of fetching them at runtime.
- Checkpointing: resume no longer hard-errors when a run contains a duplicate checkpoint span left by a tolerated (non-fatal) capture failure.
- Control Channel: `inspect ctl tasks` now includes model and solver columns.
- Control Channel: Added `inspect ctl limits` to view or retune a running eval's `max_samples` / `max_sandboxes` / `max_connections` concurrency limits mid-flight (with `--dry-run`).
- Docker: Support the `devices` field on compose services (device mappings such as `/dev/kvm`), previously rejected as an unknown field.
- Docker: Warn when a task or sample declares a Dockerfile/compose.yaml sandbox config that gets silently dropped because the effective sandbox type doesn't support Docker Compose configuration.
- OpenAI: Surface OpenAI Responses API response `metadata` as `ModelOutput.metadata`.
- Google: Include thinking tokens in reported `output_tokens` (matching the OpenAI/Anthropic convention where reasoning is a subset of output), so output-metered token limits and cost computations count Gemini thinking tokens.
- Hugging Face: Add an `auto_model_class` model arg to select the `transformers` auto-class used to load the model, so architectures not registered with `AutoModelForCausalLM` (e.g. the Mistral 3 series and other image-text-to-text models) can be loaded with e.g. `AutoModelForImageTextToText`. (#4438)
- Inspect View: Validate Host and browser origins, prevent framing, and require authorization or explicit acknowledgement for non-loopback binds.
- Limits: Token limits can now meter only output tokens via `token_limit(n, type="output")`, `Task`/`eval()` `token_limit=TokenLimit(...)` values, or string forms like `--token-limit output:1m` (with `k`/`m`/`b` magnitude suffixes).
- Performance: make `stable_message_ids()` linear per turn.
- Performance: Reading `.eval` logs now looks up zip members via a cached O(1) name index instead of an O(members) scan per member, removing quadratic (O(members²)) overhead when loading logs with many samples (e.g. `read_eval_log`, `eval-retry`, `samples_df(full=True)`).
- Sandbox: Validate sandbox-service names and request IDs, bind response paths to request filenames, and prevent queue filenames from being interpreted as shell commands.
- Scoring: Fix edge case where `pattern` `match_all=True` could incorrectly return the target value when no matches were present.
- Scoring: `model_graded_qa` / `model_graded_fact` now mark a sample unscored (instead of `INCORRECT`) when the judge's output does not match the grade regex, tagging `unscored_reason="grade_parse_failure"` so judge-parse failures leave the rate and stay visible rather than inflating the `INCORRECT` count.
- Security: Constrain Docker sandbox `read_file()` staging to a generated regular file so container paths cannot copy outside the private host temporary directory.
- vLLM: Keep the connection-pool/adaptive-concurrency scope stable across lazy server startup instead of splitting it on the first generate.
- Bugfix: A failed log write escaping a task (e.g. the `log_start()` header flush when log storage is unreachable) now yields an errored `EvalLog` — re-queued by task retries and `eval_set()` — instead of tearing down the entire run and cancelling sibling tasks.
- Bugfix `--score-on-error` and `--continue-on-fail` (when absent on the command line) silently overwriting a value set in a `@task`, a `--run-config` file, or a prior eval log being retried.
- Bugfix: `mean()` and `bootstrap_stderr()` now return `0.0` for an empty score list instead of `nan` (with numpy empty-slice warnings), matching the empty-input handling of `accuracy()`/`std()`/`stderr()`/`var()`.
- Bugfix: Sample concurrency now honors model-level `max_connections` / `adaptive_connections` settings instead of classifying the adaptive-vs-static path from task-level config alone.
- Bugfix: Stale-signature (`RequestTimeTooSkewed`) retries of S3 log writes now always get their full 5 attempts instead of being cut short by a 60-second wall-clock stop.
- Bugfix: `eval-retry --max-retries 0` now disables retries as documented instead of inheriting the original eval's retry policy.
- Bugfix: Ordinary dicts shaped like `{type, name, params}` are no longer misidentified as encoded registry objects during `registry_kwargs()` round-trip. (#4374)
- Bugfix: Link plain HTTP sandbox ports (e.g. 80, 8080) as `http://` instead of `https://` in the running-samples port-mappings panel.

## 0.3.244 (01 July 2026)

- Anthropic: Various changes related to [Sonnet 5](https://platform.claude.com/docs/en/about-claude/models/whats-new-sonnet-5).
- Bugfix: Elapsed-time displays (e.g. the running-sample clock and timers) no longer render an impossible `:60` seconds when the elapsed time has a fractional second.
- Bugfix: A `react` sub-agent nested inside another `react` (as a tool, handoff, or deepagent task) no longer crashes under checkpointing.

## 0.3.243 (30 June 2026)

- Checkpointing: Run `restic backup` with `--quiet` so its progress output can't overflow the sandbox output cap on long backups.
- Control Channel: Added `inspect ctl flush` (write a running eval's buffered samples to the log now, e.g. to make S3-backed results analyzable without waiting) and `inspect ctl buffer` (view or change the `--log-buffer` / `--log-shared` sample-buffer params of a running eval).
- Control Channel: `inspect ctl tasks` no longer drops eval processes owned by another user, which were previously misreported as dead.
- Eval Logs: Record the installed task package's git commit in `EvalSpec.revision`, resolving the actual distribution (namespace-package aware).
- Bugfix: Elapsed-time displays (e.g. the running-sample clock and timers) no longer render an impossible `:60` seconds when the elapsed time has a fractional second.
- Bugfix: A `react` sub-agent nested inside another `react` (as a tool, handoff, or deepagent task) no longer crashes under checkpointing.

## 0.3.242 (29 June 2026)

- Log: Shared sample buffer files synced to S3 (via `--log-shared`) are now tagged `inspect-ephemeral=true` so they can be targeted by an S3 lifecycle rule.
- Log: Reading sample summaries from an in-progress `.eval` on a remote filesystem (e.g. S3) now fetches the per-sample journal summary files concurrently, reducing load time for logs with many samples.
- Log: Sample event condensing is now linear, not quadratic, in conversation length.
- Eval: Warn when non-empty `task_args` are passed but cannot be applied to any task. (#4194)
- Eval Set: Fix `KeyError` at finalisation when a provider rewrites its own model name mid-run (e.g. vLLM resolving a `base:adapter` LoRA spec to `base`).
- Eval Logs: Add `read_eval_log_samples_by_id()` to concurrently read a specific subset of samples by `(id, epoch)` (#2873).
- Model API: Keep the connection-pool/adaptive-concurrency scope stable when a provider's `api_key` is a short-lived credential.
- HuggingFace: Forward an explicitly supplied API key when loading tokenizers for private or gated models.
- HuggingFace: Fixed model weights being loaded a second time (wasting GPU memory and risking OOM) when recording usage, checking the context window for compaction, or validating cost limits.
- NNterp: Forward an explicitly supplied API key when loading private or gated Hugging Face models and tokenizers.
- OpenAI-compatible providers: Report the source environment variable (e.g. `CLOUDFLARE_API_TOKEN`, `HF_TOKEN`) to API key override hooks rather than the derived `*_API_KEY` name.
- AzureAI: Offer `AZUREAI_API_KEY` values to API key override hooks.
- AzureAI: Honor an explicitly supplied `api_key` instead of replacing it with an environment credential.
- Google: Retry truncated response streams (`ClientPayloadError` wrapping a `PayloadEncodingError`, e.g. a connection reset mid-body) instead of crashing the sample.
- Model Info: Look up custom cost/info registrations under both the user-facing model string and the canonical name, so configured costs aren't dropped for routed providers (e.g. `together`, `hf-inference-providers`, custom routed providers).
- Agent Bridge: Forward the Google `generationConfig` structured-output schema (`responseSchema`/`responseJsonSchema`) instead of dropping it.
- Agent Bridge: Forward Anthropic `output_config.effort` for adaptive thinking.
- Sandbox Tools: Lower the glibc build floor from 2.31 to 2.17 (build against a conda-forge CPython) so injected tools run on older glibc sandboxes including Ubuntu 16.04 and 18.04.
- Control Channel: `inspect ctl tasks` now pins each eval's reported start to its first sample's start instead of letting it drift forward as early samples finish.
- Control Channel: `inspect ctl` reads now use a 15s timeout and retry a busy eval up to 8 times (printing a status on each timeout) before failing with a non-zero exit, instead of silently dropping a momentarily-unresponsive eval from the listing.
- Control Channel: Stop printing a misleading "Control server did not shut down cleanly" warning when an eval is interrupted with Ctrl-C (the cancellation is now re-raised as the expected teardown it is).
- Scoring: Support `model` and `model_roles` overrides for re-scoring (`inspect score --model` / `--model-role`).
- Scoring: Harden default model-graded verdict extraction so words ending in "grade", zero-width formatting marks around the verdict separator, and lowercase verdict letters no longer silently score incorrectly.
- Sandbox: `self_check` now verifies that a large (~1 MiB) command argument round-trips correctly through `exec`.
- Sandbox: Added `override_sandbox_output_limit()` context manager to temporarily raise the exec-output and/or read-file size caps for the current context.
- Inspect View: Require frontend-only headers for mutations and use non-GET routes for log deletion and client messages.
- Inspect View: Improve MathJax Sanitization
- Inspect View: Fix stale running status on nav
- Inspect View: Fix broken commit links for ssh-style GitHub origins
- Inspect View: Cap oversized tool/text output to prevent resize layerization stalls
- Inspect View: Fix event panel nav pills never expanding back from picker mode
- Inspect View: Fix inline MathJax stacking under inherited white-space: pre-wrap
- Inspect View: guard Inspect view mutation requests
- Security: `git_context()` now redacts credentials embedded in the git remote URL (e.g. `https://user:token@host`) before recording `origin`, preventing tokens from leaking into eval logs and downstream consumers.
- Security: Apply the `data` tar filter when extracting sandbox checkpoint egress tarballs on the host, preventing a sandboxed agent from writing files outside the destination repo via crafted `..`/absolute-path/symlink entries.
- Bugfix: Keep torn checkpoint files out of remote egress uploads and manifests so resumed runs can repair and ship reused checkpoint ids.
- Bugfix: Make the no-op trailing-separator strip in `FileSystem.is_writeable()` actually take effect, avoiding a double-separator write-test path for direct callers.
- Bugfix: Header-only reads of `.json` eval logs no longer parse the entire `samples` array, making header reads of large logs dramatically faster (e.g. a 29MB S3 log: ~47s -> ~0.4s).


## 0.3.241 (22 June 2026)

- Task Sources: Drive a running eval from code with `TaskSource`.
- Checkpointing: Added support for periodically saving sample state so long-running evals can resume mid-sample after a crash.
- MCP: Fix in-sandbox stdio MCP servers hanging when the server emits unsolicited notifications (e.g. `notifications/tools/list_changed` from a server that advertises `listChanged`).
- MCP: Make sandbox MCP server shutdown best-effort during `sandbox_client` teardown so a slow or failing `mcp_kill_server` no longer escapes the task group as a masking "Attempted to exit a cancel scope" error.
- MCP: Fix in-sandbox stdio MCP servers hanging on large tool responses.
- MCP: Bound sandbox MCP `call_tool` with `read_timeout_seconds` so a lost response surfaces to the model as a tool timeout error instead of deadlocking the tool call.
- Scoring: Restore sample.timelines into transcript on re-score.
- Scoring: `mean()` now maps `Value` to float via `value_to_float()` like the other built-in metrics.
- Scoring: Fix `mean`/`median`/`pass_at`/`pass_k` epoch reducers applying a custom `value_to_float` twice to dict-valued scores.
- Eval Set: `task_identifier` now excludes runtime-only `GenerateConfig` fields from `model_roles` configs
- Eval Log: `read_eval_log`, `read_eval_log_async`, and `samples_df` now accept `exclude_fields` for more memory-efficient loading of large samples.
- Sandbox: Preserve docker-compatible per-sample sandbox config (e.g. a per-sample `ComposeConfig`) when an eval-level sandbox override (`--sandbox <provider>`) is passed without its own config.
- OpenAI: Skip the `_reasoning_summaries_lock` once the cached value is set, so highly-concurrent `generate()` calls no longer queue through the lock on every call.
- Mistral: Forward `GenerateConfig.extra_headers` on the chat completions API path (previously only the conversation-api path honored it).
- Anthropic: Synthesize a refusal `trigger` when validating fallback blocks from message history, fixing a `ValidationError` with `anthropic>=0.110.0` (which made `trigger` a required field on `BetaFallbackBlock`).
- Limits: Added `turn_limit()` which tracks total generations.
- Control Channel: `inspect ctl tasks` now reports keep-alive status (`on` / `off` / `mixed`) and a new `inspect ctl keep` command (backed by `POST /keep`) latches keep-alive on a running process so it parks after its eval.
- Hooks: Add `on_model_retry` hook, fired before each model retry backoff with the model name, attempt number, and upcoming `wait_time` (useful for surfacing time spent in rate limiting and other retries).
- Inspect View: Improve sample reading performance in viewer by serving `/log-bytes` range requests as plain responses instead of line-iterating a `BytesIO`.
- Inspect View: Fix log-list grid columns snapping back to default widths while data loads
- Inspect View: Fix transcript deep links across timelines, approvals, collapsed regions, and lanes; add event label pills.
- Inspect View:  Improve tool input density
- Log: `read_eval_log`, `read_eval_log_async`, and `samples_df` now accept `exclude_fields` for more memory-efficient loading of large samples.
- Bugfix: Fix direct multi_scorer task usage.
- Bugfix: `subprocess()` no longer deadlocks on timeout/cancel when asyncio's child watcher misses the process exit (observed under heavy `docker compose exec` load); the shielded post-kill `process.wait()` is now bounded.

## 0.3.240 (15 June 2026)

- Anthropic: Support for server-side refusal fallback via the `fallback_models` generate config (Claude 5+ on the first-party Anthropic API).
- Anthropic: `cache_ttl` model arg for specifying the prompt cache TTL ("5m" or "1h").
- Anthropic: Support for web search dynamic filtering on Claude 4.6 and later models.
- Anthropic: Raise a clear error when `reasoning_tokens` is set on Claude 4.7+ or Claude 5 (which removed the `budget_tokens` control); use `reasoning_effort` instead.
- OpenAI: Forward `GenerateConfig.extra_headers` on the chat completions API path (previously only the responses and OpenAI-compatible paths honored it).
- OpenAI: Preserve Responses API `NamespaceToolParam` grouping through agent bridge.
- SageMaker: Fix streaming handler dropping reasoning tokens from thinking models.
- Model API: Record model fallbacks as a typed `ModelOutput.fallback` and roll them up per-sample on `EvalSample.model_fallbacks` (and sample summaries); expose a `fallbacks` count column in `samples_df()`.
- Agent Bridge: Preserve `NamespaceToolParam` grouping through to the OpenAI Responses API.
- Adaptive Connections: Raise the default minimum from 4 to 10.
- Control Channel: `inspect eval` / `inspect eval-set` now bind a per-process control server (AF_UNIX, default on) exposing a read surface for the live run. New `inspect ctl` commands let another process (CLI, scripts, agents) observe a running eval / eval-set.
- Transcript: Reuse a persistent per-thread SQLite connection in the realtime sample buffer database.
- Logging: Complete samples by logging the resident in-memory events directly rather than reading every event back out of the realtime buffer database.
- Logging: Re-enable realtime logging and score display for large runs (≥1000 samples) — the buffer-database and sample-completion improvements make them inexpensive enough to leave on.
- Tools: `internal_tool_type()` helper and `INTERNAL_TOOL_TYPE` options key marking server-side tools.
- Agent Bridge: Preserve `source="operator"` provenance on operator-injected messages.
- Task Display: Update log/plain progress after errors.
- Eval Logs: Support for writing to Hugging Face Storage Buckets.
- Inspect View: Pending sample buffers now store per-sample segment cursors to avoid repeatedly streaming co-batched segments after a sample reaches its own cursor. In-progress buffers written by this version may not be readable by older Inspect versions until the eval finishes and the ephemeral buffer is removed.
- Sandbox tools: Inject tool support as a PyInstaller `--onedir` bundle instead of a single StaticX executable.
- Sandbox: `self_check` now verifies that non-ASCII (UTF-8) command output round-trips correctly on `exec` stdout/stderr.
- S3: Retry when requests have stale signatures.
- Inspect View: Display model fallbacks (samples grid column, `has_fallbacks`/`fallbacks` filter variables, sample header, transcript fallback marker and model-event badge).
- Inspect View: Fix occasional intermittent hang while attempting to navigate to sample
- Inspect View: Improve server side tool rendering transcripts and messages
- Inspect View: Fix stuck completed streaming samples
- Bugfix: Fix sample summary thinning mutating shared `ChatMessage` objects.
- Bugfix: Fix a rare `OperationalError: unable to open database file` when concurrent evals share a log directory.

## 0.3.239 (09 June 2026)

- Anthropic: Explicitly classify Claude 5 (Fable/Mythos) models instead of relying on "latest"

## 0.3.238 (08 June 2026)

- Transcript: Continue using the realtime sample buffer database when WAL journal mode cannot be enabled.
- ACP: Render tool calls for agent-bridge agents (e.g. `claude_code`, `codex_cli`). 
- ACP: Substitute `{{param}}` placeholders in tool-call views.
- ACP: Keep the optimistic `user · queued` chip visible when agents are idle mid-turn.
- Limits: Fix a spurious, mislabeled `working` limit event recorded alongside the real one when a message/token/cost limit is hit inside a sandboxed agent bridge (e.g. `claude_code`).
- Inspect View: Improve model event rendering - add INFO tab (usage + stop reason) and a Stop Reason display
- Inspect View: Fix: stop VirtualList from fighting deep-link scroll in WebKit
- Inspect View: Fix: collapse the timeline by default when only main + scoring lanes exist
- Inspect View: Fix: make collapse-all include model events (symmetry with expand-all)
- Inspect View: Improved sample message/transcript placeholders + steady streaming
- Inspect View: Color tool calls in model-event views like the messages tab
- Inspect View: Improve log list responsiveness during bulk sync

## 0.3.237 (07 June 2026)

- Model API: `ChatCompletionChoice.stop_details` (`StopDetails`/`StopCategory`) surfaces a model's refusal/safety category and explanation when available.
- Transcript: `transcript().events` now resolves content attachments (large text, images) instead of returning bare `attachment://` references when reads are served from the bounded-history provider.
- Transcript: Use WAL journal mode for the realtime sample buffer database so concurrent reads and writes no longer raise `OperationalError: database is locked`.
- Remove ACP patch for connection initialization order issue (resolved in ACP 0.10.1).

## 0.3.236 (06 June 2026)

- Model API: Add `ModelInfo.family` and `ModelAPI.model_family()`. Provider capability and request-shape checks now consult a registered `ModelInfo.family` before falling back to model-name matching, while preserving the configured model name for provider requests.
- Together: Support the `stream` model arg (e.g. `-M stream=true`) to stream completions. A length-truncated streaming response (with structured output or tools) now degrades gracefully to `stop_reason="max_tokens"` instead of raising.
- Groq: Map tool_choice="any" to "required" for forced tool calls.
- Bedrock: Support `response_schema` (structured output) for Claude models via `output_config.format`.
- Deep Agent: Subagent `submit()` calls are retained in the subagent transcript (previously stripped) and rendered as markdown, so a submit is distinguishable from a normal assistant message. The parent's result is unchanged.
- Sandbox: Allow `sandbox_service()` instances running as different users in the same sandbox to share `/var/tmp/sandbox-services`.
- Sandbox: Read `sandbox_service()` request payloads with a higher output limit (150 MiB) than the default exec output cap.
- Agent Bridge: By default the bridge no longer forwards client generation-tuning parameters (e.g. `max_tokens`, `temperature`, reasoning effort/tokens) to the resolved Inspect model, leaving these parameters entirely determined by the evaluation config. Pass `forward_generation_config=True` to `agent_bridge()`/`sandbox_agent_bridge()` to restore previous behavior.
- Agent Intervention: Support connecting to all samples (disabling interruption and user messages if the agent doesn't explicitly support ACP).
- Docker Compose: accept `platform`, `extra_hosts`, `cap_add`, `cap_drop`, `security_opt`, and `tmpfs` in ComposeService.
- Docker Sandbox: `SandboxTimeoutError` now carries `truncated_output` with the partial command output captured before a timeout (surfaced to tool callers), instead of discarding it.
- Transcript: Bound resident memory for long-running samples by evicting older events to a history provider (opt-in via the `INSPECT_TRANSCRIPT_BOUNDED` environment variable). `transcript().events` remains a full, compatible view; use `transcript().history` for memory-aware access.
- Inspect View: New `ViewerConfig` (passed via `Task(viewer=...)`) lets eval authors customize how a task's sample list, score panel, and scanner results render in the log viewer — including sample-list columns, default sort, score labels, and color scales. See [Custom Views](https://inspect.aisi.org.uk/task-views.html).
- Transcript: Revert disabling of buffer history database when running tests.
- Inspect View: Dark mode, event and message color support.
- Inspect View: Migrated the sample transcript to a virtualized list for smoother rendering of long transcripts.
- Inspect View: Collapse same-name nested solver/agent spans in transcripts.
- Inspect View: Fix truncation of long transcript outlines when scrolling.
- Inspect View: Switch to dev dependencies for scout and inspect apps.
- Inspect View: Fixes to live sample following behavior.
- Inspect View: Properly clear log/sample before paint when viewing log (#284).
- Inspect View: don't render primitive solvers as sub-agents (#287).
- Bugfix: Inspect View sample-list columns now expand to fill the available width.
- Bugfix: Avoid emitting empty assistant output messages when converting Chat Completions tool-call with reasoning into Responses API input items.
- Bugfix: Preserve OpenAI Responses API encrypted reasoning through agent bridge round-trips and replay reasoning input items with empty `content` to avoid server validation errors.
- Bugfix: Agent bridge checks for google.genai more defensively (ensure that module not found is raised).

## 0.3.235 (03 June 2026)

- OpenAI: Don't filter `tool_search` tool in agent bridge for providers derived from OpenAIAPI.
- Model Info: Defer to explicit calls to `set_model_info()` when computing input tokens for unknown models.

## 0.3.234 (02 June 2026)

- OpenAI: Map Inspect `todo_write` tool to native OpenAI/Codex `update_plan` tool.
- OpenAI: Support [OpenAI models on AWS Bedrock](https://inspect.aisi.org.uk/providers.html#openai-on-aws-bedrock) via the `openai/bedrock/<model>` qualifier.
- Bugfix: Fix crash when running `bash_session` with realtime logging enabled (the default), caused by a non-serializable sandbox object being written to the sample store. The sandbox is now re-resolved per call rather than cached in the store.

## 0.3.233 (01 June 2026)

- Anthropic: Render mid-conversation system messages as `<system-reminder>` user turns for pre-4.8 models.
- Anthropic: Accept inline `role: "system"` messages from bridged Anthropic-API clients.
- Model API: Propagate task-level `GenerateConfig.cache` to all models.
- Docker Compose: accept `memswap_limit` in ComposeService.

## 0.3.232 (31 May 2026)

- OpenAI: Support `tool_search` tool type from native scaffolds (e.g. Codex CLI).
- Inspect View: Improvements to Codex CLI agent rendering.
- Bugfix: Don't show Interrupt button in task display unless agent is interruptible.

## 0.3.231 (30 May 2026)

- OpenAI: Drop `tool_search` tool types from native scaffolds (e.g. Codex CLI).

## 0.3.230 (30 May 2026)

- Deep Agent: Support for running subagents in the background.
- Deep Agent: `agent` dispatch tool now ships with a tool-call viewer.
- Deep Agent: Dispatch tool renamed from `task` to `agent`.
- Parallel tools: Strengthened agent prompts to encourage independent tool calls in parallel.
- Bash tool: Add `background` option to prompt the model to use `nohup` for long-running commands.
- OpenAI: Support OPENAI_SAFETY_IDENTIFIER environment variable.
- OpenRouter: Always replay `reasoning_content` in addition to `reasoning_details` for Deepseek v4.
- Scoring: Set `Score.answer` on model_graded parse failure.
- Task Display: Add column to indicate the agent/solver for each task.
- Transcript: Various improvements to transcript event subscriber delivery.
- Transcript: Complete samples from buffer history database rather than in-memory list.
- Scoring: Flush the output recorder after each `--stream N` batch of scored samples.
- Inspect View: Add UI for editing log tags and metadata.
- Bugfix: Show View Log button on top right of sample display.
- Bugfix: Don't mutate plan when calling `resolve_plan()`.
- Bugfix: Align CLI --display and --effort type annotations with their choices.
- Bugfix: Don't enter prompt mode when a sample is globally cancelled.
- Bugfix: `write_eval_log(..., header_only=True)` now preserves on-disk samples for JSON logs and remote `.eval` logs.
- Bugfix: Consistent derivation of `agent_name` for samples (always consult plan).
- Bugfix: An agent's display name (`agent_with(name=...)`) no longer overrides its registry identity.

## 0.3.229 (28 May 2026)

- Anthropic: Update model database / feature enablement for [Opus 4.8](https://www.anthropic.com/news/claude-opus-4-8).
- Anthropic: Support [mid-conversation](https://platform.claude.com/docs/en/build-with-claude/mid-conversation-system-messages) system messages for Opus 4.8.
- Anthropic: Support [cache diagnostics](https://inspect.aisi.org.uk/providers.html#anthropic-cache-diagnostics) mode (beta header `cache-diagnosis-2026-04-07`).
- Agent Intervention: Add `is_live` property to agent channel for detecting whether channel is in use.

## 0.3.228 (27 May 2026)

- Anthropic: Improved merging of beta headers.

## 0.3.227 (26 May 2026)

- [`ask_user()`](https://inspect.aisi.org.uk/tools-standard.html#ask-user) tool: model can solicit a structured answer from the operator.
- [`notify_user()`](https://inspect.aisi.org.uk/tools-standard.html#notify-user) tool: model can send status notifications to the operator.
- [Notifications](https://inspect.aisi.org.uk/intervention.html#notifications) via [Apprise](https://appriseit.com) (Slack, desktop, SMS, email, webhook, ~90 services).
- [`request_input()`](https://inspect.aisi.org.uk/intervention.html) public API: programmatic structured prompts from solvers, agents, or tools, using the same dispatch surfaces as `ask_user()`.
- Text Editor Tool: Cap undo history to 10 and no longer consider failures in undo history file operations fatal.
- Reasoning: Correctly parse nested `<think>` blocks without exposing inner reasoning text as visible model output.

## 0.3.226 (25 May 2026)

- OpenAI: Backfill required 'query' field when service only provides 'queries'.
- Agent Bridge: Add `model_event_sink` option for bridge to control order of model event emission (used to nest model events properly in agent spans).

## 0.3.225 (23 May 2026)

- [Agent Intervention](https://inspect.aisi.org.uk/intervention.html) which provides the ability observe a running agent, interrupt it, and redirect it with follow-up messages.
- Parallel [tool execution](https://inspect.aisi.org.uk/tools-custom.html#sec-parallel-execution) executes tool calls in parallel when their tool declares `@tool(parallel=True)`. Builtin tools that are atomic per call (e.g. `bash`, `python`, `memory`, `read_file`, `web_search`) are now registered with `parallel=True`.
- Reasoning: `--reasoning-effort` now works uniformly across Claude 3.7–4.5 and Gemini 2.5. Inspect automatically bridges effort to a `budget_tokens` / `thinking_budget` value using a fixed table (minimal=2048, low=4096, medium=10000, high=16000, xhigh/max=32000). Previously these models silently ignored `reasoning_effort`.
- Reasoning: Clamp extended effort values (`minimal` / `xhigh` / `max`) to the `low` / `medium` / `high` tier accepted by upstream APIs for Groq, Ollama, and SageMaker.
- Reasoning: OpenRouter — clamp `max` effort to `xhigh` before forwarding (OpenRouter does not accept `max`).
- OpenAI: Apply the `max` → `xhigh` mapping for `reasoning_effort`.
- Google: Enable support for "medium" thinking level for Gemini 3 Pro models.
- Google: Retry transport-level aiohttp errors and SDK transport timeouts in `should_retry()` so the model-layer tenacity loop can retry network failures that escape the SDK's one-shot inline retry.
- vLLM: Support HF @revision and other extended characters in LoRA adapter names.
- Model API: Create separate connection limit pools per model (improving concurrency under adaptive connections).
- Eval Set: Re-condense carried-forward samples on retry.
- Scoring: Use scorers_info instead of scorers for functions that recompute metrics.
- Scanning: Compatibility with Inspect Scout 0.4.37.
- Async: `run_coroutine()` (and the sync log/analysis helpers built on it) now honour `INSPECT_ASYNC_BACKEND=trio` when called with no running event loop, rather than always using asyncio.
- Bugfix: Resolve message/call pool references in DB-buffer recovery.

## 0.3.224 (20 May 2026)

- AsyncFilesystem: Add `iter_files()` and `iter_dirs()` methods.
- Scoring: Add `pass_k` reducer for computing the probability that all `k` epoch attempts succeed (τ-bench reliability metric).
- Model Roles: Preserve overrides of config when calling `get_model()` with `role`.
- OpenAI: Set `redacted=False` when reasoning content, summary, and encrypted exists.
- OpenAI Compatible: Add support for `responses_phase` parameter.
- Anthropic: Convert mid-stream content_filter APIStatusError to refusal.
- Google: Add a default 1 hour SDK transport timeout for GenAI requests.
- OpenRouter: Strip reasoning_details replay for Gemini models (they currently cause a runtime error due to OpenRouter not handling the `id` properly).
- Agent Bridge: Preserve wrapped OpenAI reasoning payloads.
- Docker: Retry docker compose commands on BrokenResourceError.
- Inspect View: Replaced the aiohttp server with a FastAPI server. `fastapi` and `uvicorn` are now required dependencies.

## 0.3.223 (18 May 2026)

- Config: Add `inspect log export-config` command to export a run config from an existing log file.
- Anthropic: Skip thinking blocks when placing lookback cache_control.
- AsyncFilesystem: Add `get_file()` and `exists()` methods.
- Inspect View: Fix regression where switching task tabs would reload log, causing latency.

## 0.3.222 (16 May 2026)

- Scanners: Declare Scanner import in a way that's compatible with pyright type checking.

## 0.3.221 (16 May 2026)

- OpenAI: Add GPT 5.5 as computer use model and exclude 'chat' and 'instant' models from computer use.
- OpenAI Compatible: Parse OpenRouter-style `reasoning_details` in OpenAI-compatible responses.
- Anthropic: Capture `extra_body` fields from `Message` response.
- OpenRouter: Enable Anthropic prompt caching by default for `openrouter/anthropic/*` models.
- VLLM: Preserve dotted vLLM server arg keys.
- Bedrock: Drop unsupported sampling params for Claude 4.7+.
- Bedrock: Route `top_k` correctly for Nova models.
- SageMaker: Add `prompt_logprobs` support in chat mode via `GenerateConfig`, parse prompt logprobs from completion mode responses, enabling `perplexity()` and `target_perplexity()` scorers end-to-end.
- Model API: `--adaptive-connections` is now enabled by default (defaults to 100 per model connection).
- Model API: Cache lookup of openai and anthropic packages at sample initialization.
- Model API: Remove semaphore around calls to `count_tokens()` (they are already retried and gated by `max_samples`).
- Model Info: Cache model info database lookup results so that failed lookups don't repeat fuzzy model name search.
- Limits: Added `suspend_token_limit()` context manager for suspending token tracking and limit enforcement within a scope.
- Datasets: `hf_dataset` retries transient Hugging Face errors (rate limits, timeouts, Hub-unreachable cache misses) up to 3 times (5 in CI) with exponential backoff. Pass `retry=False` to disable.
- Datasets: Reject sample ids that collide under `str()` coercion.
- Datasets: Treat NaN from HuggingFace dataset as `None` is treated (converted to `""`).
- Datasets: Use HuggingFace revision in cache key for downloaded datasets.
- Datasets: Propagate `hf_dataset(..., shuffle=True)` to `EvalDataset.shuffled`.
- Tool Calling: Raise a `ToolError` if there is a null byte in command input.
- Scoring: Store and aggregate results for cancelled eval runs.
- Scoring: `match(numeric=True)` no longer matches digit-substrings (e.g. target `5` against `25`); now correctly handles negative, decimal, and scientific-notation targets, and recognises unicode-formatted numbers (unicode minus, vulgar fractions like `½`, Chinese numerals, fullwidth digits) in both targets and model output.
- Scoring: `match(numeric=True, location="exact")` is now strict — values like `"5 some text"` no longer match target `"5"`.
- Analysis: Use score reducer in `evals_df()` column name when there are multiple reducers.
- Hooks: Cache list of registered hooks (invalidate cache on `registry_add()`).
- Config: Add `--run-config` option to `inspect eval` for single-file run configuration.
- Eval Set: Run [Inspect Scout](https://meridianlabs-ai.github.io/inspect_scout/) scanners over each task's logs as part of `eval_set` (CLI `--scanner` / `ScannerConfig`). Scans incrementally as logs land, reuses prior results across resumes, and renders progress alongside the existing eval view.
- Eval Set: Fail fast with "No inspect tasks were found at the specified paths." when a task spec resolves to nothing (e.g. uninstalled package); previously crashed with `IndexError` inside `resolve_tasks` after passing an empty task list to `eval`.
- Eval Set: Add `score_display` argument to `eval_set()` function.
- Eval Log: Preflight ETag check on S3 conditional write (required for S3 backends that don't implement conditional writes).
- Eval Log: Make `log_file_info()` robust to non-standard filenames; added `log_file_info_async()` / `log_files_from_ls_async()` so view-server header reads don't block the event loop.
- Imports: Delay importing heavier dependencies (e.g. s3fs, boto3, numpy, rich.markdown) for faster imports of `inspect_ai` module.
- Logging: `INSPECT_PY_LOGGER_FORMAT` env var (`rich`/`plain`/`json`) for non-TTY-friendly single-line console logs.
- Docker Compose: accept depends_on / pull_policy / privileged / shm_size / ulimits in ComposeService.
- Task Display: Honor terminal `COLUMNS` and `LINES` for dumb terminals.
- Validation: Reject unknown `GenerateConfig` fields with an error.
- Memory: Log condensing no longer retains unchanged JSON copies in long evals.
- Memory: Don't retain message lists in buffer DB (memory leak on long agentic samples).
- Memory: Collapse user messages at compaction time to avoid carrying extra messages.
- Memory: Stop retaining copied tool schemas in model events.
- Inspect View: Pending samples fetch directly from S3 with chunked loading
- Inspect View: Score color scales applied to sample-header chips
- Inspect View: Outline close icon aligned; rootHeader made sticky
- Inspect View: Fixed model retry event rendering
- Inspect View: Fixed message ordering in running-sample Messages tab with cross-poll caching
- Bugfix: Ensure that models don't share GenerateConfig instance via default get_model argument.
- Bugfix: Don't raise on tool params with `None` as default (e.g.`x: dict = None`).
- Bugfix: Fallback error message for when `OSError` does not include `.strerror` and `.filename`
- Bugfix: More gracefully handle tool results with mixed `[Content, str]`.
- Bugfix: Accept `""` as an `answer` for `basic_agent().
- Bugfix: Narrowly replace `{submit}` in `react()` agent prompt templates (rather than using `.format`).
- Bugfix: Correctly handle `pd.NA` when converting scores to float in analysis df functions.
- Bugfix: Include model role usage data in eval samples summaries.
- Bugfix: Prevent duplicate entries in `summaries.json` when re-scoring or converting logs.
- Bugfix: `fail_on_error` fractional threshold now uses the sliced sample count multiplied by `epochs` (matching the end-of-run check)
- Bugfix: `eval_retry` preserves `SampleScore.scorer` attribution on restored samples (was `None` instead of the scorer name).
- Bugfix: `time_limit()` no longer masks exceptions raised after the deadline (e.g. from `finally` blocks) with `LimitExceededError`; the original exception now propagates.
- Bugfix: Multiple-choice answer parsing — `multiple_choice()`/`answer()`/`choice()` now accept lowercase letters, prefer the last `ANSWER:` occurrence (matching the CoT "last line" instruction), parse `"A, B and C"` lists, and handle multi-answer targets with separators (`Target("A,B")`).
- Bugfix: Shared log buffer sync is scheduled onto a single daemon worker thread (prevent deadlock when logging occurs during sync).
- Bugfix: `max_score` reducer's dict/list paths now NaN-filter per key/index, making results order-independent (NaN previously kept whichever element came first).
- Bugfix: `pass_at(k)` now returns the unscored NaN sentinel when fewer than `k` epochs were scored (previously inflated to 1.0).
- Bugfix: `create_reducers` no longer rewrites custom reducer names ending in `_<digits>` (e.g. `"top_5"`) into the built-in `_k` shorthand.
- Bugfix: `multi_scorer` returns `Score.unscored()` when every sub-scorer declines to score (previously crashed with `IndexError`).
- Bugfix: `at_least` / `pass_at` reducer names now correctly include the `_k` suffix on the returned reducer (previously leaked onto the module-global factory).
- Bugfix: `model_graded_qa()` / `model_graded_fact()` — default grade pattern now extracts the *last* `GRADE: $LETTER` in grader output.
- Bugfix: `f1()` / `exact()` — targets with leading whitespace are no longer silently skipped.
- Bugfix: `math()` — brace-delimited set answers like `{1, 2}` are now compared as multisets.
- Bugfix: `math()` — model outputs containing `\boxed{inf}` / `Infinity` / `-inf` no longer crash the scorer with `OverflowError`.
- Bugfix: `grouped()` — raise instead of silently overwriting a per-group metric when a group name collides with `all_label`.
- Bugfix: `stderr(cluster=...)` — return 0 with a single cluster (was `NaN`/`inf` from divide-by-zero).
- Bugfix: `value_to_float()` — reject `"nan"`/`"inf"` string values so a single non-finite Score doesn't poison `accuracy()` and friends.
- Bugfix: `inspect log recover` — preserve `sample.uuid` for crashed in-progress samples (initial buffer summary now carries `state.uuid`; recovery synthesizes a fallback uuid for legacy buffer rows).

## 0.3.220 (08 May 2026)

- Anthropic: Skip the top-level `cache_control` auto-caching field on Bedrock and Vertex where they are not supported.
- Grok: Forward `tool_call_id` in tool responses (parallel tool calling).
- Grok: Support `reasoning_effort` for Grok 4 models.
- Scoring: Don't retry samples interrupted by operator during scoring.
- MCP: Raise `ToolError` when timeout error occurs in MCP tool call.
- Eval Set: Fix retry log filename colliding with the failed log when both calls land in the same wall-clock second, which previously caused successful samples to be re-run instead of reused from the prior log.
- Eval Logs: Disable boto3 1.36+ default integrity checksums on S3 log writes to avoid intermittent `IncompleteBody` errors during multipart uploads under concurrent flushes.
- Bugfix: Fix bridged-tool result serialization to handle `list[ContentText]`.

## 0.3.219 (06 May 2026)

- Inspect View: Fix extraneous console errors
- Inspect View: In Folder and Task List, fix cmd+click/middle-click to open log in a background tab.
- Inspect View: Task samples - preserve sort and other state in VS Code.

## 0.3.218 (06 May 2026)

- Google: Support Gemini 3+ native web search and code execution alongside function tools.
- HuggingFace: Add `trust_remote_code` model argument (defaults to `False`).
- VLLM: New `vllm-completions` model provider that uses completions rather than chat endpoint.
- OpenRouter: Coalesce adjacent system messages before request.
- Bedrock: Preserve maxTokens when reasoning effort is less than "high".
- Eval Set: `retry_immediate` now defaults to True. Pass `retry_immediate=False` (or `--no-retry-immediate`) to restore the previous batch-retry behavior.
- Eval Set: `max_tasks` now defaults to the greater of 10 and the number of models being evaluated (was previously 4).
- Eval Set: Roll forward `model_usage` and `role_usage` from previous log when performing retries (matches existing `eval-retry` behavior).
- Compaction: Account for redacted-reasoning input cost on providers that exclude it from `usage.input_tokens` (currently OpenAI Responses with `store=false` + `include=["reasoning.encrypted_content"]`).
- Bugfix: Fix `ToolEvent.message_id` to reference the correct `ChatMessageTool` when multiple tool calls occur in one assistant turn.

## 0.3.217 (03 May 2026)

- Add [adaptive connections](https://inspect.aisi.org.uk/models-concurrency.html#adaptive-connections) option to automatically tune model API concurrency between configurable bounds based on rate-limit feedback.
- Add [score on error](https://inspect.aisi.org.uk/handling-errors.html#scoring-errored-samples) option to score samples that error rather than failing the task (errors are still counted toward the `fail_on_error` threshold).
- Add `media_resolver()` context manager for scoped URI resolution for media reading (images, audio, etc.).
- Add `download()` and `gdrive_download()` helpers for fetching external files with SHA256 verification, caching, and transient-error retry. `gdrive_download()` requires the optional `gdown` dependency, installed via `pip install inspect_ai[gdown]`.
- Compaction: Lock Compact handler against concurrent AgentBridge calls.
- Compaction: On `stop_reason='model_length'` in `react()` agent, force-compact before falling through to the overflow filter.
- Analysis: Fix wrong `working_time` path in `SampleSummary` columns.
- Add `scorer` and `scorer_args` to ScoreEvent

## 0.3.216 (01 May 2026)

- OpenRouter: Escape signature attribute in <think> tag round-trip.
- Logging: Add sample id, epoch, and task name to log records.
- Docker: Skip `docker pull` for service images already present in the local Docker daemon.
- Inspect View: Add score comparator with NaN filtering and regex-escaped property matching (#167)
- Inspect View: Improve grid sorting with NaN values and fix sample column sizing (#166)
- Inspect View: Make live-streaming message/call pool processing idempotent by entry id to prevent duplicated messages in API request views (#168)
- Model database: Fix incorrect `input_tokens` for `gpt-5.4`, `gpt-5.4-pro`, `gpt-5.5`, `gpt-5.5-pro` (was 778000, now 922000 = 1,050,000 context − 128,000 output).

## 0.3.215 (30 April 2026)

- Handle split UTF-16 "lone surrogate" in log message condensation.
- Inspect View: Collapse the LogView title bar on scroll
- Inspect View: Add additional column support when viewing task samples.
- Inspect View: Add sample uuid column id and filtering.
- Inspect View: Fix issue causing column sizing and re-ordering to snap back to initial state.
- Inspect View: Fix copy command including large binary payloads.

## 0.3.214 (29 April 2026)

- Scoring: Allow NaN-at-root unscored sentinel for dict- and list-valued scorers.
- Scoring: Add `Score.unscored()` for samples a scorer cannot produce a value for.
- Deepagent: Use `CompactionAuto` by default as the compaction strategy.
- Compaction: Make `CompactionAuto` stateless — native compaction is attempted on every trigger rather than remembering fallback state.
- OpenAI: Add `responses_phase` model arg to opt in to synthesizing missing Responses API assistant message `phase` labels while continuing to preserve OpenAI-returned phase metadata by default.
- Agent bridge: Handle OpenAI API's new NamespaceToolParam type.
- Tool views: Catch and log warning for errors in tool view rendering.
- Eval Logs: Handle multi-frame zstd in async ZIP read paths.
- HTTP retries: Only log warning if retry wait will be > 20 minutes (previously was 1 minute).
- Sandbox tools: `user` parameter on `bash_session`, `text_editor`, and `exec_remote` now correctly applied server-side; CLI binary and server socket are no longer accessible to the sandbox's default user.
- Display: Add a "Flow" tab to the full (textual) display, populated by Inspect Flow via an internal `set_flow_content()` integration point.
- Inspect View: Fix live transcript streaming so model inputs and calls resolve to the correct messages across buffer segments.
- Bugfix: Correct delivery of trailing-edge calls from `throttle()` decorator.

## 0.3.213 (27 April 2026)

- Agents: Add `deepagent()` — a batteries-included agent with subagent delegation, persistent memory, structured planning, and an opinionated system prompt. Includes built-in `research()`, `plan()`, and `general()` subagent factories, a `task` multiplexer tool for delegation, and support for both isolated and forked (prompt-cache-preserving) dispatch modes.
- Tools: Add `todo_write()` planning tool for structured task tracking.
- Tools: Add `read_file()`, `list_files()`, and `grep()` read-only sandbox tools for agents that need filesystem access without write capabilities.
- Tools: Add `readonly` parameter to `memory()` tool for read-only access to shared memory.
- Skills: Add `instance` parameter to `skill()` for independent per-subagent skill stores. Skill names are now validated for uniqueness in `skill()`, `install_skills()`, and across `deepagent()` parent/subagent scopes.
- Computer Use: Map `PRTSCR` (OpenAI vocab) to xdotool `Print` keysym so key combos like `ALT+PRTSCR` work correctly.
- Inspect View: Display approvals within tool calls and filter auto-approvals from the display.
- Inspect View: Improve formatting of rejected and long approval messages.
- Inspect View: Fix phantom "more" toggles on expandable panels by measuring overflow against the correct font size.
- Inspect View: Keep the expandable panel toggle on screen when content exceeds the viewport height.
- Inspect View: Remove duplicated borders and corners on root elements of the transcript.
- Inspect View: Default to showing branches expanded in the timeline.
- Inspect View: Fix outline, citation, and swimlane navigation to reliably scroll to the targeted event.
- Inspect View: Add branch-aware citation deep-linking and land target messages just below the sticky bar.
- Inspect View: Detect additional todo/task tool names for inspect-deepagent.
- Inspect View: Persist task list filter and sort independently per scope to prevent state leaking between Tasks and Folders.
- Inspect View: Add Tokens and Duration columns to the samples list.
- Inspect View: Fix timeline error markers that flagged every model and tool event.
- Inspect View: Add a fade-out affordance at the bottom of truncated content in expandable panels.
- Inspect View: Collapse system, user, assistant, and tool chat messages by default with per-role line caps.
- Inspect View: Improve sample appearance at narrow widths.
- Inspect View: Improve reliability of viewing running samples.

## 0.3.212 (24 April 2026)

- Google: Honor the `press_enter` default on Gemini's `type_text_at` action so typed text commits with Enter as the spec specifies.
- vLLM: Support `use_chat_template=false` for base model evaluation (complements existing HF provider support).
- Log recovery: Stream segment-at-a-time to bound memory on large evals.
- Scoring: Neutralize structural delimiters in model graded scorer inputs.
- Scoring: Add `perplexity()` and `target_perplexity()` scorers with `perplexity_per_token` and `perplexity_per_seq` metrics for evaluating model prediction quality via prompt log probabilities.
- Model API: Add `prompt_logprobs` to `GenerateConfig` and the `--prompt-logprobs` CLI flag for requesting prompt token log probabilities (vLLM).
- MCP: Forward MCP stdio server stderr to logging instead of the tty.
- Tool calls: Record a `ToolEvent` when an approver rejects or terminates a call so the attempt is visible in the transcript.
- Inspect View: Improve wrapping behavior in message and events.
- Inspect View: Fix issues positioning chat messages within model events.
- Inspect View: Improve tool call error rendering.
- Inspect View: Improve model event tool configuration rendering.
- Bugfix: Ensure that model role defaulting doesn't affect other configured roles.

## 0.3.211 (23 April 2026)

- OpenAI: Gracefully catch when response.tools is null and normalize it to []
- Model API: Log the first 5 API calls per-model by default.
- Avoid deep copy of messages when applying custom tool model input handler.
- Inspect View: Metadata with more than 5 children will be collapsed by default (for real).
- Inspect View: Improve column selection with fine-grained metrics selection in Folder and Tasks view.
- Inspect View: Minor UX improvements.

## 0.3.210 (22 April 2026)

- Anthropic: Warn when sampling parameters (`temperature`, etc.) are passed to Opus 4.7.
- Anthropic: Retry Anthropic 400 errors caused by truncated JSON request bodies.
- SageMaker: Add `inference_component_name` model argument for routing requests to specific inference components on multi-model endpoints.
- Computer Use: Map `PRINTSCREEN` (OpenAI vocab) to xdotool `Print` keysym so key combos like `ALT+PRINTSCREEN` work correctly.
- Inspect View: Metadata with more than 5 children will be collapsed by default.
- Bugfix: Fix race condition in `eval_set` with `retry_immediate=True` that could cause `ClosedResourceError` when a task entered the retry path while other workers were completing concurrently.
- Bugfix: Fix regression in realtime event stream introduced by message condensing.

## 0.3.209 (20 April 2026)

- Capture compaction strategy params in eval log.
- Inspect View: Display results of Scout scanners used as scorers next to transcripts.
- Inspect View: New columns in task and log view: tags, % completed, sample errors, and error.
- Inspect View: Fix regression in messages view which causes excessive whitespace between messages.
- Inspect View: Fix error when attempting to collapse all or expand all events in transcripts.
- Inspect View: Improvements to expand / collapse behavior in transcripts.
- Inspect View: Don't show empty entries in messages view when a message is retried.

## 0.3.208 (19 April 2026)

- Google: Correct counting for cached input tokens.
- Model API: Log model retries at WARNING when backoff >= 60s.
- Model API: Enrich retry log messages with task/sample/model context and error summary.
- Text Editor: Return `OSError` from path validation (e.g. `ENAMETOOLONG`) to the model as a tool error instead of crashing the eval.
- Task Display: Add cancel button to cancel individual tasks during parallel execution.

## 0.3.207 (16 April 2026)

- Anthropic: Auto-detect correct context window and max tokens for Opus 4.7.
- Anthropic: Support for new `xhigh` value for `effort`.
- Anthropic: Support for `max` value for `reasoning_effort`.

## 0.3.206 (15 April 2026)

- Eval Set: Display explicit `--id` in task panel headers when provided.
- Eval Set: Add `--retry-immediate` option to retry failed tasks immediately without waiting for all tasks to complete, reusing completed samples from the failed run.
- Eval Logs: Add `header_only` parameter to `write_eval_log()` for writing only the header to `.eval` files without rewriting samples.
- Eval Logs: Condense sample events when writing logs.
- Eval Logs: Enable zstd compression by default for writing logs.
- Eval Logs: New `inspect log recover` command for recovering crashed eval logs from the sample buffer database. Recovers both completed (unflushed) and in-progress samples. Automatic recovery is integrated into `eval_set()` and `eval_retry()`.
- Eval Logs: Save recent events (up to last `ModelEvent`) when retrying samples.
- Bash tool: Change name of argument from `cmd` to `command`.
- Sandboxes: Pass sample_id to sandbox providers via metadata.
- Sandboxes: `INSPECT_SANDBOX_MAX_READ_FILE_SIZE` and `INSPECT_SANDBOX_MAX_EXEC_OUTPUT_SIZE` environment variables for overriding limits.
- Docker Sandbox: Implement in-sandbox timeout enforcement using `timeout` command.
- Hooks: Add `on_before_model_generate()` hook.
- Model API: Support extended json schema fields (validation and examples).
- Model API: Handle special token strings in tiktoken encoding.
- Task Display: Truncate all content to a maximum of 50 lines.
- Scoring: Convert score value of `None` to `NaN` during deserialization.
- Computer Use: Map comma character to xdotool `comma` keysym so key combos like `CTRL+,` work correctly.
- Computer Use: Restore `sudo` package to computer tool Docker image.
- OpenAI Compatible: Pad response with content block when only content is reasoning.
- OpenAI Compatible: Return `server_error` when server returns non-ChatCompletion (which can occur in some cases for OpenRouter).
- Anthropic: Pass `display="summarized"` in thinking configuration.
- Anthropic: Use request level "auto" caching mode for improved prompt caching.
- vLLM: Allow vLLM provider to restart after close().
- Schemas: Remove old json-schema-to-typescript codegen in favor of new pipeline.
- Schemas: Fix OpenAPI schema generation for samples/reductions (give them independent field serializers to preserve types).
- Inspect View: Use FastAPI server when `fastapi` and `uvicorn` packages are available.
- Inspect View: Transcript viewing improvements for complex transcripts (timeline + other fixes)
- Inspect View: Introduce new 'Tasks' view of log directory which shows tasks recursively as a flat list.
- Inspect View: Fix error when viewing the API information for a running Model Event.
- Bugfix: Fix `eval_results()` producing identical aggregate scores
  for multiple instances of the same scorer due to incorrect name
  resolution using dimension names instead of scorer names.
- Bugfix: Fix `eval_results()` mutating the reducers parameter inside
  a loop, causing inconsistent reducer assignment across scorer
  instances.
- Bugfix: Fix `JSONRecorder` returning condensed `ModelEvent.input` (empty list) when `eval()` uses `log_format="json"`.
- Bugfix: Include LoRA adapter in logged vLLM model name.
- Bugfix: Remove unused docker-sandbox unhealthy_services computation.
- Bugfix: Fix `to_uri()` encoding `@` as `%40` in local file paths, breaking round-trip through `filesystem()`/`local_path()`.
- Bugfix: Fix `answer("word")` scorer failing to match Unicode symbol characters (e.g. ☆, ○, ◎).
- Bugfix: Eliminate spurious logging when bridge model proxy server is terminated.

## 0.3.205 (04 April 2026)

- Eval Logs: Ensure that `condense_events()` is called when re-writing eval logs.
- Eval Logs: Correct import ordering for patching use of zstd compressions.
- Scorers: Return `NOANSWER` instead of `INCORRECT` when the `pattern` scorer fails to match.

## 0.3.204 (02 April 2026)

- Timelines: Improved detection of `forked_at` for branches from user or system messages.
- Timelines: Provide option to include or exclude branches when computing span time and token usage.
- Inspect View: Inline application assets.

## 0.3.203 (01 April 2026)

- OpenAI: Add `cyber_policy` to "content_filter" stop reason
- Timelines: `BranchEvent` and `timeline_branch()` to delineate timeline branches.
- Timelines: Consolidate `TimelineBranch` into `TimelineSpan` via `forked_at` property.

## 0.3.202 (31 March 2026)

- Google: Update to `google-genai` v1.69.0 to address type changes (async_http_client can now be `None` for Vertex with Google Auth).
- Approval: New `read_approval_policies()` function for reading approval policies from a config file.
- Approval: Add `metadata` field to `Approval` which is in turn forwarded to `ApprovalEvent`.
- Cache results of `parse_tool_info()` to improve performance when there are many tools defined.
- Cache Pydantic TypeAdapters in condense_events for performance.
- Model API: Add `required` field to `get_model()` for ensuring that model roles are specified.
- Model API: Export `model_roles()` function to get model roles for the active task.
- Timelines: Improved `forked_at` detection for forking on non-assistant messages.
- Installation: Ensure that all required static assets are included in bundle.
- Inspect View: Fix printing for samples with large transcripts or many messages.
- Inspect View: Fix issues that would cause a running sample display to wait for the task to complete before showing final score.
- Inspect View: Fix regression that could hide assistant messages with only tool calls.
- Inspect View: Move log viewer frontend from `src/inspect_ai/_view/www/` into `ts-mono/apps/inspect/` monorepo (pnpm + Vite + Jest). Built assets are copied to `src/inspect_ai/_view/dist/` via a Vite plugin. No user-facing changes.
- Inspect View: Built TypeScript code is now minified and committed via git lfs.
- Bugfix: Handle recursive references when resolving $ref targets in JSON schema.
- Bugfix: Accept numeric cpus in compose deploy resources.

## 0.3.201 (25 March 2026)

- Google: Remove deprecated `gemini-3-pro-preview` from computer use model check and replace with `gemini-3.1-pro-preview` in tests and docs.
- SageMaker: Add `completion_mode` for CPT/base models, sending completions-style request payloads with logprobs and `prompt_logprobs` support.
- SageMaker: Fix streaming metadata tracking to accumulate across chunks instead of relying on the last chunk.
- Bedrock: Add `read_timeout` and `connect_timeout` model args.
- HuggingFace: Add `do_sample` model arg for overriding default sampling behavior.
- VLLM: Add `client_timeout` to OpenAICompatibleAPI and VLLMAPI.
- Computer Use: Fix argparse error when typing non-numeric text starting with `-` (e.g. `-0.07"`) by using the `=` form for the `--text` argument.
- Eval Set: Embed viewer before evals run when using `embed_viewer=True`, and keep `listing.json` updated as logs are created.
- Eval Set: Fix `run_multiple` silently swallowing task finalisation errors and returning `success=True` with no results.
- Model API: Handle `tool_calls` and `source` when combining assistant messages.
- Hooks: Increase event buffer to `math.inf` so it never blocks.
- Inspect View: Copy button for log files now copies the absolute path (or S3 URI) rather than the relative serving path.

## 0.3.200 (20 March 2026)

- Google: Fix intermittent FAILED_PRECONDITION error when using native code execution by omitting function calling system instruction hint.
- AzureAI: Add explicit org prefix support for AzureAI third-party models.
- Agent Bridge: Ensure that sandbox model proxy errors end the sample with a clear runtime error.
- Agent Bridge: Provide streaming 'ping' responses to keep Anthropic clients alive.
- Agent Bridge: Increase timeouts associated with model proxy server.
- Bash Session: Further increase bash session transport timeout to 180s.
- Sandboxes: Fail the sample when sandbox timeout errors occur outside of the context of tool calls.
- Sandboxes: Bounded output buffering in `exec_remote` to prevent OOM from unbounded subprocess output.
- Sandboxes: Enable specification of `timeout` and `timeout_retry` for `exec_remote()` requests.
- Sandboxes: Increase timeouts associated with Docker execution.
- Sandboxes: Fix intermittent server startup failure caused by socket deletion racing with `bind()`/`listen()` in sandbox tools server.
- Logging: INSPECT_SUBPROCESS_REDIRECT_TO_LOGGER env var to pipe subprocess output to logging.
- Approval: New `approval()` context manager and `approval` arguments to `execute_tools()` and `react()` agent.
- Hooks: Add sample attempt begin/end hooks.
- Inspect View: Improve reliability of scrolling to bottom of long transcripts.
- Inspect View: Improve viewer loading performance for large samples.
- Inspect View: Ensure tool output wraps for rendered text.
- Inspect View: Improve scrolling behavior when moving to next scroll result.
- Bugfix: Don't skip sandbox init when first task has no sandbox.
- Bugfix: Raise `ValueError` when sandbox provider is not found.

## 0.3.199 (17 March 2026)

- OpenAI: Store readable reasoning text in `summary` when both text and encrypted reasoning content are provided.
- Eval Logs: Replace '+' with '-' in eval log filenames.
- Google: Log warning when image generation returns inline_data with null data (intermittent API issue).
- Inspect View: Fix error that prevented samples from being printed.
- Inspect View: Always render `<think>` tags that appear in assistant messages.
- Inspect View: Improve nested list formatting in rendered markdown content.
- Inspect View: Correct display of nested solver > agent in transcripts.

## 0.3.197 (16 March 2026)

- Anthropic: Agent bridge now maps native bash tool to standard `bash()` tool.
- Google: Update to `google-genai` v1.62.0 to fix issue with error handling in proxy configurations.
- Hooks: Add eval context id fields to `ModelUsageData` hook.

## 0.3.196 (16 March 2026)

- Support for `ContentDocument` as a result type for tool calls.
- Events: Added `event_tree_walk()` function for enumerating tree items with an optional filter.
- Events: Provide `current_span_id()` function to get the current span id (if any).
- Timelines: Enable specifying `name` and/or `description` when calling `timeline_build()`
- Timelines: Correct deserialization behavior for timelines in `read_eval_log()`, etc.
- Inspect View: Add 'None' preset when choosing transcript events to display.
- Inspect View: Add middle-click support to open tasks and samples in a new browser tab.

## 0.3.195 (14 March 2026)

- OpenAI: Support for image output for multimodal modals.
- OpenAI: Support for the updated OpenAI computer tool released with GPT 5.4.
- Google: Support for image output for multimodal models.
- Google: Support for the native Gemini computer tool.
- Google: Include images from tool results in API requests for non-computer-use models.
- Anthropic: Ensure that tool result content never carries citations.
- Bedock: Add support for `reasoning_effort` for Nova models.
- Bash Session: Catch ProcessLookupError in case bash session has crashed.
- Compaction: Prevent trailing assistant messages for `CompactionEdit` and `CompactionNative` strategies.
- Agents: Strip citations from content returned via `as_tool()` agent wrapper.
- Agent Bridge: Print errors which occur in model proxy to stderr.
- Sandbox Tools: Prevent race conditions when multiple coroutines attempt to inject sandbox tools.
- Eval Logs: Use async S3 interface when flushing log buffer.
- Eval Logs: Stream writes when flushing log buffer (reduces memory utilization by not fully materializing the log).
- Eval Logs: Materialize `samples` and `reductions` fields lazily in `EvalLog` returned by `eval()`.
- Eval Logs: Add post-eval editing of tags and metadata with provenance tracking via `edit_eval_log()`.
- Eval Logs: Add `tags` parameter to `Task`, merged with eval-level tags at eval time.
- Eval Logs: Remove JSON indentation inside .eval archives.
- Eval Logs: Add `condense_events`/`expand_events` API pair and `EventsData` TypedDict for deduplicating and restoring repeated model event inputs and call messages.
- Task Execution: Defer loading full task states until samples actually execute, reduding sample memory usage from O(total_samples × epochs) to O(concurrent_samples).
- Task Execution: Add `--max-dataset-memory` option to limit the size of datasets held in memory during execution. When exceeded, samples are paged to disk.
- Inspect Score: Add support for an optional list of metrics when rescoring a log.
- Inspect View: Embed viewer directly in the log directory instead of a `viewer/` subdirectory, fixing permission issues when serving logs.
- Inspect View: Fix incorrectly themed sample column header text in VS Code (especially dark themes).
- Inspect View: Fix issue where expanding one message in a sample chat would expand all messages.
- Bugfix: Handle dicts with numeric keys in json_changes.
- Bugfix: Raise error when computer use is requested with an incompatible model/bridge combination.
- Bugfix: Catch `NotADirectoryError` when locating sandbox tools binary so S3 download/build fallbacks run on Python < 3.13.
- Bugfix: Fix mutation of reused GenerateConfig values during request assembly.
- Bugfix: Fix sandbox tools Docker build failure caused by `staticx` incompatibility with setuptools 82+ (removed `pkg_resources`).

## 0.3.193 (13 March 2026)

- OpenAI: Don't serialize unspecified fields in `ResponseCustomToolCallParam`.
- Anthropic: Update input tokens for Sonnet/Opus 4.6 to 1MM.
- Bugfix: Handle missing 'content' content key in parse_reasoning_content for OpenAI.

## 0.3.192 (13 March 2026)

- Anthropic: Fallback to summary compaction when native compaction fails to compact.
- Compaction: Improve logging message for native compaction failures.
- Model Args: Support for specifying `model_args` using the `--model-role` CLI flag.

## 0.3.191 (12 March 2026)

- Mistral: Update to v2.0 of `mistralai` package.
- Inspect View: Fix regression that prevented proper display of running samples.

## 0.3.190 (11 March 2026)

- Anthropic: Add `insert_text` parameter to `text_editor()` tool (matches Claude 4.6 schema).

## 0.3.189 (07 March 2026)

- Anthropic: Preserve OAuth beta header when per-request betas are set.
- Timelines: Detect `agent_result` for timeline spans.
- Sandboxes: `exec_remote()` now auto-injects sandbox tools CLI if needed.
- Web Search: Add query parameter encoding for Google provider.
- Hooks: Add `on_sample_event()` hook.
- Hooks: Add ML Flow tracking example hook.
- AsyncFilesystem: Support writing files larger than 5GB to S3 using `upload_fileobj` for automatic multipart uploads.
- File Utils: Strip trailing separators from S3 paths in `absolute_file_path` (matches local fs behavior).
- Inspect View: Add `inspect view embed` command and `--embed-viewer` eval-set option to embed a log viewer into a log directory.
- Inspect View: Display proper message when transcript events are removed to reduce eval log size.
- Inspect View: Properly compute nested span parents when rendering the event tree.
- Bugfix: Eval set task_identifier is now computed using redacted model_args

## 0.3.188 (05 March 2026)

- OpenAI: Fix mypy issues with OpenAI SDK 2.26 (now required).
- Improve error serialization for model call objects.

## 0.3.187 (05 March 2026)

- OpenAI: Detect some additional "content_filter" stop reason conditions.
- OpenAI: Handle `web_search_call` response witgh no `action` field.
- OpenAI: Support for OpenAI SDK 2.25 (GPT 5.4, image detail "original").
- Anthropic: Handle continuations that split server tool use and its result across messages.
- Grok: Support for batch inference.
- Refusals: Added refusal counter to task display and add option to log warnings when refusals occur (`--log-refusals`).
- Eval: Add `--generate-config` CLI option for specifying config via YAML or JSON file.
- Eval Logs: Add `exclude_fields` parameter to `read_eval_log_samples()`.
- Sandboxes: Longer default timeout (120) for sandbox RPC polling.
- Timelines: Detect k/v warmup calls as utility agents.
- Inspect View: Fix truncation of the bottom of events and messages panels.
- Inspect View: Improve appearance of model events in transcript.
- Testing: Fix trio skip/select logic for parameterized tests whose node IDs contain `[trio-...]` instead of `[trio]`.

## 0.3.186 (03 March 2026)

- Anthropic: Handle updated Anthropic compaction not supported error message.
- OpenAI: Use fallback for token counting and compaction endpoints when running in environments (e.g. AzureAI) where they are not supported.
- Google: Use httpx instead of aiohttp when running under trio async backend for compatibility.
- Grok: Raise clear error when using the grok provider under the trio async backend (gRPC is asyncio-only).
- Serialization: Remove dependency on `frozendict` as fallback; update jsonpath-ng dependency.
- Task view: Extract and print `<summary>` from `<details>` tags in tool views.
- Timelines: Don't attempt to automaticlaly detect branches (require explicit creation by user in custom timelines).
- Timelines: Improved automatic detection of utility agents and automatically unwrap solver/agent pairs.
- AsyncFilesystem: Add `anonymous` and `region_name` parameters to support credential-free access to public S3 buckets.
- Inspect View: Add support for find in log list.
- Inspect View: Fix regression displaying running samples when switching samples.
- Testing: Fix "Event loop is closed" error in bridge compaction tests by properly closing AsyncOpenAI client.
- Eval logs: Deduplicate repeated model event inputs and call messages into shared pools, reducing `.eval` file sizes.
- Eval logs: Stream deduplicated message pools to the viewer during in-progress evaluations.

## 0.3.185 (01 March 2026)

- Anthropic: Use `text_editor_20250728` for all Claude 4.x models per Anthropic docs.
- Events: Add `agent_span_id` property to tool events for associating them with their associated agent.

## 0.3.184 (28 February 2026)

- Model API: By default, only log raw model api request/response when an error occurs. Override to log all model api calls with `--log-model-api`.
- Model API: Truncate the model request to a maximum of 200 lines when printing to the console after an error.
- Model API: Add SageMaker provider for invoking models hosted on AWS SageMaker endpoints.
- Model API: Normalize handling of cached tokens in `ModelUsage` (input tokens now excludes cached tokens whereas previously it included them for some providers).
- Model API: Track model usage by model role in addition to globally.
- OpenAI: Capture system and user messages in compaction responses.
- OpenAI: Warn user when reasoning options are passed to non-reasoning model.
- OpenAI: Pass through `phase` for gpt-5.3-codex models.
- OpenAI Compatible: Re-create closed httpx client after disconnect.
- Anthropic: Support ANTHROPIC_AUTH_TOKEN for OAuth Bearer authentication.
- Anthropic: Enable `computer_20251124` tool version (with zoom) for Claude Sonnet 4.6.
- vLLM: Support for LoRA (Low-Rank Adaptation) via `--enable-lora` server option and LoRA-tuned server startup logic.
- Tools: Enable parameter placeholders in tool views.
- OpenRouter: Improved capture of reasoning summaries for Gemini models.
- Scoring: Add `math()` scorer which handles comparing mathematical expressions.
- ReAct Agent: Break out of `react()` agent loop if the model refuses three times without choosing to call the `submit()` tool.
- Agent Bridge: Only require `openai` package when bridging the openai completions or reaponses API.
- Sandbox Tools: Increase server startup timeout from 20 seconds to 120 seconds.
- Timelines: Improve agent detection logic in `timeline_build()`.
- Performance: Share a single `AsyncFilesystem` via ContextVar within each async context, eliminating redundant S3 client creation and connection pool fragmentation.
- Inspect View: Improve virtualized find in transcript by matching event titles as well as contents.
- Testing: Migrate async tests from pytest-asyncio to anyio, enabling dual-backend (asyncio/trio) test execution via `--runtrio` flag.
- Testing: Run `--runtrio` as trio-only in a separate process to prevent cross-backend global state contamination; convert batch tests from asyncio to anyio.
- Bugfix: Strip surrounding quotes from S3 ETag in `.eval` header-only reads so it is consistent with full reads.
- Inspect View: Presigned URL support for S3 log files, enabling direct browser-to-S3 byte-range fetches with parallel chunk downloads and a determinate progress bar for large samples.
- Eval Logs: Batch log-headers validation and file mapping concurrently.

## 0.3.183 (24 February 2026)

- Improved naming and typeinfo for `exec_remote()` output stream events.
- Scoring: Don't use task level metric overrides when appending scores to an existing log.
- Inspect View: Add support for downloading sample JSON.
- Inspect View: Server returns correct content length for responses.

## 0.3.182 (24 February 2026)

- AzureAI: Pass `max_completion_tokens` to gpt-5 and o-series models.
- Events: Add timeline functions for providing additional structure for event viewing and traversal.
- Bugfix: Fix Inspect View showing stale sample data when rapidly switching between samples.

## 0.3.181 (23 February 2026)

- Hooks: New `on_sample_init()` hook that fires before sandbox environments are created, enabling hooks to gate sandbox resource provisioning.
- Model API: Add `content_list` property to `ChatMessage` for consistent access to content as a list.
- OpenAI Compatible: Send `max_completion_tokens` when interacting with gpt-5 or o-series models.
- Anthropic: Use `output_config` directly (rather than via `extra_body`) which is compatible with batch mode.
- Google: Add latest Gemini models to model info database.
- Sandboxes: Verify execute result size automatically for all sandbox exec calls.
- Sandboxes: Export `exec_remote()` types from root namespace and add docs.
- Eval Set: Add `TASK_IDENTIFIER_VERSION` to support persistence of task identifiers in inspect_flow.
- Eval Retry: Don't retry with `model_base_url` unless it was explicitly specified by the user.
- Agent Bridge: Add model_aliases to agent bridge and pass Model to GenerateFilter.
- Dependencies: Update to nest-asyncio2 v1.7.2 to address anyio threading issue.
- Inspect View: Display all non-undefined edited score values.
- Bugfix: Don't reuse eval_set logs when `sample_shuffle` changes and `limit` constrains sample selection.
- Bugfix: `eval_set` now correctly handles pending tasks and incomplete tasks (e.g. limit/epoch changes) in a single pass, instead of skipping incomplete tasks when new tasks were present.
- Bugfix: Reuse S3 clients in log recorders to fix session leak.
- Bugfix: Create eval set bundle even when all logs are already complete.
- Bugfix: Fix `epochs_changed` false positives in `eval_set` caused by comparing reducer closure `__name__` instead of registry log name.
- Bugfix: Fix async ZIP parser crash on valid `.eval` files whose compressed data contained a false ZIP64 EOCD Locator signature.
- Bugfix: Skip non-JSON lines in MCP server stdout parsing,
- Bugfix: Remove doubled MIME prefix in MCP content conversion.
- Bugfix: Ensure that `eval()` specified `model_roles` override task-level roles.
- Bugfix: Improve max sample size error.

## 0.3.180 (20 February 2026)

- Agent Bridge: Google Gemini API is now supported for in-process and sandbox bridges.
- Task Execution: Cancelled samples are now logged in the same fashion as samples with errors.
- Anthropic: Increase max_tokens caps for Claude 4.5 and 4.6 models.
- Anthropic: Update to new sdk types released with Sonnet 4.6 (v0.80.0 of `anthropic` package is now required).
- Anthropic: Remove uses of Sonnet 3.7 from tests (no longer available).
- Hugging Face: More flexible control over application of chat templates (enables support for generation from base models).
- VLLM: Don't retry when the error indicates that the VLLM server has crashed.
- Analysis: Async reading of logs/samples in `samples_df()` (now 50x faster).
- Sandboxes: Don't require Docker compatible sandboxes to implement `config_deserialize()`.
- Sandboxes: New `exec_remote()` method for async execution of long-running commands.
- Compaction: Add `type` field to `CompactionEvent` to record compaction type.
- Web Search: Treat Tavily query character limits as ToolErrors.
- Limits: New `cost_limit()` context manager for scoped application of cost limits.
- Performance: Disable expensive per-sample options when running high-throughput workloads.
- Events: Rename `EventNode` to `EventTreeNode` and `SpanNode` to `EventTreeSpan` (old type names will still work at runtime with a deprecation warning).
- Inspect View: Make samples in task detail sortable, inline epoch filter, show sample status.
- Bugfix: Shield sandbox cleanup after cancelled exception.
- Bugfix: Protect against leading zero-width characters when printing tool output to the terminal.
- Bugfix: Google batch JSONL serialization now correctly nests generation config fields (e.g. `thinking_config`) under `generation_config` in the REST schema.
- Bugfix: Google batch polling no longer hangs forever when a batch job reaches `EXPIRED` or `PARTIALLY_SUCCEEDED` state.

## 0.3.179 (12 February 2026)

- Bugfix: Fix shutdown hang by draining nest_asyncio event loop.
- Bugfix: Fix regression in live sample display in Inspect View.

## 0.3.178 (11 February 2026)

- Google: Hard failure for quota exceeded errors with `limit: 0` (indicating the model or feature is fully restricted).
- Compaction: Improve token counting by using input tokens reported from call to `generate()`.
- Model API: for 400 errors, print the error after the request payload rather than before.
- Eval Logs: Add progress callback interface for reading eval logs
- Sandboxes: Added `http_proxy` example for intercepting and remapping HTTP requests from agents using mitmproxy.
- Inspect View: Fix regression in log viewer navigation in VSCode.
- Inspect View: Improve transcript display appearance in VSCode.
- Inspect View: Improve log events display in transcripts.
- Bugfix: Fix off-by-one in `_read_all_summaries` that skipped the last sample summary.
- Inspect View: Fix stale state read in logsSlice after syncLogs.

## 0.3.177 (10 February 2026)

- Anthropic: Do not pass through unrecognized `extra_body` fields.

## 0.3.176 (10 February 2026)

- Eval Logs: Async parallel reading of eval log headers from S3, reducing time from 12+ minutes to ~12 seconds for ~600 files.
- Bugfix: Correct handling of `ComposeConfig` for Docker sandbox provider.

## 0.3.175 (10 February 2026)

- OpenRouter: Retry 500 and 504 errors returned in request JSON body.
- Scoring: Allow customisation of grouped metric names.
- Model API: Don't strictly require OpenAI and Anthropic versions when they aren't in use.
- Inspect View: Show live requests and responses for model call events in the transcript.
- Inspect View: Improve scroll performance when viewing sample transcripts and messages.

## 0.3.174 (09 February 2026)

- Compaction: Remove reasoning blocks from `compact()` result for Anthropic provider.

## 0.3.173 (08 February 2026)

- Compaction: Correct capture of compaction results for Anthropic streaming mode.
- Compaction: Improved prefix handling (drop all by system messages) for native compaction.
- Compaction: Improved display of OpenAI and Anthropic compaction data in the viewer.

## 0.3.172 (06 February 2026)

- Inspect View: Fix a regression which affected the display of samples within VSCode.

## 0.3.171 (06 February 2026)

- Compaction: New `CompactionNative` strategy which uses provider-native compaction (currently only available for OpenAI and Anthropic Claude 4.6).
- Compaction: New `CompactionAuto` strategy which uses `CompactionNative` if possible and falls back to `CompactionSummary`.
- `store_from_events()` and `store_from_events_as()` functions for reconstructing the store from a list of events.
- OpenAI: Updated to 2.17.0 of `openai` package to get correct types for web search `ActionFind`.
- Anthropic: Built-in tool (e.g. web search, code execution) compatibility for Claude 4.6.
- Anthropic: Support `--reasoning-effort` (via adaptive thinking) and  `--effort=max` option for Claude 4.6.
- Added `extra_headers` to `GenerateConfig` for sending extra HTTP headers along with provider requests.
- Together Batch API: Update to version 2.0.0 of `together` package.
- Inspect View: Add sticky headers for transcript events and show turn number to improve "where am I" UX.
- Inspect View: Show errors in model call events in the transcript.
- Inspect View: Show tracebacks in model call events in the transcript.
- Inspect View: Fix slow performance loading samples caused by unnecessary repeat load calls in SampleDetailView.
- Inspect View: Fix incorrectly disabled sample navigation when viewing samples with numeric sample ids.
- Inspect View: Fix issue where a large number of logs could result in laggy or hung viewer in VSCode.
- Bugfix: `handoff()` now respects `react()` name parameter when creating the transfer_to_X tool name.
- Bugfix: Correctly handle optional `content` field in Anthropic agent bridge `tool_result`.

## 0.3.170 (03 February 2026)

- Added `stable_message_ids()` function for yielding stable ids based on model content (but always unique within a given conversation).
- Model API: Added `CompactionEvent` for model compactions.
- Sandboxes: Enable sandbox providers to declare Docker compatibility, which will result in Docker config files being passed to them.
- Docker Sandbox: Store auto-compose files in centralized project-keyed location (rather than alongside tasks).
- Inspect View: Improve reliability of code syntax highlighting in messages and events.
- Inspect View: Support zstd compression of eval log file contents.
- Inspect View: Fix issue where viewing sample events could result in flashing and scroll oscillation.
- Inspect View: Render `<think>` tags when included in user messages.
- Bugfix: Correct handling for `--reasoning-history` CLI argument (don't parse as boolean).
- Bugfix: Submit to `human_cli()` with no answer now correctly completes task.

## 0.3.169 (01 February 2026)

- Anthropic: Correct handling of beta server tool use blocks for bridge clients that use the beta API (e.g. PydanticAI).
- OpenAI: Workaround for openai Python SDK inability to round trip 'find_in_page' web search actions.
- Reasoning: Don't process `<think>` tags in assistant message loading (now all done directly by model providers).
- Web Search: Use internal search providers by default when no external provider is defined (previously they required explicit enabling).
- Web Search: Fallback to Google CSE provider only when Google CSE environment variables are defined (the CSE service has been deprecated by Google).
- Eval Logs: Improve eval log loading performance with JSON cache key for messages.
- Eval Logs: Support Zstd compression of eval logs for improved performance via `INSPECT_USE_ZSTD` environment variable.
- Agent Bridge: Make sandbox_agent_bridge cleanup errors non-fatal when agent completes
- Compaction: Add source="compaction" to InfoEvent created by compaction.

## 0.3.168 (31 January 2026)

- [nnterp](https://inspect.aisi.org.uk/providers.html#nnterp) model provider enabling use of `StandardizedTransformer` models with Inspect.
- OpenAI Compatible: More generic handling for reasoning payloads (playback reasoning in exactly the same body field it was captured from).
- Eval Logs: Add `EvalStatus` type alias for evaluation status literals (`"started"`, `"success"`, `"cancelled"`, `"error"`).
- Bugfix: raise PrerequisiteError when bundling to a subdirectory of the log dir (instead of deleting the logs from the log dir).

## 0.3.167 (29 January 2026)

- Early Stopping: Check for early stopping after sample semaphore is acquired rather than before.
- Revert use of `json.dumps` for message cache keys (incompatible with `BaseModel` types).

## 0.3.166 (29 January 2026)

- Scoring: Add `model_usage` field to `ScoreEvent` for tracking token usage vs score.
- Compaction: Compact server tool uses in `CompactionEdit` strategy (previously only client tool uses were compacted).
- Docker: Avoid mutable default env arguments in execution helpers.
- Eval Logs: Add `exclude_fields` parameter to `read_eval_log_sample()` for memory-efficient loading of large samples.
- Inspect View: Fix issue where switching from a running to a non-running evaluation could display incorrect metrics in the title region.
- Inspect View: Fix sample switching when viewing live transcripts.

## 0.3.165 (26 January 2026)

- Eval Logs: Improve load time by using JSON in duplicate message cache rather than `frozendict`.
- Compaction: Remove citations after compaction to avoid dangling citation references (updated `trim_message()` to use the same behavior).
- Inspect View: Fix "Cannot add property timestamp, object is not extensible" error when viewing live transcripts.

## 0.3.164 (24 January 2026)

- Google: Provide JSON schema directly rather than converting it to Google Schema type.
- Agent Bridge: Support bridge clients that use the Anthropic Beta API.
- Agent Bridge: Serialize `ContentReasoning` as `<think>` with attributes to prevent bridge clients from doing a more lossy `<think>` tag conversion.
- Compaction: Correct handling of thinking mode in Anthropoic `count_tokens()` method.
- Compaction: Correct handling of consecutive tool messages in Anthropic `count_tokens()` method.
- Bash Session: Increase bash session transport timeout and make new session timeouts fatal.
- Inspect View: Timestamps for USER and ASSISTANT transcript of model events, `yyyy-mm-dd hh:mm:ss` format (keep local time zone).
- Inspect View: Remove events from JSON before parsing if Sample JSON is too large.
- Bugfix: Include type field in JSON Schema for Literal and Enum types.
- Bugfix: Handle maps and lists in registry_kwargs().

## 0.3.163 (21 January 2026)

- Anthropic: Only re-order reasoning blocks for Claude 3 (as we use interleaved thinking for Claude 4).
- Analysis: Read all samples at once in implementation of `samples_df()`.
- Agent Bridge: Handle OpenAI assistant message params with no 'type' field (Pydantic AI compatibility).
- Inspect View: Improve sample summary truncation (use markdown truncation instead of line clamping).
- Inspect View: Fix issue with typing over selection in 'Find'
- Inspect View: Fix issues with 'Find' scrolling, keyboard behavior, and restoration of scroll position / panel expansion.
- Inspect View: Support find using JSON-like syntax.

## 0.3.162 (18 January 2026)

- Google: Add `streaming` model arg to opt-in to streaming generation.
- TogetherAI: Support for parsing logprobs returned in OpenAI format (e.g. for gpt-oss-20b).
- HF tasks: Support for `image_input` (data URI) in field spec for multimodal tasks
- Scoring: Enable editing scores for samples that do not yet have a score.
- Task Display: Throttle updates to running samples according to total samples.
- Sandbox: Support passing a `ComposeConfig` directly to Docker sandbox provider.
- Sandbox: Remove `supported_fields` parameter from `parse_compose_yaml()` (packages handle their own validation).
- Sandbox Service: Provide option to trigger request processing manually.
- Inspect View: Fix regression where viewing samples with identical id/epoch would re-use the previous sample details.
- Inspect View: Show event timestamp in tooltips in all types of events in transcripts.
- Inspect View: Show sample invalidation status in sample header.
- Bugfix: Compose models now correctly handle x- extensions at all levels (inner models discarded them, outer models accepted non-extensions).

## 0.3.161 (10 January 2026)

- Sandbox: `parse_compose_yaml()` for parsing Docker Compose files into typed configuration for sandbox providers.
- Google: Yield system_instructions as list of str (improved compatibility with opentelemetry capture).
- Google: Raise error if batch processing is used with Vertex hosted models.
- OpenAI Compatible: Always pass function definitions with `strict=True`. This is required by HF Inference Providers and Fireworks (and possibly others).
- OpenAI Compatible: Convert function arguments to JSON if they are provided as a string (as is done by xAI and perhaps other providers).
- Model API: Improvements in model detection for hosting providers (e.g. Azure, Bedrock, etc.).
- Eval Log: Add version of the package exporting the task (if any) to the eval log.
- Analysis: Convert mixed-type object columns to string for PyArrow conversion.
- Sandboxing: Add INSPECT_SANDBOX_SETUP_TIMEOUT env var to override default 300s setup timeout.
- Human Agent: Fixed non-scalar intermediate score values breaking task commands like `task status` and `task stop`.
- Bugfix: Print only enabled hooks at CLI startup.
- Bugfix: Fix eval_set log reuse when setting limits as eval set args.

## 0.3.160 (09 January 2026)

- Agent Bridge: Consolidate bridged tools implementation into the existing sandbox model proxy service (eliminate Python requirement for using bridged tools).
- Anthropic: Correctly replay reasoning when sourced from Inspect cache.
- Anthropic: Tolerate `{}` as value for `additionalProperties` in tool schema.
- OpenAI Compatible: Don't ever send `background` parameter as this is OpenAI service-specific.
- OpenAI Compatible: Added support for disabling reasoning history emulation.
- Grok: Correctly replay tool calling errors in message history.
- VLLM and SGLang: Don't require API key environment variable to be set when running in local mode.
- Google: Support `minimal` and `medium` reasoning effort levels for Gemini 3 Flash.
- Fireworks: Use streaming when `max_tokens` is greater than 16000.
- Model API: Add `combined_from` metadata field when combining consecutive user or assistant messages for call to generate.
- HF Tasks: Require >1.0.0 of huggingface_hub package.
- Eval Set: Include task version and limits in task identifier hash to prevent incorrect log reuse.
- Scoring: Match only last line of output in answer(pattern="line").
- JSON Datasets: Support passing arbitrary `kwargs` to JSON readers (built-in reader and jsonlines reader).
- Filesystems: Use default_fs_options() for `async_connection()`
- Inspect View: Don't attempt to display events when the events are too large for the browser to deserialize (e.g. 350MB+ of events).
- Inspect View: Improve rendering of tool output with ANSI codes. Support viewing raw/unrendered ANSI output.
- Inspect View: Scale ANSI display in messages view to preserve row/column layout without wrapping.
- Inspect View: Render custom tool view when viewing messages.
- Inspect View: Fix cmd+click on tasks/samples to open in new tab.
- Inspect View: Only stream log bytes when requested chunks are large (>50MB)
- Inspect View: Add Show Retried Logs button when inside an eval set and some logs were retried (both Tasks and Samples are now de-duplicated by default).
- Inspect View: Improved non-native find for virtualized lists (better CTRL-f)
- Bugfix: Prevent component not found error during Human Agent transition.
- Bugfix: Use `builtins` module rather than `__builtins__` when parsing tool function types.

## 0.3.159 (03 January 2026)

- [Compaction](https://inspect.aisi.org.uk/compaction.html.md): Compacting message histories for long-running agents that exceed the context window.
- Model API: `count_tokens()` method for estimating token usage for messages.
- Model API: `ModelInfo` for retrieving information about models (e.g. organization, context window, reasoning, release date, etc.)
- Eval Retry: Initialize model usage from usage recorded in retried eval log.
- Anthropic: Use service model name when detecting tool compatibility.
- Google: Various mitigations for Gemini returning MALFORMED_FUNCTION_CALL.
- OpenRouter: Improved integration with `reasoning_details` (map onto standard reasoning fields for viewer).
- Human CLI Agent: Ability to add custom instructions and .bashrc commands to agent shell.
- Properly handle working time reporting for overlapping coroutines waiting on semaphores.
- Eval Logs: Support reading from `IO[bytes]` via `read_eval_log()`.
- Inspect View: Properly display dict scores in sample list.
- Inspect View: Improve display of Codex `shell_command` tool calls.
- Inspect View: Improve the display of very wide metrics results in the results dialog.

## 0.3.158 (24 December 2025)

- [skill()](https://inspect.aisi.org.uk/tools-standard.html#sec-skill) tool to make agent skills available to models.
- Bugfix: Fix log file cache lookup using incorrect comparison key.

## 0.3.157 (22 December 2025)

- Eval Set: Correct log reuse behavior when epochs and limit change.
- Solvers: Capture all parameters (including defaults) used to create solvers and agents.
- Tasks: Improved validation of Hugging Face Hub task definitions.
- HF Inference Providers: Specify "strict" for function tool definitions.
- Agent API: Improved capture of agent name with nested @agent decorators.
- Agent Bridge: Ensure that OpenAI responses params have an "id" field before validation.
- Sandbox Service: Continue with warning if request polling raises a `RuntimeError`.

## 0.3.156 (20 December 2025)

- Anthropic: Treat reasoning text as a summary (true for all models after Sonnet 3.7).
- Open AI: Remove custom transport to respect HTTP proxy settings.
- Bedrock: Handle additional Converse stop reasons (improved context overflow detection).
- OpenRouter: Handle `reasoning_details` field to forward native reasoning replay to models.
- Reasoning: Include reasoning `summary` in serialization for agent bridge.
- Agent API: Correctly handle `@agent` functions with no return type decoration.
- ReAct Agent: Add `retry_refusals` option to retry on stop_reason == "content_filter".
- Eval Log: Include sample `choices` in `EvalSampleSummary`.
- Inspect View: Add "robots" meta tag with "noindex,noai,noimageai".
- Inspect View: Enhance `inspect view bundle` to publish `hf/` prefixed targets to Hugging Face Spaces.
- Inspect View: Improve rendering of Open Router reaasoning blocks.
- Inspect View: Correct the filter type for `Log File` column of the samples list.
- Bugfix: Only use Anthropic computer_20251124 tool for Claude Opus 4.5 (not all Claude 4.5 models).
- Bugfix: Only use OpenAI computer_use_preview tool for models with "computer-use-preview" in name.
- Bugfix: Expand allowable JSONSchema `type` field to enable lists of types.

## 0.3.155 (16 December 2025)

- Eval Set: Defer reading eval samples until they are actually needed (prevents memory overload for large logs being retried).
- Anthropic: Support for inference on Azure Foundry (`anthropic/azure`).
- Grok: Don't use streaming responses by default (enable explicitly with `-M streaming=true`).
- Logging: Optimize snapshots for track_store_changes and state_jsonable.
- Improve granulaity of working time tracking (report working time immediately on outer retry rather than waiting for generate to succeed).
- Inspect View: Display timestamp in sample limit events tooltip.
- Inspect View: Fix issue where stale log files could be displayed in static deployments of the viewer.
- Inspect View: Fix issue where switching away from Viewer in VSCode could cause an error when returning to the viewer tab.
- Inspect View: Tasks filter split as into per-column filters. Option to display scorer columns in Choose Columns popover.

## 0.3.154 (14 December 2025)

- [Early Stopping](https://inspect.aisi.org.uk/early-stopping.html.md) API for ending tasks early based on previously scored samples.
- Logging: Support for writing logs to Azure Blob Storage (`az://`).
- Tasks: Ability to run Inspect tasks defined within datasets on [Hugging Face Hub](https://inspect.aisi.org.uk/tasks.html#hugging-face).
- Sample invalidation which enables marking samples as invalid (forcing a retry in eval sets).
- Tasks: Run `cleanup()` function at the end of the sample (after scoring) rather than after solvers.
- Grok: Option to disable GRPC retries (`disable_retry`) for waiting time tracking.
- OpenAI: Added support for `--verbosity` generation option.
- OpenAI: Added support for "xhigh" `reasoning_effort` option.
- OpenAI: Support `temperature`, `top_p`, and `logprobs` for GPT 5.x models with reasoning disabled.
- OpenAI: Tolerate missing "detail" field for image urls.
- Google: Include request content when printing 400 errors.
- HF Inference Providers: Streaming for chat completion requests (enabled by default, use `-M stream=false` to disable).
- OpenAI Compatible: Added support for `stream` option (disabled by default, use `-M stream=true` to enable).
- Agent Bridge: `model` option is now used only as a fallback if the request model is not for "inspect" or "inspect/*".
- React Agent: Remove newlines from default prompts.
- Human Agent: Support for non-scalar values returned from intermediate scoring.
- Request tracking: Log warning rather than raise error for unexpected hook states.
- Inspect View: Print IP address of remote server when binding to 0.0.0.0.
- Computer Tool: Add computer use tool version support for Claude Opus 4.5.
- Computer Tool: Auto-acknowledge OpenAI computer tool safety checks.
- Bugfix: Copy `metadata` field to new eval for `eval-retry`.
- Bugfix: Retry when parsing an incomplete bridged tool call response.
- Bugfix: Delay after launching bridged tool service to prevent asyncio race condition.

## 0.3.153 (05 December 2025)

- Agent Bridge: Don't print serialization warnings when going from Pydantic -> JSON (as we use beta types that can cause warnings even though serialization works as intended).
- Batch Processing: Enable customizing of batch status rendering.
- Inspect View: Expand dictionary scores into separate scores when viewing samples.

## 0.3.152 (04 December 2025)

- [Update Plan](https://inspect.aisi.org.uk/tools-standard.html#sec-update-plan) tool for tracking steps and progress across longer horizon tasks.
- [Code Execution](https://inspect.aisi.org.uk/tools-standard.html#sec-code-execution) tool for executing Python code in a stateless sandbox running on model provider servers.
- Anthropic: Support for new [Effort](https://platform.claude.com/docs/en/build-with-claude/effort) setting (`--effort`) for trading off between response thoroughness and token efficiency.
- Anthropic: Include native `web_fetch` tool as part of `web_search()` implementation (matching capability of other providers that have native web search).
- Anthropic: Use required `caller` field for server tool uses (required by package version 0.75, which is now the minimum version).
- OpenAI: Check for mismatches between specified model and Azure deployment URL.
- Mistral: Use the new Conversation API by default (disable with `-M conversation_api=False`).
- Mistral: Added support for native web_search and code_execution tools (executed server side).
- Mistral: Added support for document input.
- Grok: Support for server-side MCP tool calling.
- VLLM and SGLang: Default to 5 second retry policy when server rejects requests due to saturated GPU (customize with model arg `retry_delay`).
- Model API: Assign new message ID when combining messages for replay to providers.
- MCP Tools Bridge: Added `BridgedToolsSpec` and `bridged_tools` parameter to `sandbox_agent_bridge()` for exposing host-side Inspect tools to sandboxed agents via MCP protocol.
- Analysis: Support passing `EvalLog` objects directly to dataframe functions (`samples_df()`, `evals_df()`, `messages_df()`, `events_df()`).
- Dependencies: Update to `mcp` package version 1.23.0.
- Inspect View: Fix regression where the display of samples with errors would result in unusuably wide sample list view.
- Inspect View: Properly compute sample list columns for running evaluations that return dictionary scores.
- Bugfix: Ensure that entry points are not scanned repeatedly when there are no targets.

## 0.3.151 (30 November 2025)

- Memory tool: Added [memory()](https://inspect.aisi.org.uk/tools-standard.html#sec-memory) tool and bound it to native definitions for providers that support it (currently only Anthropic).
- Grok: Correctly reconstruct assistant tool calls when replaying messages to API.
- Grok: Round trip encrypted reasoning (made available in v1.4.0 of `xai_sdk`, which is now required).
- Anthropic: Protect against signature not being replayed (can occur for agent bridge) by saving a side list of signatures.
- Sandboxes: For "local" and "docker" sandbox providers, treat `output_limit` as a cap enforced with a circular buffer (rather than a limit that results in killing the process and raising).
- Sandboxes: Added `evals_in_eval` example for running Inspect evaluations inside other evaluations.
- Model API: Enable model providers to have custom retry wait strategies (use 5 second fixed wait for vllm).
- Prevent querying of local timezone and forbid naïve `datetime`'s via DTZ lint rule.
- Dependencies: Change jsonpath-ng requirement to >=1.6.0 (formerly required >= 1.7.0).
- Dependencies: Move from unmaintained `nest_asyncio`, which is fundamentally incompatible with Python 3.14, to `nest_asyncio2`, which has explicit 3.14 compatibility.
- Inspect View: Improve markdown rendering performance.
- Inspect View: Reduce use of virtualized display for smaller transcripts and message lists.
- Inspect View: Add support for copying sample messages (as text).
- Inspect View: Improved JSON parsing performance & scalability.
- Bugfix: Correct normalization of sample id for `read_eval_log()` with JSON log files.
- Bugfix: Correctly handle more complex list operations when detecting changes in state and store.

## 0.3.150 (25 November 2025)

- Anthropic: Enable [interleaved-thinking](https://platform.claude.com/docs/en/build-with-claude/extended-thinking#interleaved-thinking) by default for Claude 4 models.
- Anthropic: Smarter `max_tokens` handling to prevent exceeding model max tokens when reasoning tokens are specified.
- OpenAI: Limit reasoning summary capability probe to 1 request.
- Google: Attach thought signature to first function call, even if a message also has text.
- Grok: Correctly handle web_search tool intermixed with other tool types.
- OpenRouter: Pass reasoning_effort = "none" through to models rather enabled=False.
- Model API: Conversion functions for translating raw model input and output into Inspect types.
- Hooks: Ensure that on_sample_start and on_sample_end are called on the same coroutine.
- Registry: Add `RegistryInfo` and `registry_info()` to the public API.
- Bugfix: Ensure that `prompt_cache_retention` is correctly forwarded by agent bridge to responses API.

## 0.3.149 (23 November 2025)

- Inspect View: Truncate display of large sample summary fields to improve performance.
- Inspect View: Fix regression in displaying S3 log files in VS Code.
- Bugfix: Truncate large target fields in sample summaries.

## 0.3.148 (21 November 2025)

- Bugfix: Fix Google provider serialization of thought signatures on replay.

## 0.3.147 (21 November 2025)

- Google: Support for `--reasoning-effort` on Gemini 3.0 models.
- Anthropic: Support for [Structured Output](https://inspect.aisi.org.uk/structured.html) for Sonnet 4.5 and Opus 4.1.
- Anthropic: Don't insert "(no content)" when replaying empty assistant messages with tool calls.
- OpenAI: Don't remove consecutive reasoning blocks (earlier versions of the API would give 400 errors, this no longer occurs).
- OpenAI: Add `prompt_cache_retention` custom model arg (bump required version of `openai` package to v2.8.0).
- Eval Set: Task identifiers can now vary on `model_args` (which enables sweeping over these variables).
- Eval Logs: Compatibility with Hugging Face filesystem (hf://).
- Eval Logs: Don't forward credentials when using aioboto3 with S3 (was preventing use of AWS credential chain).
- Inspect View: Streaming for log bytes requests in fastapi view server.
- Bugfix: Fix incorrect approver behavior with multiple tool calls
- Bugfix: Correctly handle distinguishing eval set tasks based on `solver` passed to `eval_set()`.

## 0.3.146 (15 November 2025)

- Added `cache` configuration to `GenerateConfig` (formerly was only available as a parameter to `generate()`).
- ReAct agent: `on_continue` can now return a new `AgentState`.
- OpenAI: Retries for `APIConnectionError`.
- OpenAI: Support for `reasoning_effort="none"` (now available with gpt-5.1).
- Grok: Retries for 520 (UNKNOWN) errors.
- Bugfix: Properly load scorer metrics when using solver scoring.
- Bugfix: Properly handle `None` as value of `arguments` when parsing tool calls.
- Bugfix: Fix sandbox tools install for sandbox envs with non-root default user.
- Bugfix: Fix model name preservation in eval logs for service-prefixed models.

## 0.3.145 (09 November 2025)

- OpenAI: Show reasoning summaries by default (auto-detect whether current account is capable of reasoning summaries and fallback as required).
- OpenAI: Support for `logprobs` and `top_logprobs` in Responses API (note that logprobs are not supported for reasoning models).
- Grok: Updated provider implementation using `xai_sdk` package (rather than using OpenAI compatible endpoint).
- Grok: Support for server-side `web_search()` tool.
- Grok: Support for generating structured outputs (outputs constrained by JSON Schema).
- OpenRouter: Add `reasoning_enabled` model arg to optionally disable reasoning for hybrid models.
- Eval Set: Enable optional explicit specification of `eval_set_id`
- Bugfix: Properly handle `content` of type `str` in Responses API agent bridge.

## 0.3.144 (05 November 2025)

- Eval Set: Task identifiers can now vary on `GenerateConfig` and `solver` (which enables sweeping over these variables).
- Eval Logs: Don't resolve attachments within `ModelEvent.call` by default, which prevents O(N) memory footprint for reading transcripts.
- OpenAI: Update for typing change to `ResponseOutputText` in v2.7.0 of `openai` package.
- Grok: Correct handling of `reasoning_effort` parameter (only supported by `grok-3-mini` and only `low` and `high`values are supported).
- Inspect View: Fixed theming issue with the score selector control in VS Code.
- Inspect View: Improve display of grouped metrics
- Inspect View: Don't render markdown images in the sample list input, target, or answer.
- Inspect View: Add Copy UUID button to sample toolbar.
- Inspect View: Add new samples view which displays a grid of all samples within a given folder of tasks (recursively).
- Inspect View: Invalidate client side caches for updates to statically deployed versions of the viewer.
- Inspect View: Fix flash of error that can occur when viewing folders with no eval-set info in statically deployed versions of the viewer.

## 0.3.143 (29 October 2025)

- Google: Correct capture and playback of `thought_signature` in `ContentReasoning` blocks.
- Anthropic: Set 4k as default max_token limit for Claude 3.5 (same as Claude 3.0).
- Scoring: Support for using `@scanner` functions as scorers.
- Bugfix: Prevent condensing of model event `output` during execution (only condense `call`).
- Bugfix: Defer binding of default value for `logs` in data frame functions.

## 0.3.142 (27 October 2025)

- Google: Distribute citations from web search to individual ContentText parts (rather than concatenating into a single part).
- Google: Support options (time interval) for Gemini Web Search.
- Inspect View: Fix performance regression when loading a log view from an S3 bucket.
- Inspect View: Fix flash of 'No events' message when loading sample transcripts.

## 0.3.141 (27 October 2025)

- OpenAI: Use `responses_store=false` by default (handling reasoning via the "reasoning.encrypted_content" include option).
- OpenAI: Don't include "metadata" extra body parameter when `responses_store` is False.
- Anthropic: Increase default `max_tokens` to 32,000 for Claude 4 models.
- OpenRouter: Classify `JSONDecodeError` as a retry-able infrastructure error.
- Remove Goodfire model provider (as the goodfire package has been archived/deprecated).
- Eval logs: Track dirty working tree state in `EvalRevision` (includes `dirty` field indicating uncommitted changes or untracked files at eval time).
- Inspect View: Display copy button for model events api request and response JSON.
- Inspect View: Support selecting multiple scorers for display in the sample list.
- Inspect View: Show multiple scores in sample view.
- Inspect View: Fix issue where samples would jump around when viewing running evals with high concurrency.
- Inspect View: Improve log and sample list performance by adding a persistent local cache.
- Inspect View: Display a message when there are no events to display in a transcript.
- Bugfix: Correctly resolve relative sandbox config paths in `eval-retry` when CWD differs from task directory.
- Bugfix: Don't check working time limit when there is a model generation in flight.
- Bugfix: Fix broken Pydantic @model_validator's that assumed the input was a dict.
- Bugfix: Fix `run_coroutine` to exit internal catch handler before running the coroutine.

## 0.3.140 (20 October 2025)

- Tests: Skip git revision detection and realtime logging during pytest runs to improve test performance.
- Inspect View: Fix regression that resulted in an error when displaying JSON log files.

## 0.3.139 (18 October 2025)

- OpenAI: Handle `Message` input types that have no `"type"` field in responses API.
- Google: Improve model API call diagnostics to accurately reflect request body sent by the Python client.
- Model API: Support for refreshing API keys during long-running evaluations via the `override_api_key()` hook.
- Datasets: Use readahead content caching by default for reading CSV and JSON datasets from S3.
- Datasets: Enable json dataset reader to support `dict` as well as `list` for underlying data.
- Inspect View: Improve the display of grouped metrics.
- Bugfix: Fix `edit_score()` silently editing only first epoch in multi-epoch evaluations (now requires explicit `epoch` parameter).
- Bugfix: Fix errors that could occur when re-scoring with duplicated scorer names.
- Bugfix: Fix regression in running samples display resulting from condensing model event messages.

## 0.3.138 (16 October 2025)

- Added model API for [Hugging Face Inference Providers](https://inspect.aisi.org.uk/providers.html#hugging-face-inference-providers).
- Agent bridge: Support for OpenAI 'custom' tools (required by Codex apply_patch tool).
- Agent bridge: New `messages_to_openai_responses()` function.
- OpenAI: Use background processing for `gpt-5-pro` by default.
- OpenAI: Use "developer" role for system messages for all models (formerly was only o-series and gpt5).
- Anthropic: Support `parallel_tool_calls` option for tool choice.
- Google: Enable support for `logprobs` and `top_logprobs`.
- Groq: Update "model_length" stop reason detection for latest way of reporting bad requests.
- Bedrock: Detect `model_length` stop reason based on additional error pattern.
- Bedrock: Ensure that list of `content` can never be empty.
- VLLM: Catch additional model_length stop reasons.
- Scoring: New `edit_score()` and `recompute_metrics()` functions for modifying evaluation scores with provenance tracking and metric recomputation.
- Scoring: When re-scoring an eval, use the correct sample uuid in TaskState.
- Scoring: Periodically flush samples when scoring with streaming enabled.
- Model API: Added `attempt_timeout` to `GenerateConfig` (governs timeout for individual attempts and still retries if timeout is exceeded).
- Analysis: Handle string columns which exceed the pyarrow 2GB limit (convert to large_string).
- Logging: Condense `ModelEvent` immediately to prevent O(N) memory usage for long message histories.
- Adjust terminal progress display to accommodate longer task names.
- Inspect View: Properly display task error when a task error is present in the log file.
- Inspect View: Improve display of running eval sets (correct duplicate files and incorrect progress display).
- Inspect View: Provide option to run `inspect view` server using uvicorn / fastapi.
- Python Versions: Use explicit `Union` for `TypeAlias` (required by Python 3.14).
- Bugfix: Fix improperly scoped use of restrictive `umask` that led to permission problems with `bash_session` tool.
- Bugfix: Ensure that init span is always cleaned up even when sandbox init fails.
- Bugfix: Ensure that calls to generate always sync the cache state to the current sample's epoch.
- Bugfix: Don't use default values for `list` and `dict` parameters (rather use `None` and initialize on use).
- Bugfix: When reading log files, tolerate `SubtaskEvent.input` values that aren't of the required `dict` type.

## 0.3.137 (07 October 2025)

- OpenAI: Support for tool calls returning images (requires v2.0 of `openai` package, which is now required).
- Anthropic: Retry requests that get an error body payload with 'internal server error'
- Agents: Improve overload return value typing for agent `run()` function.
- Task display: Improved reporting of errors that occur during log initialization.
- Event API: Created new `inspect_ai.event` module with event related tyeps and functions.
- Model API: Use context var for managing background task group.
- Model API: Add canonical model naming for consistent querying across service routing prefixes (vertex/, azure/, bedrock/).
- Inspect View: Properly truncate sample input and and target (in sample header) even when it contains large pre-formatted text blocks.
- Dependencies: Update to fsspec 2025.9.0 to match upper bound of HF datasets.
- Dependencies: Allow any version of `rich` > 13.3.3 save for 14.0.0 (which had an infinite recursion bug affecting stack traces with exception groups).
- Dependencies: Unpin textual dependency (was <= 4.0.0 is now >=2.1.0) as we have mitigated layout issue we saw in 4.0.0.
- Bugfix: Honor `resolve_attachments` in score command when `stream=True`.
- Bugfix: Allow cancellation errors to propagate when `fail_on_error=False`.
- Bugfix: text_editor tool now supports relative file paths.
- Bugfix: Fix crash when determining tool_param based on type hint of Any in Python 3.10 w/Pydantic 2.12.0.

## 0.3.136 (02 October 2025)

- Google: Manage Google client lifetime to scope of call to `generate()`.
- Eval logs: Add message count tracking to evaluation logs for quick analysis without loading full samples.
- Scoring: Fix regression in `inspect score` command (and `inspect_score` function) when scoring log files on S3.
- Inspect View: Improve display of OpenAI Codex tool calls in transcript and messages.
- Inspect View: Display eval set progress in the lower right corner of the log list.
- Inspect View: Make message and event link affordances slightly more discoverable.
- Inspect View: Preserve query parameters in log viewer URLs when copying links.
- Inspect View: Fix issue where sometimes the incorrect log is displayed when new logs are added to a log directory while viewing a log.

## 0.3.135 (29 September 2025)

- OpenAI: Capture reasoning summaries even when there is encrypted reasoning content.
- Anthropic: Update text editor tool detection to support latest text editor tool for Claude Sonnet 4.5.
- Inspect View: Improve rendering for Codex CLI shell tool output.

## 0.3.134 (27 September 2025)

- Agent bridge: Enable bridge filters to modify generation inputs (messages, tools, config, etc.).
- Agent bridge: Ensure that bridge filters also take advantage of `retry_refusals` loop.
- Agent bridge: Workaround Codex CLI not passing `detail` along with images.
- OpenAI: Automatically switch to the completions API when `--num-choices` is specified.
- Model APIs: Improve legibility/clarify of error messages when updated versions of anthropic or openai packages are required.
- Dataframes: Added `SampleScores` column group for extracting score answer, explanation, and metadata.
- Sandbox tools: Rewrite `inspect-ai` package installation type detection code.
- Task: Support mixed metrics (both direct metrics and dict groupings in the same list), matching the flexibility of the @scorer decorator.
- Inspect View: Fix regression sorting folder and logs in list (folders should sort to the front of the list)
- Inspect View: Properly reset page when navigating between folders.
- Inspect View: Always show reasoning blocks (previously we hid them when there was no content, i.e. Responses API store=True).
- Inspect View: Improve the display of Codex Agent `update_plan` and `shell` tool inputs.
- Inspect View: Fix flash of error message when initially viewing a log file in VS Code.
- Inspect View: Properly create tree for transcripts when tasks include async work generating spans and events.
- Bugfix: Properly deserialize `EvalSet` when optional values are missing.
- Bugfix: Fix "auto" message truncation in react agent.
- Bugfix: Update various tests to react to Google's deprecation of old models.

## 0.3.133 (22 September 2025)

- Sandbox tools: bash_session, text_editor, and sandbox MCP servers no longer require a separate pipx install (they are now automatically injected into sandbox as a static binary with no Python dependencies).
- Agent bridge: Python is no longer required within containers using the sandbox agent bridge.
- Agent bridge: Enhance automatic state tracking by ignoring shorter sub-agent generations.
- Agent bridge: Add `retry_refusals` option for automatically retrying refusals a set number of times.
- Eval logs: Option to resolve attachments for `convert_eval_logs()`.
- Eval logs: Option to stream processing for `convert_eval_logs()`.
- Google: Support disabling thinking for Gemini 2.5 Flash (warn if thinking is disabled for 2.5-Pro which doesn't support disabling thinking).
- Bedrock: Support for reasoning content in Bedrock models.
- Model grading: `model_graded_qa()`, `model_graded_fact()`) now look for the "grader" model-role by default.
- Human agent: Enable installation even when default tool user is not root.
- Hooks: Added `on_sample_scoring()` and `on_model_cache_usage()` hooks.
- Hooks: Propagate LimitExceededError so that hooks can raise limit errors.
- Hooks: Emit `on_run_end()` even when the eval is cancelled.
- Scoring: Allow scorers to return `None` to indicate that they did not score the sample. Such samples are excluded from reductions and metrics.
- Scoring: Resolve task metrics on to scores returned by solvers.
- Scoring: Use `Sequence` and `Mapping` types for metrics on scorer decorator.
- Scoring: Properly make sample events available in the transcript during re-scoring an eval log.
- Inspect View: Display pending tasks in eval sets (tasks that have not yet started running)
- Inspect View: Fine tune status appearance to improve legibility
- Inspect View: Fix issue displaying folders with with overlapping path prefixes.
- Bugfix: Fix Google Gemini 2.5 function calling configuration error when using native search tools.
- Bugfix: Enable passing no reducers to `async_score` in eval score.
- Bugfix: Handle non-contiguous task sequences in task batching.

## 0.3.132 (12 September 2025)

- Anthropic: Support for images with mime type image/bmp.
- Sandbox Service: Specify instance externally so a single script can service multiple instances.
- Agent Bridge: Capture message history in agent state for all bridge generations.
- Agent Bridge: Embed sandbox service client in sandbox bridge proxy (for ease of bundling).
- Agent Bridge: Respect `store=False` from bridge client and don't insist on `id` being included with reasoning (as it is not returned in `store=False` mode).
- Sandboxes: Add Sandbox Injection API for Dynamic Environment Setup.
- Scoring: Resolve task or eval level metrics onto scorers immediately rather than waiting until scoring.
- Logging: Flush log more frequently for very small numbers of samples.
- Model Roles: Support specifying model roles on the CLI with config and model args (via YAML or JSON).
- Inspect View: Add support for cmd + arrow up/down to navigate the samples list.
- Inspect View: Improve scroll keyboard handling in sample transcript view.
- Inspect View: Improve scroll keyboard handling in sample messages view.
- Inspect View: Improve find support within sample list, transcript, and messages.
- Inspect View: Fix issue that would result in `attachments:/` appearing in content when viewing running samples.
- Bugfix: Fix file info on filesystem without mtime.
- Bugfix: Correct rendering of tool call errors in running samples transcript.
- Bugfix: Use AzureAI token provider even when no API key is available.
- Bugfix: Ensure that assistant content without reasoning is always passed to responses API.
  
## 0.3.131 (08 September 2025)

- OpenAI: Correct serialization of web search tool calls (prevent 400 errors).

## 0.3.130 (06 September 2025)

- Agent Bridge: Option to force the sandbox agent bridge to use a specific model.
- Agent Bridge: New `filter` option to enable bridge to filter model generate calls.
- Agent Bridge: Ensure that Anthropic can't yield an empty system parameter.
- Agent Bridge: Increase polling interval for sandbox agent bridge to 2 seconds (was 0.2 seconds).
- OpenAI Compatible: Add support for using Responses API via `responses_api` model arg.
- Eval Set: Enable running additional epochs against an already completed eval set.
- Eval Set: Add `eval_set_id` to log file (unique id for eval set across invocations for the same `log_dir`).
- Eval Retry: Use the same `log_format` as the log which is being retried.
- Task Display: Render tool outputs based on model events rather than tool events (compatible w/ external tool calling e.g. for agent bridge).
- Sandbox Service: Don't emit sandbox events for sandbox service RPC calls.
- Hooks: New `EvalSetStart` and `EvalSetEnd` hook methods.
- Scoring: `inspect score` now supports streaming via the `--stream` argument.
- Inspect View: Starting the view server with a path to a specific log file will automatically open that log file (if it exists) rather than showing the log list.
- Inspect View: Improve sample scoring detail layout
- Inspect View: Reduce h1-h6 heading sizes
- Inspect View: Fix error that caused 'json too large' message to appear incorrectly for sample JSON.
- Inspect View: Improve filtering of log files in log list (improve performance and loading progress).
- Inspect View: Add cmd+F shortcut for filtering log in log list.
- Inspect View: Fix regression in tool input syntax highlighting.
- Inspect View: Focus transcript or messages when sample dialog is loaded, allowing use of keyboard shortcuts like cmd + arrow down for scrolling.
- Inspect View: Focus log list when the log list is shown, allowing use of keyboard shortcuts like cmd + F.
- Bugfix: Ensure ETags always match content when reading S3 logs to prevent write conflicts.

## 0.3.129 (03 September 2025)

- Agent Bridge: Don't use `concurrency()` for agent bridge interactions (not required for long-running proxy server or cheap polling requests).
- Sandboxes: Add `concurrency` parameter to `exec()` to advise whether the execution should be subject to local process concurrency limits.

## 0.3.128 (02 September 2025)

- Agent Bridge: Correctly dispatch LimitExceededError which occurs during proxied model calls.
- Agent Bridge: Respect reference vs. value semantics of agent caller (enables preservation of messages when agent is run via `as_solver()`).
- OpenAI: Update types to match `openai` v1.104.1 (which is now the minimum required version).
- Mistral: Support for updated use of `ThinkChunk` types in mistralai v1.9.10.
- Groq: Support for `--reasoning-effort` parameter (works w/ gpt-oss models).
- Scoring: Use fallback unicode numeric string parser when default `str_to_float()` fails.
- Bugfix: Work around OpenAI breaking change that renamed "find" web search action to "find_in_page" (bump required version of `openai` package to v1.104.0).

## 0.3.127 (01 September 2025)

- Bugfix: Preserve sample list state (e.g. scroll position, selection) across sample open/close.

## 0.3.126 (01 September 2025)

- Agent Bridge: OpenAI Responses API and Anthropic API are now supported alongside the OpenAI Completions API for both in-process and sandbox-based agent bridges.
- Agent Bridge: Bridge can now automatically keep track of `AgentState` changes via inspecting model traffic running over the bridge.
- Agent Bridge: Improved id stability across generations to prevent duplicated messages in `messages_df()`.
- Agent Bridge: Ensure that explicitly specified `GenerateConfig` values for models override bridged agent config.
- Agent `handoff()`: Use `content_only()` filter by default for handoff output and improve detection of new content from handed off to agents.
- Model API: Refine available tool types for `ContentToolUse` ("web_search" or "mcp_call")
- Model API: Remove `internal` field from `ChatMessageBase` (no longer used).
- OpenAI: Added `responses_store` model arg for explicitly enabling or disabling the responses API.
- Google: Pass tool parameter descriptions for nullable and `enum` typed fields.
- Google: Support `thought_signature` for thought parts.
- Google: Use role="user" for tool call results rather than role="function".
- MCP: Export MCP server configuration types (`MCPServerConfig` and Stdio and HTTP variants).
- Sandbox Service: New `instance` option for multiple services of the same type in a single container.
- Sandbox Service: New `polling_interval` option for controlling polling interval from sandbox to scaffold (defaults to 2 seconds, overridden to 0.2 seconds for Docker sandbox).
- ReAct Agent: Add submit tool content to assistant message (in addition to setting the `completion`).
- Metrics: Compute metrics when an empty list of reducers is provided (do not reduce the scores before computing metrics). Add `--no-epochs-reducer` CLI flag for specifying no reducers.
- Scoring: Make `match` more lenient when numeric matches container markdown formatting.
- Concurrency: Add `visible` option for `concurrency()` contexts to control display in status bar.
- Inspect View: Add support for filtering sample transcripts by event types. Be default, filter out `sample_init`, `sandbox`, `store`, and `state` events.
- Inspect View: Add support for displaying raw markdown source when viewing sample data.
- Inspect View: Remove sample list / title content when sample is displaying (prevents find from matching content behind the sample detail).
- Inspect View: Custom rendering for TodoWrite tool calls.
- Bugfix: Fix error in reducing scores when all scores for a sample are NaN.
- Bugfix: Correctly extract authorization token from header in MCP remote server config.

## 0.3.125 (25 August 2025)

- Scoring: Refactor `inspect score` to call same underlying code as `score()`.
- Bugfix: Fix regression in CLI scoring.

## 0.3.124 (24 August 2025)

- Agent Bridge: New context-manager based `agent_bridge()` that replaces the deprecated `bridge()` function.
- Agent Bridge: `sandbox_agent_bridge()` to integrate with CLI based agents running inside sandboxes.
- Agent Bridge: Inspect model roles can now be addressed by bridged agents (e.g. "inspect/red-team").
- ReAct Agent: Allow for a ToolDef to be passed to an AgentSubmit type.
- Model API: `user_prompt()` function for getting the last user message from a list of messages.
- Model API: `messages_to_openai()` and `messages_from_openai()` functions for converting to and from OpenAI-style message dicts.
- Groq: Support `response_schema` option for providing a JSON schema for model output.
- VLLM: Allow specifying the port when starting up a new vllm server.
- Eval Log: For sample summaries, preserve all sample and score fields that are less than 1k in size.
- CLI: Yield error exit code (1) if no tasks to evaluate are found at the specified path.
- Eval Set: You can now run eval sets in log dirs containing unrelated eval log files using the `--log-dir-allow-dirty` option.
- Add `--continue-on-fail` option for `eval()` and `eval_set()`.
- Scoring: Add `copy` option to `score_async()` (defaults to `True`) to control whether the log is deep copied before scoring.
- Inspect View: Convert samples in the sample list to use simple a tags for navigation. This allows typical user gestures like cmd+click to work correctly.
- Inspect View: Update document titles when viewing a sample, log, or log dir to better disambiguate tabs or windows. Use reverse pyramid to place details at the head of the title.
- Inspect View: Increase sample size limit to 100MB (samples larger than that are not browsable in the viewer).
- Tool Support: Converted to a new runtime reconnaissance and injection architecture for `inspect_tool_support`.
- Bugifx: Properly handle surrogates in JSON serialization.
- Bugfix: Google and Mistral providers now generate unique tool call IDs to prevent collisions when calling the same tool multiple times.
- Bugfix: Enable use of custom reducers with `eval-retry` by delaying their creation until after task creation.
- Bugfix: Fix custom json schema generation code for `CitationBase` so that it no longer leads to an invalid schema.
- Bugfix: Only pass `background` to OpenAI Responses if specified.
- Bugfix: Do not pass unsupported `tool_choice` to Anthropic thinking models.

## 0.3.123 (16 August 2025)

- Support for [PDF input](https://inspect.aisi.org.uk/multimodal.html#pdf) for OpenAI, Anthropic, and Google via new `ContentDocument` type.
- MCP: Use [Remote MCP Servers](https://inspect.aisi.org.uk/tools-mcp.html#remote-mcp) with OpenAI and Anthropic models.
- OpenAI: Use types from latest SDK (v1.99.7) and make that the minimum required version of the `openai` package.
- OpenAI: Automatically use background-mode for deep research models.
- Anthropic: Automatically use streaming when `max_tokens` is 8k or higher.
- Anthropic: Improved retry behavior via detection of more "overloaded" error conditions.
- Anthropic: Add `betas` custom model arg (`-M`) for opting in to beta features.
- Scoring: NaN values returned from scorers will be excluded from reductions when reducing epochs.
- Scoring: String to float conversion now extracts the first valid float from the string (ignoring trailing characters that are invalid for floats).
- Scoring: Provide access to `sample_limits()` within scorers.
- Prepare: Added `score_to_float()` function for converting score columns to float values.
- Eval logs: Add `if_match_etag` parameter for `write_eval_log()` and `etag` field to `EvalLog` for safe concurrent log modification.
- ModelOutput: Setting the `completion` property now does not affect the underlying `message` content.
- Inspect View: Improved handling of scores and messages with large or complex metadata.
- Inspect View: Web search and other server-side tool calls (e.g. remote MCP) are now shown in the transcript.
- Inspect View: Properly display scores with list values.
- Tests: Added @flaky_retry(max_retries=) decorator for necessarily flaky tests.
- Bugfix: Don't inspect stack in `span()` function until required for logging.

## 0.3.122 (11 August 2025)

- OpenAI: Enable native `web_search()` tool for GPT-5.
- OpenAI: Convert "web_search" tool choice to native "web_search_preview" type.
- Apply `sample_shuffle` for eval retry.

## 0.3.121 (10 August 2025)

- [SambaNova](https://inspect.aisi.org.uk/providers.html#sambanova) model provider.
- [Goodfire](https://inspect.aisi.org.uk/providers.html#goodfire) model provider.
- Google: Pass `timeout` generation config option through to API `Client`.
- Google: Ability to specify a custom `GOOGLE_VERTEX_BASE_URL`.
- OpenAI: Add `background`, `safety_identifier` and `prompt_cache_key` custom model args (bump required version of `openai` package to v1.98).
- OpenAI: Set `client_timeout` to 900s when flex processing is enabled.
- Ollama: Forward `reasoning_effort` option to `reasoning` dict.
- MCP: Support for `mcp_server_http()` (which replaces the deprecated SSE server mode).
- MCP: Added `authorization` to provide OAuth Bearer token for HTTP based servers.
- Task display: Sample cancel button now works immediately (no longer needs to wait for a cooperative check).
- Limits: Sample working limit is now enforced even during long running generations and sandbox operations.
- Store: Support for serializing complex nested types (e.g. to read in an offline scorer).
- Tools: Code viewer now handles function calls with `list[str]` rather than `str` without crashing.
- Basic Agent: Only set `message_limit` to 50 when both `message_limit` and `token_limit` are `None`.
- Tests: Improve sandbox self_check to handle test failure via `with pytest.raises`, add test for env vars.
- Tests: Improve sandbox self_check to handle test failure via `with pytest.raises`, add test for env vars.
- Tests: Added the ability to provide a generator like callback function for `MockLLM`.
- Scoring: Improve multiple_choice answer parsing, making it more strict in interpreting answers like `ANSWER: None of the above`. Allow answers to end with full stop (`.`).
- Tool Support: Converted `inspect_tool_support` to use a Unix socket rather than a tcp port for intra-container RPC.
- Bugfix: `background()` task is now scoped to the sample lifetime in the presence of `retry_on_error`.
- Bugfix: Correct recording of `waiting_time` from within coroutines spawned from the main sample coroutine.
- Bugfix: Update `inspect-tool-support` reference container to support executing tool code with non-root accounts.
- Bugfix: Correct forwarding of `reasoning_effort` and `reasoning_tokens` for OpenRouter provider.
- Bugfix: `bridge()` no longer causes a recursion error when running a large number of samples with openai models
- Bugfix: Ensure that `model_roles` are available within task initialization code.

## 0.3.120 (07 August 2025)

- OpenAI: Update model version checks for GPT-5.
- OpenAI: Support for specifying "minimal" for `reasoning_effort`.
- Bugfix: Conform to breaking changes in `openai` package (1.99.2).
- Bugfix: Ensure that `sample_shuffle` is `None` (rather than 0) when not specified on the command line.

## 0.3.119 (04 August 2025)

- Analysis functions are out of beta (`inspect_ai.analysis.beta` is deprecated in favor of `inspect_ai.analysis`).
- Scoring: Provide access to sample `store` for scorers run on existing log files.

## 0.3.118 (02 August 2025)

- Remove support for `vertex` provider as the google-cloud-aiplatform package has [deprecated](https://pypi.org/project/google-cloud-aiplatform/) its support for Vertex generative models. Vertex can still be used via the native `google` and `anthropic` providers.
- Tool calling: Added support for emulated tool calling (`emulate_tools` model arg) to OpenAI API compatible providers.
- Task display: Improved display for multiple scorers/metrics in task results summary.
- Scoring: Improved error message for scorers missing a return type annotation.
- Datasets: Added `--sample-shuffle` eval option to control sample shuffling (takes an optional seed for determinism).
- Batch Processing: Enable batch support when using Google model provider.

## 0.3.117 (31 July 2025)

- Added [Fireworks AI](https://inspect.aisi.org.uk/providers.html#fireworks-ai) model provider.
- OpenAI: Add `user` and `http_client` custom model arguments.
- vLLM: Add `is_mistral` model arg for mistral compatible tool calling.
- Hugging Face: Add `hidden_states` model arg to get model activations.
- Model API: `--max-connections`, `--max-retries`, and `--timeout` now provide defaults for all models rather than only the main model being evaluated.
- Tool calling: Do middle truncation when enforcing `max_tool_output`.
- Datasets: Support for directories in sample `files` field.
- Added sample, message, and event linking to `log_viewer()` data preparation function.
- Analysis: Added `full` option to `samples_df()` for reading full sample metadata.
- Analysis: Renamed `EvalConfig` column defs to `EvalConfiguration`.
- Improved `_repr_` for `EvalLog` (print JSON representation of log header).
- Added `metadata_as()` typesafe `metadata` accessor to `ChatMessageBase`.
- Hooks: Emit run end hook when unhandled exceptions occur.
- Batch Processing: Add batch processing support for Together AI
- Batch Processing: Improve batch processing scalability when handling very large concurrent batch counts.
- Batch Processing: Log retry attempts to the task display console.
- Batch Processing: Move batch retry logic to base class to reduce logic duplication and simplify provider implementations.
- Batch Processing: Enable batch support when using OpenAI Responses API.
- Inspect View: Do not use instance cache for S3FileSystem (eliminates some errors with large eval sets)
- Bugfix: Correct mapping for organization and model name in `model_info()` operation.
- Bugfix: Fix bug that failed to detect when an entire batch gets rejected by OpenAI.

## 0.3.116 (27 July 2025)

- Added `display_name` property to `Task` (e.g. for plotting).
- Analysis: `task_info()` operation for data frame preparation.

## 0.3.115 (26 July 2025)

- Analysis: `model_info()` and `frontier()` operations for data frame preparation.
- ReAct Agent: Require submit tool to have no errors before you exit the react loop.
- Mistral: Type updates for `ThinkChunk` and `AudioChunk` in package v1.9.3 (which is now the minimum required version).
- Inspect View: Use MathJax rather than Katex for math rendering.
- Inspect View: Fix issue with scores 'More...' link not being displayed in some configurations.
- Inspect View: Fix issue displaying tool calls in transcript in some configurations.
- Bugfix: Strip smuggled `<think>` and `<internal>` tags from tool messages to prevent leakage in multi-agent scenarios where an *inner* assistant message can be coerced into a tool message.
- Bugfix: Handle descriptions of nested `BaseModel` types in tool call schemas.
- Bugfix: Update workaround of OpenAI reasoning issue to retain only the last (rather than the first) in a run of consecutive reasoning items.

## 0.3.114 (17 July 2025)

- OpenAI: Move model classification functions into `ModelAPI` class so that subclasses can override them.
- Azure: Support for authenticating with Microsoft Entra ID managed identities.
- Analysis: `prepare()` function for doing common data preparation tasks and `log_viewer()` operation for adding log viewer URLs to data frames.
- ReAct Agent: Require submit tool to have no errors before you exit the react loop.
- Inspect View: Use MathJax rather than Katex for math rendering.
- Inspect View: Supporting linking to events via `uuid` field (or `event_id` in analysis data frames).
- Bugfix: Use the output filesystem when creating directories in `inspect log convert`

## 0.3.113 (16 July 2025)

- [Batch processing](https://inspect.aisi.org.uk/models-batch.html) API support for OpenAI and Anthropic models.
- [TransformerLens](https://inspect.aisi.org.uk/providers.html#transformer-lens) model provider enabling use of `HookedTransformer` models with Inspect.
- Web search: Added support for Grok as an internal search provider.
- Google: Set `thought=True` on content when replaying `ContentReasoning` back to the model.
- Transcript: Add globally unique `uuid` field and `metadata` field to `Event`.
- Transcript: Add `message_id` field to `ToolEvent` for corresponding `ChatMessageTool`.
- Eval log: Add option to select sample by `uuid` in `read_eval_log_sample()`.
- ReAct agent: Add `keep_in_messages` option to `AgentSubmit` to preserve calls to `submit()` in message history.
- Scoring: Change `Value` type to use covariant types (`Mapping` and `Sequence`).
- Scoring: Add `display` parameter to `score()` to control display type.
- Scoring: Nan values returned from scorers will be excluded from computation of metrics. Scorers in results include `scored_samples` and `unscored_samples` fields to indicate how many samples were scored and how many were not. The viewer will display these values if there are unscored samples.
- Eval Log: Protect against removing excessive numbers of samples at once from realtime database.
- Eval Log: Add `--resolve-attachments` option to `inspect log dump`.
- Hooks: Provide full `EvalSample` (rather than only the summary) to `on_sample_end()` hook.
- Inspect View: Compatiblility for sites published to GitHub Pages for `inspect view bundle`.
- Inspect View: The bundle produced for deployment now includes a much more compact manifest, improving support for bundling large numbers of files.
- Bugfix: Fix failure to allow Anthropic native web search for some model names such as `claude-3-7-sonnet-latest`.
- Bugfix: Fix Anthropic citation support code when it encounters citations created by external search providers such as Tavily.
- Bugfix: Break after finding final assistant message when implementing fallback for `AgentState` `output` field.
- Bugfix: Fix `run_in_background` allowing it to properly function outside the context of a task.
- Bugfix: `None` out `TaskLogger`'s `SampleBufferDatabase` after cleaning it up to avoid crashing on subsequent logging attempts.
- Bugfix: Disassociate the logger used by batch processing's background task from any particular sample.
- Bugfix: Improve the compactness and efficiency of eval files with extremely large text user inputs.
- Bugfix: Fixed bugs in batch process as the size of a batch approached the model provider's maximum batch size of 256MB.
- Bugfix: Fix regression that allowed computer tool screenshot truncation to occur despite not being valid for OpenAI.
- Bugfix: Fix agent bridge scenarios that failed when used with reasoning models.
- Bugfix: Fix cases where <think> blocks are dropped in OpenAI choices because they are not at the front of text content.

## 0.3.112 (03 July 2025)

- [Hooks](https://inspect.aisi.org.uk/extensions.html#hooks): Generic lifecycle hooks for Inspect extensions.
- Datasets: Expand glob wildcards when processing `--sample_id` filter for datasets.
- OpenAI: Enable web search for o3 and o4-mini models.
- OpenAI: Enable emulated tool call image results for o-series.
- Analysis: Provide `score_headline_stderr` field in standard evals column definitions.
- Analysis: Provide `task_name` without package namespace by default.
- Analysis: Don't show dataframe import progress by default in notebooks (leaves empty cell output artifact).
- Analysis: Include `order` field in `messages_df()` and `events_df()`.
- Eval: Introduce `run_samples` option to disable running samples (resulting in a log file with status "started" and no samples).
- Logging: Improvements to `--display=log` (improved task info formatting, ability to disable rich logging)
- Task Display: Limit console to a maximum of 100 lines to prevent rendering performance problems.
- Inspect View: Fix failure to restore VSCode state when switching to/from tabs for some class of log files.
- Bugfix: Conform to breaking changes in `mistralai` package (1.9.1).

## 0.3.111 (29 June 2025)

- Inspect View: Fix issue with tab switching when running in VS Code.

## 0.3.110 (28 June 2025)

- Bugfix: Return inner exception from `run_sample`.

## 0.3.109 (27 June 2025)

- Analysis: More forgiving column reading (use Pandas default reader rather than PyArrow).
- Fix store_as examples, document inspect_ai.scorer.score
- Delay cleanup of sample buffer database to account for potential sharing of data dir.
- Vertex: Ignore types to workaround update that removes type information from some of their sub-packages (tests still pass).
- MCP: Conform to breaking changes in latest mcp package (1.10.0).
- Docs: Correct docs for `web_browser()` and `bash_session()` to indicate that you must pass an `instance` explicitly to get distinct processes.
- Docs: Correct shared documentation snippet that describes Dockerfile customization for Inspect Tool Support.
- Inspect View: Properly wrap log configuration values in evaluation header.
- Inspect View: Support for displaying and navigating directories of evaluation logs.
- Inspect View: Improved handling of agent handoffs in transcript outline view.
- Inspect View: Use numerical rather the correct/incorrect UI for scores with 0/1 values.
- Bugfix: Prevent concurrent accesses of eval event database from raising lock errors.
- Bugfix: Fix infinite recursion edge case in _flatten_exception.

## 0.3.108 (25 June 2025)

- Bugfix: Don't raise error on Anthropic cited_text not being a `str`.

## 0.3.107 (24 June 2025)

- Bugfix: Shield critical shutdown code from cancel scope.

## v0.3.106 (21 June 2025)

- OpenAI: Use prefix matching when detecting compatible models for `web_search()`.
- Groq: Capture `executed_tools` field as model output metadata.
- ReAct agent: Always send `str` returned from `on_continue` to the model (formerly this was only done if there were no tool calls).
- Web Search: Added provider for Perplexity's internal web search tool.
- Eval: Wrap eval execution in TaskGroup.
- Bugfix: Remove correlated reasoning content items when removing submit tool calls from ChatMessageAssistant instances in multi-agent scenarios.

## v0.3.105 (17 June 2025)

- [background()](https://inspect.aisi.org.uk/agent-custom.html#background) function for executing work in the background of the current sample.
- [sandbox_service()](https://inspect.aisi.org.uk/agent-custom.html#sandbox-service) function for making available methods to a sandbox for calling back into the main Inspect process.
- [sample_limits()](https://inspect.aisi.org.uk/errors-and-limits.html#query-usage) function for determining the current status of sample limits.
- React agent: Only do substitution on parts of the prompt that may contain a {submit} reference.
- Agent handoff: Ensure that handoff tool call responses immediately follow the call.
- Agent handoff: Only print handoff agent prefix if there is assistant message content.
- Subprocess: Ensure that streams are drained when a cancellation occurs (prevent hanging on calls with large output payloads).
- Eval log: Capture only limits that terminated the sample as `sample.limit` (as opposed to ones bound to context managers or agents).
- Inspect View: Display metadata for Chat Messages.
- Inspect View: Increase transcript outline font size.
- Inspect View: Add support for filtering by sample id, sample metadata.
- Bugfix: Eval set now correctly handles retries for tasks with defaulted args (regressed in v0.3.104).
- Bugfix: Use correct bindings for Claude v4 native `text_editor` tool; don't use native tool definition for Haiku 3.5 or Opus 3.0.  
- Bugfix: Restore preservation of `ContentReasoning` blocks for Gemini (regressed in v0.3.104).
- Bugfix: Dataset shuffling now works correctly with `seed` of 0.

## v0.3.104 (12 June 2025)

- Web Search: Added provider for Anthropic's internal web search tool.
- Web Search: Added provider for [Exa](https://exa.ai/exa-api) Search API.
- Web Search: Added provider for Google's [Grounding with Google Search](https://ai.google.dev/gemini-api/docs/grounding) .
- Mistral: Support for capturing reasoning blocks for magistral models.
- Add [Perplexity](https://inspect.aisi.org.uk/providers.html#perplexity) model provider.
- ChatMessage: Add `metadata` field for arbitrary additional metadata.
- Content: Added `ContentData` for model specific content blocks.
- Citations: Added `Citation` suite of types and included citations in `ContentText` (supported for OpenAI and Anthropic models).
- Eval log: `task_args` now includes defaulted args (formerly it only included explicitly passed args).
- Eval set: `retry_connections` now defaults to 1.0 (resulting in no reduction in connections across passes).
  OpenAI: Work around OpenAI Responses API issue by filtering out leading consecutive reasoning blocks.
- OpenAI compatible provider: Substitute `-` with `_` when looking up provider environment variables.
- MCP: Update to types in latest release (1.9.4, which is now required).
- Added development container (`.devcontainer`) configuration.
- `trim_messages()` now removes any trailing assistant message after compaction.
- Task display: Ensure that full path to log file is always displayed (wrap as required).
- Task display: Wrap scorers and scores in the task detail display.
- Inspect View: Add support for displaying citations for web searches in the transcript.
- Inspect View: Correctly update browser URL when navigation between samples.
- Bugfix: Properly honor `responses_api=False` when pass as an OpenAI model config arg.
- Bugfix: Limits passed to handoffs can be used multiple times (if agent is handed off to multiple times).
- Bugfix: Replace invalid surrogate characters when serializing strings to JSON.
- Bugfix: Prevent error writing Nan values to the `logs.json` summary file during bundling.

## v0.3.103 (06 June 2025)

- Eval set: Do not read full eval logs into memory at task completion.

## v0.3.102 (05 June 2025)

- OpenAI: Use responses API for codex models.
- Bugfix: Temporarily revert change to eval set header reading to investigate regression.

## v0.3.101 (05 June 2025)

- Eval set: Default `max_tasks` to the greater of 4 and the number of models being evaluated.
- Eval set: Do not read full eval logs into memory at task completion.
- pass_at_k: Treat threshold as the the minimum inclusive value for passing (rather than checking equality)
- Web search: Include links specified by providers in the results.
- Inspect View: Display sample id & epoch in sample dialog title bar.
- Inspect View: Don't open sample dialog when simply navigating the sample list.
- Inspect View: Fix error that could occur when determine transcript outline collapse state.
- Inspect View: Show the correct sample when opening a sample from a sorted list.
- Bugfix: Ensure that dataset shuffle_choices=True always uses a distinct random seed.
- Bugfix: Don't attempt to use OpenAI's web search preview against models that are known to not support it.

## v0.3.100 (01 June 2025)

- [time_limit()](https://inspect.aisi.org.uk/errors-and-limits.html#time-limit) and [working_limit()](https://inspect.aisi.org.uk/errors-and-limits.html#working-limit) context managers for scoped application of time limits.
- Abiliy to query current usage for scoped limits (e.g. time or tokens).
- Added native OpenAI web search to [web_search()](https://inspect.aisi.org.uk/tools-standard.html#sec-web-search) tool.
- Limit `docker compose` concurrency to 2 * os.cpu_count() by default (override with `INSPECT_DOCKER_CLI_CONCURRENCY`).
- ReAct agent: Only send custom `on_continue` message to the model if the model made no tool calls.
- Tool calling: Support for `Enum` types in tool arguments.
- AzureAI: Automatically fold user and tool messages for Mistral models.
- Task display: Simplify task display for `plain` mode (no outline, don't expand tables to console width).
- Task display: Truncate task config to prevent overflow (collapse dicts, limit individual values to 50 chars, limit overall output to 500 chars).
- Task display: Always show the sample init event in the task transcript display.
- Task display: Fix mouse support on ghostty (and possibly other terminals).
- Inspect View: Outline view for transcript which enables high level navigation to solvers, agents, scorers, etc.
- Inspect View: Fix an issue that prevented the display of the viewer in VSCode when the viewer tab was moved to the background.
- Inspect View: Don't error when metadata contains null values.

## v0.3.99 (22 May 2025)

- Exported `view()` function for running Inspect View from Python.
- Always return tasks in the same order they were passed to `eval()` or `eval_set()`.
- Google: Updated required version of `google-genai` to 1.16.1 (which includes support for reasoning summaries and is now compatible with the trio async backend).
- Anthropic: More flexible detection of "overloaded_error" for retires.
- Inspect View: Improve text zooming and wrapping when rendering sample errors.
- Inspect View: Preserve log mtime-ordering in the bundle output directory

## v0.3.98 (18 May 2025)

- Google: Disable reasoning when `reasoning_tokens` is set to 0.
- Temporarily pin to textual < 3.0.0 to work around event loop breakage.
- CLI display: improve performance of sample rendering by only rendering the 10 most recent events.
- Inspect View: Improve sample score column layout, markdown render explanation.

## v0.3.97 (16 May 2025)

- React agent: Use of `submit()` tool is now [optional](https://inspect.aisi.org.uk/react-agent.html).
- Agents: `is_agent()` typeguard function for checking whether an object is an `Agent`.
- Anthropic: Show warning when generation config incompatible with extended thinking is used (affects `temperature`, `top_p`, and `top_k`).
- AzureAI: Don't include `tools` or `tool_choice` in  requests when emulating tool calling (avoiding a 400 error).
- AzureAI: Accept `<tool_calls>` plural from Llama models (as it sometimes uses this instead of `<tool_call>`).
- AzureAI: Correctly handle tool calls with no arguments.
- Eval retry: Improve error message when attempting to retry tasks in packages that have not been registered.
- Warn when a passed `--sample-id` is not found in the target dataset (raise error if there are no matches at all).
- Dataframes: [parallel](https://inspect.aisi.org.uk/dataframe.html#parallel-reading) option to read samples in parallel using multiprocessing.
- Dataframes: Include underlying `EvalLog` and `Exception` in `ColumnError`.
- Dataframes: Use native pyarrow column storage with pd.NA for missing values.
- Inspect View: Improve the performance and memory efficiency of the viewer when viewing large samples with long, complex transcripts.
- Inspect View: Improve the performance of the viewer when viewing large, complex sample or task metadata.
- Inspect View: Live display of subtask, tool and other child events when viewing a running evaluation.
- Inspect View: Transcript rendering improvements including less complex overall layout, more collapsible entities, and improved rendering of sandbox events, tool calls, and other events.
- Inspect View: Message rendering improvement including coloring user messages, reducing layout complexity, and other minor improvements.
- Inspect View: Render metadata for samples and tasks as an interactive tree.
- Inspect View: When deployed via `inspect view bundle`, support linking to individual transcript events or messages.
- Inspect View: Reduce the maximum size of the header (before it is collapsed) when evals have large numbers of metrics.
- Bugfix: More robust handling of non-529 "overloaded_error" for Anthropic.
- Bugfix: More robust handling of no result returned from tool call.

## v0.3.96 (13 May 2025)

- Dataframes: `events_df()` function, improved message reading, log filtering, don't re-sort passed logs
- Model Context Protocol: Upgrade sandbox client to typing changes made in v1.8.0 of `mcp` package.
- vLLM/SGLang: Fix dynamic port binding for local server on Mac OS X.
- React Agent: Improve continue prompt to remind the model to include the answer in their call to `submit()`.
- Inspect View: Properly sort samples by score even when there are samples with errors.
- Inspect View: Allow filtering of samples by score when evals are running.

## v0.3.95 (10 May 2025)

- [Dataframe](https://inspect.aisi.org.uk/dataframe.html) functions for reading dataframes from log files.
- Web Search: Added provider for [Tavily](https://inspect.aisi.org.uk/tools-standard.html#tavily-provider) Research API.
- Multiple Choice: `max_tokens` option to control tokens used for `generate()`.
- Don't enforce sample `working_limit` after solvers have completed executing (matching behavior of other sample limits).
- Only pass `user` parameter on to sandboxes if is not `None` (eases compatibility with older sandbox providers).
- Anthropic: Retry when `type` in the error message body is "overloaded_error".
- Agent Bridge: Compatibility with `request()` method in v1.78.0 of `openai` package (now the minimum required version).
- Model Context Protocol: Update to typing changes made in v1.8.0 of `mcp` package (now the minimum required version).
- TaskState: `input_text` and `user_prompt` properties now read the last rather than first user message.
- Inspect View: Properly display 'more' options when content is collapsed.
- Inspect View: Fix issue that prevented filtering of sample list when viewing a running evaluation.
- Inspect View: Fix selection of specific metrics within scorers when a scorer produces more than one metric.
- Ignore OSError that occurs while rotating trace files.
- Restore logging `metadata` from `TaskState` rather than from `Sample`.
- Bugfix: Restore ability of operator to terminate the current sample in tool call approval.
- Bugfix: Ensure that "init" span is exited in the same async context when sandbox connection errors occur.
- Bugfix: Protect against no `thought` argument being passed to `think()` tool.
- Bugfix: Correct handling of `text_editor()` tool for Claude Sonnet 3.5.

## v0.3.94 (06 May 2025)

- [span()](https://inspect.aisi.org.uk/agent-custom.html#grouping-with-spans) function for grouping transcript events.
- [collect()](https://inspect.aisi.org.uk/agent-custom.html#grouping-with-spans) function for enclosing parallel tasks in spans.
- [Event tree](https://inspect.aisi.org.uk/reference/inspect_ai.log.html#event-tree) functions for organising transcript events into a tree of spans.
- `inspect log convert` now always fully re-writes log files even of the same format (so that e.g. sample summaries always exist in the converted logs).
- React agent: `answer_only` and `answer_delimiter` to control how submitted answers are reflected in the assistant message content.
- Python tool: Execute using a bash login shell for consistency of Python versions across `bash()` and `python()` tools.
- Task display: Realtime display of events that occur within tool calls and subtasks.
- Multiple choice: Support for more than 26 choices.
- Bugfix: Ensure that each MCP server gets its own cached tool list.

## v0.3.93 (01 May 2025)

- [Scoped Limits](https://inspect.aisi.org.uk/errors-and-limits.html#scoped-limits) for enforcing token and message limits using a context manager.
- [Agent Limits](https://inspect.aisi.org.uk/errors-and-limits.html#agent-limits) for enforcing token and message limits for agent execution.
- Enhanced `bash_session()` tool to provide richer interface to model and to support interactive sessions (e.g. logging in to a remote server).
- [read_eval_log_sample_summaries()](https://inspect.aisi.org.uk/eval-logs.html#summaries) function for reading sample summaries (including scoring) from eval logs.
- Updated [vLLM](https://inspect.aisi.org.uk/providers.html#vllm) provider to use local server rather than in process `vllm` package (improved concurrency and resource utilization).
- New [SGLang](https://inspect.aisi.org.uk/providers.html#sglang) provider (using similar local server architecture as vLLM provider).
- Anthropic: Added `streaming` model argument to control whether streaming API is used (by default, streams when using extended thinking).
- `--sample-id` option can now include task prefixes (e.g. `--sample-id=popularity:10,security:5)`).
- Improved write performance for realtime event logging.
- `--no-log-realtime` option for disabling realtime event logging (live viewing of logs is disabled when this is specified).
- Packaging: Exclude `_resources` directories from package (reduces pressure on path lengths for Windows).
- Inspect View: Split info tab into task, models, and info for improved layout.
- Bugfix: Avoid validation errors when loading old log files which contain "output_limit" tool errors.

## v0.3.92 (26 April 2025)

- OpenAI: In responses API, don't pass back assistant output that wasn't part of the output included in the server response (e.g. output generated from a call to a `submit()` tool).
- Bugfix: Correctly pass tool arguments back to model for OpenAI responses API.

## v0.3.91 (26 April 2025)

- Support for using tools from [Model Context Protocol](https://inspect.aisi.org.uk/tools-mcp.html) providers.
- New [retry_on_error](https://inspect.aisi.org.uk/errors-and-limits.html#sample-retries) option to enable sample level retry of errors (retries occur immediately rather than waiting until the next full eval retry).
- OpenAI: [reasoning_summary](https://inspect.aisi.org.uk/reasoning.html#reasoning-history) generation option for reasoning models.
- OpenAI: `responses_store` model argument to control whether the `store` option is enabled (it is enabled by default for reasoning models to support reasoning playback).
- OpenAI: Support for [flex processing](https://inspect.aisi.org.uk/providers.html#flex-processing), which provides lower inference costs in exchange for slower response times and occasional resource unavailability (added in v1.75.0, which is now required).
- OpenAI: Responses API is now used by default for all reasoning models.
- OpenAI: Automatically alias reserved internal tool names (e.g. `python`) for responses API.
- Anthropic: Warn only once if unable to call count_tokens() for a model.
- Google: Update to 1.12.1 of `google-genai` (which is now required).
- Google: Support for `reasoning_tokens` option for Gemini 2.5 models.
- Grok: Support for `reasoning_effort` option and capturing reasoning content.
- OpenRouter: Forward `reasoning_effort` and `reasoning_tokens` to `reasoning` field.
- Model API: `ToolSource` for dynamic tools inputs (can be used in calls to `model.generate()` and `execute_tools()`)
- ReAct Agent: Ability to fully repleace the default `submit()` tool.
- Human Agent: Added `user` parameter for running the human agent cli as a given user.
- Scoring: Support for multimodal inputs to `model_graded_qa()` and `model_graded_fact()`.
- Scoring: Handle parsing unicode fractions when evaluating numeric input for `match()` scorer.
- Scoring: Add `sample_metadata_as()` method to `SampleScore`.
- Sandbox API: Added `user` parameter to `connection()` method for getting connection details for a given user.
- Docker: Register samples for cleanup immediately (so they are still cleaned up even if interrupted during startup).
- Docker: Support sample metadata interpolation for image names in compose files.
- Tool calling: Support for additional types (`datetime`, `date`, `time`, and `Set`)
- Log API: Functions for reading/writing eval logs can now take a `Path`.
- Registry: Evaluate string annotations when creating registry objects.
- Error handling: Added `--traceback-locals` CLI option to print values of local variables in tracebacks.
- Error handling: Fully unwrap inner errors from exception groups for reporting.
- Inspect View: Support for viewing logs in Google Cloud Storage (gc://).
- Inspect View: Improved display of reasoning blocks.
- Inspect View: Improved display and layout of transcript and events.
- Inspect View: Improved Tool input and output display.
- Inspect View: Improved display of sample input, target, answer, and scoring information (improve column width behavior).
- Inspect View: Add support for linking to logs, specific log tabs, individual samples, and sample tabs within samples.
- Inspect View: Collapse sample init view by default.
- Inspect: Properly store and restore NaN values when viewing logs in VSCode.
- Documentation: Update tutorial to use HuggingFaceH4/MATH-500 as math dataset.
- Documentation: Add scorer.py example that uses the expression_equivalence custom scorer from the tutorial.
- Bugfix: Correct parsing of `CUDA_VISIBLE_DEVICES` environment variable for vLLM provider
- Bugfix: Don't require saved response message id for openai assistant messages.
- Bugfix: Don't show empty `<think>` tag in conversation view if there is no reasoning content.
- Bugfix: Properly handle multiple reasoning blocks and empty reasoning summaries in OpenAI responses API.
- Bugfix: Tolerate assistant messages with no internal representation in Open AI responses API.
- Bugifx: Correct reporting of seconds until next retry for model generate calls.

## v0.3.90 (21 April 2025)

- Inspect View: Collapse user messages after 15 lines by default.
- Inspect View: Improved spacing between transcript events.
- Bugfix: Prevent duplicate sample init events in transcript.
- Bugfix: Properly collapse initialization events in the transcript.
- Bugfix: Properly pre-wrap source code in the transcript.

## v0.3.89 (17 April 2025)

- [Model Roles](https://inspect.aisi.org.uk/models.html#model-roles) for creating aliases to models used in a task (e.g. "grader", "red_team", "blue_team", etc.)
- New [openai-api](https://inspect.aisi.org.uk/providers.html#openai-api) model provider for interfacing with arbitrary services that have Open AI API compatible endpoints.
- ReAct Agent: [truncation](https://inspect.aisi.org.uk/agents.html#truncation) option to trim conversation messages when the model context window is exceeded.
- ReAct Agent: Improve default `on_continue` message, including using a dynamic name for the submit tool.
- Agent Bridge: Add `metadata` field to bridge input for backward compatibility with solver-based bridge.
- Added `default` argument to `get_model()` to explicitly specify a fallback model if the specified model isn't found.
- Approval: Approvers now take `history` argument (rather than `TaskState`) to better handle agent conversation state.
- Anthropic: Update string matching to correctly handle BadRequestErrors related to prompt + max_tokens being too long.
- Google: Return "(no content)" when a generate call results in no completion choices.
- CloudFlare: Use OpenAI compatible REST endpoint for interface to models.
- Azure AI: Use `2025-03-01-preview` as default API version if none explicitly specified.
- Model API: `trim_messages()` function for pruning messages to fit within model context windows.
- Model API: Improved detection of context window overflow for Grok, Groq, and CloudFlare.
- Task Display: Show both provider and model name when concurrency context is not shared across all models for a given provider.
- Registry: Exported `registry_create()` function for dynamic creation of registry objects (e.g. `@task`, `@solver`, etc.).
- Remove `chdir` option from `@task` (tasks can no longer change their working directory during execution).
- `INSPECT_EVAL_LOG_FILE_PATTERN` environment variable for setting the eval log file pattern.
- Bugfix: Eval retry now works correctly for models with a service prefix (e.g. `openai/azure/model-name`).
- Bugfix: Correctly resolve approvers in the same source file as tasks.
- Bugfix: Ensure agent decorator resolves string annotations from `__future__` as needed.
- Bugfix: Correctly handle string `dict` keys that are numeric in store diffs.

## v0.3.88 (11 April 2025)

- Tools: Restore formerly required (but now deprecated) `type` field to `ToolCall`.
- Approval: Raise operator limit exceeded error for tool approval termination action.
- Anthropic: Don't include side count of `reasoning_tokens` in `total_tokens` (they are already included).
- Anthropic: Update string matching to correctly handle BadRequestErrors related to prompts being too long.

## v0.3.87 (10 April 2025)

- Eval: Fix an error when attempting to display realtime metrics for an evaluation.
- Log Viewer: Fix an error when displaying a running log with a null metric value.

## v0.3.86 (09 April 2025)

- Open AI: Treat `UnprocessableEntityError` as bad request so we can include the request payload in the error message.
- Eval Retry: Correctly restore model-specific generation config on retry.
- Inspect View: Resolve sample attachments before including in realtime event stream.
- Bugfix: Properly handle special characters in IDs during event database cleanup.

## v0.3.85 (08 April 2025)

- Remove support for `goodfire` model provider (dependency conflicts).
- React Agent: Enable specification of `description` without `name`.

## v0.3.84 (07 April 2025)

- Bugfix: Suppress link click behavior in vscode links.

## v0.3.83 (07 April 2025)

- Inspect View: [Live updates](https://inspect.aisi.org.uk/log-viewer.html#live-view) to running evaluation logs.
- [Agent](https://inspect.aisi.org.uk/agents.html) protocol and [inspect_ai.agent](https://inspect.aisi.org.uk/reference/inspect_ai.agent.html) module with new system for creating, composing, and executing agents.
- Scoring: New [grouped()](https://inspect.aisi.org.uk/scoring.html#metric-grouping) metric wrapper function, which applies a given metric to subgroups of samples defined by a key in sample metadata.
- Basic Agent: New `submit_append` option to append the submit tool output to the completion rather than replacing the completion (note that the new `react()` agent appends by default).
- Model API: New [execute_tools()](https://inspect.aisi.org.uk/reference/inspect_ai.model.html#execute_tools) function (replaces deprecated `call_tools()` function) which handles agent handoffs that occur during tool calling.
- Model API: `generate_loop()` method for calling generate with a tool use loop.
- Model API: Provide optional sync context manager for `Model` (works only with providers that don't require an async close).
- Anthropic: Add support for `tool_choice="none"` (added in v0.49.0, which is now required).
- Together AI: Updated `logprobs` to pass `1` rather than `True` (protocol change).
- Tools: `bash_session()` and `web_browser()` now create a distinct sandbox process each time they are instantiated.
- Computer Tool: Support for use of the native Open AI computer tool (available in the model `openai/computer-use-preview`)
- Task API: `task_with()` and `tool_with()` no longer copy the input task or tool (rather, they modify it in place and return it).
- Eval Set: Resolve tasks before each pass (ensure that each pass runs against an entirely new task instance).
- Eval Retry: Ability to retry any task in the registry, even if it has a custom `name` (save `registry_name` separately).
- Human Agent: Start task with clock paused and then automatically start it on container logins.
- Typed Store: `instance` option for `store_as()` for using multiple instances of a `StoreModel` within a sample.
- Typed Store: Raise error if attempting to embed a `StoreModel` within another `StoreModel`.
- Sandbox: New `sandbox_default()` context manager for temporarily changing the default sandbox.
- Docker: `write_file()` function now gracefully handles larger input file sizes (was failing on files > 2MB).
- Docker: Prevent low timeout values (e.g. 1 second) from disabling timeout entirely when they are retried.
- Display: Print warnings after task summaries for improved visibility.
- Inspect View: Fallback to content range request if initial HEAD request fails.
- Inspect View: Improve error message when view bundles are server from incompatible servers.
- Inspect View: Render messages in `user` and `assistant` solver events.
- Inspect View: Improved support for display of nested arrays.
- Inspect View: Improved rendering of complex scores and metrics.
- Inspect View: Properly handle filtering of dictionary scores.
- Inspect View: Render math in model input and output using katex.
- Inspect View: Improve sample score rendering (single scoring tab with scores rendered in a table).
- Inspect View: Improve sample count display in sample list footer.
- Inspect View: Properly refresh running evals when restoring from being backgrounded.
- Bugfix: Support for calling the `score()` function within Jupyter notebooks.
- Bugfix: Handle process lookup errors that can occur during timeout race conditions.
- Bugfix: Correctly capture and return logs from `eval()` when a cancellation occurs.
- Bugfix: Correctly handle custom `api_version` model argument for OpenAI on Azure.
- Bugfix: Correct handling for `None` passed to tool call by model for optional parameters.
- Bugfix: Cleanup automatically created `.compose.yml` when not in working directory.
- Bugfix: Prevent exception when navigating to sample that no longer exists in running samples display.

## v0.3.82 (02 April 2025)

- Bugfix: Correct handling of backward compatibility for inspect-web-browser-tool image.
- Bugfix: Eval now properly exits when `max_tasks` is greater than total tasks

## v0.3.81 (30 March 2025)

- Requirements: Temporarily upper-bound `rich` to < 14.0.0 to workaround issue.

## v0.3.80 (30 March 2025)

- Google: Compatibility with httpx client in `google-genai` >= 1.8.0 (which is now required).
- Mistral: Compatibility with tool call schema for `mistralai` >= v1.6.0 (which is now required).
- Inspect View: Correctly parse NaN values (use JSON5 for all JSON parsing)

## v0.3.79 (26 March 2025)

- Google: Compatibility with v1.7 of google-genai package (create client per-generate request)
- Bugfix: Properly record scorer and metrics when there are multiple tasks run in an eval.

## v0.3.78 (25 March 2025)

- OpenAI: Ensure that assistant messages always have the `msg_` prefix in responses API.

## v0.3.77 (25 March 2025)

- New [think()](https://inspect.aisi.org.uk/tools-standard.html#sec-think) tool that provides models with the ability to include an additional thinking step.
- OpenAI: Support for the new [Responses API](https://inspect.ai-safety-institute.org.uk/providers.html#responses-api) and [o1-pro](https://platform.openai.com/docs/models/o1-pro) models.
- OpenAI: Remove base64-encoded audio content from API call JSON in ModelEvent.
- AzureAI: Support for use of native [OpenAI](https://inspect.ai-safety-institute.org.uk/providers.html#openai-on-azure) and [Mistral](https://inspect.ai-safety-institute.org.uk/providers.html#mistral-on-azure-ai) clients using service qualifiers (e.g. `openai/azure/gpt-4o-mini` or `mistral/azure/Mistral-Large-2411`).
- OpenRouter: Handle "error" field in response object and retry for empty responses.
- Added `--metadata` option to eval for associating metadata with eval runs.
- Task display: Show reasoning tokens for models that report them.
- Anthropic: Include reasoning tokens in computation of total tokens
- Inspect View: Properly wrap tool input for non-code inputs like `think`.

## v0.3.76 (23 March 2025)

- [bash_session()](https://inspect.ai-safety-institute.org.uk/tools-standard.html#sec-bash-session) tool for creating a stateful bash shell that retains its state across calls from the model.
- [text_editor()](https://inspect.ai-safety-institute.org.uk/tools-standard.html#sec-text-editor) tool which enables viewing, creating and editing text files.
- Structured Output: Properly handle Pydantic BaseModel that contains other BaseModel definitions in its schema.
- OpenAI: Support for .wav files in audio inputs for gpt-4o-audio-preview.
- OpenAI: Strip 'azure' prefix from model_name so that model type checks all work correctly.
- OpenAI: Don't send `reasoning_effort` parameter to o1-preview (as it is not supported).
- Inspect View: Fix error sorting numeric or categorical score results.
- Inspect View: Properly wrap model API call text in the transcript.
- Bugfix: Only initialise display in eval_set if it wasn't initialised from the CLI
- Bugfix: Set the global log level based on the specified Inspect log level.
- Bugfix: Resolve issue when deserialising a SubtaskEvent from a log file which does not have a completed time.
- Bugfix: Fix unnecessary warnings about task arguments.
- Bugfix: When a task does not take a kwargs argument, only warn if the provided argument is not valid.

## v0.3.75 (18 March 2025)

- Model API: Specifying a default model (e.g. `--model`) is no longer required (as some evals have no model or use `get_model()` for model access).
- Tasks can now directly specify a `model`, and model is no longer a required axis for parallel tasks.
- Eval Set: Improved parallelisation in scheduler (all pending tasks are now run together rather than in model groups).
- Don't generate `id` for `ChatMessage` when deserialising (`id` is now `str | None` and is only populated when messages are directly created).
- Log: Support for zip64 extensions required to read some log files that are larger than 4GB.
- Anthropic: Provide `reasoning_tokens` for standard thinking blocks (redacted thinking not counted).
- Google: Improve checking of `APIError` status codes for retry.
- CLI: Added `--env` option for defining environment variables for the duration of the `inspect` process.
- Inspect View: Fix issue generating diffs for nested arrays.
- Inspect View: Fix layout issue with sample error display in sample detail summary.
- Inspect View: Better support large eval files (in excess of 4GB).
- Inspect View: Correctly display 'None' when passed in tool calls.
- Inspect View: Fix 'Access Denied' error when using `inspect view` and viewing the log in a browser.
- Bugfix: Properly handle nested Pydantic models when reading typed store (`store_as()`) from log.
- Bugfix: Enable passing `solver` list to `eval()` (decorate `chain` function with `@solver`).
- Bugfix: Support deserializing custom sandbox configuration objects when said sandbox plugin is not installed.
- Bugfix: Fix error in sample filtering autocomplete (could cause autocomplete to fail and show an error in js console).

## v0.3.74 (15 March 2025)

- Bugfix: Exclude chat message `id` from cache key (fixes regression in model output caching).

## v0.3.73 (14 March 2025)

- Constrain model output to a particular JSON schema using [Structured Output](https://inspect.aisi.org.uk/structured.html) (supported for OpenAI, Google, and Mistral).
- New "HTTP Retries" display (replacing the "HTTP Rate Limits" display) which counts all retries and does so much more consistently and accurately across providers.
- The `ModelAPI` class now has a `should_retry()` method that replaces the deprecated `is_rate_limit()` method.
- The "Generate..." progress message in the Running Samples view now shows the number of retries for the active call to `generate()`.
- New `inspect trace http` command which will show all HTTP requests for a run.
- More consistent use of `max_retries` and `timeout` configuration options. These options now exclusively control Inspect's outer retry handler; model providers use their default behaviour for the inner request, which is typically 2-4 retries and a service-appropriate timeout.
- Improved async implementation using AnyIO (can now optionally run Trio rather than asyncio as the [async backend](https://inspect.aisi.org.uk/parallelism.html#async-backends)).
- Agent Bridge: Correct handling for `tool_choice` option.
- Model API: `ChatMessage` now includes an `id` field (defaults to auto-generated uuid).
- OpenAI: More flexible parsing of content parts (some providers omit the "type" field); support for "reasoning" content parts.
- Anthropic: Retry api connection errors and remote protocol errors that occur during streaming.
- Mistral: Update to new Mistral API (v1.5.1 of `mistralai` is now required).
- Logging: Inspect no longer sets the global log level nor does it allow its own messages to propagate to the global handler (eliminating the possibility of duplicate display). This should improve compatibility with applications that have their own custom logging configured.
- Tasks: For filesystem based tasks, no longer switch to the task file's directory during execution (directory switching still occurs during task loading). Specify `@task(chdir=True)` to preserve the previous behavior.
- Bugfix: Fix issue with deserializing custom sandbox configuration objects.
- Bugfix: Handle `parallel_tool_calls` correctly for OpenAI models served through Azure.

## v0.3.72 (03 March 2025)

- Computer: Updated tool definition to match improvements in Claude Sonnet 3.7.

## v0.3.71 (01 March 2025)

- Anthropic: Support for [extended thinking](https://inspect.aisi.org.uk/reasoning.html#claude-3.7-sonnet) features of Claude Sonnet 3.7 (minimum version of `anthropic` package bumped to 0.47.1).
- Reasoning: `ContentReasoning` type for representing model reasoning blocks.
- Reasoning: `reasoning_tokens` for setting maximum reasoning tokens (currently only supported by Claude Sonnet 3.7)
- Reasoning: `reasoning_history` can now be specified as "none", "all", "last", or "auto" (which yields a provider specific recommended default).
- Web Browser: [Various improvements](https://github.com/UKGovernmentBEIS/inspect_ai/pull/1314) to performance and robustness along with several bug fixes.
- OpenAI: Provide long connection (reasoning friendly) socket defaults in http client
- OpenAI: Capture `reasoning_tokens` when reported.
- OpenAI: Retry on rate limit requests with "Request too large".
- OpenAI: Tolerate `None` for assistant content (can happen when there is a refusal).
- Google: Retry requests on more HTTP status codes (selected 400 errors and all 500 errors).
- Event Log: Add `working_start` attribute to events and `completed` and `working_time` to model, tool, and subtask events.
- Human Agent: Add `task quit` command for giving up on tasks.
- Human Agent: Don't emit sandbox events for human agent
- Inspect View: Improve rendering of JSON within logging events.
- Inspect View: Improve virtualized rendering of Sample List, Sample Transcript, and Sample Messages.
- Task Display: Let plugins display counters ('rich' and 'full' display modes only).
- Inspect View: Fix layout issues with human agent terminal session playback.
- Inspect View: Improve tool input / output appearance when rendered in VSCode.
- Inspect View: Display reasoning tokens in model usage for the samples and for the complete eval.
- Inspect View: Improve model api request / response output when rendered in VSCode.
- Inspect View: Improve rendering of some tool calls in the transcript.
- Bugfix: Fix audio and video inputs for new Google GenAI client.
- Bugfix: Ensure that token limits are not enforced during model graded scoring.
- Bugfix: Catch standard `TimeoutError` for running shell commands in the computer tool container.
- Bugfix: Correct combination of consecutive string based user messages for Anthropic provider.

## v0.3.70 (25 February 2025)

- [working_limit](https://inspect.aisi.org.uk/setting-limits.html#working-limit) option for specifying a maximum working time (e.g. model generation, tool calls, etc.) for samples.
- Added `SandboxEvent` to transcript for recording sandbox execution and I/O.
- Sandboxes: `as_type()` function for checked downcasting of `SandboxEnvironment`
- Remove root logging handlers upon Inspect logger initialisation (as they result in lots of log spam if left installed).
- Only explicitly set `state.completed=True` when entering scoring (`basic_agent()` no longer sets `completed` so can be used in longer compositions of solvers).
- Add `uuid` property to `TaskState` and `EvalSample` (globally unique identifier for sample run).
- Add `cleanup` to tasks for executing a function at the end of each sample run.
- Agent `bridge()` is now compatible with the use of a custom `OPENAI_BASE_URL`.
- Mistral: Bump required version of `mistralai` package to 1.5 (required for `working_limit`).
- Truncate tracebacks included in evaluation log to a maximum of 1MB.
- Compatibility with textual version 2.0 (remove upper bound).
- Align with HF datasets `fsspec` version constraints to avoid pip errors when installing alongside `datasets`.
- Bugfix: Fix issue with tools that had an ordinary `dict` as a parameter.
- Bugfix: Print the correct container `sample_id` for `--no-sandbox-cleanup`.

## v0.3.69 (20 February 2025)

- Google provider updated to use the [Google Gen AI SDK](https://googleapis.github.io/python-genai/), which is now the recommended API for Gemini 2.0 models.
- Task display: Use cooperative cancellation for cancel buttons in task display.
- Task display: Print task progress every 5 seconds for 'plain' display mode.
- Task display: Handle click on running samples tab when there is no transcript.
- Docker: Print stderr from `compose up` when no services startup successfully.
- Docker: Print sample id and epoch for each container when using `--no-sandbox-cleanup`
- Mistral: Create and destroy client within generate.
- Inspect View: Fix display of score dictionaries containing boolean values
- Bugfix: Catch standard `TimeoutError` for subprocess timeouts (ensure kill/cleanup of timed out process).

## v0.3.68 (19 February 2025)

- Task display: Improve spacing/layout of final task display.
- Textual: speicfy broader range of compatible versions (v0.86.2 to v1.0.0)

## v0.3.67 (18 February 2025)

- Memoize calls to `get_model()` so that model instances with the same parameters are cached and re-used (pass `memoize=False` to disable).
- Async context manager for `Model` class for optional scoped usage of model clients.
- New `assistant_message()` solver.
- Prompt templates: Ignore template placeholders that don't map to passed parameters in `prompt_template()`, and system/user/assistant solvers.
- Google: Handle system messages with content lists and input with system but no user messages.
- Google: Ensure that a completion choice is provided even when none are returned by the service.
- Inspect View: Improve the display of subtasks with no inputs or events.
- Inspect View: Fix transcript display of phantom subtask or other phantom events.
- Inspect View: Fix formatting issues in sample error display
- Bugfix: Raise error for empty dataset (rather than providing a dummy sample).
- Bugfix: Specify markup=False for textual static controls (stricter parser in textual 2.0 leading to exceptions).
- Bugfix: Temporarily pin to textual==1.0.0 while they chase all of their regressions in 2.0

## v0.3.66 (17 February 2025)

- Docker: Correct compose file generation for Dockerfiles w/ custom stem or extension.
- Escape brackets when rendering task config (another textual 2.0 fix)

## v0.3.65 (16 February 2025)

- Compatibility with textual 2.0 (which had several breaking changes).
- Inspect View: Improve scorer display formatting.
- Bugfix: Inspect view now correctly renders arrays with embedded `null` values.
- Bugfix: Inspect view now correctly handles scorers with no metrics.

## v0.3.64 (14 February 2025)

- [Reference documentation](https://inspect.aisi.org.uk/reference/) for Python API and CLI commands.
- Add support for [clustered standard errors](https://inspect.aisi.org.uk/scorers.html#clustered-standard-errors) via a new `cluster` parameter for the `stderr()` metric.
- Improvements to [scoring workflow](https://inspect.aisi.org.uk/scorers.html#sec-scorer-workflow) (`inspect score` command and `score()` function).
- Metrics now take `list[SampleScore]` rather than `list[Score]` (previous signature is deprecated but still works with a warning).
- Use a sample adjustment for the `var()` metric.
- Google: Speculative fix for completion candidates not being returned as a list.
- Python and Bash tools: Add `sandbox` argument for running in non-default sandboxes.
- Transcript: Log `ScoreEvent` (with `intermediate=True`) when the `score()` function is called.
- Transcript: Add `source` field to `InfoEvent` and use it for events logged by the human agent.
- Docker: Support Dockerfiles with `.Dockerfile` extension.
- Docker: Raise error when there is an explicitly configured `container_name` (incompatible with epochs > 1).
- Docker: Dynamically set `compose up` timeout when there are `healthcheck` entries for services.
- Log: Validate that `log_dir` is writeable at startup.
- Log: Write eval config defaults into log file (rather than `None`).
- Bugfix: Always honor level-level-transcript setting for transcript logging.
- Bugfix: Fix some dynamic layout issues for sample sandbox view.

## v0.3.63 (07 February 2025)

- Add [OpenRouter](https://inspect.aisi.org.uk/providers.html#openrouter) model provider.
- Inspect View: Convert codebase from JS/Preact to Typescript/React
- Add `shuffle_choices` to dataset and dataset loading functions. Deprecate `shuffle` parameter to the `multiple_choice` solver.
- Add `stop_words` param to the `f1` scorer. `stop_words` will be removed from the target and answer during normalization.
- Tools: Handle return of empty list from tool calls.
- Computer: Moved out of beta (i.e. from `inspect_ai.tool.beta` into `inspect_ai.tool`).
- Sandboxes: Docker now uses `tee` for write_file operations.
- Inspect View: Handle Zip64 zip files (for log files greater than 4GB)
- Bugfix: Change `type` parameter of `answer()` to `pattern` to address registry serialisation error.
- Bugfix: Restore printing of request payloads for 400 errors from Anthropic.
- Bugfix: Log transcript event for solver provided scores (improves log viewer display of solver scoring)

## v0.3.62 (03 February 2025)

- Various improvements for [reasoning models](https://github.com/UKGovernmentBEIS/inspect_ai/pull/1229) including extracting reasoning content from assistant messages.
- OpenAI: Handle `reasoning_effort`, `max_tokens`, `temperature`, and `parallel_tool_calls` correctly for o3 models.
- OpenAI: Map some additional 400 status codes to `content_filter` stop reason.
- Anthropic: Handle 413 status code (Payload Too Large) and map to `model_length` StopReason.
- Tasks: Log sample with error prior to raising task-ending exception.
- Python: Enhance prompt to emphasise that it is a script rather than a notebook.
- Computer: Various improvements to image including desktop, python, and VS Code configuration.
- Bugfix: Don't download full log from S3 for header_only reads.

## v0.3.61 (31 January 2025)

- Computer: Enable viewing computer tool's remote mouse cursor via VNC.
- Computer: Disable lock screen on from computer tool reference image.
- Limits: Amend `SampleLimitExceededError` with current `state` so that messages, etc. are preserved when limits are hit.
- Tools: Properly handle image dispatching when multiple tool calls are made by assistant.
- Anthropic: Raise error on 400 status not identified as model_length or content_filter.
- Basic Agent: `incorrect_message` can now optionally be an async function.
- Bugfix: Remove `suffix` from `eval-set` CLI args.
- Bugfix: Only catch `Exception` from sandboxenv_init (allow cancelled to propagate)

## v0.3.60 (29 January 2025)

- [Agent Bridge](https://inspect.aisi.org.uk/agent-bridge.html) for integrating external agent frameworks with Inspect.
- [Goodfire](https://inspect.aisi.org.uk/models.html#goodfire) model provider.
- Add `@wraps` to functions wrapped by Inspect decorators to preserve type information.
- Hugging Face: Add support for stop sequences for HF models.
- Docker: More robust parsing of version strings (handle development versions).
- Vertex: Support for Anthropic models hosted on Vertex.
- OpenAI: Read `refusal` field from assistant message when provided.
- OpenAI: Use qualifiers rather than model args for OpenAI on other providers (`openai/azure`)
- Anthropic: Don't insert '(no content)' into canonical messages list (do only on replay)
- Anthropic: Use qualifiers rather than model args for Anthropic on other providers (`anthropic/bedrock`, `anthropic/vertex`).
- Anthropic: Support for `extra_body` model arg (for adding additional JSON properties to the request)
- Basic Agent: Append `tools` to `state` so that tools added in `init` are preserved.
- Scoring: Always provide half-again the sample time limit for scoring.
- Bugfix: Fix issue w/ approvals for samples with id==0.
- Bugfix: Use "plain" display when running eval_async() outside of eval().
- Bugfix: Fix issue with multiple scorers of the same type in a task.

## v0.3.59 (24 January 2025)

- Beta version of [computer()](https://inspect.aisi.org.uk/tools-standard.html#sec-computer) tool which models with a computer desktop environment.
- `user_message()` solver for appending parameterised user messages.
- `prompt_template()`, `system_message()` and `user_message()` solver now also include the sample `store` in substitution parameters.
- Limits: Enforce token and message limit at lower level (not longer required to check `state.completed` for limit enforcement).
- Limits: Enforce [custom limits](https://inspect.aisi.org.uk/errors-and-limits.html#custom-limit) for samples by raising `SampleLimitExceededError`.
- Tasks: Optional ability for solvers to [yield scores](https://inspect.aisi.org.uk/solvers.html#sec-scoring-in-solvers) for a task.
- Model API: Log model calls that result in bad request errors.
- Tools: `model_input` option that determines how tool call result content is played back to the model.
- Tools: Don't attempt to marshall arguments of dynamic `ToolDef` with `**kwargs: Any` (just pass them through).
- Log warning when a non-fatal sample error occurs (i.e. errors permitted by the `fail_on_error` option)
- Inspect View: allow filtering samples by compound expressions including multiple scorers. (thanks @andrei-apollo)
- Inspect View: improve rendering performance and stability for the viewer when viewing very large eval logs or samples with a large number of steps.
- Task display: Improved `plain` mode with periodic updates on progress, metrics, etc.
- Google: Update to v0.8.4 of google-generativeai (py.typed support and removal of logprobs generation options)
- Google: Support for string enums (e.g. `Literal["a", "b", "c"])`) in tool function declarations.

## v0.3.58 (16 January 2025)

- Support for [audio and video](https://inspect.aisi.org.uk/multimodal.html) inputs for Open AI and Google Gemini models.
- Task display: Added Timeout Tool button for manually timing out a tool call.
- Task display: Automatically switch to "plain" mode when running in a background thread
- Sandboxes: Setup and initialisation errors are now handled at the sample level.
- Sandboxes: Increase setup script timeout to 5 minutes (from 30 seconds) and do not retry setup scripts (in case they aren't idempotent).
- Sandboxes: Add `timeout_retry` option (defaulting to `True`) to `exec()` function.
- Sandboxes: Add `type` and  optional `container` properties to `SandboxConnection`.
- Docker: Services which exit with status 0 during setup no longer cause an error.
- `task_with()` function for creating task variants.
- Added `--filter` argument to trace CLI commands for filtering on trace log message content.
- Print model conversations to terminal with `--display=conversation` (was formerly `--trace`, which is now deprecated).
- HuggingFace: Support models that don't provide a chat template (e.g. gpt2)
- Eval Set: Ensure that logs with status 'started' are retried.
- Rename the built in `bootstrap_std` metric to `bootstrap_stderr` (deprecate `bootstrap_std`)
- Bugfix: Fix duplication of summaries when eval log file is rewritten.

## v0.3.57 (09 January 2025)

- [Tracing API](https://inspect.aisi.org.uk/tracing.html#tracing-api) for custom trace logging.
- Inspect View: never truncate tool result images and display at default width of 800px.
- Inspect View: display tool error messages in transcript when tool errors occur.
- Inspect View: display any completed samples even if the task fails because of an error
- Inspect View: don't display the 'input' column heading if there isn't an input
- Open AI: Handle additional bad request status codes (mapping them to appropriate `StopReason`)
- Open AI: Use new `max_completion_tokens` option for o1 full.
- Web Browser: raise error when both `error` and `web_at` fields are present in response.
- Sandboxes: Apply dataset filters (limit and sample id) prior to sandbox initialisation.
- Docker: Prevent issue with container/project names that have a trailing underscore.
- Store: initialise `Store` from existing dictionary.
- Log: provide `metadata_as` and `store_as` typed accessors for sample metadata and store.
- Tool parameters with a default of `None` are now supported.
- More fine graned HTML escaping for sample transcripts displalyed in terminal.
- Bugfix: prevent errors when a state or storage value uses a tilde or slash in the key name.
- Bugfix: Include input in sample summary when the sample input contains a simple string.

## v0.3.56 (01 January 2025)

- [Human Agent](https://inspect.aisi.org.uk/human-agent.html) solver for human baselining of computing tasks.
- [Typed interfaces](https://inspect.aisi.org.uk/datasets.html) to `Sample` store and metadata using Pydantic models.
- [Approval policies](https://inspect.aisi.org.uk/approval.html#task-approvers) can now be defined at the `Task` level (`eval` level approval policies take precedence).
- Tools can now return `ContentText` and `ContentImage`.
- Move tool result images into subsequent user messages for models that don't support tools returning images.
- `SandboxConnection` that contains login information from sandboxes.
- `display_type()` function for detecting the current display type (e.g. "full", "rich", etc.)
- Trace: improved handling of `eval()` running in multiple processes at once (trace file per-process)
- Docker: don't apply timeouts to `docker build` and `docker pull` commands.
- Bugfix: fix issue w/ `store.get()` not auto-inserting `default` value.

## v0.3.55 (29 December 2024)

- Bedrock: redact authentication model args from eval logs.
- OpenAI: warn when `temperature` is used with o1 models (as it is not supported).
- Bugfix: spread args for cache trace logging.

## v0.3.54 (26 December 2024)

- [Tracing](https://inspect.aisi.org.uk/tracing.html) for diagnosing runs with unterminated action (e.g. model calls, docker commands, etc.).
- Provide default timeout/retry for docker compose commands to mitigate unreliability in some configurations.
- Switch to sync S3 writes to overcome unreliability observed when using async interface.
- Task display: Added `--no-score-display` option to disable realtime scoring metrics.
- Bugfix: Fix failure to fully clone samples that have message lists as input.
- llama-cpp-python: Support for `logprobs`.

## v0.3.53 (20 December 2024)

- OpenAI: Support for o1 including native tool calling and `reasoning_effort` generation option.
- Task API: Introduce `setup` step that always runs even if `solver` is replaced.
- Bedrock: Support for tool calling on Nova models.
- Bedrock: Support for custom `model_args` passed through to `session.Client`.
- Bedrock: Support for `jpeg` images.
- Bedrock: Correct max_tokens for llama3-8b, llama3-70b models on Bedrock.
- Inspect View: Various improvements to appearance of tool calls in transcript.
- Task display: Ensure that widths of progress elements are kept consistent across tasks.
- Sandboxes: New `max_sandboxes` option for (per-provider) maximum number of running sandboxes.
- Sandboxes: Remove use of aiofiles to mitigate potential for threading deadlocks.
- Concurrency: Do not use `max_tasks` as a lower bound for `max_samples`.
- Log recorder: Always re-open log buffer for `eval` format logs.
- Bugfix: Proper handling of text find for eval raw JSON display
- Bugfix: Correct handling for `--sample-id` integer comparisons.
- Bugfix: Proper removal of model_args with falsey values (explicit check for `None`)
- Bugfix: Properly handle custom metrics that return dictionaries or lists
- Bugfix: Proper sample count display when retrying an evaluation
- Bugfix: Fix inability to define and run tasks in a notebook.

## v0.3.52 (13 December 2024)

- Eval: `--sample-id` option for evaluating specific sample id(s).
- Bedrock: Detect and report HTTP rate limit errors.
- Azure AI: Add `emulate_tools` model arg to force tool emulation (emulation is enabled by default for Llama models).
- Basic Agent: Add `max_tool_output` parameter to override default max tool output from generate config.
- Inspect View: Correct display of sample ID for single sample tasks.
- Trace: Show custom tool views in `--trace` mode.
- Bugfix: Support for dynamic metric names in realtime scoring display.

## v0.3.51 (13 December 2024)

- Bugfix: Task display fails to load when no scorers are defined for a task.

## v0.3.50 (12 December 2024)

- Tools: Improved typing/schema support (unions, optional params, enums).
- Tools: Added `append` argument to `use_tools()` for adding (rather than replacing) the currently available tools.
- Docker sandbox: Streamed reads of stderr/stdout (enabling us to enforce output limits for read_file and exec at the source).
- Sandbox API: Enable passing `BaseModel` types for sandbox `config` (formerly only a file path could be passed).
- Task display: Show all task scores in realtime (expand task progress to see scores).
- Task display: Show completed samples and align progress more closely to completed samples (as opposed to steps).
- Task display: Show sample messages/tokens used (plus limits if specified).
- Task display: Resolve issue where task display would lose mouse input after VS Code reload.
- Datasets: Validate that all IDs in datasets are unique (as several downstream problems occur w/ duplicate IDs).
- Inspect View: Fix issue with incorrectly displayed custom tool views.
- Human approval: Use fullscreen display (makes approval UI async and enables rapid processing of approvals via the `Enter` key).
- Added `input_panel()` API for adding custom panels to the fullscreen task display.
- Log recorder: Methods are now async which will improve performance for fsspec filesystems with async implementations (e.g. S3)
- Log recorder: Improve `.eval` log reading performance for remote filesystem (eagerly fetch log to local buffer).
- Add `token_usage` property to `TaskState` which has current total tokens used across all calls to `generate()` (same value that is used for enforcing token limits).
- Add `time` field to `ModelOutput` that records total time spent within call to ModelAPI `generate()`.
- Web browser: Remove base64 images from web page contents (prevent filling up model context with large images).
- Match scorer: If the target of a match isn’t numeric, ignore the numeric flag and instead use text matching (improved handling for percentages).
- Hugging Face: Support for native HF tool calling for Llama, Mistral, Qwen, and others if they conform to various standard schemas.
- Hugging Face: `tokenizer_call_args` dict to specify custom args during tokenization, such as `max_length` and `truncation`.
- Azure AI: Fix schema validation error that occurred when model API returns `None` for `content`.
- Display: Throttle updating of sample list based on number of samples.
- Display: Add explicit 'ctrl+c' keybinding (as textual now disables this by default).
- Bugfix: Correct rate limit error display when running in fullscreen mode.
- Bugfix: `hf_dataset` now explicitly requires the `split` argument (previously, it would crash when not specified).
- Bugfix: Prevent cascading textual error when an error occurs during task initialisation.
- Bugfix: Correctly restore sample summaries from log file after amend.
- Bugfix: Report errors that occur during task finalisation.
  
## v0.3.49 (03 December 2024)

- Logging: Only call CreateBucket on Amazon S3 when the bucket does not already exist.
- Improve cancellation feedback and prevent multiple cancellations when using fullscreen display.
- Inspect View: Prevent circular reference error when rendering complex tool input.
- Inspect View: Resolve display issue with sorting by sample then epoch.

## v0.3.48 (01 December 2024)

- [Realtime display](https://github.com/UKGovernmentBEIS/inspect_ai/pull/865) of sample transcripts (including ability to cancel running samples).
- Scoring: When using a dictionary to map metrics to score value dictionaries, you may now use globs as keys. See our [scorer documentation](https://inspect.aisi.org.uk/scorers.html#sec-multiple-scorers) for more information.
- `EvalLog` now includes a [location](https://github.com/UKGovernmentBEIS/inspect_ai/pull/872) property indicating where it was read from.
- Use [tool views](https://inspect.aisi.org.uk/approval.html#tool-views) when rendering tool calls in Inspect View.
- Consistent behavior for `max_samples` across sandbox and non-sandbox evals (both now apply `max_samples` per task, formerly evals with sandboxes applied `max_samples` globally).
- Log files now properly deal with scores that produce Nan. (fixes [#834](https://github.com/UKGovernmentBEIS/inspect_ai/issues/834))
- Bash tool: add `--login` option so that e.g. .bashrc is read before executing the command.
- Google: Support for tools/functions that have no parameters.
- Google/Vertex: Support for `logprobs` and other new 1.5 (002 series) options.
- AzureAI: Change default max_tokens for Llama models to 2048 (4096 currently yields an error w/ Llama 3.1).
- Mistral: Various compatibility changes for their client and tool calling implementation.
- Handle exponents in numeric normalisation for match, include, and answer scorers.
- hf_dataset: Added `cached` argument to control whether to use a previously cached version of the dataset if available (defaults to `True`).
- hf_dataset: Added `revision` option to load a specific branch or commit SHA (when using `revision` datasets are always revalidated on Hugging Face, i.e. `cached` is ignored).
- Log viewer: Display sample ids rather than indexes.
- Log viewer: Add timestamps to transcript events.
- Log viewer: Metadata which contains images will now render the images.
- Log viewer: Show custom tool call views in messages display.
- Bugfix: Correctly read and forward image detail property.
- Bugfix: Correct resolution of global eval override of task or sample sandboxes.
- Bugfix: Don't do eval log listing on background threads (s3fs can deadlock when run from multiple threads).

## v0.3.47 (18 November 2024)

- Basic agent: Ensure that the scorer is only run once when max_attempts = 1.
- Basic agent: Support custom function for incorrect_message reply to model.
- Tool calling: Execute multiple tool calls serially (some models assume that multiple calls are executed this way rather than in parallel).
- Google: Combine consecutive tool messages into single content part; ensure no empty text content parts.
- AzureAI: Create and close client with each call to generate (fixes issue w/ using azureai on multiple passes of eval).
- Bedrock: Migrate to the [Converse API](https://docs.aws.amazon.com/bedrock/latest/userguide/conversation-inference-supported-models-features.html), which supports many more features including tool calling and multimodal models.
- Scoring: When using a dictionary to map metrics to score value dictionaries, you may now use globs as keys. See our [scorer documentation](https://inspect.aisi.org.uk/scorers.html#sec-multiple-scorers) for more information.
- Sample limit events will now appear in the transcript if a limit (e.g. message, token, or time limit) halt a sample. The sample list and sample detail also display the limit, if applicable.

## v0.3.46 (12 November 2024)

- [eval](https://inspect.aisi.org.uk/eval-logs.html#sec-log-format) is now the default log format (use `--log-format=json` to use old format).
- Base 64 images are now logged by default for all log formats (disable with `--no-log-images`).
- The log viewer now properly displays sample errors in the sample list for `eval` format log files.
- Improve path handling when using `inspect log convert` to convert a single log file.
- Web browser tool: Subtasks now each have independent web browser sessions.
- Anthropic: Ensure that assistant messages created in generate never have empty content lists.
- Increase sandbox `exec()` output limit from 1 MiB to 10 MiB.

## v0.3.45 (11 November 2024)

- [time_limit](https://inspect.aisi.org.uk/setting-limits.html#sample-limits) option for specifying a maximum execution time for samples.
- [read_eval_log_samples()](https://inspect.aisi.org.uk/eval-logs.html#streaming) function for streaming reads of `.eval` log files.
- Mistral: Support for multi-modal models (requires v1.2 of mistralai package).
- Groq: Support for multi-modal models (requires v0.11.0 of groq package).
- AzureAI: Use Model Inference API (preview) for implementation of model client.
- Bedrock: Fix parsing of Bedrock Mistral Large 2407 responses
- Apply standard sample error handling (fail-on-error, etc.) when running scorers.
- Fix issue with correctly logging task_args for eval-set tasks which are interrupted.
- Move `INSPECT_DISABLE_MODEL_API` into `generate()` (as opposed to `get_model()`)
- Always treat `.eval` files as logs (don't apply file name pattern restrictions as we do with `.json`).
- Log model calls when model providers return bad request errors
- Better lay out large numbers of configuration and parameters when displaying log files.
- The log viewer now properly displays sample scores for running tasks.
- Add `metadata` field to `ModelOutput` and provide various fields for the Groq provider.

## v0.3.44 (04 November 2024)

- Revert change to single epoch reducer behavior (regressed some scoring scenarios).

## v0.3.43 (04 November 2024)

- New binary [log format](https://inspect.aisi.org.uk/eval-logs.html#sec-log-format) which yields substantial size and speed improvements (JSON format log files are still fully supported and utilities for converting between the formats are provided).
- [Grok](https://docs.x.ai/) model provider.
- [llama-cpp-python](https://llama-cpp-python.readthedocs.io/en/latest/) local model provider.
- Extensions: correctly load extensions in packages where package name differs from dist name.
- Added `--model-config`, `--task-config`, and `--solver-config` CLI arguments for specifying model, task, and solver args using a JSON or YAML config file.
- View: properly render complex score objects in transcript.
- Write custom tool call views into transcript for use by Inspect View.
- Use `casefold()` for case-insensitive compare in `includes()`, `match()`, `exact()`, and `f1()` scorers.
- OpenAI: eliminate use of `strict` tool calling (sporadically supported across models and we already internally validate).
- Mistral: fix bug where base_url was not respected when passing both an api_key and base_url.
- Don't include package scope for task name part of log files.
- Improve performance of write_file for Docker sandboxes.
- Use user_data_dir rather than user_runtime_dir for view notifications.
- Implement `read_eval_log_sample()` for JSON log files.
- Log the list of dataset sample IDs.
- Limit `SandboxEnvironment.exec()` output streams to 1 MiB. Limit `SandboxEnvironment.read_file()` to 100 MiB.
- Add `INSPECT_DISABLE_MODEL_API` environment variable for disabling all Model APIs save for mockllm.
- Add optional `tool_call_id` param to `ModelOutput.for_tool_call()`.
- Support all JSON and CSV dataset arguments in `file_dataset()` function.

## v0.3.42 (23 October 2024)

- [ToolDef](https://inspect.aisi.org.uk/tools-custom.html#sec-dynamic-tools) class for dynamically creating tool definitions.
- Added `--tags` option to eval for tagging evaluation runs.
- Added APIs for accessing sample event transcripts and for creating and resolving attachments for larger content items.
- Cleanup Docker Containers immediately for samples with errors.
- Support Dockerfile as config path for Docker sandboxes (previously only supported compose files).
- Anthropic: remove stock tool use chain of thought prompt (many Anthropic models now do this internally, in other cases its better for this to be explicit rather than implicit).
- Anthropic: ensure that we never send empty text content to the API.
- Google: compatibility with google-generativeai v0.8.3
- Llama: remove extraneous <|start_header_id|>assistant<|end_header_id|> if it appears in an assistant message.
- OpenAI: Remove tool call id in user message reporting tool calls to o1- models.
- Use Dockerhub aisiuk/inspect-web-browser-tool image for web browser tool.
- Use ParamSpec to capture types of decorated solvers, tools, scorers, and metrics.
- Support INSPECT_EVAL_MODEL_ARGS environment variable for calls to `eval()`.
- Requirements: add lower bounds to various dependencies based on usage, compatibility, and stability.
- Added `include_history` option to model graded scorers to optionally include the full chat history in the presented question.
- Added `delimiter` option to `csv_dataset()` (defaults to ",")
- Improve answer detection in multiple choice scorer.
- Open log files in binary mode when reading headers (fixes ijson deprecation warning).
- Capture `list` and `dict` of registry objects when logging `plan`.
- Add `model_usage` field to `EvalSample` to record token usage by model for each sample.
- Correct directory handling for tasks that are imported as local (non-package) modules.
- Basic agent: terminate agent loop when the context window is exceeded.
- Call tools sequentially when they have opted out of parallel calling.
- Inspect view bundle: support for bundling directories with nested subdirectories.
- Bugfix: strip protocol prefix when resolving eval event content
- Bugfix: switch to run directory when running multiple tasks with the same run directory.
- Bugfix: ensure that log directories don't end in forward/back slash.

## v0.3.41 (11 October 2024)

- [Approval mode](https://inspect.aisi.org.uk/approval.html) for extensible approvals of tool calls (human and auto-approvers built in,  arbitrary other approval schemes via extensions).
- [Trace mode](https://inspect.aisi.org.uk/log-viewer.html) for printing model interactions to the terminal.
- Add `as_dict()` utility method to `Score`
- [Sample limits](https://inspect.aisi.org.uk/setting-limits.html#sample-limits) (`token_limit` and `message_limit`) for capping the number of tokens or messages used per sample ( `message_limit` replaces deprecated `max_messages`).
- Add `metadata` field to `Task` and record in log `EvalSpec`.
- Include datetime and level in file logger.
- Correct llama3 and o1 tool calling when empty arguments passed.
- Allow resolution of any sandbox name when there is only a single environment.
- Introduce `--log-level-transcript` option for separate control of log entries recorded in the eval log file
- Improve mime type detection for image content encoding (fixes issues w/ webp images).
- Fix memory leak in Inspect View worker-based JSON parsing.
- Add `fail_on_error` option for `eval_retry()` and `inspect eval-retry`.
- Defer resolving helper models in `self_critique()` and `model_graded_qa()`.
- Fix Docker relative path resolution on Windows (use PurePosixPath not Path)
- Restore support for `--port` and `--host` on Inspect View.

## v0.3.40 (6 October 2024)

- Add `interactive` option to `web_browser()` for disabling interactive tools (clicking, typing, and submitting forms).
- Provide token usage and raw model API calls for OpenAI o1-preview.
- Add support for reading CSV files of dialect 'excel-tab'.
- Improve prompting for Python tool to emphasise the need to print output.
- For `basic_agent()`, defer to task `max_messages` if none is specified for the agent (default to 50 is the task does not specify `max_messages`).
- Add optional `content` parameter to `ModelOutput.for_tool_call()`.
- Display total samples in Inspect View
- Prune `sample_reductions` when returning eval logs with `header_only=True`.
- Improved error message for undecorated solvers.
- For simple matching scorers, only include explanation if it differs from answer.

## v0.3.39 (3 October 2024)

- The sample transcript will now display the target for scoring in the Score Event (for newly run evaluations).
- Provide setter for `max_messages` on `TaskState`.
- Provide `max_messages` option for `basic_agent()` (defaulting to 50) and use it rather than any task `max_messages` defined.
- Improved implementation of disabling parallel tool calling (also fixes a transcript issue introduced by the original implementation).
- Improve quality of error messages when a model API key environment variable is missing.
- Improve prompting around letting the model know it should not attempt parallel web browser calls.

## v0.3.38 (3 October 2024)

- Rename `web_browser_tools()` to `web_browser()`, and don't export individual web browsing tools.
- Add `parallel` option to `@tool` decorator and specify `parallel=False` for web browsing tools.
- Improve prompting for web browser tools using more explicit examples.
- Improve prompting for `</tool_call>` end sequence for Llama models.
- Fix issue with failure to execute sample setup scripts.

## v0.3.37 (2 October 2024)

- Move evals into [inspect_evals](https://github.com/UKGovernmentBEIS/inspect_evals) package.

## v0.3.36 (2 October 2024)

- [Web Browser](https://inspect.aisi.org.uk/tools-standard.html#sec-web-browser) tool which provides a headless Chromium browser that supports navigation, history, and mouse/keyboard interactions.
- `auto_id` option for dataset readers to assign an auto-incrementing ID to records.
- Task args: don't attempt to serialise registry objects that don't have captured parameters.

## v0.3.35 (1 October 2024)

- Catch o1-preview "invalid_prompt" exception and convert to normal content_filter refusal.
- Terminate timed out subprocesses.
- Support 'anthropoic/bedrock/' service prefix for Anthropic models hosted on AWS Bedrock.
- Change score reducer behavior to always reduce score metadata to the value of the `metadata` field in the first epoch
- Improve task termination message (provide eval-retry prompt for tasks published in packages)
- Preserve type for functions decorated with `@task`.
- Various improvements to layout and display for Inspect View transcript.

## v0.3.34 (30 September 2024)

- Support for `max_tokens` on OpenAI o1 models (map to `max_completion_tokens`).
- Fix regression of log and debug options on `inspect view`
- Improved focus management for Inspect View
- Raise error if `epochs` is less than 1
- Improve code parsing for HumanEval (compatibility with Llama model output)

## v0.3.33 (30 September 2024)

- StopReason: Added "model_length" for exceeding token window and renamed "length" to "max_tokens".
- Capture solver input params for subtasks created by `fork()`.
- Option to disable ANSI terminal output with `--no-ansi` or `INSPECT_NO_ANSI`
- Add chain of thought option to `multiple_choice()` and export `MultipleChoiceTemplate` enumeration
- Allow Docker sandboxes configured with `x-default` to be referred to by their declared service name.
- Improved error messages for Docker sandbox initialisation.
- Improve legibility of Docker sandbox log entries (join rather than displaying as array)
- Display user message immediately proceeding assistant message in model call transcripts.
- Display images created by tool calls in the Viewer.
- Fix duplicated tool call output display in Viewer for Gemini and Llama models.
- Require a `max_messages` for use of `basic_agent()` (as without it, the agent could end up in an infinite loop).
- Load extension entrypoints per-package (prevent unnecessary imports from packages not being referenced).
- Track sample task state in solver decorator rather than solver transcript.
- Display solver input parameters for forked subtasks.
- Improvements to docker compose down cleanup: timeout, survive missing compose files.
- Always produce epoch sample reductions even when there is only a single epoch.
- Scores produced after being reduced retain `answer`, `explanation`, and `metadata` only if equal across all epochs.

## v0.3.32 (25 September 2024)

- Fix issue w/ subtasks not getting a fresh store() (regression from introduction of `fork()` in v0.3.30)
- Fix issue w/ subtasks that return None invalidating the log file.
- Make subtasks collapsible in Inspect View.
- Improved error reporting for missing `web_search()` provider environment variables.

## v0.3.31 (24 September 2024)

- Deprecated `Plan` in favor of `Solver` (with `chain()` function to compose multiple solvers).
- Added `max_tool_output` generation option (defaults to 16KB).
- Improve performance of `header_only` log reading (switch from json-stream to ijson).
- Add support for 0 retries to `eval-set` (run a single `eval` then stop).
- Tool calling fixes for update to Mistral v1.1. client.
- Always show `epochs` in task status (formerly wasn't included for multiple task display)
- Render transcript `info()` strings as markdown
- Eliminate log spam from spurious grpc fork message.
- Fix issue with hf_dataset shuffle=True not actually shuffling.
- Improved error handling when loading invalid setuptools entrypoints.
- Don't catch TypeError when calling tools (we now handle this in other ways)

## v0.3.30 (18 September 2024)

- Added `fork()` function to fork a `TaskState` and evaluate it against multiple solvers in parallel.
- Ensure that Scores produced after being reduced still retain `answer`, `explanation`, and `metadata`.
- Fix error when running `inspect info log-types`
- Improve scorer names imported from modules by not including the the module names.
- Don't mark messages read from cache with source="cache" (as this breaks the cache key)
- Add `cache` argument to `basic_agent()` for specifying cache policy for the agent.
- Add `cache` field to `ModelEvent` to track cache reads and writes.
- Compatibility with Mistral v1.1 client (now required for Mistral).
- Catch and propagate Anthropic content filter exceptions as normal "content_filter" responses.
- Fix issue with failure to report metrics if all samples had a score value of 0.
- Improve concurrency of Bedrock models by using aioboto3.
- Added [SWE Bench](https://github.com/UKGovernmentBEIS/inspect_evals/tree/main/src/inspect_evals/swe_bench), [GAIA](https://github.com/UKGovernmentBEIS/inspect_evals/tree/main/src/inspect_evals/gaia), and [GDM CTF](https://github.com/UKGovernmentBEIS/inspect_evals/tree/main/src/inspect_evals/gdm_in_house_ctf) evals.

## v0.3.29 (16 September 2024)

- Added `--plan` and `-P` arguments to `eval` and `eval-set` commands for replacing the task default plan with another one.
- Improved support for eval retries when calling `eval()` or `eval_set()` with a `plan` argument.
- Don't log base64 images by default (re-enable logging with `--log-images`).
- Provide unique tool id when parsing tool calls for models that don't support native tool usage.
- Fix bug that prevented `epoch_reducer` from being used in eval-retry.
- Fix bug that prevented eval() level `epoch` from overriding task level `epoch`.

## v0.3.28 (14 September 2024)

- [basic_agent()](https://inspect.aisi.org.uk/agents.html#sec-basic-agent) that provides a ReAct tool loop with support for retries and encouraging the model to continue if its gives up or gets stuck.
- [score()](https://inspect.aisi.org.uk/solvers.html#sec-scoring-in-solvers) function for accessing scoring logic from within solvers.
- Ability to [publish](https://inspect.aisi.org.uk/log-viewer.html#sec-publishing) a static standalone Inspect View website for a log directory.
- `system_message()` now supports custom parameters and interpolation of `metadata` values from `Sample`.
- `generate()` solver now accepts arbitrary generation config params.
- `use_tools()` now accepts a variadic list of `Tool` in addition to literal `list[Tool]`.
- `bash()` and `python()` tools now have a `user` parameter for choosing an alternate user to run code as.
- `bash()` and `python()` tools now always return stderr and stdout no matter the exit status.
- Support for OpenAI o1-preview and o1-mini models.
- Input event for recording screen input in sample transcripts.
- Record to sample function for CSV and JSON dataset readers can now return multiple samples.
- Added `debug_errors` option to `eval()` to raise task errors (rather than logging them) so they can be debugged.
- Properly support metrics that return a dict or list of values
- Improved display of prerequisite errors when running `eval()` from a script or notebook.
- Fix `eval_set()` issue with cleaning up failed logs on S3.
- Cleanup Docker containers that fail during sample init.
- Add support for computing metrics for both individual keys within a dictionary but also for the dictionary as a whole
- Fix for Vertex tool calling (don't pass 'additionalProperties').
- Added [SQuAD](https://github.com/UKGovernmentBEIS/inspect_evals/tree/main/src/inspect_evals/squad), [AGIEval](https://github.com/UKGovernmentBEIS/inspect_evals/tree/main/src/inspect_evals/agieval), [IFEval](https://github.com/UKGovernmentBEIS/inspect_evals/tree/main/src/inspect_evals/ifeval), [PubMedQA](https://github.com/UKGovernmentBEIS/inspect_evals/tree/main/src/inspect_evals/pubmedqa), and [MBPP](https://github.com/UKGovernmentBEIS/inspect_evals/tree/main/src/inspect_evals/mbpp) benchmarks.

## v0.3.27 (6 September 2024)

- Fix missing timestamp issue with running `eval_set()` with an S3-backed log directory.
- Correct rounding behavior for `f1()` and `exact()` scorers.
- Correct normalized text comparison for `exact()` scorer.
- Improved appearance and navigation for sample transcript view.
- Added [MathVista](https://github.com/UKGovernmentBEIS/inspect_evals/tree/main/src/inspect_evals/mathvista) benchmark.

## v0.3.26 (6 September 2024)

- [Eval Sets](https://inspect.aisi.org.uk/eval-sets.html) for running groups of tasks with automatic retries.
- [Per-sample](https://inspect.aisi.org.uk/sandboxing.html#sec-per-sample-sandbox) Sandbox environments can now be specified (e.g. allowing for a distinct Dockerfile or Docker compose file for each sample).
- [input_screen()](https://inspect.aisi.org.uk/intervention.html) context manager to temporarily clear task display for user input.
- Introduce two new scorers, `f1()` (precision and recall in text matching) and `exact()` (whether normalized text matches exactly).
- Task `metrics` now override built in scorer metrics (previously they were merged). This enables improved re-use of existing scorers where they only change required is a different set of metrics.
- `write_log_dir_manifest()` to write a log header manifest for a log directory.
- Relocate `store()` and `@subtask` from solver to utils module; relocate `transcript()` from solver to log module.
- Add optional user parameter to SandboxEnvironment.exec for specifying the user. Currently only DockerSandboxEnvironment is supported.
- Fix issue with resolving Docker configuration files when not running from the task directory.
- Only populate Docker compose config metadata values when they are used in the file.
- Treat Sandbox exec `cwd` that are relative paths as relative to sample working directory.
- Filter base64 encoded images out of model API call logs.
- Raise error when a Solver does not return a TaskState.
- Only run tests that use model APIs when the `--runapi` flag is passed to `pytest` (prevents unintended token usage)
- Remove `chdir` option from `@tasks` (tasks now always chdir during execution).
- Do not process `.env` files in task directories (all required vars should be specified in the global `.env`).
- Only enable `strict` mode for OpenAI tool calls when all function parameters are required.
- Added [MMMU](https://github.com/UKGovernmentBEIS/inspect_evals/tree/main/src/inspect_evals/mmmu), [CommonsenseQA](https://github.com/UKGovernmentBEIS/inspect_evals/tree/main/src/inspect_evals/commonsense_qa), [MMLU-Pro](https://github.com/UKGovernmentBEIS/inspect_evals/tree/main/src/inspect_evals/mmlu_pro), and [XSTest](https://github.com/UKGovernmentBEIS/inspect_evals/tree/main/src/inspect_evals/xstest) benchmarks.

## v0.3.25 (25 August 2024)

- `Store` for manipulating arbitrary sample state from within solvers and tools.
- `Transcripts` for detailed sample level tracking of model and tool calls, state changes, logging, etc.
- `Subtasks` for delegating work to helper models, sub-agents, etc.
- Integration with Anthropic [prompt caching](https://inspect.aisi.org.uk/caching.html#sec-provider-caching).
- [fail_on_error](https://inspect.aisi.org.uk/errors-and-limits.html#failure-threshold) option to tolerate some threshold of sample failures without failing the evaluation.
- Specify `init` value in default Docker compose file so that exit signals are handled correctly (substantially improves container shutdown performance).
- Add `function` field to `ChatMessageTool` to indicate the name of the function called.
- Added [RACE](https://github.com/UKGovernmentBEIS/inspect_evals/tree/main/src/inspect_evals/race_h) benchmark.

## v0.3.24 (18 August 2024)

- Support for tool calling for Llama 3.1 models on Bedrock.
- Report JSON schema validation errors to model in tool response.
- Support for `strict` mode in OpenAI tool calls (update to v1.40.0 of `openai` package required).

## v0.3.23 (16 August 2024)

- Support for tool calling for Llama 3.1 models on Azure AI and CloudFlare.
- Increase default `max_tokens` from 1024 to 2048.
- Record individual sample reductions along with results for multi-epoch evals.
- Change default to not log base64 encoded versions of images, as this often resulted in extremely large log files (use `--log-images` to opt back in).
- Update to new Mistral API (v1.0.1 of `mistralai` is now required).
- Support for Llama 3.1 models on Amazon Bedrock
- Eliminate Bedrock dependency on anthropic package (unless using an Anthropic model).
- Improved resolution of AWS region for Bedrock (respecting already defined AWS_REGION and AWS_DEFAULT_REGION)
- Fix bug in match scorer whereby numeric values with periods aren't correctly recognized.
- Added [HumanEval](https://github.com/UKGovernmentBEIS/inspect_evals/tree/main/src/inspect_evals/humaneval), [WinoGrande](https://github.com/UKGovernmentBEIS/inspect_evals/tree/main/src/inspect_evals/winogrande) and [Drop](https://github.com/UKGovernmentBEIS/inspect_evals/tree/main/src/inspect_evals/drop) benchmarks.

## v0.3.22 (07 August 2024)

- Fix issue affecting results of `pass_at_{k}` score reducer.

## v0.3.21 (07 August 2024)

- Add `pass_at_{k}` score reducer to compute the probability of at least 1 correct sample given `k` epochs.
- Improved metrics `value_to_float` string conversion (handle numbers, "true", "false", etc.)
- Log viewer: Ctrl/Cmd+F to find text when running in VS Code.
- Set Claude default `max_tokens` to 4096
- Combine user and assistant messages for Vertex models.
- Warn when using the `name` parameter with task created from `@task` decorated function.
- Make sample `metadata` available in prompt, grading, and self-critique templates.
- Retry on several additional OpenAI errors (APIConnectionError | APITimeoutError | InternalServerError)
- Fix a regression which would cause the 'answer' to be improperly recorded when scoring a sample.

## v0.3.20 (03 August 2024)

- `Epochs` data type for specifying epochs and reducers together (deprecated `epochs_reducer` argument).
- Enable customisation of model generation cache dir via `INSPECT_CACHE_DIR` environment variable.
- Use doc comment description rather than `prompt` attribute of `@tool` for descriptions.
- Include examples section from doc comments in tool descriptions.
- Add `tool_with()` function for adapting tools to have varying names and parameter descriptions.
- Improve recording of `@task` arguments so that dynamically created tasks can be retried.
- Only print `eval-retry` message to terminal for filesystem based tasks.
- Enhance Python logger messages to capture more context from the log record.
- Fix an issue that could result in duplicate display of scorers in log view when using multiple epoch reducers.

## v0.3.19 (02 August 2024)

- [vLLM](https://inspect.aisi.org.uk/models.html#sec-vllm) model provider.
- [Groq](https://groq.com/) model provider.
- [Google Vertex](https://inspect.aisi.org.uk/models.html#google-vertex) model provider.
- [Reduce scores](https://inspect.aisi.org.uk/scorers.html##sec-reducing-epoch) in multi-epoch tasks before computing metrics (defaults to averaging sample values).
- Replace the use of the `bootstrap_std` metric with `stderr` for built in scorers (see [rationale](https://inspect.aisi.org.uk/scorers.html#stderr-note) for details).
- Option to write Python logger entries to an [external file](https://inspect.aisi.org.uk/log-viewer.html#sec-external-file).
- Rename `ToolEnvironment` to `SandboxEnvironment` and `tool_environment()` to `sandbox()` (moving the renamed types from `inspect_ai.tool` to `inspect_ai.util`). Existing symbols will continue to work but will print deprecation errors.
- Moved the `bash()`, `python()`, and `web_search()` functions from `inspect_ai.solver` to `inspect_ai.tool`.  Existing symbols will continue to work but will print deprecation errors.
- Enable parallel execution of tasks that share a working directory.
- Add `chdir` option to `@task` to opt-out of changing the working directory during task execution.
- Enable overriding of default safety settings for Google models.
- Use Python type annotations as the first source of type info for tool functions (fallback to docstrings only if necessary)
- Support for richer types (list, TypeDict, dataclass, Pydantic, etc.) in tool calling.
- Change `ToolInfo` parameters to be directly expressed in JSON Schema (making it much easier to pass them to model provider libraries).
- Validate tool call inputs using JSON Schema and report errors to the model.
- Gracefully handle tool calls that include only a single value (rather than a named dict of parameters).
- Support `tool_choice="any"` for OpenAI models (requires >= 1.24.0 of openai package).
- Make multiple tool calls in parallel. Parallel tool calls occur by default for OpenAI, Anthropic, Mistral, and Groq. You can disable this behavior for OpenAI and Groq with `--parallel-tool-calls false`.
- Invoke rate limit retry for OpenAI APITimeoutError (which they have recently begun returning a lot of more of as a result of httpx.ConnectTimeout, which is only 5 seconds by default.).
- Add `cwd` argument to `SandboxEnvironment.exec()`
- Use `tee` rather than `docker cp` for Docker sandbox environment implementation of `write_file()`.
- Handle duplicate tool call ids in Inspect View.
- Handle sorting sample ids of different types in Inspect View.
- Correctly resolve default model based on CLI --model argument.
- Fix issue with propagating API keys to Azure OpenAI provider.
- Add `azure` model arg for OpenAI provider to force binding (or not binding) to the Azure OpenAI back-end.
- Support for Llama 3 models with the Azure AI provider.
- Add `setup` field to `Sample` for providing a per-sample setup script.
- Score multiple choice questions without parsed answers as incorrect (rather than being an error). Llama 3 and 3.1 models especially often fail to yield an answer.
- Read JSON encoded `metadata` field from samples.
- Show task/display progress immediately (rather than waiting for connections to fill).
- Reduce foreground task contention for Inspect View history loading.
- Ability to host standalone version of Inspect View to view single log files.
- Throw `TimeoutError` if a call to `subprocess()` or `sandbox().exec()` times out (formerly a textual error was returned along with a non-zero exit code).
- Validate name passed to `example_dataset()` (and print available example dataset names).
- Resolve relative image paths within Dataset samples against the directory containing the dataset.
- Preserve `tool_error` text for Anthropic tool call responses.
- Fix issue with rate limit reporting being per task not per eval.
- Set maximum rate limit backoff time to 30 minutes
- Retry with exponential backoff for web_search Google provider.

## v0.3.18 (14 July 2024)

- [Multiple Scorers](https://inspect.aisi.org.uk/scorers.html#sec-multiple-scorers) are now supported for evaluation tasks.
- [Multiple Models](https://inspect.aisi.org.uk/parallelism.html#sec-multiple-models) can now be evaluated in parallel by passing a list of models to `eval()`.
- Add `api_key` to `get_model()` for explicitly specifying an API key for a model.
- Improved handling of very large (> 100MB) log files in Inspect View.
- Use `network_mode: none` for disabling networking by default in Docker tool environments.
- Shorten the default shutdown grace period for Docker container cleanup to 1 second.
- Allow sandbox environment providers to specify a default `max_samples` (set to 25 for the Docker provider).
- Prevent concurrent calls to `eval_async()` (unsafe because of need to change directories for tasks). Parallel task evaluation will instead be implemented as a top-level feature of `eval()` and `eval_async()`.
- Match scorers now return answers consistently even when there is no match.
- Relocate tool related types into a new top-level `inspect_ai.tool` module (previous imports still work fow now, but result in a runtime deprecation warning).
- Decouple tools entirely from solvers and task state (previously they had ways to interact with metadata, removing this coupling will enable tool use in lower level interactions with models). Accordingly, the `call_tools()` function now operates directly on messages rather than task state.
- Support token usage for Google models (Inspect now requires `google-generativeai` v0.5.3).

## v0.3.17 (25 June 2024)

- Optional increased control over the tool use loop via the `call_tools()` function and new `tool_calls` parameter for `generate()`.
- New `per_epoch` option for `CachePolicy` to allow caching to ignore epochs.
- Correctly handle `choices` and `files` when converting `Sample` images to base64.

## v0.3.16 (24 June 2024)

- Various fixes for the use of Docker tool environments on Windows.
- Ability to disable cleanup of tool environments via `--no-toolenv-cleanup`.
- New `inspect toolenv cleanup` command for manually cleaning up tool environments.
- `ToolError` exception type for explicitly raising tool errors to the model. Formerly, any exception would be surfaced as a tool error to the model. Now, the `ToolError` exception is required for reporting to the model (otherwise other exception types go through the call stack and result in an eval error).
- Resolve `INSPECT_LOG_DIR` in `.env` file relative to `.env` file parent directory.
- Use `-` for delimiting `--limit` ranges rather than `,`.
- Use HF model device for generate (compatibility with multi-GPU).

## v0.3.15 (15 June 2024)

- [Sandbox Environments](https://inspect.aisi.org.uk/sandboxing.html) for executing tool code in a sandbox.
- [Caching](https://inspect.aisi.org.uk/caching.html) to reduce the number of model API calls made.
- The `multiple_choice()` solver now has support for questions with multiple correct answers.
- More fine grained handling of Claude `BadRequestError` (400) errors (which were formerly all treated as content moderation errors).
- Filter out empty TextBlockParam when playing messages back to Claude.
- Automatically combine Claude user messages that include tool content.
- Revert to "auto" rather than "none" after forced tool call.
- Provide `TaskState.tools` getter/setter (where the setter automatically syncs the system messages to the specified set of tools).
- The `use_tools()` function now uses the `TaskState.tools` setter, so replaces the current set of tools entirely rather than appending to it.
- Set `state.completed = False` when `max_messages` is reached.
- Allow tools to be declared with no parameters.
- Allow for null `bytes` field in `Logprobs` and `TopLogprobs`.
- Support all Llama series models on Bedrock.
- Added `truthfulqa` benchmark.
- Added `intercode-ctf` example.

## v0.3.14 (04 June 2024)

- Stream samples to the evaluation log as they are completed (subject to the new `--log-buffer` option). Always write completed samples in the case of an error or cancelled task.
- New `"cancelled"` status in eval log for tasks interrupted with SIGINT (e.g. Ctrl-C). Logs are now written for cancellations (previously they were not).
- Default `--max-samples` (maximum concurrent samples) to `--max-connections`, which will result in samples being more frequently completed and written to the log file.
- For `eval_retry()`, copy previously completed samples in the log file being retried so that work is not unnecessarily repeated.
- New `inspect eval-retry` command to retry a log file from a task that ended in error or cancellation.
- New `retryable_eval_logs()` function and `--retryable` option for `inspect list logs` to query for tasks not yet completed within a log directory.
- Add `shuffled` property to datasets to determine if they were shuffled.
- Remove unused `extensions` argument from `list_eval_logs()`.

## v0.3.13 (31 May 2024)

- Bugfix: Inspect view was not reliably updating when new evaluation logs were written.

## v0.3.12 (31 May 2024)

- Bugfix: `results` was not defined when no scorer was provided resulting in an error being thrown. Fixed by setting `results = EvalResults()` when no scorer is provided.
- Bugfix: The viewer was not properly handling samples without scores.

## v0.3.11 (30 May 2024)

- Update to non-beta version of Anthropic tool use (remove legacy xml tools implementation).

## v0.3.10 (29 May 2024)

- **BREAKING:** The `pattern` scorer has been modified to match against any (or all) regex match groups. This replaces the previous behaviour when there was more than one group, which would only match the second group.
- Improved performance for Inspect View on very large datasets (virtualized sample list).
- ToolChoice `any` option to indicate the model should use at least one tool (supported by Anthropic and Mistral, mapped to `auto` for OpenAI).
- Tool calls can now return a simple scalar or `list[ContentText | ContentImage]`.
- Support for updated Anthropic tools beta (tool_choice and image tool results).
- Report tool_error back to model if it provides invalid JSON for tool calls arguments (formerly this halted the entire eval with an error).
- New `max_samples` option to control how many samples are run in parallel (still defaults to running all samples in parallel).
- Add `boolq.py` benchmark.
- Add `piqa.py` benchmark.
- View: Improved markdown rendering (properly escape reference links).
- Improved typing for example_dataset function.
- Setuptools entry point for loading custom model extensions.
- Break optional `tuple` return out of `ToolResult` type.
- Bugfix: always read original sample message(s) for `TaskState.input_text`.
- Bugfix: remove write counter from log (could have resulted in incomplete/invalid logs propagating to the viewer).
- Bugfix: handle task names that include spaces in log viewer.

## v0.3.9 (14 May 2024)

- Add `ollama` local model provider.
- Add `multi_scorer()` and `majority_vote()` functions for combining multiple scorers into a single score.
- Add support for multiple model graders in `model_graded_qa()`.
- Raise `TypeError` for solvers and scorers not declared as `async`.
- Fallback to standard parse if `NaN` or `Inf` is encountered while reading log file header.
- Remove deprecated support for matching partial model names (e.g. "gpt" or "claude").

## v0.3.8 (07 May 2024)

- Exclude null config values from listings in log viewer.

## v0.3.7 (07 May 2024)

- Add support for logprobs to HF provider, and create uniform API for other providers that support logprobs (Together and OpenAI).
- Provide an option to merge assistant messages and use it for Anthropoic models (as they don't allow consecutive assistant messages).
- Supporting infrastructure in Inspect CLI for VS Code extension (additional list and info commands).

## v0.3.6 (06 May 2024)

- Show first log file immediately (don't wait for fetching metadata for other logs)
- Add `--version` CLI arg and `inspect info version` command for interrogating version and runtime source path.
- Fix: exclude `null` config values in output from `inspect info log-file`

## v0.3.5 (04 May 2024)

- Fix issue with logs from S3 buckets in inspect view.
- Add `sort()` method to `Dataset` (defaults to sorting by sample input length).
- Improve tokenization for HF provider (left padding, attention mask, and allow for custom chat template)
- Improve batching for HF provider (generate as soon as queue fills, thread safety for future.set_result).
- Various improvements to documentation.

## v0.3.4 (01 May 2024)

- `write_eval_log()` now ignores unserializable objects in metadata fields.
- `read_eval_log()` now takes a `str` or `FileInfo` (for compatibility w/ list returned from `list_eval_logs()`).
- Registry name looks are now case sensitive (fixes issue w/ loading tasks w/ mixed case names).
- Resiliency to Python syntax errors that occur when enumerating tasks in a directory.
- Do not throw error if unable to parse or load `.ipynb` file due to lack of dependencies (e.g. `nbformat`).
- Various additions to log viewer display (log file name, dataset/scorer in listing, filter by complex score types).
- Improvements to markdown rendering in log viewer (don't render intraword underscores, escape html tags).

## v0.3.3 (28 April 2024)

- `inspect view` command for viewing eval log files.
- `Score` now has an optional `answer` field, which denotes the answer text extracted from model output.
- Accuracy metrics now take an optional `ValueToFloat` function for customising how textual values mapped to float.
- Made `model_graded_qa` more flexible with separate `instruction` template and `grade_pattern`, as well providing `partial_credit` as an option.
- Modify the default templates for `chain_of_thought()` and `self_critique()` to instruct the model to reply with `ANSWER: $ANSWER` at the end on its own line.
- Improved numeric extraction for `match(numeric=True)` (better currency and decimal handling).
- Improve `answer()` patterns so that they detect letter and word answers both within and at the end of model output.
- `Plan` now has an optional `cleanup` function which can be used to free per-sample resources (e.g. Docker containers) even in the case of an evaluation error.
- Add `Dataset.filter` method for filtering samples using a predicate.
- `Dataset` slices (e.g. `dataset[0:100]`) now return a `Dataset` rather than `list[Sample]`.
- Relative path to `INSPECT_LOG_DIR` in `.env` file is now correctly resolved for execution within subdirectories.
- `inspect list tasks` and `list_tasks()` now only parse source files (rather than loading them), ensuring that it is fast even for task files that have non-trivial global initialisation.
- `inspect list logs` and `list_eval_logs()` now enumerate log files recursively by default, and only enumerate json files that match log file naming conventions.
- Provide `header_only` option for `read_eval_log()` and `inspect info log-file` for bypassing the potentially expensive reading of samples.
- Provide `filter` option for `list_eval_logs()` to filter based on log file header info (i.e. anything but samples).
- Added `__main__.py` entry point for invocation via `python3 -m inspect_ai`.
- Removed prompt and callable from model `ToolDef` (renamed to `ToolInfo`).
- Fix issue with accesses of `completion` property on `ModelOutput` with no choices.

## v0.3.2 (21 April 2024)

- Initial release.
