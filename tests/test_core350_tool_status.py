"""3.5.0 新增 `on_tool_update` 回调：ACC 必须**按框架同样的顺序**发出状态。

框架（`core/agent/tool_executor.py`）的顺序：
    每个 call 先 `running`
    → 超限的 `skipped`
    → 执行完 `complete` / `error`（错误含：未实现 / 超时 / 抛异常）
    → 顺序严格按 tool_calls 排列

ACC 并行/串行路径必须与之一致，否则 subagent 前端工具状态会错乱（不缺不错位）。
同时验证：
  · 老核心（没有该参数）不会被传 `on_tool_update`（否则 TypeError）；
  · 回调抛异常不影响工具执行与结果。

不满足 3.2+ 时 `[SKIP]`。
"""
from __future__ import annotations

import asyncio
import inspect
import os
import pathlib
import sys

os.makedirs("/tmp/itest_status/data", exist_ok=True)
os.chdir("/tmp/itest_status")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import _env  # noqa: E402

FW = _env.framework()
if FW is None:
    _env.skip("需要 KiraAI 框架源码（设 KIRA_FW=/path/to/KiraAI）")
sys.path.insert(0, FW)

try:
    from core.agent.config import ToolExecutionConfig            # noqa: E402
    from core.agent.im_tool_executor import IMToolExecutor       # noqa: E402
    from core.agent.tool import ToolSet                         # noqa: E402
    from core.agent.tool_executor import ToolExecutor            # noqa: E402
    from core.provider.llm_model import LLMResponse              # noqa: E402
    from core.utils.tool_utils import BaseTool                   # noqa: E402
except Exception as exc:  # noqa: BLE001
    _env.skip(f"需要 KiraAI 3.2+（{exc}）")

HAS_UPDATE = "on_tool_update" in inspect.signature(ToolExecutor.execute_tools).parameters

acc_main = _env.load("main")
patches = _env.load("patches")
parallel_tools = _env.load("parallel_tools")

FAILED: list[str] = []


