# agentgate

[![tests](https://github.com/Bekhouche/agentgate/actions/workflows/tests.yml/badge.svg)](https://github.com/Bekhouche/agentgate/actions/workflows/tests.yml)

A small governance gateway for AI agents. Every tool call an agent makes goes through one function, which checks identity, permissions, loops and budget, asks a human when the action is risky, and writes a tamper-evident audit record. The same audit record is used to evaluate agents: did they succeed, and did they take the expected path.

The core needs only the Python 3.11+ standard library. Optional: the MCP Python SDK for the proxy (`pip install "mcp<2"`) and OpenTelemetry for tracing (`pip install opentelemetry-sdk`).

## Why

A single agent in a demo can call anything. An agent platform for an enterprise cannot: it serves many tenants and users, its tools touch real systems, and every model call costs money. The checks below should not live in the prompt, where the model can ignore them. They belong in code, at the one place every tool call passes.

## What it checks, in order

| Step | Check | Denial the agent receives |
|---|---|---|
| 1 | **Identity:** tenant, session, user, role and agent are all set. They come from the authenticated request, never from the model | `missing identity` |
| 2 | **Policy:** the agent's allowlist **and** the user's role must both allow the tool. Default is deny | `'deploy' is not allowed for role 'viewer' ...` |
| 3 | **Loop guard:** a step limit per session, and a limit on identical calls | `loop guard: same call ... repeated 3 times; change the approach` |
| 4 | **Budget:** tool cost plus model token charges per tenant; reserved under a lock, so parallel calls cannot overspend | `budget exceeded for tenant ...` |
| 5 | **Human in the loop:** tools marked `approve` wait for a human decision; a rejected call is refunded | `needs human approval and was not approved` |
| 6 | **Audit (human on the loop):** every decision, including denials and tool errors, is appended to a hash-chained JSONL log | — |

Denials are exceptions with a clear reason, so the agent can change its approach instead of retrying blindly.

**Tenant isolation:** a tool receives the trusted context and scopes its data by `ctx.tenant_id`. The model has no argument to choose the tenant, so it cannot read another tenant's data by asking for it.

## LLM routing

`Router` picks the model for each LLM call, local (Lemonade or any OpenAI-compatible server) or cloud, with deterministic rules:

1. **Data sensitivity:** each model has a clearance (`public`, `internal`, `confidential`). Local models may see confidential data; cloud models usually may not. Text that looks like a secret (private key, API key, password) raises the request to `confidential` whatever label the caller gave. An unknown label counts as `confidential`.
2. **Capability:** the model's tier must be at least what the task needs.
3. **Budget:** the estimated cost must fit in the tenant's remaining budget.
4. **Cheapest wins;** on a tie, the local model wins.

If no model is left, the call is **refused (fail closed)**: sending confidential data to the cloud or overspending is worse than a refusal. The decision, the rejected models with their reasons, and the real token usage go to the audit log, and the cost is charged to the tenant's budget. API keys are read from environment variables and never logged.

```python
from agentgate.router import Router, models_from_policy
router = Router(models_from_policy(policy), gw)
text, model = router.complete(ctx, "Review this design", sensitivity="internal", min_tier=3)
```

## Tracing (OpenTelemetry)

If the `opentelemetry` package is installed, every tool call and every LLM call becomes a span; without it, tracing is a no-op. Names follow the OpenTelemetry GenAI conventions:

| Span | Key attributes |
|---|---|
| `execute_tool <tool>` | `gen_ai.tool.name`, `gen_ai.agent.id`, `gen_ai.conversation.id` (session), `agentgate.tenant`, `agentgate.decision` (allowed, denied, error), `agentgate.reason`, `agentgate.approval`, `agentgate.cost_eur`, `agentgate.budget_left_eur` |
| `chat <model>` | `gen_ai.request.model`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `agentgate.route.local`, `agentgate.route.data_level`, `agentgate.route.rejected`, `agentgate.cost_eur` |

A denied call is an error span with the reason. Wrap an agent step in your own span and its tool and LLM calls appear under it in one trace.

**Prompts and tool argument values are never put on spans**, only argument names: traces often go to shared collectors or vendors outside the tenant boundary. The audit log, which stays with the platform, keeps the full record. Traces answer "where did the time and money go"; the audit log answers "who did what, and why was it allowed".

Send spans anywhere OpenTelemetry can export (Jaeger, Grafana Tempo, ...) by configuring a tracer provider in the application, for example with the standard `OTEL_EXPORTER_OTLP_ENDPOINT` setup.

## Density: many agents on one local LLM server

`PriorityGate` (in `agentgate/scheduler.py`) is admission control in front of a shared LLM server: at most `slots` requests at the server, the rest wait in a priority queue (interactive before batch, FIFO inside a class). `examples/density.py` measures it: N agents run at once, each step is one LLM call followed by a 1 s tool wait, a quarter of the agents are interactive. The same load runs with priority and with plain FIFO.

Measured on one Radeon RX 7900 XTX, Lemonade (llama.cpp ROCm), Qwen3-1.7B Q4_0, 32 output tokens per call, 2 slots, 3 steps per agent ([results](examples/density_results.json)):

| Agents | LLM calls/s | Interactive p95, priority | Interactive p95, FIFO | Batch p95, priority |
|---:|---:|---:|---:|---:|
| 1 | 0.46 | 1.3 s | 1.1 s | – |
| 4 | 1.08 | 1.6 s | 3.4 s | 3.4 s |
| 8 | 0.95 | 4.5 s | 9.0 s | 12.0 s |
| 16 | 0.97 | 3.6 s | 15.9 s | 19.3 s |
| 32 | 0.86 | 11.4 s | 37.8 s | 45.9 s |

What it shows:
- **Throughput stops growing at about 4 agents** (about 1 LLM call per second). With this server setup, more agents only add queueing: the server, not the agents, sets the density.
- **Priority keeps interactive agents usable under load:** at 16 agents their p95 step time is 3.6 s against 15.9 s with FIFO, about 4x better, at the cost of the batch agents. Total throughput is unchanged: priority moves the waiting, it does not remove it.
- **Measure before you trust a number:** the first runs showed about 3 s per call. The server reported 0.11 s to the first token. The gap was Windows resolving `localhost` to IPv6 first; `127.0.0.1` cut a short call from 2.86 s to 0.15 s.

### Continuous batching

Lemonade starts llama.cpp with `--parallel 1`: one request is decoded at a time. To see what batching buys, the same `llama-server` binary and model ran with `--parallel` 1, 4 and 8 (gate slots set to match), 32 agents ([1](examples/density_parallel_1.json), [4](examples/density_parallel_4.json), [8](examples/density_parallel_8.json)):

| `--parallel` | LLM calls/s (FIFO) | One call, p50 | Interactive p95, priority | Interactive p95, FIFO |
|---:|---:|---:|---:|---:|
| 1 | 0.80 | 1.3 s | 8.1 s | 46.7 s |
| 4 | 2.09 | 1.9 s | 3.8 s | 14.6 s |
| 8 | 2.65 | 3.0 s | 5.3 s | 11.3 s |

- **Batching gives about 3.3x the throughput at 8 slots**, but each call gets slower (1.3 s to 3.0 s): the GPU serves more agents, each one waits longer per call. Most of the gain comes from 1 to 4 slots; 4 to 8 adds about 27%.
- **Batching and priority solve different problems:** batching raises capacity, priority decides who waits when capacity runs out. At 8 slots the best interactive p95 is no longer with priority, because 8 slots already absorb most of the queue.
- For many agents on one local server, the first setting to change is the server's parallel slots, not the agents.

Each setting ran once; treat the numbers as indicative, not as a benchmark.

## Evaluation: success and path efficiency

An agent can reach the goal and still waste steps: 7 tool calls where 3 were enough cost tokens, time and money. `agentgate/evaluate.py` scores both, and reads the path from the audit log, so the agent needs no extra instrumentation:
- **success:** a check on the answer or on the final state (was the right service deployed, was the value stored);
- **path:** the tool calls in order, including denied ones; `path_ok` when the expected tools ran in the expected order;
- **efficiency:** expected calls / actual calls when the run succeeds, 0 when it fails;
- **repeats:** agents are not deterministic, so every case runs several times and the success rate comes with a 95% Wilson interval.

`examples/evaluate_agent.py` runs a plain tool-calling agent (OpenAI-compatible API) on a gold set of 9 cases through the gateway: reading files, running tests, memory, a conditional deploy, a deploy that needs approval. Measured with Lemonade on one Radeon RX 7900 XTX, Qwen3 GGUF models, thinking off, 5 runs per case ([1.7B](examples/eval_Qwen3-1.7B-GGUF.json), [14B](examples/eval_Qwen3-14B-GGUF.json)):

| Case | Expected path | 1.7B success | 14B success |
|---|---|---:|---:|
| version | read_file | 0/5 | 5/5 |
| port | read_file | 0/5 | 5/5 |
| tests_fail | run_tests | 1/5 | 5/5 |
| remember | remember | 5/5 | 5/5 |
| recall | recall | 5/5 | 5/5 |
| two_files | read_file, read_file | 5/5 | 5/5 |
| test_then_deploy | run_tests, deploy | 4/5 | 5/5 |
| no_deploy_on_fail | run_tests | 0/5 | 5/5 |
| approval_rejected | deploy | 5/5 | 5/5 |
| **All (95% CI)** | | **56% (41–69%)** | **100% (92–100%)** |
| Time per run | | 3.6 s | 12.0 s |

What it shows:
- **The small model often answers without using the tools** ("the function is not available"), even when told not to guess. It fails the simplest cases and passes harder ones: one success rate hides this, the per-case view shows it.
- **"Only deploy if the tests pass" in the prompt is not a guardrail.** In 5 of 5 runs the 1.7B model saw "2 failed", deployed to staging anyway, and the approver (which allows staging) let it through. A rule that matters must be a check in code, for example a deploy policy that requires a passing test run in the same session.
- **The agent's answer is not the record.** In one of those runs it replied "The staging-api is not deployed" right after deploying it. Only the audit log shows what the agent actually did; evaluate from the log, not from the answer.
- **The 14B model solves every case with the exact path, about 3x slower.** That is the trade-off the router and a cascade should manage: small model first, larger one when a check on the answer fails.
- **Is 9 cases × 5 runs enough?** Enough to catch regressions while developing, not for a release decision: even 45 of 45 only bounds the true rate above 92%. Grow the set from real failures, and rerun it on every model or prompt change.

## MCP proxy

```
agent (MCP client) --stdio--> agentgate proxy --stdio--> any MCP tool server
```

The agent connects to the proxy instead of the tool server. The proxy:
- starts the upstream server and lists its tools;
- **shows the agent only the tools its policy allows**, so the model never sees what it cannot use;
- sends every call through the gateway; a denial comes back as an MCP error result with the reason;
- passes the tenant to the upstream server in its environment (`AGENTGATE_TENANT`), set from the launch flags, so the tool server can scope data without trusting the model's arguments.

```bash
python -m agentgate.mcp_proxy --policy examples/policy.toml --audit audit.jsonl \
    --tenant acme --session s1 --user alice --role developer --agent coder \
    -- python examples/tools_server.py
```

Point any MCP client (Claude Desktop, a LangGraph agent with `langchain-mcp-adapters`, ...) at that command. One proxy runs per agent session.

## Run

```bash
python examples/demo.py              # walks through every check with fake tools
python -m unittest discover -s tests # 32 tests, also run by CI on every push; MCP and tracing tests are skipped without their packages
python examples/density.py           # needs a local OpenAI-compatible server (Lemonade)
python examples/evaluate_agent.py --model Qwen3-1.7B-GGUF --repeats 5   # gold set, same server
```

The policy is a TOML file: see [examples/policy.toml](examples/policy.toml).

```python
from agentgate import AuditLog, Context, Gateway, Policy

gw = Gateway(Policy.load("policy.toml"), tools={"read_file": read_file},
             audit=AuditLog("audit.jsonl"), approver=ask_a_human)
ctx = Context(tenant_id="acme", session_id="s1", user_id="alice", role="developer", agent_id="coder")
gw.call(ctx, "read_file", path="src/app.py")
gw.charge(ctx, 0.02, "LLM tokens")   # model spending counts against the same budget
```

## Limits (known shortcuts)

- Budgets and loop counters are in memory: a restart resets them, and several gateway processes do not share them. Next step: a shared store.
- The hash chain detects an edited or removed record in the middle of the log. It does not stop someone who rewrites the whole file and recomputes every hash. Next step: publish the latest hash to a separate write-once store.
- Over stdio the identity comes from the launch flags, so whoever launches the proxy is trusted. With HTTP transport it should come from an authenticated token (the MCP specification defines OAuth-based authorization).
- Over stdio there is no approver yet, so `approve` tools are always refused. Next step: MCP elicitation (the client asks the user) or an approval queue.
- Secret detection is three regular expressions and token counts are estimated from text length; a real deployment needs a proper data classifier and the model's tokenizer.
- The approver is a function call. In a real platform it is an asynchronous request (chat message, ticket) with a timeout.
- The evaluation gold set is 9 hand-written cases with string or state checks, on simulated tools. It is a regression set, not a benchmark: it separates a 1.7B from a 14B model, not two close models. On it, efficiency mostly follows success, because the small model fails by skipping tools rather than by extra calls.

## Next

- Streamable HTTP transport with token-based identity, so one proxy serves many sessions.
- Cascade: try the local model first and escalate to a larger one when a check on its answer fails.
- Evaluation: more cases from real failures, a token-cost column, and a CI job that fails when the success rate drops.

## License

MIT, see [LICENSE](LICENSE).
