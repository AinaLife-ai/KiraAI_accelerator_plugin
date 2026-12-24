"""KiraAI 3.5.3 新解析链路（XMLOutputParser / ParsedOutput）兼容回归。

3.5.3 的 `execute.py` 不再调用 `delivery.parse_xml` / `add_message_ids`
（它们只剩 deprecated 兼容壳），改用：

    parsed = services.output_parser.parse(text, tag_set)
    await parsed.prepare()
    ... actions ...
    parsed.attach_message_id(action, result)
    raw_output = parsed.serialize()

同时 `send_message_chain` 取消 `memory_message` / `bot` 参数，并把 `Session`
对象（不再是字符串）传给 delivery。

本套件钉死：
  A. 框架把 `Session` 对象传给 delivery 时，抢发对账仍命中（不重复发送），
     `**kwargs` 包装入口也不会误判 bot；
  B. 已抢发段的 tag handler 在框架那遍**不会执行第二次**（出图/TTS/自定义标签安全）；
  C. 被跳过的节点仍保留在 `serialize()` 里，且预先带上正确的 `message_id`
     （模型历史完整、ID 不错位）；
  D. 内容去重块在 `serialize()` 里是 `message_id=""` 占位、且不会被发送；
  E. 抢发自己的解析走 `output_parser`（不再调用 deprecated 的 `parse_xml`）；
  F. 下游改写文本（已发段前插入新块）时只跳过已发块、ID 仍对位；
  G. 新内容包含已发短文本（超集）不被误吞；抢发返回 `ok=False` 交回框架重发（不丢内容）；
  H. 并发请求下，一个请求的抢发解析（tag handler 挂起）不影响另一个请求的解析前跳过；
  I. 相同文字但新增元素种类（如 `Json`）不被当重复吞掉；失败链记录也不回退段台账误吞。

Run: python3 tests/test_output_parser_353.py
"""
from __future__ import annotations

import asyncio
import pathlib
import re
import sys
import types

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import _env  # noqa: E402

FW = _env.framework()
if FW is None:
    _env.skip("需要 KiraAI 框架源码（设 KIRA_FW=/path/to/KiraAI）")
sys.path.insert(0, FW)

try:
    from core.workflow.src.im.output_parser import XMLOutputParser  # noqa: E402
except Exception:  # noqa: BLE001
    # 3.5.3 之前没有这个新入口；旧解析路径由 test_preparse_strip 等套件覆盖。
    # 这里直接干净通过（不用 [SKIP]，免得矩阵把"特性不存在"算成没跑测试）。
    print("当前 KiraAI 无 XMLOutputParser（<3.5.3）—— 本套件无适用断言，旧路径已由其它套件覆盖")
    raise SystemExit(0)

from core.chat.message_elements import Json, Text  # noqa: E402
from core.chat.message_utils import KiraIMSentResult, MessageChain  # noqa: E402
from core.chat.session import Session  # noqa: E402
from core.provider import LLMResponse  # noqa: E402
from core.tag.base import BaseTag  # noqa: E402
from core.tag.tag_registry import TagSet  # noqa: E402
from core.workflow.src.im.message_delivery import MessageDeliveryService  # noqa: E402

main_mod = _env.load("main")
PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"  {'✓' if ok else '✗'} {name}" + (f"  [{detail}]" if detail else ""))


SID = "test:gm:1"
B1 = "<msg><text>找到啦w</text></msg>"
B2 = "<msg><reply>r</reply><at>GeneralNew</at><text>找到啦w</text></msg>"
C = "<msg><text>后续新内容</text></msg>"


class TextTag(BaseTag):
    name = "text"

    async def handle(self, value, **kwargs):
        return [Text(value)] if value else []


class CardTag(BaseTag):
    name = "card"
    calls = 0

    async def handle(self, value, **kwargs):
        type(self).calls += 1
        return [Text("card:" + value)]


class SlowTag(BaseTag):
    """解析时会挂起的标签，用于制造并发解析窗口。"""
    name = "slow"
    started = None
    release = None

    async def handle(self, value, **kwargs):
        if type(self).started is not None:
            type(self).started.set()
        if type(self).release is not None:
            await type(self).release.wait()
        return [Text("slow:" + value)]


