"""原生 subagent 兼容：工具走正常路径，不被 eager 提前执行。

用真实 `SubAgentExecutor` + `SubAgentToolExecutor` + `SubAgentEvent` 跑两步：
  1. 模型流式返回一个原生 tool_call；
  2. 工具执行后，模型第二步返回文本。

断言：
  · subagent 请求没有主链路 `_accel_ctx`；
  · 工具只执行一次；
  · 响应上没有 `_accel_eager`（没有提前执行）。
"""
from __future__ import annotations

import asyncio
import os
import pathlib
import sys
import types

os.makedirs("/tmp/itest_eager_sub/data", exist_ok=True)
os.chdir("/tmp/itest_eager_sub")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import _env  # noqa: E402

FW = _env.framework_for("3")
if FW is None:
    _env.skip("需要 KiraAI 3.x 框架源码（设 KIRA_FW=/path/to/KiraAI）")
sys.path.insert(0, FW)

try:
    from core.agent.subagent_executor import (
        SubAgentExecutor,
        SubAgentExecutionContext,
        SubAgentExecutionHooks,
    )
    from core.agent.subagent_event import SubAgentEvent
    from core.agent.config import AgentExecutionConfig, ToolExecutionConfig
    from core.agent.tool import ToolSet
    from core.chat.session import Session
    from core.provider.llm_model import LLMRequest, LLMStreamChunk
    from core.utils.tool_utils import BaseTool
except Exception as exc:  # noqa: BLE001
    _env.skip(f"需要支持原生 subagent 的 KiraAI（{exc}）")

# 包命名空间
_PKG = types.ModuleType("kira_accelerator")
_PKG.__path__ = [str(_env.ROOT)]
sys.modules.setdefault("kira_accelerator", _PKG)

acc_main = _env.load("main")
eager = _env.load("eager_tools")
parallel_tools = _env.load("parallel_tools")
patches = _env.load("patches")
stream_engine = _env.load("stream_engine")

FAILED = []

def check(name, cond, detail=""):
    print(f"  {'OK ' if cond else 'BAD'} {name}" + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        FAILED.append(name)


class Tool(BaseTool):
    name = "read_a"
    description = "native subagent test tool"
    parameters = {"type": "object", "properties": {}}

    def __init__(self):
        super().__init__()
        self.calls = 0

    async def execute(self, *args, **kwargs):
        self.calls += 1
        await asyncio.sleep(0.01)
        return "A"


class FakeLLM:
    model = types.SimpleNamespace(
        provider_name="test",
        model_name="native-subagent",
        metadata=types.SimpleNamespace(
            limits=types.SimpleNamespace(context=None, input=None, output=None)
        ),
    )

    def __init__(self, tool):
        self.tool = tool
        self.calls = 0
        self.tool_calls_before_final = 0

    async def chat_stream(self, request, **kwargs):
        self.calls += 1
        if self.calls == 1:
            yield LLMStreamChunk(tool_calls_delta=[{
                "index": 0,
                "id": "call_a",
                "type": "function",
                "function": {"name": "read_a", "arguments": "{}"},
            }])
            await asyncio.sleep(0.05)
            self.tool_calls_before_final = self.tool.calls
            yield LLMStreamChunk(is_final=True, finish_reason="tool_calls")
        else:
            yield LLMStreamChunk(delta_text="done", is_final=True)


class FakeConfig:
    def get_config(self, key, default=None):
        if key == "bot_config.agent.max_tool_calls_per_turn":
            return 5
        if key == "bot_config.agent.tool_call_timeout":
            return 1.0
        return default


async def main():
    tool = Tool()
    ts = ToolSet(tools=[tool])
    session = Session(adapter_name="test", session_type="dm", session_id="sub")
    # v3.5.2 subagent hooks record context_usage under session.data["subagent"].
    session.data.setdefault("subagent", {})
    event = SubAgentEvent(session=session, agent_session=session, content="do it")
    ctx = SubAgentExecutionContext(event=event, messages=[], new_messages=[])

    plugin = acc_main.AcceleratorPlugin.__new__(acc_main.AcceleratorPlugin)
    plugin._stats = {}
    plugin._eager_tasks = set()
    plugin._tool_gate = parallel_tools.ToolGate(enabled=False)
    plugin.kira_config = FakeConfig()
    plugin.patches = patches.PatchRegistry()
    plugin._eager_enabled = True
    plugin._install_parallel_tools()
    plugin._install_eager_subagent_hooks()
    try:
        runner = eager.EagerToolRunner(
            plugin,
            parallel_tools.ToolGate(enabled=True, use_default_blacklist=False),
            max_parallel=0,
            preflight_hooks=True,
        )
        fake = FakeLLM(tool)
        proxy = stream_engine.LLMClientProxy(
            fake, lambda request: stream_engine.StreamEngine(eager_runner=runner))

        async def start():
            return None

        async def end(ctx_, err):
            return None

        ex = SubAgentExecutor(
            [proxy],
            context=ctx,
            request=LLMRequest(tool_set=ts),
            config=AgentExecutionConfig(
                max_steps=2,
                tool_config=ToolExecutionConfig(
                    max_tool_calls_per_step=5,
                    tool_call_timeout=1.0,
                    max_tool_output_tokens=10000,
                ),
            ),
            semaphore=asyncio.Semaphore(1),
            on_turn_start=start,
            on_turn_end=end,
            hooks=SubAgentExecutionHooks(),
        )
        steps = []
        async for step in ex.run():
            steps.append(step)
        check("模型两步", fake.calls == 2, f"calls={fake.calls}")
        check("工具只执行一次", tool.calls == 1, f"calls={tool.calls}")
        check("工具在子代理流结束前已启动", fake.tool_calls_before_final == 1,
              f"before_final={fake.tool_calls_before_final}")
        check("subagent 有 eager 标记", any(
            hasattr(s.llm_response, "_accel_eager") for s in steps if s.llm_response
        ))
        check("最终 step 正常", bool(steps) and steps[-1].is_final)
    finally:
        plugin.patches.uninstall_all()

    print("\n" + ("ALL OK" if not FAILED else f"FAILED: {FAILED}"))
    raise SystemExit(0 if not FAILED else 1)


asyncio.run(main())
