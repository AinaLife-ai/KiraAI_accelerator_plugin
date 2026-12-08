"""递归护栏的作用域：**同一个任务**才算递归，子任务不算。

## 背景（2026-12-08 用户反馈）

```
WARNING [sticker-plus] VLM selection failed, falling back to random:
```

冒号后面**什么都没有** —— 说明抛出的异常 `str()` 为空。

根因：`_IN_FLIGHT` 是 contextvars，`asyncio.create_task()` 会**复制**创建时的
上下文给子任务。sticker-plus 在「抢发解析」里起后台任务做 VLM 选图，用的又是
同一个 client（默认模型）⇒ 子任务看到 `_IN_FLIGHT` 里还留着这个 client ⇒
被误判成"递归重入" ⇒ 抛 `_RecursionGuard()`（message 为空）⇒ 插件只能打
`VLM selection failed, falling back to random: `，然后每次退回随机选图。
关掉 acc 就没有 `_IN_FLIGHT`，所以不报这个错。

## 修复（两条）

1. 判据从 `client` 改成 **(client, 当前任务)**：真正的递归是**同任务**重入；
2. `_accel_chat` 捕获 `_RecursionGuard` / `_NoStreamSupport` ⇒ **降级非流式**
   （与 `make_chat_wrapper` 同语义），不再把空异常抛给调用方。

## 本套件

  A. 流式过程中起的后台任务用同一 client 再调 `chat()` ⇒ 必须成功（不得抛护栏）；
  B. 真正的递归（同任务里 chat_stream 又调 chat）⇒ 自动降级非流式、不递归、不抛；
  C. 并发两个任务用同一 client ⇒ 都正常（历史回归）；
  D. 没有 chat_stream 的 client ⇒ 降级非流式（不抛）。
"""
from __future__ import annotations

import asyncio
import os
import pathlib
import sys

os.makedirs("/tmp/itest_recguard/data", exist_ok=True)
os.chdir("/tmp/itest_recguard")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import _env  # noqa: E402

FW = _env.framework()
if FW is None:
    _env.skip("需要 KiraAI 框架源码（设 KIRA_FW=/path/to/KiraAI）")
sys.path.insert(0, FW)

try:
    from core.provider.llm_model import LLMRequest, LLMResponse, LLMStreamChunk  # noqa: E402
except Exception as exc:  # noqa: BLE001
    _env.skip(f"需要 KiraAI 3.x（{exc}）")

se = _env.load("stream_engine")

PASS, FAIL = [], []

def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"  {'✓' if ok else '✗'} {name}" + (f"  [{detail}]" if detail else ""))


def make_proxy(client):
    return se.LLMClientProxy(
        client,
        lambda request: se.StreamEngine(
            force_stream=True, emit=None, on_complete=None, hold_sticker=False),
    )


class ChildDuringStream:
    """A：流式过程中起子任务，用**同一个 client** 再调 chat（sticker-plus 形态）。"""

    model = type("M", (), {"provider_name": "p", "model_id": "m", "model_name": "m"})()

    def __init__(self):
        self.child_error = None
        self.child_text = None
        self.spawned = False

    async def chat(self, request, **kw):
        return LLMResponse("NONSTREAM")

    async def chat_stream(self, request, **kw):
        if not self.spawned:
            self.spawned = True
            async def _child():
                try:
                    r = await PROXY.chat(LLMRequest(messages=[]))
                    self.child_text = r.text_response
                except BaseException as exc:  # noqa: BLE001
                    self.child_error = f"{type(exc).__name__}: {exc}"
            asyncio.create_task(_child())
        await asyncio.sleep(0.02)
        yield LLMStreamChunk(delta_text="MAIN", is_final=True)


class TrueRecursion:
    """B：chat_stream（基类兜底形态）在**同一个任务**里调用 chat。"""

    model = type("M", (), {"provider_name": "p", "model_id": "m2", "model_name": "m2"})()

    def __init__(self):
        self.chat_calls = 0

    async def chat(self, request, **kw):
        self.chat_calls += 1
        if self.chat_calls > 5:
            raise RuntimeError("infinite recursion")
        return LLMResponse("PLAIN")

    async def chat_stream(self, request, **kw):
        # 与框架 `LLMProvider.chat_stream` 的兜底实现完全一致
        resp = await PROXY.chat(request)
        yield LLMStreamChunk(delta_text=resp.text_response, is_final=True)


class NoStream:
    """D：没有 chat_stream。"""

    model = type("M", (), {"provider_name": "p", "model_id": "m3", "model_name": "m3"})()

    async def chat(self, request, **kw):
        return LLMResponse("PLAIN2")


async def main():
    global PROXY

    # ── A ──
    a = ChildDuringStream()
    PROXY = make_proxy(a)
    resp = await PROXY.chat(LLMRequest(messages=[]))
    await asyncio.sleep(0.15)
    check("A. 主流式正常", resp.text_response == "MAIN", resp.text_response)
    check("★ A. 流式中起的子任务可以再用同一 client（不抛护栏）",
          a.child_error is None, str(a.child_error))
    check("A. 子任务拿到了结果", a.child_text in ("MAIN", "NONSTREAM"), str(a.child_text))

    # ── B ──
    b = TrueRecursion()
    PROXY = make_proxy(b)
    try:
        resp = await asyncio.wait_for(PROXY.chat(LLMRequest(messages=[])), timeout=3)
        ok = resp.text_response == "PLAIN"
    except Exception as exc:  # noqa: BLE001
        ok = False
        resp = repr(exc)
    check("★ B. 真递归自动降级非流式（不抛、不死循环）", ok, str(resp))
    check("B. 非流式只调用一次", b.chat_calls == 1, f"calls={b.chat_calls}")

    # ── C ──
    c = ChildDuringStream()
    PROXY = make_proxy(c)
    r1, r2 = await asyncio.gather(
        PROXY.chat(LLMRequest(messages=[])),
        PROXY.chat(LLMRequest(messages=[])),
    )
    check("C. 并发两个任务都能流式返回",
          r1.text_response == "MAIN" and r2.text_response == "MAIN",
          f"{r1.text_response}/{r2.text_response}")

    # ── D ──
    d = NoStream()
    PROXY = make_proxy(d)
    try:
        resp = await asyncio.wait_for(PROXY.chat(LLMRequest(messages=[])), timeout=3)
        ok = resp.text_response == "PLAIN2"
        detail = resp.text_response
    except Exception as exc:  # noqa: BLE001
        ok = False
        detail = repr(exc)
    check("★ D. 没有 chat_stream ⇒ 降级非流式（不抛）", ok, detail)

    print("\n" + ("ALL OK" if not FAIL else f"FAILED: {FAIL}"))
    raise SystemExit(0 if not FAIL else 1)


asyncio.run(main())
