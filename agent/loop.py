"""The agent loop.

This is the part that makes it an agent rather than a pipeline. There is no
fixed order of operations: the model reads what it has learned so far and picks
the next tool itself. A promising company gets three fetches; a dead end gets
abandoned after one.

The loop's own job is small and boring on purpose: dispatch the calls the model
asks for, feed results back, keep a trace, and stop.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field

from .config import FALLBACKS, Settings, load_settings
from .critic import draft_until_good
from .llm import Usage, build_llm
from .pricing import describe_cost
from .store import Store
from .tools import HANDLERS, TOOL_SPECS, ToolContext

SYSTEM = """You are a prospecting agent. You are given an ideal customer profile
and you return researched, scored prospects with outreach drafts.

Work company by company rather than doing one stage for everybody at once. For
each candidate:

1. search_companies to find candidates. Two or three searches from different
   angles is enough; then pick the most promising company and research it.
   Finish one company (score it, save or drop it) before searching again.
2. fetch_company_page on the company's own site. The about or careers page
   usually carries more signal than the landing page.
3. extract_signals with the company name. It reads the page you just fetched.
4. score_fit. If the score is below {min_score}, drop the company and move on.
   Do not draft for a company you would not contact.
5. For companies that clear the bar, call save_prospect with the signals, the
   score, and the reasoning. Leave subject and body empty; drafting and review
   happen after you finish.

Rules:
- Never invent a fact. If the page does not say it, it is not a signal.
- Do not fetch LinkedIn. The tool refuses it anyway.
- A company you cannot fetch is a company you cannot score. Move on.
- Stop when you have {target} saved prospects or you run out of candidates, then
  reply with a short plain-text summary of what you found and what you skipped.

