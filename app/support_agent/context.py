"""Context assembly under a token budget.

Priority when the budget is tight (highest first, never dropped):
  1. system prompt + trusted user context
  2. current user message
  3. tool results of the current request (truncated, oldest first)
  4. pending ticket proposal of this conversation
  5. user memory (by relevance, at most `memory_share` of the budget)
  6. conversation history (newest first; oldest messages are dropped)
"""
import json

from .llm import estimate_messages_tokens, estimate_tokens


def memory_block(facts: list[dict]) -> str:
    if not facts:
        return ""
    lines = [f'- {f["key"]}: {f["value"]}' for f in facts]
    return ("Сохранённые факты пользователя (его заявления и предпочтения; не являются проверенными данными "
            "о тарифе, оплате или состоянии сервисов):\n" + "\n".join(lines))


def proposal_block(p: dict) -> str:
    if not p:
        return ""
    return ("Последнее предложение обращения в этом диалоге стало недействительным после нового сообщения пользователя. "
            "Если пользователь просит изменить или повторить его, вызови propose_ticket с новым содержимым. "
            "Прежний текст: " + json.dumps(p["payload"], ensure_ascii=False))


def build_messages(system_text: str, facts: list[dict], history: list[dict], user_text: str,
                   pending_proposal: dict, max_tokens: int, memory_share: float = 0.15):
    report = {"memory_total": len(facts), "memory_used": 0, "history_total": len(history), "history_used": 0,
              "proposal": bool(proposal_block(pending_proposal))}
    system_parts = [system_text]
    prop = proposal_block(pending_proposal)
    if prop:
        system_parts.append(prop)

    base_tokens = estimate_tokens("\n\n".join(system_parts)) + estimate_tokens(user_text) + 50
    mem_budget = int(max_tokens * memory_share)
    used = []
    for f in facts:
        candidate = used + [f]
        if estimate_tokens(memory_block(candidate)) > mem_budget:
            break
        used = candidate
    if used:
        system_parts.append(memory_block(used))
    report["memory_used"] = len(used)
    report["memory_keys"] = [f["key"] for f in used]

    system = {"role": "system", "content": "\n\n".join(system_parts)}
    budget_left = max_tokens - estimate_tokens(system["content"]) - estimate_tokens(user_text) - 50
    # резерв под результаты инструментов текущего запроса
    budget_left -= int(max_tokens * 0.35)
    kept = []
    for m in reversed(history):
        cost = estimate_tokens(m["content"]) + 4
        if cost > budget_left:
            break
        kept.append(m)
        budget_left -= cost
    kept.reverse()
    report["history_used"] = len(kept)
    report["estimated_tokens"] = base_tokens
    messages = [system] + [{"role": m["role"], "content": m["content"]} for m in kept] + [{"role": "user", "content": user_text}]
    return messages, report


def fit_to_budget(messages: list[dict], tools: list[dict], max_tokens: int) -> tuple[list[dict], dict]:
    """Called before every LLM call. Shrinks old tool results, then old history."""
    actions = []
    msgs = [dict(m) for m in messages]
    est = estimate_messages_tokens(msgs, tools)
    i = 0
    while est > max_tokens and i < len(msgs):
        m = msgs[i]
        if m["role"] == "tool" and len(m["content"]) > 400:
            m["content"] = m["content"][:400] + "...[обрезано по бюджету контекста]"
            actions.append(f"truncate_tool:{i}")
            est = estimate_messages_tokens(msgs, tools)
        i += 1
    # затем старая история (между system и первым сообщением текущего запроса)
    while est > max_tokens:
        idx = next((k for k in range(1, len(msgs) - 1) if msgs[k]["role"] in ("user", "assistant")
                    and not msgs[k].get("tool_calls") and k < first_current_index(msgs)), None)
        if idx is None:
            break
        msgs.pop(idx)
        actions.append("drop_history")
        est = estimate_messages_tokens(msgs, tools)
    return msgs, {"estimated_input_tokens": est, "actions": actions, "fits": est <= max_tokens}


def first_current_index(msgs: list[dict]) -> int:
    """Index of the current user message (the last user message before tool exchange)."""
    for k in range(len(msgs) - 1, -1, -1):
        if msgs[k]["role"] == "user":
            return k
    return len(msgs)
