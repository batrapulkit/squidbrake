# LangGraph

This example guards a [LangGraph](https://langchain-ai.github.io/langgraph/) agent's tools with
`client.Gateway` ([`client.py`](../../client.py)).

Pass your `@tool` list through `gw.guard_tools(tools)` before handing it to LangGraph's `ToolNode`:

```python
tools = gw.guard_tools([read_notes, refund_invoice, run_shell])
tool_node = ToolNode(tools)
```

Before each tool executes, `Gateway` posts the call to the local Squidbrake gateway:

- If the rule says **allow**, the tool runs immediately and Squidbrake records the output and duration.
- If the rule says **review**, the call waits while a person approves or rejects it in the dashboard
  (or on a phone / Slack). If approved, the tool runs; if rejected, the tool never runs.
- If the rule says **deny**, the tool function is never called.

When Squidbrake blocks or a reviewer rejects a call, `gw.guard` raises `Denied` carrying the reason
(including any note the reviewer typed). `gw.guard_tools` catches `Denied` and returns `refusal(exc)`
as the `ToolMessage` content — for example:

```text
NOT RUN: a person rejected invoice.refund in Squidbrake (wrong invoice id). Don't retry it; ask the user how to proceed.
```

Because the refusal comes back as a normal `ToolMessage` instead of raising an unhandled exception,
the graph stays intact and the model reads the rejection note on the next step.

## Run against a local gateway

1. Start Squidbrake with `start.bat` (Windows) or `./start.sh` (macOS/Linux). The dashboard is at
   `http://localhost:8080/dashboard`.
2. Set `GATEWAY_API_KEY` (or `SQUIDBRAKE_KEY`) to the agent key printed on first start. The URL
   defaults to `http://localhost:8080`.
3. Install the example dependencies in a virtual environment (LangGraph stays out of Squidbrake's
   root `requirements.txt`):

   ```bash
   pip install -r examples/langgraph/requirements.txt
   ```

4. Run the demo. The default run drives a `StateGraph` (`MessagesState` + `ToolNode`) with a
   scripted model node, so **no LLM API key is needed**:

   ```powershell
   # PowerShell
   $env:GATEWAY_API_KEY = "<agent-key>"
   python examples/langgraph/demo.py
   ```

   ```bash
   # macOS/Linux
   GATEWAY_API_KEY="<agent-key>" python examples/langgraph/demo.py
   ```

The three tool calls trigger all three outcomes in the dashboard against the shipped `rules.yaml`:

- `notes.read` matches `allow-reads` and runs immediately.
- `invoice.refund` matches `approve-refunds` and pauses in the dashboard for a person to approve or
  reject it. Approve it to let the refund run, or reject it with a note to see your rejection note
  returned to the model as the tool result.
- `shell.exec` with `rm -rf /` is blocked immediately (`block-destructive-shell`), so the function
  never runs.

## Run with a real model

Pass `--agent` with `OPENAI_API_KEY` set (and optionally `LANGGRAPH_MODEL`, default `gpt-4o-mini`)
to run the same guarded `StateGraph` with `ChatOpenAI`:

```bash
GATEWAY_API_KEY="<agent-key>" OPENAI_API_KEY="sk-..." python examples/langgraph/demo.py --agent
```
