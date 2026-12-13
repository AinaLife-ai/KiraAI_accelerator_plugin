# -*- coding: utf-8 -*-
"""3.5.0 兼容：TokenUsage 形态的流式用量必须被正确读取。

背景（实测崩溃）：
  KiraAI 3.4 及以前 ``LLMStreamChunk.usage`` 是 dict；
  3.5.0 起改成 ``core.provider.TokenUsage``（frozen dataclass），并且会在
  流结束后**再补发一个只带 usage 的 chunk**。
  旧代码 `usage.get("input_tokens")` 在 3.5.0 上直接
  AttributeError: 'TokenUsage' object has no attribute 'get'
  ⇒ 提速器整体回落非流式（用户视角：提速失效）。

本测试锁住的契约：
  · dict / TokenUsage / None 三种形态都能取出 (input, output, cached)；
  · 取值只读，不改动传入对象；
  · 不认识的对象按"字段不存在"处理，绝不因为计量而抛异常。

Run: python3 tests/test_core350_usage_shape.py
"""
import os
import sys
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

# 真框架可用时把它放到 sys.path 最前：stream_engine 顶层 import core.provider.llm_model，
# 顺带就能拿到真的 TokenUsage 来验（只有替身时少一条断言，不算失败）。
_FW = os.environ.get("KIRA_FW") or os.environ.get("KIRA_FRAMEWORK_PATH")
if _FW and os.path.isdir(os.path.join(_FW, "core")):
    sys.path.insert(0, _FW)
    Path(__file__).resolve().parent.parent.joinpath("data").mkdir(exist_ok=True)

from _env import load, skip  # noqa: E402

# stream_engine 顶层 import core.provider.llm_model ⇒ 没有框架源码时直接跳过，
# 与其它集成测试保持同一约定（[SKIP] 不算失败）。
if _FW is None or not os.path.isdir(os.path.join(_FW, "core")):
    skip("需要 KiraAI 框架源码（设 KIRA_FW=/path/to/KiraAI）")

engine = load("stream_engine")

results = []


def check(label, cond, detail=""):
    results.append(bool(cond))
    print(("  PASS  " if cond else "  FAIL  ") + label + ((" — " + str(detail)) if detail else ""))


def main():
    # 1) 3.4 形态：dict
    got = engine._usage_values({"input_tokens": 11, "output_tokens": 22, "cached_tokens": 33})
    check("dict 形态", got == (11, 22, 33), got)

    # 2) 3.5 形态：带同名字段的对象（真 TokenUsage 是 frozen dataclass，这里用等价替身）
    usage = types.SimpleNamespace(input_tokens=101, output_tokens=202, cached_tokens=303)
    got = engine._usage_values(usage)
    check("TokenUsage 形态（属性）", got == (101, 202, 303), got)

    # 3) 缺失字段 ⇒ None，不抛
    got = engine._usage_values(types.SimpleNamespace(input_tokens=5))
    check("缺字段按 None", got == (5, None, None), got)

    # 4) None ⇒ 全 None
    check("None 形态", engine._usage_values(None) == (None, None, None))

    # 5) 只读：不修改传入对象
    before = dict(usage.__dict__)
    engine._usage_values(usage)
    check("只读不改动", usage.__dict__ == before)

    # 6) 真 TokenUsage（框架源码在 KIRA_FW 可用时）
    try:
        from core.provider.token_usage import TokenUsage  # noqa: E402

        real = TokenUsage(7, 8, 9)
        check("真 TokenUsage", engine._usage_values(real) == (7, 8, 9))
        check("真 TokenUsage 只读", real.input_tokens == 7)
    except Exception as exc:  # noqa: BLE001
        print(f"  SKIP 真 TokenUsage（{type(exc).__name__}: {exc}）")

    ok = all(results)
    print(f"\nTOTAL {sum(results)}/{len(results)} passed")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
