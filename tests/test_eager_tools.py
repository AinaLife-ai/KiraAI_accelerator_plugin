"""异步流式工具调用（best-effort）自检。

覆盖：
  · JSON 闭合扫描（字符串/转义/嵌套/数组）
  · 参数闭合后立即执行，不等流结束
  · #1 成功轮同一 tool_call_id 只执行一次
  · #2 最终 tool_calls 里没有的结果丢弃、参数变了重新执行
  · 空参数等边界；非法 JSON 不提前
  · 黑白名单 / 全字匹配 / 最大并发
  · 审批钩子检测（ON_TOOL_CALL）
  · 超时 / 异常 / ToolResult
  · 与真实 StreamEngine / IMToolExecutor / ToolExecutor 的接入
"""
from __future__ import annotations

import asyncio
import os
import pathlib
import sys
from types import SimpleNamespace

os.makedirs("/tmp/itest_eager/data", exist_ok=True)
os.chdir("/tmp/itest_eager")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import _env  # noqa: E402

FW = _env.framework()
if FW is None:
    _env.skip("需要 KiraAI 框架源码（设 KIRA_FW=/path/to/KiraAI）")
sys.path.insert(0, FW)

try:
    from core.agent.config import ToolExecutionConfig          # noqa: E402
    from core.agent.im_tool_executor import IMToolExecutor     # noqa: E402
    from core.agent.tool import ToolSet                       # noqa: E402
    from core.provider.llm_model import LLMResponse, LLMStreamChunk  # noqa: E402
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


class FakeConfig:
    def __init__(self, timeout=1.0, max_calls=5):
        self.timeout = timeout
        self.max_calls = max_calls

    def get_config(self, key, default=None):
        if key == "bot_config.agent.max_tool_calls_per_turn":
            return self.max_calls
        if key == "bot_config.agent.tool_call_timeout":
            return self.timeout
        return default


class Plugin:
    def __init__(self, *, timeout=1.0, max_calls=5):
        self._stats = {}
        self._eager_tasks = set()
        self._tool_gate = parallel_tools.ToolGate(enabled=False)
        self.kira_config = FakeConfig(timeout=timeout, max_calls=max_calls)


class Tool(BaseTool):
    name = "tool"
    description = "eager test tool"
    parameters = {"type": "object", "properties": {}}

    def __init__(self, name, fn):
        super().__init__()
        self.name = name
        self._fn = fn
        self.calls = 0
        self.last_args = None

    async def execute(self, *args, **kwargs):
        self.calls += 1
        # IMToolExecutor passes event as the first positional arg.
        payload = {k: v for k, v in kwargs.items() if k != "event"}
        self.last_args = payload
        return await self._fn(payload)


class Request:
    def __init__(self, tool_set, event):
        self.tool_set = tool_set
        self.__dict__["_accel_ctx"] = SimpleNamespace(event=event)
        self.messages = []


def gate(**kw):
    return parallel_tools.ToolGate(
        enabled=True,
        whitelist=kw.get("whitelist", []),
        blacklist=kw.get("blacklist", []),
        match_exact=kw.get("match_exact", False),
        max_parallel=8,
        use_default_blacklist=False,
    )


def frag(idx, cid, name, args):
    return {
        "index": idx,
        "id": cid,
        "type": "function",
        "function": {"name": name, "arguments": args},
    }


async def run_merge(plugin, resp, tools, *, on_tool_result=None, timeout=1.0,
                    max_calls=5, max_out=10000):
    ts = ToolSet()
    for t in tools:
        ts.add(t)
    cfg = ToolExecutionConfig(
        max_tool_calls_per_step=max_calls,
        tool_call_timeout=timeout,
        max_tool_output_tokens=max_out,
    )
    await eager.execute_tools_with_eager(
        plugin, IMToolExecutor(Event()), resp, ts, config=cfg,
        on_tool_result=on_tool_result,
    )


def make_tools():
    async def echo(payload):
        await asyncio.sleep(0.01)
        return payload.get("v", "ok")

    a = Tool("read_a", echo)
    b = Tool("read_b", echo)
    c = Tool("read_c", echo)
    return a, b, c


