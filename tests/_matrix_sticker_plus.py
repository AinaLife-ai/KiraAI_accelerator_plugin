"""【手动/工具型】两种修复叠加时的行为矩阵（不在 run_tests.sh 里）

依赖外部两个插件目录，所以不进自动套件：
    PYTHONPATH=... python3 tests/_matrix_sticker_plus.py
可用 SP_OLD_DIR / SP_NEW_DIR 指定。

两种修复叠加时的行为矩阵（acc 侧开关 × 插件侧去重）。

场景（同一条 assistant 回复里只有一个 <sticker_plus>）：

  A. acc 1.1.1（消费 ON） + sticker-plus 1.6.0（无去重） = 1 张  ← 我们单独修好
  B. acc 1.1.1（消费 OFF）+ sticker-plus 1.6.1（有去重） = 1 张  ← 对方单独修好
  C. acc 1.1.1（消费 ON） + sticker-plus 1.6.1（有去重） = 1 张  ← 两边都开（推荐）
  D. 对照：acc 消费 OFF + 1.6.0（无去重）           = 2 张  ← 修复前

用**真插件类**跑（两个目录由环境变量指定，找不到就跳过该组合）。
"""
from __future__ import annotations

import asyncio
import os
import pathlib
import sys
import types

os.makedirs("/tmp/itest_sp_matrix/data", exist_ok=True)
os.chdir("/tmp/itest_sp_matrix")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import _env  # noqa: E402

FW = _env.framework()
if FW is None:
    _env.skip("需要 KiraAI 框架源码（设 KIRA_FW=/path/to/KiraAI）")
sys.path.insert(0, FW)

import core.plugin  # noqa: F401  # noqa: E402
from core.chat.message_utils import KiraIMSentResult                # noqa: E402
from core.tag import TagSet                                          # noqa: E402
from core.chat.message_elements import Text                          # noqa: E402
from core.workflow.src.im.message_delivery import MessageDeliveryService  # noqa: E402

main_mod = _env.load("main")

OLD = os.environ.get("SP_OLD_DIR", "/var/minis/shared/peer_eager/kira-ai-plugin-sticker-plus")
NEW = os.environ.get("SP_NEW_DIR", "/tmp/sppr5/kira-ai-plugin-sticker-plus")

SID = "qq:dm:10001"
PASS, FAIL = [], []

def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"  {'✓' if ok else '✗'} {name}" + (f"  [{detail}]" if detail else ""))


class FakeCtx:
    min_message_delay = 0.0
    max_message_delay = 0.0

    def __init__(self):
        self.sent = []

    async def send_message_chain(self, sid, chain=None, **kwargs):
        self.sent.append(chain)
        return KiraIMSentResult(message_id="S", ok=True)

    async def publish_notice(self, *a, **k):
        return None


def load_plugin_module(directory: str):
    name = "sp_probe_" + str(abs(hash(directory)))
    pkg = types.ModuleType(name)
    pkg.__path__ = [directory]
    sys.modules[name] = pkg
    return __import__(name + ".main", fromlist=["StickerPlusPlugin"])


class Event:
    def __init__(self):
        self.sid = SID
        self.event_id = "evt-matrix"
        self.supported_elements = ["text", "sticker", "img"]
        self.messages = []
        self.session = None
        self._is_stopped = False

    @property
    def is_stopped(self):
        return self._is_stopped

    def stop(self):
        self._is_stopped = True


class _Delivery(MessageDeliveryService):
    seen: list = []

    @staticmethod
    async def parse_xml(xml_data, tag_set):
        _Delivery.seen.append(xml_data)
        return await MessageDeliveryService.parse_xml(xml_data, tag_set)


async def _count(directory: str, consume: bool) -> int:
    """跑一次完整的「抢发解析 → 剥离 → 框架解析」，返回真正发出的表情条数。"""
    mod = load_plugin_module(directory)
    ctx = FakeCtx()
    plugin = mod.StickerPlusPlugin.__new__(mod.StickerPlusPlugin)
    plugin.ctx = ctx
    plugin._closing = False
    plugin._manager = types.SimpleNamespace(
        pick_emoji=_fake_pick, )
    plugin._pending_sends = {}
    plugin._bg_sends = set()

    # 真实的 tag 构建 / 调度 / 发送链路
    event = Event()
    ts = TagSet()

    class _TextTag(__import__("core.tag", fromlist=["BaseTag"]).BaseTag):
        name = "text"

        async def handle(self, value, **kwargs):
            return [Text(value)] if value else []

    ts.register(_TextTag())
    ts.register(plugin._build_sticker_plus_tag(event))

    seg = "<msg><sticker_plus>调皮</sticker_plus></msg>"
    acc = main_mod.AcceleratorPlugin(
        types.SimpleNamespace(
            message_delivery=_Delivery, message_processor=None,
            adapter_mgr=None, provider_mgr=None,
            send_message_chain=ctx.send_message_chain,
        ),
        {"section_stream": {"consume_tag_segments": consume}},
    )
    ok = await acc._emit_segment(seg, main_mod.SendCtx(SID, event, ts))
    left = seg if not ok else "<msg/>"
    # 框架那遍（只有没被剥离掉才会真的再解析一次）
    if ok:
        es = _env.load("early_sent")
        segs = acc._sent_ledger.get(acc._ckey(SID, event.event_id)) or []
        left = es.strip_early_sent_smart(seg, len(segs), segs)
    await _Delivery.parse_xml(left, ts)

    # 等后台任务跑完
    for _ in range(60):
        if not [t for t in plugin._bg_sends if not t.done()]:
            break
        await asyncio.sleep(0.02)
    return len(ctx.sent)


async def _fake_pick(emotion, context):
    from core.chat.message_elements import Sticker
    import types as _t
    return _t.SimpleNamespace(id=1, description="测试"), "/tmp/x.png"


async def _patched_count(directory: str, consume: bool) -> int:
    """把 image_to_base64 换掉，避免真去读图。"""
    mod = load_plugin_module(directory)
    mod.image_to_base64 = _fake_b64
    return await _count(directory, consume)


async def _fake_b64(path):
    return "AAAA"


async def main():
    if not (os.path.isdir(OLD) and os.path.isdir(NEW)):
        _env.skip(f"需要两个插件目录：{OLD} / {NEW}")

    try:
        a = await _count_variant(OLD, True)
        b = await _count_variant(NEW, False)
        c = await _count_variant(NEW, True)
        d = await _count_variant(OLD, False)
    except Exception as exc:  # noqa: BLE001
        check("矩阵可执行", False, repr(exc))
    else:
        check("A. acc 消费 ON + 插件 1.6.0（无去重） ⇒ 1 张", a == 1, f"{a}")
        check("B. acc 消费 OFF + 插件 1.6.1（有去重） ⇒ 1 张", b == 1, f"{b}")
        check("C. 两边都开 ⇒ 1 张（推荐配置）", c == 1, f"{c}")
        check("D. 对照：两边都关 ⇒ 2 张（修复前的 bug）", d == 2, f"{d}")

    print("\n" + ("ALL OK" if not FAIL else f"FAILED: {FAIL}"))
    raise SystemExit(0 if not FAIL else 1)


async def _count_variant(directory: str, consume: bool) -> int:
    mod = load_plugin_module(directory)
    if hasattr(mod, "image_to_base64"):
        mod.image_to_base64 = _fake_b64
    return await _count(directory, consume)


asyncio.run(main())
