"""The agent loop: model call, tool calls, model call, until the model answers. The tools one model call asked for run side by side.

A run is traced with the spans of the OpenTelemetry GenAI semantic conventions: `invoke_agent <Agent>` for the run, `chat <model>` for each model call
(model.create makes it) and `execute_tool <tool>` for each tool call. Every one of them carries the conversation (gen_ai.conversation.id) and the
customer (app.customer.id, app.customer.name), and error.type when it failed.
"""
import asyncio, dataclasses, logging, time

from .. import config, model, telemetry
from . import policies

log = logging.getLogger("fakeco.agents")
PRIORITY = ["ok", "error", "tool_timeout_recovered", "context_overflow", "agent_bug"]   # the worst outcome of a turn wins
MAX_CYCLES = 40
BUG_ANSWER = ("I couldn't total your positions. An unexpected error ({type}: {message}) happened in my own code after the portfolio data came back, "
              "so I have no figures to give you.")
FAILED_ANSWER = "Sorry, I ran into a problem and couldn't finish that. Please try again later."   # the Concierge's own call can fail too: nothing about how
RUN_ATTRIBUTES = ("gen_ai.conversation.id", "app.customer.id", "app.customer.name")   # the keys of `base` that go on every span of a run


def worst(*outcomes):
    return max(outcomes, key=PRIORITY.index)


@dataclasses.dataclass
class ToolResult:
    text: str                       # what the model reads
    error: tuple = None             # (type, message) when the tool failed
    outcome: str = "ok"
    cards: list = dataclasses.field(default_factory=list)
    data: object = None             # the backend's JSON, for the agent's own code
    calls: list = dataclasses.field(default_factory=list)   # the tool calls a specialist made (ask tools)


@dataclasses.dataclass
class Agent:
    name: str
    system: str
    tools: list                     # tool definitions (Messages API)
    execute: object                 # async (tool name, arguments) -> ToolResult
    after_tools: object = None      # the agent's own code on a tool result: (tool name, ToolResult) -> ToolResult; a bug in it is an agent bug


@dataclasses.dataclass
class Result:
    answer: str = ""
    cards: list = dataclasses.field(default_factory=list)
    outcome: str = "ok"
    error: tuple = None             # (type, message) when the agent itself failed
    calls: list = dataclasses.field(default_factory=list)   # [{"agent", "tool", "arguments", "result", "error"}], for the support transcript
    used: list = dataclasses.field(default_factory=list)    # names of the tools this agent called
    seen: list = dataclasses.field(default_factory=list)    # the text of every tool result this agent read
    span_context: object = None     # the span this run happened in: its invoke_agent span
    started_at: int = None          # when this run started and ended (Unix ns); the evaluation records are stamped with the end
    ended_at: int = None


async def _tool(agent, use, attributes):
    """One tool call, as an `execute_tool <tool>` span. A result the model reads as an error (is_error) marks the span failed."""
    name, args = use["name"], use["input"]
    attributes = {**attributes, "gen_ai.operation.name": "execute_tool", "gen_ai.agent.name": agent.name, "gen_ai.tool.name": name, "gen_ai.tool.type": "function",
                  "gen_ai.tool.call.id": use["id"]}
    description = next((t.get("description") for t in agent.tools if t["name"] == name), None)
    if description:
        attributes["gen_ai.tool.description"] = description
    with telemetry.span(f"execute_tool {name}", attributes=attributes) as sp:
        try:
            r = await agent.execute(name, args)
        except asyncio.CancelledError:
            raise
        except Exception as e:   # the tool code itself broke; the model is told, as with any failed tool
            log.exception("tool %s of %s failed", name, agent.name)
            r = ToolResult(f"{type(e).__name__}: {e}", error=(type(e).__name__, str(e)), outcome="error")
        if r.error:
            telemetry.fail(sp, *r.error)
        return r


async def run(agent, messages, base, *, system=None, stall=False, attrs=None, on_start=None):
    """One agent run for the newest message of `messages`, as an `invoke_agent <Agent>` span. base and attrs: what is known about the run (the
    conversation, the customer, the prompt version); the RUN_ATTRIBUTES of base go on every span of the run, attrs on its invoke_agent span.
    on_start: called with the invoke_agent span, as soon as it starts."""
    system = system or agent.system
    res, msgs, cycles = Result(), list(messages), 0
    common = {k: base[k] for k in RUN_ATTRIBUTES if base and base.get(k) is not None}
    with telemetry.span(f"invoke_agent {agent.name}", attributes={**(attrs or {}), **common, "gen_ai.operation.name": "invoke_agent",
                                                                  "gen_ai.provider.name": config.PROVIDER, "gen_ai.agent.name": agent.name}) as sp:
        res.span_context, res.started_at = sp.get_span_context(), time.time_ns()
        sp.set_attribute("gen_ai.request.model", config.model_for(agent.name))
        if on_start:
            on_start(sp)
        while not res.answer and cycles < MAX_CYCLES:
            cycles += 1
            try:
                reply = await model.create(agent.name, system, msgs, agent.tools, policies.POLICY[agent.name], stall=stall and cycles == 1, attributes=common)
            except model.ModelError as e:   # the provider rejected the request: the run fails, and says so in its answer
                overflow = e.error_type == "ContextWindowExceededError"
                res.error, res.outcome, res.cards = (e.error_type, str(e)), worst(res.outcome, "context_overflow" if overflow else "error"), []
                res.answer = policies.overflow_answer(msgs) if overflow and agent.name != "Concierge" else FAILED_ANSWER
                telemetry.fail(sp, e.error_type, str(e))
                break
            msgs.append({"role": "assistant", "content": reply["content"]})
            uses = [b for b in reply["content"] if b["type"] == "tool_use"]
            if not uses:
                res.answer = "\n".join(b["text"] for b in reply["content"] if b["type"] == "text")
                break
            results = await asyncio.gather(*(_tool(agent, u, common) for u in uses))
            for u, r in zip(uses, results):
                res.used.append(u["name"])
                res.calls.append({"agent": agent.name, "tool": u["name"], "arguments": u["input"], "result": r.text[:2000], "error": r.text[:500] if r.error else None})
                res.calls += r.calls
                res.outcome = worst(res.outcome, r.outcome)
            if agent.after_tools:
                try:
                    results = [r if r.error else agent.after_tools(u["name"], r) for u, r in zip(uses, results)]
                except Exception as e:
                    # a bug in the agent's own code. No further model call is made; the agent answers with the failure.
                    log.exception("the code of %s failed after its tools", agent.name)
                    res.outcome, res.cards = "agent_bug", []
                    res.answer = BUG_ANSWER.format(type=type(e).__name__, message=e)
                    telemetry.fail(sp, type(e).__name__, str(e))
                    break
            res.cards = [c for r in results if not r.error for c in r.cards]   # the cards of the newest tool results
            res.seen += [r.text for r in results]
            msgs.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": u["id"], "content": r.text, **({"is_error": True} if r.error else {})}
                                                     for u, r in zip(uses, results)]})
        if not res.answer:   # MAX_CYCLES model calls all asked for tools, or the last answer had no text
            res.answer, res.outcome = FAILED_ANSWER, worst(res.outcome, "error")
            telemetry.fail(sp, "NoAnswerError", f"no answer after {cycles} model calls")
        sp.set_attributes({"app.agent.outcome": res.outcome, "app.agent.cycles": cycles})
        res.ended_at = time.time_ns()
    return res
