"""3.4.2 动态注入工具：ON_LLM_REQUEST 里后加的工具也必须能被 eager 提前执行。

3.4.2 把内置图片生成从 `<img>` 标签改成原生工具：
`DefaultPlugin.inject_builtin_tags`（Priority.SYS_HIGH）在 ON_LLM_REQUEST 里
往 `req.tool_set` 动态 add `generate_image` / `generate_selfie`。

acc 的 capture 钩子是 Priority.LOW ⇒ 一定在它之后；
但 eager 的 prepare 发生在 `chat()` 调用时（StreamEngine.run），
那时 tool_set 已完整。本测试钉死这个时序，防止未来有人改成
"在 ON_LLM_REQUEST 里就抓 tool_set 快照"。

同时覆盖：动态工具在合并阶段也只执行一次。
"""
from __future__ import annotations

import asyncio
import os
import pathlib
import sys

os.makedirs("/tmp/itest_eager_dyn/data", exist_ok=True)
os.chdir("/tmp/itest_eager_dyn")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import _env  # noqa: E402

FW = _env.framework()
if FW is None:
    _env.skip("需要 KiraAI 框架源码（设 KIRA_FW=/path/to/KiraAI）")
sys.path.insert(0, FW)

try:
    from core.agent.config import ToolExecutionConfig          # noqa: E402
    from core.agent.im_tool_executor import IMToolExecutor     # noqa: E402
    from core.agent.tool import ToolSet                        # noqa: E402
    from core.plugin.handlers import (                         # noqa: E402
        EventHandler,
        EventType,
        event_handler_reg,
        Priority,
    )
    from core.provider.llm_model import LLMRequest, LLMResponse  # noqa: E402
    from core.utils.tool_utils import BaseTool                 # noqa: E402
except Exception as exc:  # noqa: BLE001
    _env.skip(f"需要 KiraAI 3.2+（{exc}）")

eager = _env.load("eager_tools")
parallel_tools = _env.load("parallel_tools")

FAILED: list[str] = []

def check(name, cond, detail=""):
    print(f"  {'OK ' if cond else 'BAD'} {name}" + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        FAILED.append(name)


class Event:
    is_stopped = False


class DynamicTool(BaseTool):
    """模仿 3.4.2 的 generate_image：请求时才动态挂进 tool_set。"""

    name = "generate_image"
    description = "generate an image"
    parameters = {
        "type": "object",
        "properties": {"prompt": {"type": "string"}},
        "required": ["prompt"],
    }

    def __init__(self):
        super().__init__()
        self.calls = 0
        self.prompts: list[str] = []

    async def execute(self, *args, **kwargs):
        self.calls += 1
        self.prompts.append(str(kwargs.get("prompt", "")))
        await asyncio.sleep(0.01)
        return "image_paths:\n- /tmp/dyn.png"


class Plugin:
    def __init__(self, timeout=1.0):
        self._stats = {}
        self._eager_tasks = set()
        self.kira_config = type("C", (), {
            "get_config": staticmethod(
                lambda k, d=None: 5 if "max_tool_calls" in k else timeout
            )
        })()

    def _eager_patch_active(self):
        return True


def gate():
    return parallel_tools.ToolGate(
        enabled=True, whitelist=[], blacklist=[], match_exact=False,
        max_parallel=8, use_default_blacklist=False,
    )


async def main():
    tool = DynamicTool()
    injected: list[EventHandler] = []

    async def inject(event, req, tag_set):
        # 与 3.4.2 内置插件一致：SYS_HIGH，动态 add 工具
        if req.tool_set is None:
            req.tool_set = ToolSet()
        req.tool_set.add(tool)

    handler = EventHandler(EventType.ON_LLM_REQUEST, Priority.SYS_HIGH, inject)
    event_handler_reg.register(handler)
    injected.append(handler)
    try:
        plugin = Plugin()
        request = LLMRequest(messages=[])
        request.__dict__["_accel_ctx"] = type("Ctx", (), {"event": Event()})()

        # 框架顺序：priority 降序 ⇒ SYS_HIGH(100) 先，acc 的 LOW(-50) 后
        await inject(None, request, None)
        check("SYS_HIGH 之后 tool_set 里有动态工具",
              request.tool_set is not None and "generate_image" in request.tool_set)

        runner = eager.EagerToolRunner(
            plugin, gate(), max_parallel=0, preflight_hooks=True)
        turn = runner.prepare(request)
        check("eager 能拿到动态注入的工具（prepare 非空）", turn is not None)

        turn.feed({
            "index": 0,
            "id": "call_img",
            "type": "function",
            "function": {"name": "generate_image", "arguments": '{"prompt": "a cat"}'},
        })
        await asyncio.sleep(0.05)
        check("动态工具在流结束前已执行", tool.calls == 1, f"calls={tool.calls}")
        turn.finalize()
        await asyncio.sleep(0.02)

        resp = LLMResponse("")
        resp.tool_calls = [{
            "id": "call_img",
            "type": "function",
            "function": {"name": "generate_image", "arguments": '{"prompt": "a cat"}'},
        }]
        turn.attach(resp)
        await eager.execute_tools_with_eager(
            plugin, IMToolExecutor(Event()), resp, request.tool_set,
            config=ToolExecutionConfig(
                max_tool_calls_per_step=5,
                tool_call_timeout=1.0,
                max_tool_output_tokens=10000,
            ),
        )
        check("合并阶段没有重复执行", tool.calls == 1, f"calls={tool.calls}")
        check("结果正确写回",
              bool(resp.tool_results)
              and resp.tool_results[0]["tool_call_id"] == "call_img"
              and "image_paths" in resp.tool_results[0]["content"])
        check("参数原样传给工具", tool.prompts == ["a cat"], str(tool.prompts))

        # 反向：如果有人在 ON_LLM_REQUEST 阶段就快照 tool_set，会漏掉动态工具。
        # 用"空 tool_set 快照"模拟这种错误实现，确认 eager 不会拿它执行任何工具。
        plugin2 = Plugin()
        stale = LLMRequest(messages=[])
        stale.__dict__["_accel_ctx"] = type("Ctx", (), {"event": Event()})()
        stale.tool_set = ToolSet()          # 快照发生在注入之前
        turn2 = eager.EagerToolRunner(
            plugin2, gate(), max_parallel=0, preflight_hooks=True).prepare(stale)
        if turn2 is not None:
            turn2.feed({
                "index": 0,
                "id": "call_img",
                "type": "function",
                "function": {"name": "generate_image",
                             "arguments": '{"prompt": "a cat"}'},
            })
            await asyncio.sleep(0.05)
            turn2.finalize()
        check("空 tool_set 快照不会执行任何工具", tool.calls == 1,
              f"calls={tool.calls}")
    finally:
        for h in injected:
            event_handler_reg.del_handler(h)

    print("\n" + ("ALL OK" if not FAILED else f"FAILED: {FAILED}"))
    raise SystemExit(0 if not FAILED else 1)


asyncio.run(main())
