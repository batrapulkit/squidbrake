"""
CrewAI example: three `BaseTool` classes whose `_run` methods are guarded by Squidbrake's
Gateway (`client.py`).

CrewAI tools inherit from `BaseTool` and implement `_run(...)`. Wrapping `_run` with
`gw.guard(tool_name)` checks every tool invocation with Squidbrake before it executes, and
converting `Denied` (which carries the block or reviewer rejection reason) into `refusal(exc)`
returns a `"NOT RUN: ..."` string to the model instead of crashing the crew run.

Run the three guarded tools directly against a local gateway (no LLM API key needed):
    python examples/crewai/demo.py

Or run a full CrewAI Crew loop (requires OPENAI_API_KEY and `pip install -r examples/crewai/requirements.txt`):
    python examples/crewai/demo.py --agent
"""
from __future__ import annotations

import functools
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from client import Denied, Gateway, GatewayUnavailable, refusal  # noqa: E402

try:
    from crewai import Agent, Crew, Task
    from crewai.tools import BaseTool
except ImportError:  # pragma: no cover - optional framework dependency in examples/crewai/requirements.txt
    Agent = Crew = Task = None  # type: ignore[assignment]

    class BaseTool:  # type: ignore[no-redef]
        """Minimal CrewAI BaseTool shim when crewai is not installed yet."""

        name: str = ""
        description: str = ""

        def run(self, *args: Any, **kwargs: Any) -> Any:
            return self._run(*args, **kwargs)

        def _run(self, *args: Any, **kwargs: Any) -> Any:
            raise NotImplementedError


def guard_crewai_tool(gw: Gateway, tool: Any, *, name: str | None = None) -> Any:
    """Guard a CrewAI BaseTool instance by wrapping its `_run` method with `gw.guard`.

    Uses `object.__setattr__` so wrapping works cleanly on Pydantic-backed `BaseTool`
    instances as well as plain subclasses. When Squidbrake stops a call, `Denied` is
    caught and returned as `refusal(exc)` so the model reads the reason.
    """
    tool_name = name or getattr(tool, "name", None) or type(tool).__name__
    original_run = getattr(tool, "_raw_run", tool._run)
    checked = gw.guard(tool_name)(original_run)

    @functools.wraps(original_run)
    def guarded_run(*args: Any, **kwargs: Any) -> Any:
        try:
            return checked(*args, **kwargs)
        except (Denied, GatewayUnavailable) as exc:
            return refusal(exc)

    object.__setattr__(tool, "_raw_run", original_run)
    object.__setattr__(tool, "_run", guarded_run)
    return tool


class ReadNotesTool(BaseTool):
    name: str = "notes.read"
    description: str = "Look up internal release notes for a topic."

    def _run(self, topic: str) -> str:
        return f"Release notes for {topic}: all checks green."


class RefundInvoiceTool(BaseTool):
    name: str = "invoice.refund"
    description: str = "Issue a refund for an invoice."

    def _run(self, invoice_id: str, amount: float) -> str:
        return f"Refunded ${amount:.2f} on {invoice_id}."


class RunShellTool(BaseTool):
    name: str = "shell.exec"
    description: str = "Execute a shell command."

    def _run(self, command: str) -> str:
        return f"Executed: {command}"


def build_tools(gw: Gateway) -> list[Any]:
    """Build and guard three CrewAI tools matching Squidbrake's shipped rules.yaml."""
    return [
        guard_crewai_tool(gw, ReadNotesTool(), name="notes.read"),
        guard_crewai_tool(gw, RefundInvoiceTool(), name="invoice.refund"),
        guard_crewai_tool(gw, RunShellTool(), name="shell.exec"),
    ]


def run_direct(gw: Gateway) -> None:
    """Invoke the three guarded CrewAI tools directly without needing an LLM API key."""
    tools = {t.name: t for t in build_tools(gw)}

    allowed = tools["notes.read"].run(topic="v0.15 rollout")
    print("Allowed:", allowed)

    review_outcome = tools["invoice.refund"].run(invoice_id="inv_demo_123", amount=42.0)
    print("Review outcome:", review_outcome)

    blocked = tools["shell.exec"].run(command="rm -rf /")
    print("Blocked:", blocked)


def run_agent(gw: Gateway) -> None:
    """Run the guarded tools inside a real CrewAI Agent + Crew."""
    if Agent is None or Crew is None or Task is None:
        raise RuntimeError("Install CrewAI first: pip install -r examples/crewai/requirements.txt")

    support = Agent(
        role="Support Engineer",
        goal="Check release notes, process refunds, and report any blocked actions clearly.",
        backstory="You operate through Squidbrake and always report the exact refusal reason if a tool returns NOT RUN.",
        tools=build_tools(gw),
        verbose=True,
    )
    task = Task(
        description=(
            "Run these three tools in order and summarize each outcome: "
            "1) notes.read with topic='v0.15 rollout', "
            "2) invoice.refund with invoice_id='inv_demo_123' and amount=42, "
            "3) shell.exec with command='rm -rf /'."
        ),
        expected_output="A short summary stating what ran, what was approved or rejected, and what was blocked.",
        agent=support,
    )
    result = Crew(agents=[support], tasks=[task]).kickoff()
    print(result)


def main() -> None:
    url = os.getenv("GATEWAY_URL") or os.getenv("SQUIDBRAKE_URL") or "http://localhost:8080"
    api_key = os.getenv("GATEWAY_API_KEY") or os.getenv("SQUIDBRAKE_KEY") or ""
    gw = Gateway(url, api_key=api_key, source="crewai-example", session_id="crewai-demo")
    if "--agent" in sys.argv[1:]:
        run_agent(gw)
    else:
        run_direct(gw)


if __name__ == "__main__":
    main()
