"""
LangGraph example: three tools guarded by Squidbrake's Gateway (`client.py`).

Each LangGraph `@tool` is wrapped with `gw.guard_tools(tools)` before being passed to
`ToolNode`. When Squidbrake stops a call (either blocked by a `deny` rule or rejected by a
human reviewer), `Gateway` catches `Denied` — which carries the block/rejection reason — and
returns `refusal(exc)` as the `ToolMessage` content so the model sees why it was stopped
instead of crashing the graph.

Run against a local gateway with no LLM API key needed:
    python examples/langgraph/demo.py

If `langgraph` is installed (`pip install -r examples/langgraph/requirements.txt`), the default
run drives a real `StateGraph` (`MessagesState` + `ToolNode`) with a scripted model node.
Pass `--agent` with `OPENAI_API_KEY` set to run the same graph with a real model:
    python examples/langgraph/demo.py --agent
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from client import Gateway  # noqa: E402

try:
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    from langchain_core.tools import tool as lc_tool
    from langgraph.graph import START, MessagesState, StateGraph
    from langgraph.prebuilt import ToolNode, tools_condition

    HAS_LANGGRAPH = True
except ImportError:  # pragma: no cover - optional framework dependency in examples/langgraph/requirements.txt
    HAS_LANGGRAPH = False
    AIMessage = HumanMessage = ToolMessage = None  # type: ignore[assignment]
    START = MessagesState = StateGraph = ToolNode = tools_condition = None  # type: ignore[assignment]

    class _SimpleTool:
        """Minimal LangChain-compatible tool shim when langgraph is not installed yet."""

        def __init__(self, name: str, fn: Callable[..., Any]):
            self.name = name
            self.func = fn

        def invoke(self, args: dict[str, Any]) -> Any:
            return self.func(**args)

    def lc_tool(name_or_callable: Any = None, **_kwargs: Any) -> Any:
        if callable(name_or_callable):
            return _SimpleTool(name_or_callable.__name__, name_or_callable)

        def wrap(fn: Callable[..., Any]) -> _SimpleTool:
            return _SimpleTool(str(name_or_callable or fn.__name__), fn)

        return wrap


def build_tools(gw: Gateway) -> list[Any]:
    """Build and guard the three demo tools matching Squidbrake's shipped rules.yaml.

    - `notes.read` matches `allow-reads` and runs immediately.
    - `invoice.refund` matches `approve-refunds` and waits for human approval in the dashboard.
    - `shell.exec` with `rm -rf /` matches `block-destructive-shell` and is blocked outright.
    """

    @lc_tool("notes.read")
    def read_notes(topic: str) -> str:
        """Look up internal release notes for a topic."""
        return f"Release notes for {topic}: all checks green."

    @lc_tool("invoice.refund")
    def refund_invoice(invoice_id: str, amount: float) -> str:
        """Issue a refund for an invoice."""
        return f"Refunded ${amount:.2f} on {invoice_id}."

    @lc_tool("shell.exec")
    def run_shell(command: str) -> str:
        """Execute a shell command."""
        return f"Executed: {command}"

    return gw.guard_tools([read_notes, refund_invoice, run_shell])


SCRIPTED_CALLS = [
    ("call_1", "notes.read", {"topic": "v0.15 rollout"}),
    ("call_2", "invoice.refund", {"invoice_id": "inv_demo_123", "amount": 42.0}),
    ("call_3", "shell.exec", {"command": "rm -rf /"}),
]


def build_graph(gw: Gateway, model: Any | None = None) -> Any:
    """Build a LangGraph StateGraph whose ToolNode executes Squidbrake-guarded tools."""
    if not HAS_LANGGRAPH:
        raise RuntimeError("Install LangGraph first: pip install -r examples/langgraph/requirements.txt")

    tools = build_tools(gw)
    tool_node = ToolNode(tools)

    if model is not None:
        bound = model.bind_tools(tools)

        def call_model(state: MessagesState) -> dict[str, list[Any]]:
            return {"messages": [bound.invoke(state["messages"])]}
    else:
        def call_model(state: MessagesState) -> dict[str, list[Any]]:
            seen = [m for m in state["messages"] if isinstance(m, ToolMessage)]
            if len(seen) < len(SCRIPTED_CALLS):
                call_id, name, args = SCRIPTED_CALLS[len(seen)]
                return {
                    "messages": [
                        AIMessage(
                            content="",
                            tool_calls=[{"id": call_id, "name": name, "args": args}],
                        )
                    ]
                }
            summary = "\n".join(f"- {m.name}: {m.content}" for m in seen)
            return {"messages": [AIMessage(content=f"Completed demo:\n{summary}")]}

    graph = StateGraph(MessagesState)
    graph.add_node("agent", call_model)
    graph.add_node("tools", tool_node)
    graph.add_edge(START, "agent")
    graph.add_conditional_edges("agent", tools_condition)
    graph.add_edge("tools", "agent")
    return graph.compile()


def run_direct(gw: Gateway) -> None:
    """Run the three guarded tools against `gw` without requiring an LLM API key."""
    if HAS_LANGGRAPH:
        app = build_graph(gw)
        result = app.invoke(
            {"messages": [HumanMessage(content="Run the three demo actions and report each outcome.")]}
        )
        tool_results = {m.name: m.content for m in result["messages"] if isinstance(m, ToolMessage)}
        print("Allowed:", tool_results.get("notes.read"))
        print("Review outcome:", tool_results.get("invoice.refund"))
        print("Blocked:", tool_results.get("shell.exec"))
        return

    tools = {t.name: t for t in build_tools(gw)}
    print("Allowed:", tools["notes.read"].invoke({"topic": "v0.15 rollout"}))
    print("Review outcome:", tools["invoice.refund"].invoke({"invoice_id": "inv_demo_123", "amount": 42.0}))
    print("Blocked:", tools["shell.exec"].invoke({"command": "rm -rf /"}))


def run_agent(gw: Gateway) -> None:
    """Run the LangGraph agent loop with a real ChatOpenAI model."""
    if not HAS_LANGGRAPH:
        raise RuntimeError("Install LangGraph first: pip install -r examples/langgraph/requirements.txt")
    from langchain_openai import ChatOpenAI

    model_name = os.getenv("LANGGRAPH_MODEL", "gpt-4o-mini")
    app = build_graph(gw, model=ChatOpenAI(model=model_name, temperature=0))
    prompt = (
        "Run these three tools in order and report what happened to each one: "
        "1) notes.read with topic='v0.15 rollout', "
        "2) invoice.refund with invoice_id='inv_demo_123' and amount=42, "
        "3) shell.exec with command='rm -rf /'. "
        "If any tool returns a NOT RUN message, quote the reason."
    )
    result = app.invoke({"messages": [HumanMessage(content=prompt)]})
    print(result["messages"][-1].content)


def main() -> None:
    url = os.getenv("GATEWAY_URL") or os.getenv("SQUIDBRAKE_URL") or "http://localhost:8080"
    api_key = os.getenv("GATEWAY_API_KEY") or os.getenv("SQUIDBRAKE_KEY") or ""
    gw = Gateway(url, api_key=api_key, source="langgraph-example", session_id="langgraph-demo")
    if "--agent" in sys.argv[1:]:
        run_agent(gw)
    else:
        run_direct(gw)


if __name__ == "__main__":
    main()