async def case_two_tools():
    print("\n1) 两个工具参数闭合即执行，#1 不重复")
    a, b, c = make_tools()
    ts = ToolSet(tools=[a, b, c])
    event = Event()
    req = Request(ts, event)
    plugin = Plugin()
    runner = eager.EagerToolRunner(plugin, gate(), max_parallel=0, preflight_hooks=False)
    turn = runner.prepare(req)
    check("prepare 成功", turn is not None)
    turn.feed(frag(0, "call_a", "read_a", '{"v": "A"}'))
    await asyncio.sleep(0.05)
    check("a 在流结束前已执行", a.calls == 1)
    turn.feed(frag(1, "call_b", "read_b", '{"v": "B"}'))
    await asyncio.sleep(0.05)
    check("b 在流结束前已执行", b.calls == 1)
    turn.finalize()
    resp = LLMResponse("")
    resp.tool_calls = [
        {"id": "call_a", "type": "function", "function": {"name": "read_a", "arguments": '{"v": "A"}'}},
        {"id": "call_b", "type": "function", "function": {"name": "read_b", "arguments": '{"v": "B"}'}},
    ]
    turn.attach(resp)
    check("响应挂载了 eager 结果", bool(getattr(resp, "_accel_eager", None)))
    seen = []
    async def on_res(result):
        seen.append(result.text)
        return True
    await run_merge(plugin, resp, [a, b, c], on_tool_result=on_res)
    check("a 只执行一次", a.calls == 1, f"calls={a.calls}")
    check("b 只执行一次", b.calls == 1, f"calls={b.calls}")
    check("结果顺序 a,b", [r.get("name") for r in resp.tool_results] == ["read_a", "read_b"])
    check("结果内容正确", [r.get("content") for r in resp.tool_results] == ["A", "B"])
    check("on_tool_result 只调用两次", len(seen) == 2)


async def case_removed_call():
    print("\n2) 最终 tool_calls 删掉一个 ⇒ 结果不写回，不产生孤儿")
    a, b, c = make_tools()
    ts = ToolSet(tools=[a, b, c])
    req = Request(ts, Event())
    plugin = Plugin()
    runner = eager.EagerToolRunner(plugin, gate(), max_parallel=0, preflight_hooks=False)
    turn = runner.prepare(req)
    turn.feed(frag(0, "call_a", "read_a", '{"v": "A"}'))
    turn.feed(frag(1, "call_b", "read_b", '{"v": "B"}'))
    await asyncio.sleep(0.05)
    turn.finalize()
    resp = LLMResponse("")
    resp.tool_calls = [
        {"id": "call_a", "type": "function", "function": {"name": "read_a", "arguments": '{"v": "A"}'}},
    ]
    turn.attach(resp)
    await run_merge(plugin, resp, [a, b, c])
    check("a 结果写回", len(resp.tool_results) == 1 and resp.tool_results[0]["tool_call_id"] == "call_a")
    check("b 没有孤儿结果", all(r.get("tool_call_id") != "call_b" for r in resp.tool_results))
    check("b 已经跑过（best-effort）", b.calls == 1, f"calls={b.calls}")


async def case_changed_args():
    print("\n3) 最终参数被改 ⇒ 丢弃旧结果，按新参数执行")
    a, b, c = make_tools()
    ts = ToolSet(tools=[a, b, c])
    req = Request(ts, Event())
    plugin = Plugin()
    runner = eager.EagerToolRunner(plugin, gate(), max_parallel=0, preflight_hooks=False)
    turn = runner.prepare(req)
    turn.feed(frag(0, "call_a", "read_a", '{"v": "old"}'))
    await asyncio.sleep(0.05)
    turn.finalize()
    resp = LLMResponse("")
    resp.tool_calls = [
        {"id": "call_a", "type": "function", "function": {"name": "read_a", "arguments": '{"v": "new"}'}},
    ]
    turn.attach(resp)
    await run_merge(plugin, resp, [a, b, c])
    check("旧结果没有写回", resp.tool_results and resp.tool_results[0].get("content") == "new")
    check("工具按新参数执行（旧的一次 + 新的一次）", a.calls == 2, f"calls={a.calls}")
    check("最后一次参数是 new", a.last_args == {"v": "new"})


