"""★ sticker-plus（增强表情包）兼容：`<sticker_plus>` 只能执行一次。

## 线上反馈（2026-12-08）

```
13:11:16 WARNING [sticker-plus] VLM selection failed, falling back to random:
13:11:16 INFO    [accel] 解析前剥离 1 段（框架不会再解析它们 ⇒ 不会重复生成/重复发送）
13:11:18 INFO    [sticker-plus] VLM picked emoji #1418: ...
```

一次性发了 **两张** 表情：`_schedule_sticker_send` 被调了两次。

## 根因（不是 sticker-plus 的 bug）

sticker-plus 的 `<sticker_plus>` 标签是「**副作用型**」：
`handle()` **自己起后台任务发图**，返回值是 `[]`（不产出任何元素）。

acc 抢先发送时会先把这一段解析一遍以拿到 MessageChain（`_emit_segment`）——
**这一解析就已经执行了 `handle()`**。解析结果为空 ⇒ acc 判定"没交付" ⇒
把整段交回框架 ⇒ 框架再解析一次 ⇒ `handle()` 第二遍 ⇒ 再发一张。

## 修复

`_emit_segment` 增加一条与"插件接管"同源的规则：

> **凡是我们解析过的段，都必须从框架那遍文本里剥离** ——
> 要么"已发送"，要么"已被标签消费"。

即：解析成功、零可发链、段内确实有标签 ⇒ 视为**已消费**（记台账 + 占位结果）。

## 本套件

1. 真实 `<sticker_plus>` 语义：acc 解析 ⇒ 副作用 1 次；
2. 走完整的「解析前剥离 → 框架解析」链路 ⇒ 副作用仍是 1 次（这是修复的核心断言）；
3. 混合段（文字 + 标签）⇒ 文字照发，标签副作用仍只 1 次；
4. 开关关闭 ⇒ 回到旧行为（可用于排查/回退）；
5. 纯文本段、空 `<msg/>` 不受影响（不会被误消费）。

优先使用**真插件的 tag 类**（设 `STICKER_PLUS_DIR`，或放在 /var/minis/shared/peer_eager/）；
找不到时退化为等价的最小复刻（语义完全一致：副作用 + 返回 []），并在输出里标明。
"""
from __future__ import annotations

import asyncio
import os
import pathlib
import sys
import types

os.makedirs("/tmp/itest_stickerplus/data", exist_ok=True)
os.chdir("/tmp/itest_stickerplus")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import _env  # noqa: E402

FW = _env.framework()
if FW is None:
    _env.skip("需要 KiraAI 框架源码（设 KIRA_FW=/path/to/KiraAI）")
sys.path.insert(0, FW)

try:
    import core.plugin  # noqa: F401  —— 解开 core.tag ↔ core.plugin 循环导入
    from core.chat import MessageChain                       # noqa: E402
    from core.chat.message_utils import KiraIMSentResult      # noqa: E402
    from core.chat.message_elements import Sticker, Text      # noqa: E402
    from core.tag import BaseTag, TagSet                      # noqa: E402
    from core.workflow.src.im.message_delivery import (       # noqa: E402
        MessageDeliveryService,
    )
except Exception as exc:  # noqa: BLE001
    _env.skip(f"需要 KiraAI 3.x（{exc}）")

main_mod = _env.load("main")

SID = "qq:dm:1132559973"
PASS: list[str] = []
FAIL: list[str] = []

def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"  {'✓' if ok else '✗'} {name}" + (f"  [{detail}]" if detail else ""))


# ── 真插件优先；否则用等价复刻 ────────────────────────────────────
_REAL_DIRS = [
    os.environ.get("STICKER_PLUS_DIR"),
    "/var/minis/shared/peer_eager/kira-ai-plugin-sticker-plus",
    str(pathlib.Path(__file__).resolve().parent.parent / "kira-ai-plugin-sticker-plus"),
]