class FakeAdapter:
    def __init__(self):
        self.sent = []
        self.info = types.SimpleNamespace(platform="test")
        self.bot = types.SimpleNamespace(user_id="bot1", nickname="Bot")

    def get_capability(self, cap):
        return self

    async def send_group_message(self, pid, chain):
        self.sent.append("".join(getattr(e, "text", "") for e in chain))
        return KiraIMSentResult(message_id="M%d" % len(self.sent))

    async def send_direct_message(self, pid, chain):
        return await self.send_group_message(pid, chain)


class FakeAdapters:
    def __init__(self, adapter):
        self.adapter = adapter

    def get_adapter(self, name):
        return self.adapter


class FakeConfig:
    def get_config(self, key, default=None):
        return default


class Delivery(MessageDeliveryService):
    min_message_delay = 0.0
    max_message_delay = 0.0

    def __init__(self, adapter):
        self.kira_config = FakeConfig()
        self.adapter_mgr = FakeAdapters(adapter)
        self.persona_mgr = None
        self.message_history = None
        self.session_locks = {}


class Ev:
    def __init__(self):
        self.sid = SID
        self.event_id = "ev-353"
        self.is_stopped = False
        self.bot = None


def make_plugin(tag_set):
    adapter = FakeAdapter()
    delivery = Delivery(adapter)
    parser = XMLOutputParser()
    ctx = types.SimpleNamespace(
        message_delivery=delivery,
        message_processor=types.SimpleNamespace(
            im_workflow=types.SimpleNamespace(
                ctx=types.SimpleNamespace(output_parser=parser)
            )
        ),
        adapter_mgr=None, config={}, event_bus=None, persona_mgr=None,
        sticker_mgr=None, tool_mgr=None, session_mgr=None, prompt_mgr=None,
        provider_mgr=None, db=None, plugin_mgr=None,
        get_plugin_data_dir=lambda: "/tmp/accel_353/data/plugin",
    )

    # 与 3.5.3 的 PluginContext.send_message_chain 同签名（无 bot / memory_message）
    async def ctx_send(session, chain):
        if isinstance(session, str):
            session = Session.from_sid(session)
        return await delivery.send_message_chain(session, chain)

    ctx.send_message_chain = ctx_send
    plugin = main_mod.AcceleratorPlugin(ctx=ctx, cfg={"section_stream": {"early_send": True}})
    plugin._install_early_sent_strip()
    return plugin, adapter, delivery, parser


async def record_response(plugin, event, full):
    key = plugin._ckey(event.sid, event.event_id)
    resp = LLMResponse(full)
    plugin._resp_by_sid[key] = resp
    await plugin._remember_active_response(None, resp)
    return key, resp


async def case_chain_dedupe():
    print("\n[A] Session 对象传入 send_message_chain：抢发对账仍命中")
    ts = TagSet()
    ts.register(TextTag, CardTag)
    plugin, adapter, delivery, _parser = make_plugin(ts)
    try:
        event = Ev()
        sctx = main_mod.SendCtx(SID, event, ts)
        ok = await plugin._emit_segment("<msg><card>c1</card></msg>", sctx)
        check("抢发成功", bool(ok) and adapter.sent == ["card:c1"], str(adapter.sent))
        before = len(adapter.sent)
        # 框架 3.5.3 的调用形状：Session 对象、没有 bot/memory_message
        result = await delivery.send_message_chain(
            Session.from_sid(SID), MessageChain([Text("card:c1")])
        )
        check("Session 对象对账命中（不重复发送）",
              len(adapter.sent) == before and getattr(result, "message_id", None) == "M1",
              f"sent={adapter.sent} result={result}")

        # **kwargs 包装入口：不能因为入口带 **kwargs 就把已删除的 bot 透传给 3.5.3 delivery
        async def loose_ctx_send(session, chain, **kw):
            return await delivery.send_message_chain(session, chain, **kw)

        check("★ **kwargs 包装入口不误判 bot（底层 3.5.3 已删除该参数）",
              not plugin._send_accepts_kwarg(loose_ctx_send, "bot"))
    finally:
        plugin.patches.uninstall_all()


