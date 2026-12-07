"""Controllable OpenAI-compatible chat/completions server for tests.

Each incoming call pops one step from `FakeLLM.script`:
  {"text": "...", "delay": 0.05}                 streamed text, delay between chunks
  {"tool_calls": [{"name": ..., "arguments": {...}}]}
  {"status": 429, "retry_after": "0.1"} / {"status": 503}
  {"hang": 10}                                    accept and never answer in time
  {"text": "...", "break_after": 2}               stream a few chunks, then drop the connection
When the script is empty a neutral text answer is returned.
"""
import asyncio
import json

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse


class FakeLLM:
    def __init__(self):
        self.script: list = []
        self.requests: list = []
        self.default_delay = 0.0

    def reset(self, *steps):
        self.script = list(steps)
        self.requests = []
        self.default_delay = 0.0


fake = FakeLLM()
app = FastAPI()


def chunk(delta: dict = None, finish: str = None, usage: dict = None) -> str:
    body = {"id": "fake", "object": "chat.completion.chunk", "model": "fake-model",
            "choices": [] if usage else [{"index": 0, "delta": delta or {}, "finish_reason": finish}]}
    if usage:
        body["usage"] = usage
    return f"data: {json.dumps(body, ensure_ascii=False)}\n\n"


@app.get("/v1/models")
async def models():
    return {"data": [{"id": "fake-model"}]}


@app.post("/v1/chat/completions")
async def completions(request: Request):
    body = await request.json()
    fake.requests.append(body)
    step = fake.script.pop(0) if fake.script else {"text": "Готово."}

    if "status" in step:
        headers = {"Retry-After": step["retry_after"]} if step.get("retry_after") else {}
        return JSONResponse({"error": {"message": "fake error"}}, status_code=step["status"], headers=headers)
    if "hang" in step:
        await asyncio.sleep(step["hang"])
        return JSONResponse({"error": "too late"}, status_code=504)

    prompt_tokens = sum(len(json.dumps(m, ensure_ascii=False)) for m in body["messages"]) // 3

    async def gen():
        if "tool_calls" in step and step.get("gemini_style"):
            # как OpenAI-совместимый слой Gemini: каждый вызов целиком, без index, с thought_signature
            for i, tc in enumerate(step["tool_calls"]):
                call = {"id": f"call_g{i}", "type": "function",
                        "function": {"name": tc["name"], "arguments": json.dumps(tc["arguments"], ensure_ascii=False)}}
                if i == 0:
                    call["extra_content"] = {"google": {"thought_signature": "sig-0"}}
                yield chunk({"role": "assistant", "tool_calls": [call]})
            yield chunk(finish="stop")
            yield "data: [DONE]\n\n"
            return
        if "tool_calls" in step:
            for i, tc in enumerate(step["tool_calls"]):
                args = tc["arguments"] if isinstance(tc["arguments"], str) else json.dumps(tc["arguments"], ensure_ascii=False)
                yield chunk({"tool_calls": [{"index": i, "id": f"call_{i}", "type": "function",
                                             "function": {"name": tc["name"], "arguments": ""}}]})
                yield chunk({"tool_calls": [{"index": i, "function": {"arguments": args}}]})
            yield chunk(finish="tool_calls")
            yield chunk(usage={"prompt_tokens": prompt_tokens, "completion_tokens": 20})
            yield "data: [DONE]\n\n"
            return
        text = step["text"]
        parts = [text[i:i + 8] for i in range(0, len(text), 8)] or [""]
        delay = step.get("delay", fake.default_delay)
        for n, p in enumerate(parts):
            if step.get("break_after") is not None and n >= step["break_after"]:
                raise ConnectionResetError("fake stream broken")
            if delay:
                await asyncio.sleep(delay)
            yield chunk({"content": p})
        yield chunk(finish="stop")
        yield chunk(usage={"prompt_tokens": prompt_tokens, "completion_tokens": max(1, len(text) // 3)})
        yield "data: [DONE]\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")