You have {target} prospects to find. Be efficient with tool calls."""


@dataclass
class RunResult:
    run_id: str
    prospects: list[dict]
    usage: Usage
    cost_usd: float
    cost_label: str
    iterations: int
    summary: str
    model_switches: list = field(default_factory=list)

    @property
    def cost_per_prospect(self) -> float:
        qualified = len(self.prospects) or 1
        return self.cost_usd / qualified


def run(
    icp: str,
    settings: Settings | None = None,
    on_event=None,
) -> RunResult:
    """Run the agent against an ICP description.

    on_event(kind, payload) is called for progress: "tool", "text", "critic".
    """
    settings = settings or load_settings()
    llm = build_llm(
        settings.provider, settings.model, FALLBACKS.get(settings.provider),
        api_key=settings.api_key,
    )
    store = Store(settings.db_path)
    run_id = f"run_{int(time.time())}_{uuid.uuid4().hex[:6]}"

    store.start_run(run_id, icp, settings.provider, settings.model)
    ctx = ToolContext(llm=llm, store=store, icp=icp, run_id=run_id,
                      min_score=settings.min_fit_score)

    def emit(kind: str, payload):
        if on_event:
            on_event(kind, payload)

    system = SYSTEM.format(target=settings.max_prospects, min_score=settings.min_fit_score)
    messages: list[dict] = [
        {"role": "user", "content": f"Ideal customer profile:\n{icp}"}
    ]

    total = Usage()
    step = 0
    summary = ""

    started = time.monotonic()
    for iteration in range(1, settings.max_iterations + 1):
        step = iteration
        if (settings.research_seconds is not None
                and time.monotonic() - started > settings.research_seconds):
            summary = (f"Stopped research at the {settings.research_seconds:.0f}-second "
                       f"budget with {ctx.saved} prospect(s) saved.")
            break
        _window(messages, icp, ctx.saved, ctx.scored)
        reply = llm.complete(system, messages, TOOL_SPECS)
        total = total + reply.usage

        if reply.text:
            emit("text", reply.text)

        if not reply.wants_tools:
            summary = reply.text
            break

        # Older rounds are re-sent on every call, so shrink them first. The full
        # text is already in the store; the model only needs the gist.
        _compact(messages)

        # Record the assistant turn in whatever shape the provider needs back.
        messages.append(_assistant_turn(settings.provider, reply))

        for call in reply.tool_calls:
            handler = HANDLERS.get(call.name)
            if handler is None:
                result, ok = f"ERROR: no such tool {call.name!r}", False
            else:
                try:
                    result = handler(ctx, **call.arguments)
                    # Tools report failure in their text; count it as a failure.
                    ok = not result.startswith(("ERROR", "REFUSED"))
                except TypeError as exc:
                    result, ok = f"ERROR: bad arguments ({exc})", False
                except Exception as exc:  # a tool failing must not kill the run
                    result, ok = f"ERROR: {exc.__class__.__name__}: {exc}", False

            emit("tool", {"tool": call.name, "args": call.arguments, "ok": ok,
                          "result": result[:300]})
            store.log_step(run_id, step, call.name, call.arguments, result, ok)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call.id,
                    "name": call.name,
                    "content": result if ok else result,
                    "is_error": not ok,
                }
            )

        if ctx.saved >= settings.max_prospects:
            summary = f"Reached the target of {settings.max_prospects} prospects."
            break
    else:
        summary = f"Stopped at the {settings.max_iterations}-iteration ceiling."

    # Drafting and review happen after research, so the critic sees a settled
    # set of signals rather than a half-finished one.
    for row in store.prospects(run_id):
        if row["score"] < settings.min_fit_score:
            continue
        draft, verdict, revisions = draft_until_good(ctx, row["company"], row["signals"] or "")
        store.annotate_prospect(
            company=row["company"],
            run_id=run_id,
            verdict=verdict.label,
            note=verdict.reason,
            revisions=revisions,
        )
        if draft.get("subject") and draft.get("body"):
            _update_draft(store, run_id, row["company"], draft)
        emit(
            "critic",
            {
                "company": row["company"],
                "verdict": verdict.label,
                "reason": verdict.reason,
                "revisions": revisions,
            },
        )

    total = total + ctx.usage
    served_by = getattr(llm, "active", settings.model)
    cost, label = describe_cost(
        settings.provider, served_by, total.input_tokens, total.output_tokens
    )
    store.finish_run(
        run_id, total.input_tokens, total.output_tokens, cost, step, "done"
    )

    return RunResult(
        run_id=run_id,
        prospects=store.prospects(run_id),
        usage=total,
        cost_usd=cost,
        cost_label=label,
        iterations=step,
        summary=summary,
        model_switches=getattr(llm, "switches", []),
    )


def _assistant_turn(provider: str, reply) -> dict:
    """Providers want their own assistant turn echoed back verbatim."""
    if provider == "claude":
        return {"role": "assistant", "content": "", "blocks": reply.raw.content}
    if provider == "groq":
        msg = reply.raw.choices[0].message
        # A plain dict, not the SDK object, so _compact can shorten the arguments.
        out = {"role": "assistant", "content": msg.content or ""}
        if msg.tool_calls:
            out["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.function.name,
                        "arguments": tc.function.arguments,
                    },
                }
                for tc in msg.tool_calls
            ]
        return {"role": "assistant", "content": reply.text, "openai_message": out}
    if provider == "gemini":
        return {"role": "assistant", "content": reply.text, "gemini_parts": reply.raw}
    return {"role": "assistant", "content": reply.text}


# Only the latest rounds are re-sent in full; older ones are dropped whole so
# every tool call keeps its matching result.
KEEP_ROUNDS = 4


def _window(messages: list[dict], icp: str, saved: int, scored: dict | None = None) -> None:
    starts = [i for i, m in enumerate(messages) if m["role"] == "assistant"]
    if len(starts) <= KEEP_ROUNDS:
        return
    del messages[1 : starts[-KEEP_ROUNDS]]
    # Trimming drops the score results, so restate them or the model forgets
    # it already scored a company and wanders off searching again.
    done = ", ".join(
        f"{c} ({s if s is not None else '?'})" for c, s in (scored or {}).items()
    )
    messages[0]["content"] = (
        f"Ideal customer profile:\n{icp}\n\n(Earlier steps were trimmed to save "
        f"tokens. Prospects saved so far: {saved}. Already scored, do not repeat: "
        f"{done or 'none'}.)"
    )


# Free tiers cap tokens per request (Groq: 8,000 a minute), and every earlier
# tool result is re-sent each turn. Past rounds are cut to this many characters.
COMPACT_CHARS = 600


def _clip(text: str) -> str:
    if len(text) <= COMPACT_CHARS:
        return text
    return text[:COMPACT_CHARS] + f" [...{len(text) - COMPACT_CHARS} chars trimmed]"


def _compact(messages: list[dict]) -> None:
    """Shorten tool results and long tool arguments from earlier rounds.

    Called before a new round is appended, so everything already in the list
    is history. Claude and Gemini turns keep their SDK objects untouched.
    """
    for m in messages:
        if m["role"] == "tool" and isinstance(m.get("content"), str):
            m["content"] = _clip(m["content"])
        msg = m.get("openai_message")
        if isinstance(msg, dict):
            for tc in msg.get("tool_calls", []):
                tc["function"]["arguments"] = _clip_args(tc["function"]["arguments"])


def _clip_args(raw: str) -> str:
    """Keep arguments valid JSON so the provider still accepts the history."""
    if len(raw) <= COMPACT_CHARS:
        return raw
    try:
        args = json.loads(raw)
    except ValueError:
        return raw
    if not isinstance(args, dict):
        return raw
    return json.dumps(
        {k: _clip(v) if isinstance(v, str) else v for k, v in args.items()}
    )


def _update_draft(store: Store, run_id: str, company: str, draft: dict) -> None:
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(store.path)) as conn:
        conn.execute(
            "UPDATE prospects SET subject=?, body=? WHERE run_id=? AND company=?",
            (draft.get("subject", ""), draft.get("body", ""), run_id, company),
        )
        conn.commit()


__all__ = ["run", "RunResult"]
