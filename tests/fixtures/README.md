# Recordings of real instrumentations

Each `recorded_<name>.jsonl` file has the spans one real instrumentation sent to an OTLP/HTTP receiver.
One JSON line is one span: scope, ids, name, kind, trace state, attributes, events, times. Nothing was changed.
The model was a mock (no keys, no real model calls). The user message is "What is 6 times 7?".
The helper `body_of_a_recording` in `otlp_helpers.py` turns a recording back into an OTLP request. The tests are in
`test_capture_otlp_recordings.py`. A test keeps this list, the script docstring and the README in step.

| File | Package and version | Recorded | Notes |
|---|---|---|---|
| `recorded_otel_openai_v2` | opentelemetry-instrumentation-openai-v2 2.4b0, opentelemetry-util-genai 0.4b0 | 2026-12-15 | `OTEL_SEMCONV_STABILITY_OPT_IN=gen_ai_latest_experimental`, `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=SPAN_ONLY` |
| `recorded_otel_openai_v2_default` | opentelemetry-instrumentation-openai-v2 2.4b0 | 2026-12-15 | Default settings: no message text in the spans (it goes to log records) |
| `recorded_openllmetry_openai` | opentelemetry-instrumentation-openai 0.64.1 | 2026-12-15 | Content on by default |
| `recorded_openllmetry_openai_old` | opentelemetry-instrumentation-openai 0.40.14 | 2026-12-15 | `gen_ai.prompt.N.*` and `gen_ai.completion.N.*` |
| `recorded_logfire_openai` | logfire 6.2.0, openai 3.69.1 | 2026-12-15 | `instrument_openai`, not sent to the Logfire cloud |
| `recorded_openinference_openai` | openinference-instrumentation-openai 0.1.80 | 2026-12-15 | |
| `recorded_openinference_openai_hidden` | openinference-instrumentation-openai 0.1.80 | 2026-12-15 | `OPENINFERENCE_HIDE_INPUTS=true`, `OPENINFERENCE_HIDE_OUTPUTS=true`: the text is `__REDACTED__` |
| `recorded_langchain_openinference` | openinference-instrumentation-langchain 0.1.93, langchain-core 1.9.5 | 2026-12-15 | Retriever, chain and model spans |
| `recorded_llamaindex_openinference` | openinference-instrumentation-llama-index 4.7.14, llama-index-core 0.14.26 | 2026-12-15 | A wrapper span (`chat`) and a provider span (`complete`) |
| `recorded_pydantic_ai_logfire` | pydantic-ai-slim 2.81.0, logfire 6.2.0 | 2026-12-15 | One tool call: two model calls |
| `recorded_otel_fastapi` | opentelemetry-sdk 1.46.1, opentelemetry-instrumentation-fastapi 0.67b1, fastapi 0.168.1 | 2026-12-15 | Request with `tracestate: mb=bench-1`. The model span was built by hand |

Other files here are test data for the other scripts.
