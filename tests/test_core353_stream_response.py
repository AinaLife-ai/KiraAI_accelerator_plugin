"""KiraAI 3.5.3：流式 chunk 携带完整 LLMResponse（`chunk.response`）必须保留。

3.5.3 新增 `LLMStreamChunk.response`（含 provider 私有状态，如 OpenAI Responses
的 `message_extra["openai_responses"]` 加密 reasoning；ChatGPT 的 `chat()` 也直接
依赖 final chunk 的 `response`）。

加速器的流式引擎以前只聚合 `delta_text / tool_calls_delta / usage`，会：
  - 丢掉 `chunk.response` 及其 `message_extra`（Responses 工具续轮断链）；
  - 把不带 `index` 的完整 tool_call 片段（Responses final chunk）全部塞进 index 0，
    多个工具调用互相覆盖/合并；
  - 遇到“只有 final response、没有 delta”的兼容端点时产出空响应。

本套件钉死：
  A. final chunk 携带 `response` ⇒ 引擎返回该完整响应对象（保留 message_extra 等）；
  B. 响应缺字段时用流式累积补齐（text / reasoning / usage / time）；
  C. 不带 index 的多个完整 tool_call 全部保留且互不合并；
  D. 早发文本 + 工具轮标记仍正常写回返回的 fallback response。

Run: python3 tests/test_core353_stream_response.py
"""
from __future__ import annotations

import asyncio
import dataclasses
import pathlib
import sys
import types

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import _env  # noqa: E402

FW = _env.framework()
if FW is None:
    _env.skip("需要 KiraAI 框架源码（设 KIRA_FW=/path/to/KiraAI）")
sys.path.insert(0, FW)

from core.provider.llm_model import LLMResponse, LLMStreamChunk  # noqa: E402

if "response" not in {f.name for f in dataclasses.fields(LLMStreamChunk)}:
    print("当前 KiraAI 的 LLMStreamChunk 没有 response 字段（<3.5.3）—— 本套件无适用断言")
    raise SystemExit(0)

se = _env.load("stream_engine")
StreamEngine = se.StreamEngine
PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"  {'✓' if ok else '✗'} {name}" + (f"  [{detail}]" if detail else ""))


class _Req:
    def __init__(self):
        self.__dict__ = {}
        self.messages = []
        self.system_prompt = []
        self.user_prompt = []
        self.tool_set = None