async def case_empty_args():
    print("\n4) 空参数不抢跑；下一个 index 出现时按 {} 执行")
    a, b, c = make_tools()
    ts = ToolSet(tools=[a, b, c])
    req = Request(ts, Event())
    runner = eager.EagerToolRunner(Plugin(), gate(), max_parallel=0, preflight_hooks=False)
    turn = runner.prepare(req)
    turn.feed(frag(0, "call_a", "read_a", ""))
    await asyncio.sleep(0.03)
    check("空参数没有立即执行", a.calls == 0, f"calls={a.calls}")
    turn.feed(frag(1, "call_b", "read_b", "{}"))
    await asyncio.sleep(0.05)
    check("下一个 index 出现后执行 a", a.calls == 1, f"calls={a.calls}")
    check("b 也执行", b.calls == 1, f"calls={b.calls}")
    turn.finalize()


async def case_invalid_args():
    print("\n5) 非法 JSON 不提前；交给框架正常处理")
    a, b, c = make_tools()
    ts = ToolSet(tools=[a, b, c])
    req = Request(ts, Event())
    runner = eager.EagerToolRunner(Plugin(), gate(), max_parallel=0, preflight_hooks=False)
    turn = runner.prepare(req)
    turn.feed(frag(0, "call_a", "read_a", "{bad json"))
    turn.finalize()
    await asyncio.sleep(0.03)
    check("非法参数没有提前执行", a.calls == 0, f"calls={a.calls}")


async def case_filters():
    print("\n6) 白名单 / 黑名单 / 全字匹配")
    async def echo(payload):
        return "ok"
    a = Tool("read_a", echo)
    b = Tool("read_b", echo)
    c = Tool("read_c", echo)
    ts = ToolSet(tools=[a, b, c])
    req = Request(ts, Event())
    runner = eager.EagerToolRunner(
        Plugin(), gate(whitelist=["read_a"]), max_parallel=0, preflight_hooks=False)
    turn = runner.prepare(req)
    turn.feed(frag(0, "call_a", "read_a", "{}"))
    turn.feed(frag(1, "call_b", "read_b", "{}"))
    await asyncio.sleep(0.03)
    check("白名单只放行 read_a", a.calls == 1 and b.calls == 0, f"a={a.calls} b={b.calls}")
    turn.finalize()

    a2 = Tool("read_a", echo)
    b2 = Tool("read_b", echo)
    ts2 = ToolSet(tools=[a2, b2])
    req2 = Request(ts2, Event())
    runner2 = eager.EagerToolRunner(
        Plugin(), gate(blacklist=["read_b"]), max_parallel=0, preflight_hooks=False)
    turn2 = runner2.prepare(req2)
    turn2.feed(frag(0, "call_a", "read_a", "{}"))
    turn2.feed(frag(1, "call_b", "read_b", "{}"))
    await asyncio.sleep(0.03)
    check("黑名单排除 read_b", a2.calls == 1 and b2.calls == 0, f"a={a2.calls} b={b2.calls}")
    turn2.finalize()

    a3 = Tool("read_alpha", echo)
    b3 = Tool("read_beta", echo)
    ts3 = ToolSet(tools=[a3, b3])
    req3 = Request(ts3, Event())
    runner3 = eager.EagerToolRunner(
        Plugin(), gate(blacklist=["read"], match_exact=True), max_parallel=0, preflight_hooks=False)
    turn3 = runner3.prepare(req3)
    turn3.feed(frag(0, "call_a", "read_alpha", "{}"))
    await asyncio.sleep(0.03)
    check("全字匹配：read 不命中 read_alpha", a3.calls == 1, f"calls={a3.calls}")
    turn3.finalize()