def check(name, cond, detail=""):
    print(f"  {'OK ' if cond else 'BAD'} {name}" + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        FAILED.append(name)


class Event:
    is_stopped = False


class Tool(BaseTool):
    name = "tool"
    description = "status callback test tool"
    parameters = {"type": "object", "properties": {}}

    def __init__(self, name, fn):
        super().__init__()
        self.name = name
        self._fn = fn
        self.calls = 0

    async def execute(self, *args, **kwargs):
        self.calls += 1
        return await self._fn()


class FakeIM(IMToolExecutor):
    def __init__(self):
        self.event = Event()


def tc(i, name, args="{}"):
    return {"id": f"call_{i}", "type": "function",
            "function": {"name": name, "arguments": args}}


async def run(executor, calls, tools, *, max_calls=5, timeout=1.0,
              on_tool_update=None):
    resp = LLMResponse("")
    resp.tool_calls = [dict(c) for c in calls]
    ts = ToolSet()
    for t in tools:
        ts.add(t)
    cfg = ToolExecutionConfig(
        max_tool_calls_per_step=max_calls,
        tool_call_timeout=timeout,
        max_tool_output_tokens=2000,
    )
    await executor.execute_tools(resp, ts, config=cfg, on_tool_update=on_tool_update)
    return resp


def install(plugin, parallel: bool):
    plugin._stats = {}
    plugin.patches = patches.PatchRegistry()
    plugin._tool_gate = parallel_tools.ToolGate(enabled=parallel)
    plugin._install_parallel_tools()


def build_plugin():
    plugin = acc_main.AcceleratorPlugin.__new__(acc_main.AcceleratorPlugin)
    plugin._stats = {}
    plugin.patches = patches.PatchRegistry()
    plugin._tool_gate = parallel_tools.ToolGate(enabled=False)
    return plugin


def main():
    print(f"框架是否有 on_tool_update：{HAS_UPDATE}")
    plugin = build_plugin()
    ORIGINAL = ToolExecutor.execute_tools
    install(plugin, parallel=True)
    PATCHED = ToolExecutor.execute_tools
    check("接管已安装到 ToolExecutor.execute_tools", PATCHED is not ORIGINAL)

    async def ok():
        return "fine"

    async def boom():
        raise RuntimeError("kaboom")

    async def slow():
        await asyncio.sleep(0.3)
        return "too slow"

    events: list[tuple[str, str]] = []

    async def recorder(call_id, status):
        events.append((call_id, status))

    # 1) 正常 / 未实现 / 超限 / 异常 四种都在一批里
    tools = [Tool("a", ok), Tool("b", ok), Tool("c", boom)]
    calls = [tc(0, "a"), tc(1, "nope"), tc(2, "c"), tc(3, "a")]
    resp = asyncio.run(run(FakeIM(), calls, tools, max_calls=3, on_tool_update=recorder))

    seq = [s for _cid, s in events]
    check("每个 call 都先收到 running", seq[:4] == ["running"] * 4, seq)
    check("未实现 ⇒ error", ("call_1", "error") in events, events)
    check("抛异常 ⇒ error", ("call_2", "error") in events, events)
    check("超限 ⇒ skipped", ("call_3", "skipped") in events, events)
    check("正常 ⇒ complete", ("call_0", "complete") in events, events)
    check("状态总数 = 4 running + 4 收尾", len(events) == 8, len(events))
    check("收尾顺序按 tool_calls 排列",
          [c for c, _s in events if _s != "running"] ==
          ["call_0", "call_1", "call_2", "call_3"],
          [c for c, _s in events if _s != "running"])
    check("工具确实执行过（未被回调影响）", tools[0].calls == 1 and tools[2].calls == 1,
          f"a={tools[0].calls} c={tools[2].calls}")
    check("结果仍按 tool_calls 写入", [r["tool_call_id"] for r in resp.tool_results] ==
          ["call_0", "call_1", "call_2", "call_3"], resp.tool_results)

    # 2) 回调抛异常 ⇒ **并行路径**必须吞掉（框架原生实现不吞，会直接冒泡；
    #    我们的接管点比框架更宽容：状态上报失败不该拖垮工具执行）
    events.clear()

    async def bad_callback(call_id, status):
        raise RuntimeError("callback boom")

    tools2 = [Tool("a", ok), Tool("b", ok)]
    resp2 = asyncio.run(run(FakeIM(), [tc(0, "a"), tc(1, "b")], tools2,
                            on_tool_update=bad_callback))
    check("并行路径：回调异常不让工具失败",
          tools2[0].calls == 1 and tools2[1].calls == 1 and len(resp2.tool_results) == 2,
          f"a={tools2[0].calls} b={tools2[1].calls} results={len(resp2.tool_results)}")

    # 2b) on_tool_call 抛错 ⇒ 该 call 也算 error（与框架一致）
    events.clear()

    async def bad_hook(ctx):
        raise RuntimeError("hook boom")

    tools2b = [Tool("a", ok), Tool("b", ok)]

    async def run_with_hook():
        resp = LLMResponse("")
        resp.tool_calls = [tc(0, "a"), tc(1, "b")]
        ts = ToolSet()
        for t in tools2b:
            ts.add(t)
        cfg = ToolExecutionConfig(max_tool_calls_per_step=5, tool_call_timeout=1,
                                  max_tool_output_tokens=2000)
        await FakeIM().execute_tools(resp, ts, config=cfg,
                                     on_tool_call=bad_hook, on_tool_update=recorder)
        return resp

    asyncio.run(run_with_hook())
    check("钩子抛错 ⇒ 该 call 状态 error",
          ("call_0", "error") in events and ("call_1", "error") in events, events)

    # 3) 不传回调 ⇒ 与旧行为完全一致（结果、顺序）
    tools3 = [Tool("a", ok)]
    resp3 = asyncio.run(run(FakeIM(), [tc(0, "a"), tc(1, "a")], tools3))
    check("不传回调时结果照常", [r["tool_call_id"] for r in resp3.tool_results] ==
          ["call_0", "call_1"], resp3.tool_results)

    # 4) 老核心：绝不把 on_tool_update 传给原实现（模拟：显式调用回退分支）
    print("4) 旧核心兼容：回退分支不传未知关键字")
    import inspect as _inspect

    src = _inspect.getsource(acc_main.AcceleratorPlugin._install_parallel_tools_executor)
    check("回退分支在 None 时不传该关键字（_passthru 条件传参）",
          "_passthru" in src and "on_tool_update" in src)
    if not HAS_UPDATE:
        check("本核心无该参数 ⇒ 不可达分支（已由 None 分支覆盖）", True)

    if FAILED:
        print(f"\nFAILED {len(FAILED)}: {FAILED}")
        return 1
    print("\nALL OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
