# Microsoft AutoGen

This example guards [Microsoft AutoGen](https://microsoft.github.io/autogen/) agent tools with
`client.Gateway` ([`client.py`](../../client.py)).

AutoGen's `AssistantAgent` takes plain Python functions directly in `tools=[...]`. Wrap each
function with `gw.guard(name)` before passing it to the agent:

```python
agent = AssistantAgent(
    name="support_agent",
    model_client=model_client,
    tools=[
        guard_tool(gw, "notes.read", read_notes),
        guard_tool(gw, "invoice.refund", refund_invoice),
        guard_tool(gw, "shell.exec", run_shell),
    ],
)
```

Before each tool executes, `Gateway` posts the call to the local Squidbrake gateway:

- If the rule says **allow**, the function runs immediately and Squidbrake records its output and
  duration.
- If the rule says **review**, the call waits while a person approves or rejects it in the dashboard
  (or on a phone / Slack). If approved, the function runs; if rejected, it never runs.
- If the rule says **deny**, the function is never called.

When Squidbrake blocks or a reviewer rejects a call, `gw.guard` raises `Denied` carrying the reason
(including any note the reviewer typed). `guard_tool` catches `Denied` and returns `refusal(exc)` as
the tool's return value — for example:

```text
NOT RUN: a person rejected invoice.refund in Squidbrake (wrong invoice id). Don't retry it; ask the user how to proceed.
```

Because the refusal comes back as a normal string result rather than an unhandled exception, the
model reads the rejection note on its next turn.

## Run against a local gateway

1. Start Squidbrake with `start.bat` (Windows) or `./start.sh` (macOS/Linux). The dashboard is at
   `http://localhost:8080/dashboard`.
2. Set `GATEWAY_API_KEY` (or `SQUIDBRAKE_KEY`) to the agent key printed on first start. The URL
   defaults to `http://localhost:8080`.
3. Install the example requirements in a virtual environment (AutoGen stays out of Squidbrake's root
   `requirements.txt`; optional if you only run the direct tool demo):

   ```bash
   pip install -r examples/autogen/requirements.txt
   ```

4. Run the demo to fire all three guarded functions against the shipped `rules.yaml` (no LLM API key
   needed):

   ```powershell
   # PowerShell
   $env:GATEWAY_API_KEY = "<agent-key>"
   python examples/autogen/demo.py
   ```

   ```bash
   # macOS/Linux
   GATEWAY_API_KEY="<agent-key>" python examples/autogen/demo.py
   ```

The three calls trigger all three outcomes in the dashboard:

- `notes.read` matches `allow-reads` and runs immediately.
- `invoice.refund` matches `approve-refunds` and waits in the dashboard for a person to approve or
  reject it. Approve it to let the refund run, or reject it with a note to see the refusal message
  returned to the model.
- `shell.exec` with `rm -rf /` is blocked immediately (`block-destructive-shell`), so the function
  never runs.

## Run with an AutoGen AssistantAgent

With `OPENAI_API_KEY` set (and optionally `AUTOGEN_MODEL`, default `gpt-4o-mini`) and AutoGen
installed, pass `--agent` to run the guarded tools inside `AssistantAgent.run`:

```bash
GATEWAY_API_KEY="<agent-key>" OPENAI_API_KEY="sk-..." python examples/autogen/demo.py --agent
```