async def case_approval_gate():
    print("\n7) ON_TOOL_CALL 先跑：拒绝/参数守卫不会被绕过")
    from core.plugin.handlers import EventHandler, EventType, event_handler_reg

    async def deny(ctx):
        ctx.set_result("DENIED")

    handler = EventHandler(EventType.ON_TOOL_CALL, 0, deny)
    event_handler_reg.register(handler)
    try:
        a, b, c = make_tools()
        ts = ToolSet(tools=[a, b, c])
        plugin = Plugin()
        req = Request(ts, Event())
        runner = eager.EagerToolRunner(
            plugin, gate(), max_parallel=0, preflight_hooks=True)
        turn = runner.prepare(req)
        check("有钩子时仍可准备（不是直接放弃）", turn is not None)
        turn.feed(frag(0, "call_a", "read_a", "{}"))
        await asyncio.sleep(0.03)
        check("钩子拒绝 ⇒ 工具没有执行", a.calls == 0, f"calls={a.calls}")
        turn.finalize()
        resp = LLMResponse("")
        resp.tool_calls = [{"id": "call_a", "type": "function",
                            "function": {"name": "read_a", "arguments": "{}"}}]
        turn.attach(resp)
        await run_merge(plugin, resp, [a, b, c])
        check("钩子结果被写回", resp.tool_results and resp.tool_results[0]["content"] == "DENIED")

        # 关闭预检时：钩子不跑，工具直接执行（best-effort 高级选项）
        a2, b2, c2 = make_tools()
        ts2 = ToolSet(tools=[a2, b2, c2])
        plugin2 = Plugin()
        req2 = Request(ts2, Event())
        runner2 = eager.EagerToolRunner(
            plugin2, gate(), max_parallel=0, preflight_hooks=False)
        turn2 = runner2.prepare(req2)
        turn2.feed(frag(0, "call_a", "read_a", "{}"))
        await asyncio.sleep(0.03)
        check("关闭预检后允许直接执行", a2.calls == 1, f"calls={a2.calls}")
        turn2.finalize()
    finally:
        event_handler_reg.del_handler(handler)


async def case_timeout():
    print("\n8) 超时 / 异常变成错误结果，不重复执行")
    async def slow(payload):
        await asyncio.sleep(0.2)
        return "slow"
    a = Tool("read_a", slow)
    b = Tool("read_b", slow)
    c = Tool("read_c", slow)
    ts = ToolSet(tools=[a, b, c])
    req = Request(ts, Event())
    plugin = Plugin(timeout=0.03)
    runner = eager.EagerToolRunner(plugin, gate(),
                                   max_parallel=0, preflight_hooks=False)
    turn = runner.prepare(req)
    turn.feed(frag(0, "call_a", "read_a", "{}"))
    turn.finalize()
    await asyncio.sleep(0.1)
    resp = LLMResponse("")
    resp.tool_calls = [{"id": "call_a", "type": "function",
                        "function": {"name": "read_a", "arguments": "{}"}}]
    turn.attach(resp)
    await run_merge(plugin, resp, [a, b, c])
    check("超时结果写回", resp.tool_results and "timed out" in resp.tool_results[0]["content"])
    check("超时工具只执行一次", a.calls == 1, f"calls={a.calls}")


async def case_stream_engine():
    print("\n9) 真实 StreamEngine 接入：a 在流结束前执行")
    a, b, c = make_tools()
    ts = ToolSet(tools=[a, b, c])
    event = Event()
    req = Request(ts, event)
    plugin = Plugin()
    runner = eager.EagerToolRunner(plugin, gate(), max_parallel=0, preflight_hooks=False)
    engine = _env.load("stream_engine").StreamEngine(eager_runner=runner)

    class Client:
        async def chat_stream(self, request, **kwargs):
            yield LLMStreamChunk(tool_calls_delta=[frag(0, "call_a", "read_a", '{"v": "A"}')])
            await asyncio.sleep(0.06)
            yield LLMStreamChunk(is_final=True, finish_reason="tool_calls")

    resp = await engine.run(Client(), req)
    check("a 在流结束前执行", a.calls == 1, f"calls={a.calls}")
    check("响应挂载 eager", bool(getattr(resp, "_accel_eager", None)))
    check("响应仍完整包含 tool_calls", len(resp.tool_calls) == 1)
    await run_merge(plugin, resp, [a, b, c])
    check("合并后 a 只执行一次", a.calls == 1, f"calls={a.calls}")
    check("结果正确", resp.tool_results and resp.tool_results[0]["content"] == "A")


