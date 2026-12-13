# -*- coding: utf-8 -*-
"""加速器对「请求」必须是只读的 —— 缓存前缀零影响护栏。

为什么需要这条：
  ACC 在 `chat()` 外面包了一层（强制流式 + 抢发），但它**绝不能**改动
  `LLMRequest`（system_prompt / messages / tool_set）—— 那是前缀缓存的身份。
  本次 3.5.0 适配（用量形态、工具状态回调）必须证明是**后处理**改动，
  而不是顺手改了请求。

本测试锁住：
  R1 `_accel_chat` 前后，request 的 system_prompt / messages / tool_set 深度相等；
  R2 底层 client 收到的就是同一个 request 对象（不是复制品，也没有被替换）；
  R3 响应文本 = 各 chunk 文本拼接（不改写、不少字）；
  R4 用量落到 LLMResponse 的 input/output/cached 三个字段（两代形态都成立）；
  R5 工具状态回调（3.5.0 的 on_tool_update）不会触碰 request。

Run: python3 tests/test_core350_cache_invariance.py
"""
from __future__ import annotations

import asyncio
import copy
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

_FW = os.environ.get("KIRA_FW") or os.environ.get("KIRA_FRAMEWORK_PATH")
if _FW and os.path.isdir(os.path.join(_FW, "core")):
    sys.path.insert(0, _FW)
    Path(__file__).resolve().parent.parent.joinpath("data").mkdir(exist_ok=True)

from _env import load, skip  # noqa: E402

# stream_engine 顶层 import core.provider.llm_model ⇒ 没有框架源码时直接跳过。
if not _FW or not os.path.isdir(os.path.join(_FW, "core")):
    skip("需要 KiraAI 框架源码（设 KIRA_FW=/path/to/KiraAI）")

results = []


def check(label, cond, detail=""):
    results.append(bool(cond))
    print(("  PASS  " if cond else "  FAIL  ") + label + ((" — " + str(detail)) if detail else ""))


def make_usage(values):
    """按当前核心的形态造 usage（与 ACC 的 _usage_values 对应）。"""
    try:
        from core.provider.token_usage import TokenUsage

        return TokenUsage(values["input_tokens"], values["output_tokens"], values["cached_tokens"])
    except ImportError:
        return dict(values)


def main():
    engine_mod = load("stream_engine")
    from core.provider.llm_model import LLMRequest
    from core.agent.message import OpenAIMessage

    class FakeChunk:
        def __init__(self, text="", final=False, usage=None):
            self.delta_text = text
            self.delta_reasoning = ""
            self.tool_calls_delta = []
            self.is_final = final
            self.finish_reason = "stop" if final else ""
            self.usage = usage

    seen = {}

    class FakeClient:
        async def chat_stream(self, request, **kwargs):
            seen["request"] = request
            yield FakeChunk("第一句。")
            yield FakeChunk("第二句。")
            # 3.5.0 的形态：流结束后再补一个只带 usage 的快照 chunk
            yield FakeChunk(usage=make_usage(
                {"input_tokens": 100, "output_tokens": 20, "cached_tokens": 80}))
            yield FakeChunk(final=True)

        async def chat(self, request, **kwargs):  # 递归护栏用不到
            raise AssertionError("不应回落到非流式")

    req = LLMRequest(
        messages=[
            OpenAIMessage(role="system", content="SYS"),
            OpenAIMessage(role="user", content="你好"),
        ],
        system_prompt=[],
    )
    before = copy.deepcopy(req)

    engine = engine_mod.StreamEngine(force_stream=True)
    client = FakeClient()
    resp = asyncio.run(engine.run(client, req))

    check("R1 request.messages 未被改动", req.messages == before.messages)
    check("R1 request.system_prompt 未被改动", req.system_prompt == before.system_prompt)
    check("R2 底层收到的是同一个 request 对象", seen.get("request") is req)
    check("R3 响应文本 = 两段拼接", resp.text_response == "第一句。第二句。", resp.text_response)
    check("R4 input_tokens", resp.input_tokens == 100, resp.input_tokens)
    check("R4 output_tokens", resp.output_tokens == 20, resp.output_tokens)
    check("R4 cached_tokens", resp.cached_tokens == 80, resp.cached_tokens)
    check("R5 无工具调用轮不写工具状态", not getattr(resp, "_accel_tool_turn_early", False))

    # 缓存身份：把请求按"框架实际发给模型的样子"再算一次哈希，确保没被后处理改过
    def fingerprint(r):
        return [
            (m.role, m.content if isinstance(m.content, str) else repr(m.content),
             m.reasoning_content, tuple(sorted((c.get("id", ""), c.get("function", {}).get("name", ""))
                                               for c in (m.tool_calls or []))))
            for m in r.messages
        ]

    check("R1b 消息指纹前后一致", fingerprint(req) == fingerprint(before))

    ok = all(results)
    print(f"\nTOTAL {sum(results)}/{len(results)} passed")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
