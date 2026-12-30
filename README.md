# MorganaBoard sample scripts

MorganaBoard watches your live agent. It never calls your agent itself. You run one small script next to your agent. Each script is one file. Read it, run it, or copy and change it.

A *monitor* is one watched agent. A *conversation* is a list of messages: user messages and agent messages. The last user message is the one your agent replies to. A *sample* is one real conversation from your live agent. The `mb` command line tool moves the data: `mb monitor run` and `mb monitor capture`.

## Before you start

Get the scripts:

```bash
git clone https://github.com/morganalabs/morganaboard-samples.git
cd morganaboard-samples
```

Install the `mb` command line tool (macOS and Linux). For Windows, see the [releases page](https://github.com/morganalabs/mb-cli/releases).

```bash
curl -fsSL https://raw.githubusercontent.com/morganalabs/mb-cli/main/install.sh | bash
```

Sign in with `mb login --url https://morganabench.morganalabs.ai`. For a runner that runs without a person, use a scoped token instead. Put it in `MB_TOKEN`, then store it together with the server URL: `printf '%s' "$MB_TOKEN" | mb login --with-token --url https://morganabench.morganalabs.ai`.

The [MorganaBoard CLI guide](https://morganabench.morganalabs.ai/docs/cli-guide/monitor/) describes the `mb monitor` commands. You must sign in to read it.

## Choose your scripts

| You have | Use this script |
|---|---|
| An agent with an HTTP endpoint | `feed-http.py` |
| An agent that is a command line program | `feed-stdin.py` |
| An agent that sends OpenTelemetry traces | `capture-otlp.py` |
| An agent that writes a JSON log of its conversations | `capture-jsonl.py` |

A "feed" script gives benchmark conversations to your agent: `mb monitor run --pull | feed script | mb monitor run --send`. A "capture" script sends real conversations: `capture script | mb monitor capture`. A full setup uses one script of each kind.

Nothing in these pipes waits for the end of the stream. `--pull` writes each case as soon as it gets it, and asks the server again every 10 seconds when no case is left. A script writes its line as soon as the line is ready, and flushes it. `--send` sends 10 lines together, or what it has 2 seconds after the first one. `capture` does the same with 20 lines and 5 seconds.

The CLI pulls each case once. If you stop the pipe (Ctrl+C) or a script fails, a case that the CLI already wrote can be lost before its result is sent, and its cycle waits for it. Start again with `mb monitor run --pull --reset-cursor`: you get the cases that have no result. See [At-most-once delivery](https://morganabench.morganalabs.ai/docs/cli-guide/monitor/#at-most-once-delivery).

Run a script with `uv run script.py ...`. `uv` installs what the script needs. Without `uv`, use `python script.py ...`. Only `capture-otlp.py` needs a package: `pip install opentelemetry-proto`. Python 3.10 or newer. Run `python script.py --help` to see the whole manual of a script.

## feed-http.py

```bash
mb monitor run --monitor ID --pull \
  | python feed-http.py --url http://localhost:8000/chat --bearer-env AGENT_TOKEN \
  | mb monitor run --monitor ID --send
```

- `--url`: your endpoint.
- `--body`: the request body. `{{last_user_message}}` and `{{messages}}` are filled in. A value that is only `{{messages}}` is the list itself. Inside a longer text, the list is put in as JSON text. Default `{"message": "{{last_user_message}}"}`.
- `--timeout`: seconds for one whole request: connect, send and the full reply (default 60).
- `--reply-path`: where the agent message is in the reply, for example `choices.0.message.content`. The text is kept as your agent sent it. An empty text marks the conversation as failed.
- `--bearer-env`: the name of an environment variable that holds your token. Never put the token itself on the command line.
- `--insecure`: the script does not send a credential over plain `http` to another machine. It stops with exit code 2. Use `https`. With `--insecure` it sends it and prints a warning; do this only on a network that you trust. A credential is the bearer token, or a `--header` whose name holds `auth`, `cookie`, `key`, `token`, `secret` or `password`. `http` to this machine (`localhost`, `127.0.0.1`) always works.

Your agent must read the W3C trace context of the request (see "How benchmark traffic is kept out" below).

## feed-stdin.py

```bash
mb monitor run --monitor ID --pull \
  | python feed-stdin.py --cmd "my-agent --flag" \
  | mb monitor run --monitor ID --send
```

- `--cmd`: your command. No shell is used: the script splits the text into arguments and starts the program directly. So no shell can run text from it. It splits the text the way a shell does (with `shlex.split`), so put quotes around an argument that has a space: `--cmd 'my-agent --name "two words"'`. Pipes and `$VARS` do not work: put them in a wrapper script.
- `--timeout`: seconds to wait for each command to end (default 60).
- `--concurrency`: commands at the same time (default 1).
- `--pass-env`: an environment variable to give to your command. Besides these and the [benchmark mark](#warning-feed-stdinpy-with-capture-otlppy), the command gets only `PATH`, `HOME`, `LANG`, `LC_ALL` and `TMPDIR`. Names that start with `MB_` are refused: they belong to the `mb` tool, and `MB_TOKEN` is your MorganaBoard token. Your agent has no need for it.

What your command must do:

- **Input:** read stdin until the end of input. It is the last user message as plain UTF-8 text. It holds no earlier messages and no JSON. The script starts one command for each conversation, then closes stdin.
- **Output:** write the agent message to stdout as plain text, not JSON. All of stdout is the message. The script decodes it as UTF-8 (a bad byte becomes `\ufffd`). It does not change the text in any other way. So `print(answer)` puts a line break at the end of the message. To avoid it, use `print(answer, end="")` in Python or `printf '%s' "$answer"` in a shell. No output, or only line breaks, is a failure.
- **Exit:** end with exit code 0. Your output can stay in a buffer until then: the script reads until your command ends. A command that is killed on a timeout loses what it did not flush, and the conversation is failed.
- **Background programs:** do not leave a program running that holds stdout. After your command ends, the script waits 1 second for the end of the output. Then it stops the programs that your command started and takes what it has. A program that left the process group of the command cannot be stopped this way, and the conversation is failed.
- **stderr:** you can write to it. The script drops it, because it can hold conversation text. To debug your command, run it by hand.

The conversation is marked as failed on a non-zero exit code, on a timeout, on no output or only line breaks, and on more than 1,000,000 bytes of output.

**One command for each conversation**, on purpose. A long running program that answers line by line is not supported. Each answer would depend on how that program buffers its output, and the script could not tell where one answer ends. If you want your agent to stay running, write your own feed script (see [Write your own](#write-your-own)).

**The scripts do not batch**, on purpose. Your agent is the slow step, so a buffer in a script would add delay and could lose lines. `mb` batches the network calls instead (see [the start of this page](#morganaboard-sample-scripts); change it with `--batch-size` and `--flush-interval`), and for more throughput from this script, raise `--concurrency` (1 to 16).

There is no channel for metadata: only the agent message goes back. If you need more, for example the earlier messages or a retrieval trace, write your own feed script (see [Write your own](#write-your-own)).

### Warning: feed-stdin.py with capture-otlp.py

**Benchmark conversations can come back as real samples.** The script gives your command no exporter settings, but an OpenTelemetry exporter sends to port 4318 by default, and `capture-otlp.py` listens there.

The script marks each command through its environment:

| Variable | Value |
|---|---|
| `OTEL_RESOURCE_ATTRIBUTES` | `mb.benchmark_example_id=<id>` (added to yours, if you pass one) |
| `MORGANABOARD_BENCHMARK_EXAMPLE_ID` | `<id>` |

- **You do nothing** if your command sets up a standard OpenTelemetry SDK and sends its spans itself. The SDK reads `OTEL_RESOURCE_ATTRIBUTES`, and `capture-otlp.py` drops each trace with that resource attribute. This is tested with the Python SDK.
- **You must act** if your command builds its resource without the SDK defaults, or only passes your message to a server that is already running (the server does not get these variables). Then send the mark with your spans, or turn export off when `MORGANABOARD_BENCHMARK_EXAMPLE_ID` is set.
- **You must act** if your command writes the log that `capture-jsonl.py` reads. Write a field when `MORGANABOARD_BENCHMARK_EXAMPLE_ID` is set, and name it in `--skip-if`.

Then check your samples in MorganaBoard.

## capture-otlp.py

```bash
python capture-otlp.py --port 4318 | mb monitor capture --monitor ID
```

Point the OTLP exporter of your agent at `http://127.0.0.1:4318/v1/traces` (protobuf over HTTP).

- `--port` and `--host`: where to listen. The default host is this machine only.
- `--quiet-seconds`: a trace is done when its root span has ended and no span came for this time (default 30).
- `--secret-env`: an environment variable with a shared secret. Use it on a shared machine.

Your agent must send spans that hold the model call with its message text.

### The spans that the script reads

The script reads span attributes only. It does not read span names, span kinds, span events or logs. A span is a model call when it matches a row. The script uses the first row that matches.

| Form | The span has | Where the messages are |
|---|---|---|
| OpenTelemetry GenAI (`openai-v2`, OpenLLMetry, Logfire, Pydantic AI) | `gen_ai.input.messages` or `gen_ai.output.messages` | Each is a list, as JSON text or as an OTLP array. An item is `{"role", "parts": [{"type": "text", "content"}]}` or `{"role", "content"}`. |
| Older OpenLLMetry | `gen_ai.prompt.0.role` or `gen_ai.completion.0.role` | `gen_ai.prompt.N.role` and `.content` for the input. `gen_ai.completion.N.role` and `.content` for the output. |
| OpenInference | `openinference.span.kind` = `LLM` | `llm.input_messages.N.message.role` and `.content`, or `.contents.M.message_content.type` and `.text`. The same under `llm.output_messages.N`. With no message attributes: `input.value` and `output.value`, if they are plain text (not JSON, not `__REDACTED__`). |
| A model call with no text | `gen_ai.operation.name` = `chat`, `text_completion` or `generate_content` | None. |

Example value of `gen_ai.input.messages`:

```json
[{"role": "user", "parts": [{"type": "text", "content": "How do I reset my password?"}]}]
```

The roles are `system`, `user` and `assistant`. The script reads text only, not tool calls or images. If your spans look different, change the function `read_llm_call()` in the script.

### How a trace becomes a sample

- One trace (all spans with one trace id) makes at most one sample. The trace id is the sample id.
- The input messages come from the model call that **started first**. The script leaves out `system` messages and ends at the last `user` message that has text.
- The agent message is the last `assistant` text of the model call that **ended last**. If it has none, the agent message is empty.
- **Edit this if your agent makes other model calls.** With a query rewrite, a guardrail or a router before the answer, the sample holds that internal prompt. With a judge or a title after it, the sample holds that output. Change `build_sample()` to pick your calls, or make `read_llm_call()` return `None` for the other calls.
- The time is the start of the first span.

When there is no sample, the script counts why, and prints the counters on stderr every 60 seconds and at the end:

- No model call: `noise_traces`.
- Model calls but no message text: `no_content_traces`. The first time, the script also prints which setting to turn on.
- No user message with text: `unmapped_traces`.

What `capture-otlp.py` was tested with. Each recording was made with a mocked model and no real model calls. The names in brackets are the recordings in `tests/fixtures`.

| | What |
|---|---|
| Tested with | `opentelemetry-instrumentation-openai-v2` 2.4b0 (`recorded_otel_openai_v2`). OpenLLMetry `opentelemetry-instrumentation-openai` 0.64.1 and 0.40.14 (`recorded_openllmetry_openai`, `recorded_openllmetry_openai_old`). `logfire` 6.2.0 `instrument_openai` (`recorded_logfire_openai`). OpenInference for OpenAI 0.1.80, LangChain 0.1.93 and LlamaIndex 4.7.14 (`recorded_openinference_openai`, `recorded_langchain_openinference`, `recorded_llamaindex_openinference`). Pydantic AI 2.81.0 with Logfire, with a tool call (`recorded_pydantic_ai_logfire`). The plain OpenTelemetry SDK 1.46.1 with the FastAPI instrumentation: the transport and the benchmark marker only; the model span was built by hand (`recorded_otel_fastapi`). |
| Should work, not tested | Other OpenInference and OpenLLMetry instrumentors (Anthropic, Bedrock, and so on). |
| Does not work | Reading from an observability service (Langfuse, LangSmith, Datadog, Arize, the Logfire cloud): point your agent at this script instead. gRPC: set `OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf`. OTLP JSON. Spans without message text: no sample is made. |

Message text must be in the spans. Settings that matter:

- OpenTelemetry `openai-v2` puts the text in log records by default, and the script does not read logs. Set `OTEL_SEMCONV_STABILITY_OPT_IN=gen_ai_latest_experimental` and `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=SPAN_ONLY` (`recorded_otel_openai_v2_default` has no text).
- OpenInference hides the text when `OPENINFERENCE_HIDE_INPUTS` or `OPENINFERENCE_HIDE_OUTPUTS` is set (`recorded_openinference_openai_hidden`).
- Logfire: use `send_to_logfire=False` and `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` to send to this script.

## capture-jsonl.py

```bash
tail -F agent-log.jsonl \
  | python capture-jsonl.py --user-field user --agent-field agent --id-field id --skip-if benchmark \
  | mb monitor capture --monitor ID
```

It reads lines such as `{"id": "r-17", "user": "...", "agent": "...", "time": "2026-01-01T10:00:00Z"}`. A sample holds one user turn: no earlier messages.

- `--user-field`, `--agent-field`, `--time-field`: where the values are in each log line (dot path, for example `request.messages.0.text`).
- `--id-field`: use this value as the sample id, so the same line is stored once. Set it with `tail -F`, which reads the last 10 lines again on each start.
- `--skip-if`: skip a line when this field is set. Use it to skip benchmark traffic: your agent writes this field, for example `"benchmark": true`, for a request with the header `X-MorganaBoard-Benchmark-Example-Id`.

Your agent must write the time with a UTC offset (`Z` or `+02:00`) or as a Unix time.

## How benchmark traffic is kept out of your samples

`feed-http.py` marks each request as benchmark traffic. The mark is the W3C `traceparent` header with the sampled flag `01`, the header `tracestate: mb=<id>`, and the header `X-MorganaBoard-Benchmark-Example-Id`.

Your agent must do three things:

1. Read the incoming W3C trace context and continue that trace.
2. Use a `parentbased_*` sampler, so the mark is kept.
3. Copy the context into the threads that it starts.

`feed-stdin.py` starts a command, so it can send no header. It puts the mark in the environment of the command (see [the warning](#warning-feed-stdinpy-with-capture-otlppy)). `capture-otlp.py` drops each trace with the mark. `capture-jsonl.py` drops lines with the field of `--skip-if`. This is not a guarantee. Check your samples in MorganaBoard to be sure that no benchmark conversation is in them.

## Write your own

A script is any program that reads lines on stdin and writes lines on stdout. The rules for the lines:

- One JSON object on each line, in UTF-8, with `\n` at the end. A line is at most 1 MiB: `mb` skips a longer one.
- **You must read stdin line by line.** Do not wait for the end of input, and do not read in blocks that wait until they are full. `mb monitor run --pull` does not end, so your program would never answer.
- **You must flush stdout after each line.** A program that writes to a pipe often holds its output in a buffer. Then `mb` gets the answer late, when the buffer is full or your program ends. If you stop the pipe first, the answer is lost.
  - Python: `print(line, flush=True)`, or run `python -u`.
  - C: `fflush(stdout)`. For a C program that you cannot change, `stdbuf -oL program` can help. It does not change the buffer of a Python program.
  - Node: `process.stdout.write()` needs no flush.
- Write only these lines to stdout. Write your log to stderr, and never log conversation text.

- A feed script reads one JSON line for each benchmark conversation. The line is one item of `GET /monitors/{id}/benchmark-examples`. It has `id`, `cycle_id`, `cycle_at`, `track`, `benchmark_id`, `last_user_message` and `example.inputs.messages`.
- It writes the same line back with `example.outputs.response` (the agent message) and `example.outputs.environment.user_time` added. It may add `failed`, `error` and `duration_ms`. Keep all other fields.
- A capture script writes one sample for each line: `{"id"?, "inputs": {"messages": [...]}, "outputs": {"response": "...", "environment": {"user_time": "2026-01-01T10:00:00Z"}}}`.
- You need no library to read or write a line.
- Test your script with `mb monitor run --pull` and `mb monitor capture --dry-run`.

## Tests

`tests/` has the tests of the scripts. Run them with:

```bash
uv run --no-project --with-requirements tests/requirements.txt pytest tests
```

Some tests check each line against the models of the MorganaBench SDK. The SDK is not public yet: without it, those checks are skipped.