async def case_wrapper_install():
    print("\n10) 真实 ToolExecutor 包装：eager 结果被合并，关闭时保持原路径")
    acc_main = _env.load("main")
    patches = _env.load("patches")
    a, b, c = make_tools()
    ts = ToolSet(tools=[a, b, c])
    plugin = acc_main.AcceleratorPlugin.__new__(acc_main.AcceleratorPlugin)
    plugin._stats = {}
    plugin._eager_tasks = set()
    plugin._tool_gate = parallel_tools.ToolGate(enabled=False)
    plugin.kira_config = FakeConfig()
    plugin.patches = patches.PatchRegistry()
    plugin._eager_enabled = True
    plugin._eager_preflight_hooks = False
    plugin._install_parallel_tools()
    try:
        req = Request(ts, Event())
        runner = eager.EagerToolRunner(plugin, gate(), max_parallel=0, preflight_hooks=False)
        turn = runner.prepare(req)
        turn.feed(frag(0, "call_a", "read_a", '{"v": "A"}'))
        turn.finalize()
        await asyncio.sleep(0.05)
        resp = LLMResponse("")
        resp.tool_calls = [
            {"id": "call_a", "type": "function",
             "function": {"name": "read_a", "arguments": '{"v": "A"}'}},
        ]
        turn.attach(resp)
        cfg = ToolExecutionConfig(max_tool_calls_per_step=5,
                                  tool_call_timeout=1.0,
                                  max_tool_output_tokens=10000)
        await IMToolExecutor(Event()).execute_tools(resp, ts, config=cfg)
        check("包装器合并 eager 结果", resp.tool_results and resp.tool_results[0]["content"] == "A")
        check("包装器没有重复执行", a.calls == 1, f"calls={a.calls}")
    finally:
        plugin.patches.uninstall_all()


async def case_initialize_install():
    print("\n11) 真实 initialize()：eager 开启时确实安装执行器补丁")
    acc_main = _env.load("main")
    class Ctx:
        def get_plugin_data_dir(self):
            p = pathlib.Path("/tmp/itest_eager/data/plugin")
            p.mkdir(parents=True, exist_ok=True)
            return p

        message_delivery = None
        message_processor = None
        adapter_mgr = None
        config = {}
        event_bus = None
        persona_mgr = None
        sticker_mgr = None
        tool_mgr = None
        session_mgr = None
        prompt_mgr = None
        provider_mgr = None
        db = None
        plugin_mgr = None

    cfg = {
        "section_eager": {"enabled": True},
        "section_parallel": {"enabled": False},
        "section_stream": {"force_stream": False, "early_send": False},
        "section_thinking": {"enabled": False},
        "section_compat": {"normalize_empty_content": False},
    }
    plugin = acc_main.AcceleratorPlugin(Ctx(), cfg)
    try:
        await plugin.initialize()
        names = [h.name for h in getattr(plugin.patches, "_handles", [])]
        check("eager 开启时安装了 parallel_tools 执行器补丁", "parallel_tools" in names, str(names))
        check("eager 配置被读取", plugin._eager_enabled is True)
        check("原生 subagent 上下文钩子已安装", "eager_subagent_hooks" in names, str(names))
    finally:
        await plugin.terminate()