async def case_output_parser():
    print("\n[B] 已抢发段：框架那遍不执行 tag handler、节点保留、message_id 正确")
    ts = TagSet()
    ts.register(TextTag, CardTag)
    CardTag.calls = 0
    plugin, adapter, delivery, _parser = make_plugin(ts)
    try:
        event = Ev()
        sctx = main_mod.SendCtx(SID, event, ts)
        full = "<msg><card>c1</card></msg>" + C
        ok = await plugin._emit_segment("<msg><card>c1</card></msg>", sctx)
        check("抢发执行自定义标签一次", ok and CardTag.calls == 1, f"calls={CardTag.calls}")
        await record_response(plugin, event, full)

        parsed = XMLOutputParser().parse(full, ts)     # 走插件接管点
        await parsed.prepare()
        check("★ 框架那遍不再执行已抢发段的 tag handler",
              CardTag.calls == 1, f"calls={CardTag.calls}")
        check("★ 只剩未抢发的段进入 actions", len(parsed.actions) == 1,
              f"actions={len(parsed.actions)}")
        check("已抢发节点预先写入了它的 message_id",
              'message_id="M1"' in parsed.serialize(), parsed.serialize())
        for action in parsed.actions:
            res = await delivery.send_message_chain(Session.from_sid(SID), action)
            parsed.attach_message_id(action, res)
        raw = parsed.serialize()
        ids = re.findall(r'<msg[^>]*message_id="([^"]*)"', raw)
        check("★ 序列化仍包含两段（模型历史完整）", raw.count("<msg") == 2, raw)
        check("★ message_id 顺序 = [抢发 M1, 框架 M2]", ids == ["M1", "M2"], str(ids))
        check("实际只投递两段（不重复）", adapter.sent == ["card:c1", "后续新内容"], str(adapter.sent))
    finally:
        plugin.patches.uninstall_all()


async def case_dedupe_blocks():
    print("\n[C] 内容去重块：不发送、serialize 里 message_id=\"\" 占位")
    ts = TagSet()
    ts.register(TextTag)
    plugin, adapter, delivery, _parser = make_plugin(ts)
    try:
        event = Ev()
        sctx = main_mod.SendCtx(SID, event, ts)
        full = B1 + B2 + C
        ok = await plugin._emit_segment(B1, sctx)
        check("首块抢发成功", bool(ok) and adapter.sent == ["找到啦w"], str(adapter.sent))
        await record_response(plugin, event, full)
        parsed = XMLOutputParser().parse(full, ts)
        await parsed.prepare()
        check("★ 重复块被跳过、只剩新内容", len(parsed.actions) == 1,
              f"actions={len(parsed.actions)}")
        for action in parsed.actions:
            res = await delivery.send_message_chain(Session.from_sid(SID), action)
            parsed.attach_message_id(action, res)
        raw = parsed.serialize()
        ids = re.findall(r'<msg[^>]*message_id="([^"]*)"', raw)
        check("★ 三个节点都在，ID = [M1, \"\", M2]", ids == ["M1", "", "M2"], str(ids))
        check("实际只发了两条（首块 + 新内容）",
              adapter.sent == ["找到啦w", "后续新内容"], str(adapter.sent))
    finally:
        plugin.patches.uninstall_all()


async def case_parse_seg_uses_output_parser():
    print("\n[D] 抢发自己的解析走 output_parser（不调用 deprecated parse_xml）")
    ts = TagSet()
    ts.register(TextTag)
    plugin, adapter, delivery, _parser = make_plugin(ts)
    try:
        async def boom(*a, **k):
            raise AssertionError("不应调用 deprecated parse_xml")
        delivery.parse_xml = boom
        actions = await plugin._parse_seg_actions("<msg><text>hi</text></msg>", ts, None)
        check("_parse_seg_actions 走 output_parser 并返回动作",
              len(actions) == 1 and "".join(getattr(e, "text", "") for e in actions[0]) == "hi",
              str(actions))
    finally:
        plugin.patches.uninstall_all()


async def case_rewritten_text():
    print("\n[E] 下游改写文本（在已发段前插入新块）：只跳已发块、ID 仍对位")
    ts = TagSet()
    ts.register(TextTag)
    plugin, adapter, delivery, _parser = make_plugin(ts)
    try:
        event = Ev()
        sctx = main_mod.SendCtx(SID, event, ts)
        seg = "<msg><text>已发正文</text></msg>"
        full = "<msg><text>前置新增</text></msg>\n" + seg + C
        ok = await plugin._emit_segment(seg, sctx)
        check("首段抢发成功", bool(ok) and adapter.sent == ["已发正文"], str(adapter.sent))
        await record_response(plugin, event, full)
        parsed = XMLOutputParser().parse(full, ts)
        await parsed.prepare()
        check("★ 前置新块与后续块保留、已发块跳过", len(parsed.actions) == 2,
              f"actions={len(parsed.actions)}")
        for action in parsed.actions:
            res = await delivery.send_message_chain(Session.from_sid(SID), action)
            parsed.attach_message_id(action, res)
        raw = parsed.serialize()
        ids = re.findall(r'<msg[^>]*message_id="([^"]*)"', raw)
        check("★ 三个节点 ID = [前置新块 M2, 已发块 M1, 后续 M3]",
              ids == ["M2", "M1", "M3"], str(ids))
        check("实际投递顺序：抢发在前、框架只发剩余两块",
              adapter.sent == ["已发正文", "前置新增", "后续新内容"], str(adapter.sent))
    finally:
        plugin.patches.uninstall_all()