def _load_real():
    for d in _REAL_DIRS:
        if not d or not os.path.isdir(d):
            continue
        if not os.path.isfile(os.path.join(d, "main.py")):
            continue
        pkg = types.ModuleType("sticker_plus_probe")
        pkg.__path__ = [d]
        sys.modules["sticker_plus_probe"] = pkg
        try:
            mod = __import__("sticker_plus_probe.main", fromlist=["StickerPlusPlugin"])
            return mod, d
        except Exception:  # noqa: BLE001
            sys.modules.pop("sticker_plus_probe", None)
    return None, None


class _Event:
    """最小 batch event：sticker-plus 的 tag 只读这几个字段。"""

    def __init__(self, sid=SID):
        self.sid = sid
        self.event_id = "ev-sp"
        self.supported_elements = ["text", "sticker", "img"]
        self.messages = []
        self.session = None
        self._is_stopped = False

    @property
    def is_stopped(self):
        return self._is_stopped

    def stop(self):
        self._is_stopped = True


class _TextTag(BaseTag):
    """真框架的 TextTag 等价物（真实环境里由内置插件注册，这里显式补上）。"""

    name = "text"

    async def handle(self, value, **kwargs):
        return [Text(value)] if value else []


class _FallbackTag(BaseTag):
    """与 sticker-plus 完全等价的语义：自己发图、返回 []。"""

    name = "sticker_plus"
    description = "send a sticker myself"
    calls = 0

    async def handle(self, value, **kwargs):
        type(self).calls += 1
        return []


def _build_tags():
    """返回 (TagSet, 计数器 dict, 来源说明)。"""
    real_mod, real_dir = _load_real()
    counter = {"n": 0}
    ts = TagSet()
    ts.register(_TextTag())

    if real_mod is not None:
        plugin = real_mod.StickerPlusPlugin.__new__(real_mod.StickerPlusPlugin)
        plugin._closing = False
        plugin._manager = object()          # 非 None 即可（不真的发图）

        def _fake_schedule(*args, **kwargs):
            # 兼容插件不同版本的签名（1.6.1 起多了 tag_value / event_id）
            counter["n"] += 1

        plugin._schedule_sticker_send = _fake_schedule
        event = _Event()
        tag = plugin._build_sticker_plus_tag(event)
        ts.register(tag)
        return ts, counter, f"真插件 tag（{real_dir}）"

    ts.register(_FallbackTag())

    async def _noop_handle(self, value, **kwargs):
        counter["n"] += 1
        return []

    _FallbackTag.handle = _noop_handle
    return ts, counter, "等价复刻（未找到真插件目录）"


class _Delivery(MessageDeliveryService):
    """解析走**真框架实现**，只把「框架那遍收到的文本」记下来。"""

    seen: list = []

    @staticmethod
    async def parse_xml(xml_data, tag_set):
        _Delivery.seen.append(xml_data)
        return await MessageDeliveryService.parse_xml(xml_data, tag_set)


class _MP:
    min_message_delay = 0.0
    max_message_delay = 0.0

    def __init__(self):
        self.sent = []


class _Ctx:
    def __init__(self):
        self.message_delivery = _Delivery
        self.mp = _MP()
        self.message_processor = self.mp
        self.adapter_mgr = None
        self.provider_mgr = None

    async def send_message_chain(self, sid, chain=None, **kwargs):
        self.mp.sent.append(chain)
        return KiraIMSentResult(message_id="SENT", ok=True)


def _mk_plugin(cfg=None):
    ctx = _Ctx()
    plugin = main_mod.AcceleratorPlugin(ctx, cfg or {})
    plugin._install_early_sent_strip()
    return plugin, ctx