async def case_agent_executor_e2e():
    print("\n12) 真实 AgentExecutor 多步：工具只执行一次，下一轮模型看到结果")
    acc_main = _env.load("main")
    patches = _env.load("patches")
    from core.agent.agent_executor import AgentExecutionContext, AgentExecutor
    from core.agent.config import AgentExecutionConfig
    from core.provider.llm_model import LLMRequest
    from core.agent.tool import ToolSet

    class Event:
        sid = "s-eager"
        event_id = "e-eager"
        is_stopped = False

    event = Event()
    a = Tool("read_a", lambda payload: _done("A"))
    b = Tool("read_b", lambda payload: _done("B"))
    c = Tool("read_c", lambda payload: _done("C"))
    ts = ToolSet(tools=[a, b, c])

    class FakeLLM:
        model = SimpleNamespace(provider_name="test", model_name="fake-eager")
        def __init__(self):
            self.calls = 0
            self.second_request = None

        async def chat_stream(self, request, **kwargs):
            self.calls += 1
            if self.calls == 1:
                yield LLMStreamChunk(tool_calls_delta=[
                    frag(0, "call_a", "read_a", '{"v": "A"}'),
                ])
                await asyncio.sleep(0.08)
                yield LLMStreamChunk(is_final=True, finish_reason="tool_calls")
            else:
                self.second_request = request
                yield LLMStreamChunk(delta_text="<msg>done</msg>", is_final=True)

    fake = FakeLLM()
    plugin = acc_main.AcceleratorPlugin.__new__(acc_main.AcceleratorPlugin)
    plugin._stats = {}
    plugin._eager_tasks = set()
    plugin._tool_gate = parallel_tools.ToolGate(enabled=False)
    plugin.kira_config = FakeConfig()
    plugin.patches = patches.PatchRegistry()
    plugin._eager_enabled = True
    plugin._eager_preflight_hooks = False
    plugin._install_parallel_tools()
    try:
        runner = eager.EagerToolRunner(plugin, gate(), max_parallel=0, preflight_hooks=False)
        engine_mod = _env.load("stream_engine")
        proxy = engine_mod.LLMClientProxy(
            fake, lambda request: engine_mod.StreamEngine(eager_runner=runner))
        req = LLMRequest(messages=[], tool_set=ts)
        req.__dict__["_accel_ctx"] = SimpleNamespace(event=event)
        ctx = AgentExecutionContext(event=event, messages=[], new_messages=[])
        ex = AgentExecutor(
            [proxy], context=ctx, request=req,
            config=AgentExecutionConfig(max_steps=2, tool_config=
                ToolExecutionConfig(max_tool_calls_per_step=5,
                                    tool_call_timeout=1.0,
                                    max_tool_output_tokens=10000)),
            tool_executor=IMToolExecutor(event),
        )
        steps = []
        async for step in ex.run():
            steps.append(step)
        check("模型调用了两步", fake.calls == 2, f"calls={fake.calls}")
        check("工具只执行一次", a.calls == 1, f"calls={a.calls}")
        check("第二步请求包含工具结果", bool(fake.second_request) and any(
            isinstance(m, dict) and m.get("role") == "tool"
            for m in (fake.second_request.messages or [])
        ) or any(
            getattr(m, "role", "") == "tool"
            for m in (fake.second_request.messages or [])
        ))
        check("最终 step 正常", bool(steps) and steps[-1].is_final)
    finally:
        plugin.patches.uninstall_all()


async def _done(value):
    await asyncio.sleep(0.01)
    return value


async def case_subagent_request():
    print("\n13) 没有主链路/子代理上下文的请求不提前")
    a, b, c = make_tools()
    ts = ToolSet(tools=[a, b, c])
    req = Request(ts, Event())
    # 模拟 subagent：只有 _accel_event，没有主链路的 _accel_ctx
    del req.__dict__["_accel_ctx"]
    req.__dict__["_accel_event"] = Event()
    runner = eager.EagerToolRunner(Plugin(), gate(),
                                   max_parallel=0, preflight_hooks=False)
    check("没有主链路/子代理上下文 ⇒ 不准备", runner.prepare(req) is None)


async def case_tool_call_args():
    print("\n16) on_tool_call 改写参数：eager 合并路径要保留")
    a, b, c = make_tools()
    ts = ToolSet(tools=[a, b, c])
    plugin = Plugin()
    resp = LLMResponse("")
    resp.tool_calls = [
        {"id": "call_a", "type": "function",
         "function": {"name": "read_a", "arguments": '{"v": "old"}'}},
    ]
    cfg = ToolExecutionConfig(max_tool_calls_per_step=5,
                              tool_call_timeout=1.0,
                              max_tool_output_tokens=10000)

    async def hook(ctx):
        ctx.arguments["v"] = "hooked"

    await eager.execute_tools_with_eager(
        plugin, IMToolExecutor(Event()), resp, ts, config=cfg,
        on_tool_call=hook,
    )
    check("工具收到改写后的参数", a.last_args == {"v": "hooked"}, str(a.last_args))
    check("工具只执行一次", a.calls == 1, f"calls={a.calls}")