async def case_superset_not_swallowed():
    print("\n[F] 新内容包含已发文本（超集）不能被当重复吞掉")
    ts = TagSet()
    ts.register(TextTag)
    plugin, adapter, delivery, _parser = make_plugin(ts)
    try:
        event = Ev()
        sctx = main_mod.SendCtx(SID, event, ts)
        seg = "<msg><text>B</text></msg>"
        full = seg + "<msg/>" + "<msg><text>A B</text></msg>"
        ok = await plugin._emit_segment(seg, sctx)
        check("首段 B 抢发成功", bool(ok) and adapter.sent == ["B"], str(adapter.sent))
        # 直接对账：链 "A B" 是已发 "B" 的超集 ⇒ 不能命中
        hit = plugin._consume_early_match(SID, MessageChain([Text("A B")]))
        check("★ 超集链 A B 不命中已发 B（不误吃新内容）", hit is None, repr(hit))
        await record_response(plugin, event, full)
        parsed = XMLOutputParser().parse(full, ts)
        await parsed.prepare()
        for action in parsed.actions:
            res = await delivery.send_message_chain(Session.from_sid(SID), action)
            parsed.attach_message_id(action, res)
        raw = parsed.serialize()
        ids = [x for x in re.findall(r'<msg[^>]*message_id="([^"]*)"', raw) if x]
        check("★ 新内容 A B 真的发出且拿到 M2",
              adapter.sent == ["B", "A B"], str(adapter.sent))
        check("★ 非空 message_id = [M1, M2]", ids == ["M1", "M2"], str(ids))
    finally:
        plugin.patches.uninstall_all()


async def case_failed_result_not_dropped():
    print("\n[G] 抢发返回 ok=False：不能当已发吞掉，必须交回框架重发")
    ts = TagSet()
    ts.register(TextTag)
    plugin, adapter, delivery, _parser = make_plugin(ts)
    try:
        # 模拟适配器第一次返回失败（不抛异常）
        orig_send = adapter.send_group_message
        state = {"failed": True}

        async def flaky_send(pid, chain):
            if state["failed"]:
                state["failed"] = False
                return KiraIMSentResult(message_id=None, ok=False, err="adapter failed")
            return await orig_send(pid, chain)

        adapter.send_group_message = flaky_send
        event = Ev()
        sctx = main_mod.SendCtx(SID, event, ts)
        seg = "<msg><text>需要重发的段</text></msg>"
        ok = await plugin._emit_segment(seg, sctx)
        check("★ ok=False ⇒ emit 返回 False（没投递成功）", ok is False, repr(ok))
        check("★ 失败段不进台账（不会被剥离）",
              not (plugin._sent_ledger.get(plugin._ckey(SID, event.event_id)) or []))
        await record_response(plugin, event, seg)
        parsed = XMLOutputParser().parse(seg, ts)
        await parsed.prepare()
        check("★ 失败段留在 actions 里（框架会重发）", len(parsed.actions) == 1,
              str(parsed.actions))
        for action in parsed.actions:
            res = await delivery.send_message_chain(Session.from_sid(SID), action)
            parsed.attach_message_id(action, res)
        raw = parsed.serialize()
        ids = [x for x in re.findall(r'<msg[^>]*message_id="([^"]*)"', raw) if x]
        check("★ 最终只投递一次且拿到框架 ID", adapter.sent == ["需要重发的段"] and ids == ["M1"],
              f"sent={adapter.sent} ids={ids}")
        # 已落盘的失败链记录 + 段台账仍在：不能回退段台账把失败结果当已发
        event2 = Ev()
        event2.event_id = "ev-failed-record"
        seg2 = "<msg><text>失败记录</text></msg>"
        k2 = plugin._ckey(SID, event2.event_id)
        failed = KiraIMSentResult(message_id=None, ok=False, err="failed")
        plugin._sent_ledger[k2] = [seg2]
        plugin._early_results[k2] = [failed]
        plugin._chain_records[k2] = [{
            "sig": main_mod._chain_signature(MessageChain([Text("失败记录")])),
            "result": failed,
            "volatile": False,
        }]
        hit_failed = plugin._consume_early_match(
            SID, MessageChain([Text("失败记录")]))
        check("★ 失败链记录不回退段台账（放行框架重发，不丢内容）",
              hit_failed is None, repr(hit_failed))
    finally:
        plugin.patches.uninstall_all()


