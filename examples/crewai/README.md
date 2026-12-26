# CrewAI

This example guards [CrewAI](https://www.crewai.com/) `BaseTool` tools with `client.Gateway`
([`client.py`](../../client.py)).

CrewAI tools are subclasses of `BaseTool` with a `_run` method. `guard_crewai_tool(gw, tool)`
wraps `_run` with `gw.guard(name)` so every call is checked by Squidbrake before it executes:

```python
tools = [
    guard_crewai_tool(gw, ReadNotesTool(), name="notes.read"),
    guard_crewai_tool(gw, RefundInvoiceTool(), name="invoice.refund"),
    guard_crewai_tool(gw, RunShellTool(), name="shell.exec"),
]
```

Before a tool runs, `Gateway` posts the call to the local Squidbrake gateway:

- If the rule says **allow**, `_run` executes immediately and Squidbrake records the output and duration.
- If the rule says **review**, the call waits while a person approves or rejects it in the dashboard
  (or on a phone / Slack). If approved, `_run` executes; if rejected, `_run` never runs.
- If the rule says **deny**, `_run` is never called.

When Squidbrake blocks or a reviewer rejects a call, `gw.guard` raises `Denied` carrying the reason
(including any note the reviewer wrote). `guard_crewai_tool` catches `Denied` and returns
`refusal(exc)` as the tool's output string — for example:

```text
NOT RUN: a person rejected invoice.refund in Squidbrake (wrong invoice id). Don't retry it; ask the user how to proceed.
```

That way the rejection note reaches the model cleanly instead of aborting the crew run.

## Run against a local gateway

1. Start Squidbrake with `start.bat` (Windows) or `./start.sh` (macOS/Linux). The dashboard is at
   `http://localhost:8080/dashboard`.
2. Set `GATEWAY_API_KEY` (or `SQUIDBRAKE_KEY`) to the agent key printed on first start. The URL
   defaults to `http://localhost:8080`.
3. Install the example requirements in a virtual environment (CrewAI stays out of Squidbrake's root
   `requirements.txt`; optional if you only run the direct tool demo):

   ```bash
   pip install -r examples/crewai/requirements.txt
   ```

4. Run the demo to fire all three guarded tools against the shipped `rules.yaml` (no LLM API key
   needed):

   ```powershell
   # PowerShell
   $env:GATEWAY_API_KEY = "<agent-key>"
   python examples/crewai/demo.py
   ```

   ```bash
   # macOS/Linux
   GATEWAY_API_KEY="<agent-key>" python examples/crewai/demo.py
   ```

The three calls trigger all three outcomes in the dashboard:

- `notes.read` matches `allow-reads` and runs immediately.
- `invoice.refund` matches `approve-refunds` and waits in the dashboard for a person to approve or
  reject it. Approve it to let the refund run, or reject it with a note to see the refusal message
  returned to the model.
- `shell.exec` with `rm -rf /` is blocked immediately (`block-destructive-shell`), so `_run` never
  executes.

## Run with a full CrewAI Crew

With `OPENAI_API_KEY` set and `crewai` installed, pass `--agent` to run the guarded tools inside
`Crew.kickoff()`:

```bash
GATEWAY_API_KEY="<agent-key>" OPENAI_API_KEY="sk-..." python examples/crewai/demo.py --agent
```