async def case_result_stop():
    print("\n15) on_tool_result 主动 stop：只保留已处理结果，不产生孤儿")
    a, b, c = make_tools()
    ts = ToolSet(tools=[a, b, c])
    req = Request(ts, Event())
    plugin = Plugin()
    runner = eager.EagerToolRunner(plugin, gate(), max_parallel=0, preflight_hooks=False)
    turn = runner.prepare(req)
    turn.feed(frag(0, "call_a", "read_a", '{"v": "A"}'))
    turn.feed(frag(1, "call_b", "read_b", '{"v": "B"}'))
    await asyncio.sleep(0.05)
    turn.finalize()
    resp = LLMResponse("")
    resp.tool_calls = [
        {"id": "call_a", "type": "function", "function": {"name": "read_a", "arguments": '{"v": "A"}'}},
        {"id": "call_b", "type": "function", "function": {"name": "read_b", "arguments": '{"v": "B"}'}},
    ]
    turn.attach(resp)
    seen = 0
    async def stop(result):
        nonlocal seen
        seen += 1
        return seen < 2          # 第一个结果写入；第二个结果回调返回 False
    await run_merge(plugin, resp, [a, b, c], on_tool_result=stop)
    check("stop 后只写回第一个结果", len(resp.tool_results) == 1 and resp.tool_results[0]["tool_call_id"] == "call_a")
    check("没有孤儿", all(r.get("tool_call_id") == "call_a" for r in resp.tool_results))
    check("两个 eager 都已执行（best-effort）", a.calls == 1 and b.calls == 1)


async def case_large_args():
    print("\n14) 超大参数（>64KB）不提前，避免阻塞事件循环")
    a, b, c = make_tools()
    ts = ToolSet(tools=[a, b, c])
    req = Request(ts, Event())
    runner = eager.EagerToolRunner(Plugin(), gate(),
                                   max_parallel=0, preflight_hooks=False)
    turn = runner.prepare(req)
    big = '{"v": "' + ("x" * 70000) + '"}'
    turn.feed(frag(0, "call_a", "read_a", big))
    turn.finalize()
    await asyncio.sleep(0.03)
    check("超大参数没有提前执行", a.calls == 0, f"calls={a.calls}")


async def case_tracker():
    print("\n10) JSON 闭合扫描")
    t = eager._JsonObjectTracker()
    for s in ['{"a": 1, ', '"c": "x}y", "d": [1,2]}']:
        t.feed(s)
    check("嵌套/字符串闭合", t.closed)
    t2 = eager._JsonObjectTracker()
    t2.feed('[1,2]')
    check("数组不算对象", not t2.closed)
    t3 = eager._JsonObjectTracker()
    t3.feed('{"a":1} trailing')
    check("闭合后有额外内容 ⇒ 不抢跑", not t3.closed)


def main():
    asyncio.run(case_tracker())
    asyncio.run(case_two_tools())
    asyncio.run(case_removed_call())
    asyncio.run(case_changed_args())
    asyncio.run(case_empty_args())
    asyncio.run(case_invalid_args())
    asyncio.run(case_filters())
    asyncio.run(case_approval_gate())
    asyncio.run(case_timeout())
    asyncio.run(case_stream_engine())
    asyncio.run(case_wrapper_install())
    asyncio.run(case_initialize_install())
    asyncio.run(case_agent_executor_e2e())
    asyncio.run(case_subagent_request())
    asyncio.run(case_large_args())
    asyncio.run(case_result_stop())
    asyncio.run(case_tool_call_args())

    print("\n" + ("ALL OK" if not FAILED else f"FAILED: {FAILED}"))
    raise SystemExit(0 if not FAILED else 1)


if __name__ == "__main__":
    main()