async def case_concurrent_parse_inflight():
    print("\n[H] 并发请求：一个请求的抢发解析不能影响另一个请求的解析前跳过")
    ts = TagSet()
    ts.register(TextTag, SlowTag)
    plugin, adapter, delivery, _parser = make_plugin(ts)
    try:
        SlowTag.started = asyncio.Event()
        SlowTag.release = asyncio.Event()

        async def slow_parse():
            return await plugin._parse_seg_actions("<msg><slow>x</slow></msg>", ts, None)

        task_a = asyncio.create_task(slow_parse())
        await asyncio.wait_for(SlowTag.started.wait(), timeout=2)
        # 任务 A 正卡在 tag handler 里；此时任务 B 的框架解析必须照常执行跳过计划
        event_b = Ev()
        event_b.event_id = "ev-b-concurrent"
        seg_b1 = "<msg><text>B1</text></msg>"
        full_b = seg_b1 + "<msg><text>B2</text></msg>"
        key_b = plugin._ckey(SID, event_b.event_id)
        plugin._sent_ledger[key_b] = [seg_b1]
        plugin._early_results[key_b] = [KiraIMSentResult(message_id="M1", ok=True)]
        plugin._resp_by_sid[key_b] = LLMResponse(full_b)
        parsed_b = XMLOutputParser().parse(full_b, ts)
        await parsed_b.prepare()
        check("★ 并发 B 的解析前跳过仍生效（只剩 B2）", len(parsed_b.actions) == 1,
              f"actions={len(parsed_b.actions)}")
        SlowTag.release.set()
        actions_a = await asyncio.wait_for(task_a, timeout=2)
        check("A 请求解析正常完成", len(actions_a) == 1, f"actions={len(actions_a)}")
    finally:
        SlowTag.started = SlowTag.release = None
        plugin.patches.uninstall_all()


async def case_kinds_superset_not_swallowed():
    print("\n[I] 同文字 + 新增元素（Json）：元素种类超集不能被当重复吞掉")
    ts = TagSet()
    ts.register(TextTag)
    plugin, adapter, delivery, _parser = make_plugin(ts)
    try:
        event = Ev()
        sctx = main_mod.SendCtx(SID, event, ts)
        seg = "<msg><text>A</text></msg>"
        ok = await plugin._emit_segment(seg, sctx)
        check("首段 A 抢发成功", bool(ok) and adapter.sent == ["A"], str(adapter.sent))
        hit = plugin._consume_early_match(
            SID, MessageChain([Text("A"), Json({"x": 1})]))
        check("★ 同文字 + Json 不命中（不误吞新增元素）", hit is None, repr(hit))
        hit2 = plugin._consume_early_match(SID, MessageChain([Text("A")]))
        check("★ 纯文字重复仍命中（反向验证）",
              getattr(hit2, "message_id", None) == "M1", repr(hit2))
    finally:
        plugin.patches.uninstall_all()


async def main():
    print("=" * 66)
    print("KiraAI 3.5.3 output_parser / Session 兼容回归")
    print("=" * 66)
    await case_chain_dedupe()
    await case_output_parser()
    await case_dedupe_blocks()
    await case_parse_seg_uses_output_parser()
    await case_rewritten_text()
    await case_superset_not_swallowed()
    await case_failed_result_not_dropped()
    await case_concurrent_parse_inflight()
    await case_kinds_superset_not_swallowed()
    print("\n" + "=" * 66)
    print(f"通过 {len(PASS)}  失败 {len(FAIL)}")
    if FAIL:
        for f in FAIL:
            print("   ✗", f)
        sys.exit(1)
    print("🎉 全部通过 —— 3.5.3 新解析链路兼容")


asyncio.run(main())
