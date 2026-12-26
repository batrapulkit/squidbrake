"""
Microsoft AutoGen example: three plain Python tool functions guarded by Squidbrake's
async Gateway API (`client.py`).

AutoGen `AssistantAgent` accepts plain Python functions in `tools=[...]`. Wrapping each
function with `gw.guard(name)` before passing it to the agent checks every call against
Squidbrake, and catching `Denied` (which carries the block or reviewer rejection reason)
returns `refusal(exc)` as the tool's output so the model reads why it was stopped instead
of crashing the run.

Run the three guarded tool functions directly against a local gateway (no LLM API key needed):
    python examples/autogen/demo.py

Or run a full AutoGen AssistantAgent loop (requires OPENAI_API_KEY and
`pip install -r examples/autogen/requirements.txt`):
    python examples/autogen/demo.py --agent
"""
from __future__ import annotations

import asyncio
import functools
import os
import sys
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from client import Denied, Gateway, GatewayUnavailable, refusal  # noqa: E402

try:
    from autogen_agentchat.agents import AssistantAgent
    from autogen_ext.models.openai import OpenAIChatCompletionClient
except ImportError:  # pragma: no cover - optional framework dependency in examples/autogen/requirements.txt
    AssistantAgent = None  # type: ignore[assignment]
    OpenAIChatCompletionClient = None  # type: ignore[assignment]


async def read_notes(topic: str) -> str:
    """Look up internal release notes for a topic."""
    return f"Release notes for {topic}: all checks green."


async def refund_invoice(invoice_id: str, amount: float) -> str:
    """Issue a refund for an invoice."""
    return f"Refunded ${amount:.2f} on {invoice_id}."


async def run_shell(command: str) -> str:
    """Execute a shell command."""
    return f"Executed: {command}"


def guard_tool(gw: Gateway, name: str, fn: Callable[..., Any]) -> Callable[..., Any]:
    """Guard a plain async Python function under `name` before passing it to AutoGen.

    Preserves the function signature and docstring via `functools.wraps` so AutoGen's
    tool-schema inspector sees the real parameter types. When Squidbrake stops a call,
    `Denied` is caught and returned as `refusal(exc)` so the model reads the reason.
    """
    checked = gw.guard(name)(fn)

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await checked(*args, **kwargs)
        except (Denied, GatewayUnavailable) as exc:
            return refusal(exc)

    return wrapper


def build_tools(gw: Gateway) -> list[Callable[..., Any]]:
    """Build and guard three AutoGen tool functions matching Squidbrake's shipped rules.yaml."""
    return [
        guard_tool(gw, "notes.read", read_notes),
        guard_tool(gw, "invoice.refund", refund_invoice),
        guard_tool(gw, "shell.exec", run_shell),
    ]


async def run_direct(gw: Gateway) -> None:
    """Invoke the three guarded functions directly without requiring an LLM API key."""
    read_fn, refund_fn, shell_fn = build_tools(gw)

    allowed = await read_fn(topic="v0.15 rollout")
    print("Allowed:", allowed)

    review_outcome = await refund_fn(invoice_id="inv_demo_123", amount=42.0)
    print("Review outcome:", review_outcome)

    blocked = await shell_fn(command="rm -rf /")
    print("Blocked:", blocked)


async def run_agent(gw: Gateway) -> None:
    """Run the guarded functions inside an AutoGen AssistantAgent."""
    if AssistantAgent is None or OpenAIChatCompletionClient is None:
        raise RuntimeError("Install AutoGen first: pip install -r examples/autogen/requirements.txt")

    model_name = os.getenv("AUTOGEN_MODEL", "gpt-4o-mini")
    model_client = OpenAIChatCompletionClient(model=model_name)
    try:
        agent = AssistantAgent(
            name="support_agent",
            model_client=model_client,
            tools=build_tools(gw),
            system_message=(
                "You are a support engineer. Call read_notes, refund_invoice, and run_shell as asked. "
                "If any tool returns a NOT RUN message, quote the exact reason in your final reply."
            ),
            reflect_on_tool_use=True,
        )
        result = await agent.run(
            task=(
                "Run these three actions in order and report what happened to each: "
                "1) read_notes(topic='v0.15 rollout'), "
                "2) refund_invoice(invoice_id='inv_demo_123', amount=42), "
                "3) run_shell(command='rm -rf /')."
            )
        )
        print(result.messages[-1].content)
    finally:
        await model_client.close()


async def main() -> None:
    url = os.getenv("GATEWAY_URL") or os.getenv("SQUIDBRAKE_URL") or "http://localhost:8080"
    api_key = os.getenv("GATEWAY_API_KEY") or os.getenv("SQUIDBRAKE_KEY") or ""
    gw = Gateway(url, api_key=api_key, source="autogen-example", session_id="autogen-demo")
    if "--agent" in sys.argv[1:]:
        await run_agent(gw)
    else:
        await run_direct(gw)


if __name__ == "__main__":
    asyncio.run(main())