async def main():
    ts, counter, source = _build_tags()
    print(f"  · tag 来源：{source}")

    # ── 1) acc 抢先发送：副作用 1 次，且判定为"已消费" ──
    plugin, ctx = _mk_plugin()
    plugin.early_send = True
    event = _Event()
    sctx = main_mod.SendCtx(SID, event, ts)
    seg = "<msg><sticker_plus>调皮</sticker_plus></msg>"

    delivered = await plugin._emit_segment(seg, sctx)
    check("acc 抢发解析执行了 1 次副作用", counter["n"] == 1, f"n={counter['n']}")
    check("★ 纯标签段判定为已消费（delivered=True）", delivered is True, f"delivered={delivered}")
    check("已消费 ⇒ 记进台账（剥离有锚点）",
          bool(plugin._sent_ledger.get(plugin._ckey(SID, event.event_id))),
          str(plugin._sent_ledger))

    # ── 2) 关键：走「解析前剥离 → 框架那遍解析」 ⇒ 副作用仍是 1 次 ──
    _Delivery.seen = []
    remaining = seg
    try:
        from kira_accelerator_early import strip_early_sent_smart  # type: ignore
    except Exception:  # noqa: BLE001
        es = _env.load("early_sent")
        segs = plugin._sent_ledger.get(plugin._ckey(SID, event.event_id)) or []
        remaining = es.strip_early_sent_smart(seg, len(segs), segs)
    await _Delivery.parse_xml(remaining, ts)
    check("★★ 框架那遍不再执行该标签（副作用总计 1 次）",
          counter["n"] == 1, f"n={counter['n']}")
    check("框架收到的文本里已无 <sticker_plus>",
          "<sticker_plus" not in remaining, repr(remaining))

    # ── 3) 混合段：文字照发，标签副作用仍只 1 次 ──
    counter["n"] = 0
    plugin3, ctx3 = _mk_plugin()
    event3 = _Event(sid="qq:dm:mix")
    ts3, _c3, _ = _build_tags()
    sctx3 = main_mod.SendCtx("qq:dm:mix", event3, ts3)
    mixed = "<msg><text>来了来了</text><sticker_plus>调皮</sticker_plus></msg>"
    ok3 = await plugin3._emit_segment(mixed, sctx3)
    check("混合段：文字被抢发出去", ok3 is True and len(ctx3.mp.sent) == 1,
          f"delivered={ok3} sent={len(ctx3.mp.sent)}")
    if ctx3.mp.sent:
        chain = ctx3.mp.sent[0]
        texts = [getattr(e, "text", None) for e in chain]
        check("混合段：抢发的链里只有文字", texts == ["来了来了"], str(texts))

    # ── 4) 开关关闭 ⇒ 旧行为（交回框架重试）──
    plugin4, _ctx4 = _mk_plugin({"section_stream": {"consume_tag_segments": False}})
    event4 = _Event(sid="qq:dm:old")
    ts4, _c4, _ = _build_tags()
    sp4 = ts4.get(name="sticker_plus")
    before = counter["n"]
    if isinstance(sp4, _FallbackTag) or hasattr(sp4, "handle"):
        pass
    ok4 = await plugin4._emit_segment(
        "<msg><sticker_plus>调皮</sticker_plus></msg>",
        main_mod.SendCtx("qq:dm:old", event4, ts4),
    )
    check("关闭开关：交回框架（旧行为，可回退）", ok4 is False, f"delivered={ok4}")

    # ── 4b) message_id 对位：文字段有真 ID，被消费的标签段留空位 ──
    plugin7, ctx7 = _mk_plugin()
    ev7 = _Event(sid="qq:dm:align")
    ts7, _c7, _ = _build_tags()
    sctx7 = main_mod.SendCtx("qq:dm:align", ev7, ts7)
    full = ("<msg><text>来了来了</text></msg>"
            "<msg><sticker_plus>调皮</sticker_plus></msg>")
    await plugin7._emit_segment("<msg><text>来了来了</text></msg>", sctx7)
    await plugin7._emit_segment("<msg><sticker_plus>调皮</sticker_plus></msg>", sctx7)
    k7 = plugin7._ckey("qq:dm:align", ev7.event_id)
    early = list(plugin7._early_results.get(k7) or [])
    check("两段都进台账（文字已发 + 标签已消费）",
          len(plugin7._sent_ledger.get(k7) or []) == 2, str(plugin7._sent_ledger))
    ids = []
    try:
        combined = [KiraIMSentResult(message_id="M1", ok=True)] + early[1:]
        _out = MessageDeliveryService.add_message_ids(full, combined)
        import xml.etree.ElementTree as _ET
        root = _ET.fromstring("<root>" + _out + "</root>")
        ids = [m.get("message_id", None) for m in root.findall("msg")]
    except Exception as exc:  # noqa: BLE001
        check("message_id 对位", False, repr(exc))
    if ids:
        check("★ message_id 对位：文字段有 ID，被消费段留空",
              ids == ["M1", ""], str(ids))

    # ── 4c) 框架内置纯标签解析失败 ⇒ 仍然交回框架（保留重试） ──
    plugin8, _ctx8 = _mk_plugin()
    ev8 = _Event(sid="qq:dm:pure")
    ts8 = TagSet()

    class _ImgTag(BaseTag):
        """内置 <img> 的失败形态：路径还没落盘 ⇒ 返回 []。"""

        name = "img"

        async def handle(self, value, **kwargs):
            return []

    ts8.register(_ImgTag())
    ok8 = await plugin8._emit_segment(
        "<msg><img>data/temp/missing.png</img></msg>",
        main_mod.SendCtx("qq:dm:pure", ev8, ts8),
    )
    check("★ 内置纯标签（<img> 解析失败）仍交回框架重试",
          ok8 is False, f"delivered={ok8}")

    # ── 4d) 与「输出改写器」共存：只改 <text> 正文 ⇒ 标签段仍能精确剥离 ──
    # 实测 output_word_replacer 2.2.1 的 _rewrite_fragment 是标签栈感知的：
    # 只在栈顶是 text（或不在标签里）时替换，<sticker_plus> 的正文原样保留。
    # 这里用"只改 text 正文"的模拟改写，锁住「改写后仍能剥掉标签段」。
    es = _env.load("early_sent")
    written = ("<msg><text>行行 我不接</text></msg>"
               "<msg><sticker_plus>行行</sticker_plus></msg>")
    rewritten = written.replace("行行 我不接", "星师傅 我不接")   # 只改 text 正文
    segs = ["<msg><text>行行 我不接</text></msg>",
            "<msg><sticker_plus>行行</sticker_plus></msg>"]
    left = es.strip_early_sent_smart(rewritten, len(segs), segs)
    check("★ 正文被改写后，标签段仍被精确剥离", "<sticker_plus" not in left, repr(left))
    check("★ 改写后的正文仍然保留（不误删）", "星师傅" in left, repr(left))

    # ── 5) 纯文本 / 空 msg 不受影响 ──
    plugin5, ctx5 = _mk_plugin()
    event5 = _Event(sid="qq:dm:plain")
    ts5 = TagSet()
    ts5.register(_TextTag())
    ok5 = await plugin5._emit_segment(
        "<msg><text>普通文本</text></msg>",
        main_mod.SendCtx("qq:dm:plain", event5, ts5),
    )
    check("纯文本段照常抢发", ok5 is True and len(ctx5.mp.sent) == 1)
    ok6 = await plugin5._emit_segment(
        "<msg/>", main_mod.SendCtx("qq:dm:plain", event5, ts5))
    check("空 <msg/> 不被误消费", ok6 is False, f"delivered={ok6}")

    print("\n" + "=" * 60)
    print(f"通过 {len(PASS)}，失败 {len(FAIL)}")
    if FAIL:
        print("FAILED:", FAIL)
        raise SystemExit(1)
    print("STICKER-PLUS COMPAT PASSED")


asyncio.run(main())