async def main():
    print("=" * 66)
    print("KiraAI 3.5.3 chunk.response / 完整 tool_call 兼容回归")
    print("=" * 66)

    print("\n[A] final chunk 带完整 response：保留对象与 message_extra")
    full_text = "<msg><text>第一段</text></msg><msg><text>第二段</text></msg>"
    final_resp = LLMResponse(full_text)
    final_resp.reasoning_content = "先想一下"
    final_resp.message_extra = {"openai_responses": {"reasoning": [{"type": "reasoning"}],
                                                     "call_ids": ["c1", "c2"],
                                                     "provider_id": "p", "model": "m"}}
    final_resp.tool_calls = [
        {"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": "{\"path\":\"a\"}"}},
        {"id": "c2", "type": "function", "function": {"name": "search", "arguments": "{\"q\":\"b\"}"}},
    ]

    class RespClient:
        def chat_stream(self, request, **kw):
            async def gen():
                yield LLMStreamChunk(delta_text="<msg><text>第一段</text></msg>")
                yield LLMStreamChunk(delta_reasoning="先想")
                yield LLMStreamChunk(
                    response=final_resp,
                    tool_calls_delta=list(final_resp.tool_calls),  # 不带 index 的完整调用
                    usage=final_resp.usage,
                    is_final=True,
                    finish_reason="tool_calls",
                )
            return gen()

        async def chat(self, request, **kw):
            raise AssertionError("不应回落 chat")

    emitted = []

    async def emit(seg):
        emitted.append(seg)
        return True

    resp = await StreamEngine(force_stream=True, emit=emit).run(RespClient(), _Req())
    check("★ 返回的是 final chunk 的完整响应对象（保留 message_extra）",
          resp is final_resp and resp.message_extra.get("openai_responses", {}).get("call_ids") == ["c1", "c2"],
          f"same={resp is final_resp} extra={getattr(resp, 'message_extra', None)}")
    check("★ 两个不带 index 的完整 tool_call 都保留且不合并",
          [c["id"] for c in resp.tool_calls] == ["c1", "c2"]
          and resp.tool_calls[0]["function"]["name"] == "read_file"
          and resp.tool_calls[1]["function"]["name"] == "search",
          str(resp.tool_calls))
    check("text_response 完整", resp.text_response == full_text)
    check("reasoning_content 保留", resp.reasoning_content == "先想一下")
    check("早发标记仍写回 fallback response（工具轮标记）",
          resp.__dict__.get("_accel_early_sent_count") == 1
          and resp.__dict__.get("_accel_tool_turn_early") is True
          and emitted == ["<msg><text>第一段</text></msg>"],
          f"early={resp.__dict__.get('_accel_early_sent_count')} tool={resp.__dict__.get('_accel_tool_turn_early')} emitted={emitted}")

    print("\n[B] fallback response 缺字段：用流式累积补齐")
    sparse = LLMResponse("")
    sparse.message_extra = {"provider": "x"}

    class SparseClient:
        def chat_stream(self, request, **kw):
            async def gen():
                yield LLMStreamChunk(delta_text="<msg><text>补</text></msg>")
                yield LLMStreamChunk(delta_reasoning="想")
                yield LLMStreamChunk(
                    response=sparse,
                    usage=types.SimpleNamespace(input_tokens=5, output_tokens=6, cached_tokens=1),
                    is_final=True,
                    finish_reason="stop",
                )
            return gen()

    resp2 = await StreamEngine(force_stream=True, emit=None).run(SparseClient(), _Req())
    check("返回对象仍是 sparse（message_extra 不丢）",
          resp2 is sparse and sparse.message_extra == {"provider": "x"})
    check("text_response 用流式文本补齐", resp2.text_response == "<msg><text>补</text></msg>",
          repr(resp2.text_response))
    check("reasoning_content 用流式文本补齐", resp2.reasoning_content == "想")
    check("usage / time 用流式值补齐",
          resp2.input_tokens == 5 and resp2.output_tokens == 6 and resp2.cached_tokens == 1
          and isinstance(resp2.time_consumed, (int, float)),
          f"{resp2.input_tokens}/{resp2.output_tokens}/{resp2.cached_tokens}/{resp2.time_consumed}")

    print("\n[C] 旧格式（没有 chunk.response）仍走原聚合路径")
    class LegacyClient:
        def chat_stream(self, request, **kw):
            async def gen():
                yield LLMStreamChunk(delta_text="<msg><text>旧</text></msg>")
                yield LLMStreamChunk(
                    tool_calls_delta=[{"index": 0, "id": "x1", "type": "function",
                                       "function": {"name": "f", "arguments": "{}"}}],
                    is_final=True,
                )
            return gen()

    resp3 = await StreamEngine(force_stream=True, emit=None).run(LegacyClient(), _Req())
    check("旧路径聚合正常", resp3.text_response == "<msg><text>旧</text></msg>"
          and len(resp3.tool_calls) == 1
          and resp3.tool_calls[0]["id"] == "x1",
          f"{resp3.text_response!r} {resp3.tool_calls}")

    print("\n[D] 只在完整 response 里给 tool_calls（delta 为空）仍按工具轮标记")
    tool_resp = LLMResponse("")
    tool_resp.tool_calls = [{"id": "t1", "type": "function",
                             "function": {"name": "lookup", "arguments": "{}"}}]

    class ToolOnlyClient:
        def chat_stream(self, request, **kw):
            async def gen():
                yield LLMStreamChunk(delta_text="<msg><text>先说一句</text></msg>")
                yield LLMStreamChunk(response=tool_resp, is_final=True,
                                     finish_reason="tool_calls")
            return gen()

    emitted_tool = []

    async def emit_tool(seg):
        emitted_tool.append(seg)
        return True

    resp4 = await StreamEngine(force_stream=True, emit=emit_tool).run(ToolOnlyClient(), _Req())
    check("返回完整 response（tool_calls 保留）", resp4 is tool_resp
          and resp4.tool_calls and resp4.tool_calls[0]["id"] == "t1",
          str(resp4.tool_calls))
    check("早发文本仍标记为工具轮内已发（不会成为孤儿文本）",
          resp4.__dict__.get("_accel_tool_turn_early") is True
          and resp4.__dict__.get("_accel_early_sent_count") == 1,
          f"tool={resp4.__dict__.get('_accel_tool_turn_early')} "
          f"early={resp4.__dict__.get('_accel_early_sent_count')}")

    print("\n" + "=" * 66)
    print(f"通过 {len(PASS)}  失败 {len(FAIL)}")
    if FAIL:
        for f in FAIL:
            print("   ✗", f)
        sys.exit(1)
    print("🎉 全部通过 —— 3.5.3 chunk.response / 完整 tool_call 兼容")


asyncio.run(main())
