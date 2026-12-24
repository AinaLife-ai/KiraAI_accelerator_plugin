"""v1.2.0 / KiraAI v3.5.2：SDK 缓存已移除，代理缓存按客户端实例身份复用。

issue #122 验收：
  · 插件不再 patch `_build_client`，不再持有/关闭 SDK；
  · 旧配置 `reuse_http_client: true` 被忽略（不恢复旧补丁）；
  · 流式代理缓存只在**同一个客户端实例**上复用；删除重建后的新实例
    （即使 ModelInfo 相等）必须拿到新代理，不能继续用已 terminate 的旧实例；
  · 框架 reload(model) 更新原实例配置后，代理看到的仍是新配置。
"""
import os
import sys
from pathlib import Path

os.makedirs(os.environ.get("ACCEL_TEST_TMP", "/tmp/itest") + "/data", exist_ok=True)
os.chdir(os.environ.get("ACCEL_TEST_TMP", "/tmp/itest"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _env  # noqa: E402

FW = _env.framework()
if FW is None:
    _env.skip("需要 KiraAI 框架源码（设 KIRA_FW=/path/to/KiraAI）")
sys.path.insert(0, FW)

from core.provider.provider import ModelInfo, ModelType  # noqa: E402
(OpenAICompatibleLLMClient,) = _env.resolve("OpenAICompatibleLLMClient")

main_mod = _env.load("main")
PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"  {'✓' if ok else '✗'} {name}" + (f"  [{detail}]" if detail else ""))


def info(model_id="m", base_url="http://127.0.0.1:9/v1", key="sk-x"):
    return ModelInfo(
        ModelType.LLM, model_id, "p", "P",
        provider_config={"base_url": base_url, "api_key": key},
        model_config={},
    )


def make_plugin():
    plugin = main_mod.AcceleratorPlugin(ctx=None, cfg={
        "section_takeover": {"reuse_http_client": True},
        "section_stream": {"force_stream": True, "early_send": False},
    })
    plugin.patches.uninstall_all()
    return plugin


def test_no_sdk_cache():
    print("\n1) 源码与运行态都不再有 SDK 缓存")
    src = (Path(__file__).resolve().parent.parent / "main.py").read_text(encoding="utf-8")
    check("源码无 _ReusableHTTPClient", "_ReusableHTTPClient" not in src)
    check("源码无 _install_client_cache", "def _install_client_cache" not in src)
    check("源码无 _close_client_cache", "def _close_client_cache" not in src)

    orig_build = OpenAICompatibleLLMClient._build_client
    plugin = make_plugin()
    plugin._install_stream_engine()
    check("配置 reuse_http_client=true 也不再接管 _build_client",
          OpenAICompatibleLLMClient._build_client is orig_build)
    check("插件实例没有 SDK 缓存字典", not hasattr(plugin, "_client_cache"))
    plugin.patches.uninstall_all()


def test_proxy_cache_identity():
    print("\n2) 代理缓存按客户端实例身份复用")
    plugin = make_plugin()
    plugin._install_stream_engine()
    try:
        c1 = OpenAICompatibleLLMClient(info("m1"))
        p1 = plugin._stream_wrap_client(c1)
        p1_again = plugin._stream_wrap_client(c1)
        check("同一客户端实例复用同一代理", p1 is p1_again)
        check("代理包的是原客户端", getattr(p1, "_wrapped", None) is c1)

        c2 = OpenAICompatibleLLMClient(info("m1"))  # 相同配置 / 相同 ModelInfo
        p2 = plugin._stream_wrap_client(c2)
        managed = hasattr(c1, "_lifecycle_lock")
        if managed:
            check("v3.5.2 受管客户端：新实例不复用旧代理（防已 terminate 的旧实例）",
                  p2 is not p1 and getattr(p2, "_wrapped", None) is c2)
            check("旧代理仍指向旧客户端", getattr(p1, "_wrapped", None) is c1)
        else:
            check("旧框架：相同 ModelInfo 仍复用旧代理",
                  p2 is p1 and getattr(p1, "_wrapped", None) is c1)
            print("  -    旧框架每次 get_model_client 新建实例，按 ModelInfo 相等复用代理")

        # 删除重建：ModelInfo 相等，但实例不同
        check("两个客户端的 ModelInfo 相等（测试前提）", c1.model == c2.model)
    finally:
        plugin.patches.uninstall_all()


def test_reload_same_instance():
    print("\n3) 框架 reload(model) 后代理看到新配置")
    plugin = make_plugin()
    plugin._install_stream_engine()
    try:
        client = OpenAICompatibleLLMClient(info("m1", base_url="http://old/v1", key="old"))
        proxy = plugin._stream_wrap_client(client)
        new_info = info("m1", base_url="http://new/v1", key="new")
        changed = client.reload(new_info) if hasattr(client, "reload") else None
        if changed is None:
            # 旧框架没有 reload；直接改 model 验证透传
            client.model = new_info
            print("  -    旧框架无 reload()，直接替换 model 验证透传")
        check("代理 .model 透传新 base_url",
              proxy.model.provider_config.get("base_url") == "http://new/v1",
              proxy.model.provider_config)
        check("代理 .model 透传新 api_key",
              proxy.model.provider_config.get("api_key") == "new")
        if changed is not None:
            check("配置变化触发框架 reload 返回 True", changed is True, changed)
    finally:
        plugin.patches.uninstall_all()


def main():
    test_no_sdk_cache()
    test_proxy_cache_identity()
    test_reload_same_instance()
    print("\n" + "=" * 58)
    print(f"通过 {len(PASS)}  失败 {len(FAIL)}")
    if FAIL:
        print("失败项:")
        for x in FAIL:
            print("   ✗", x)
        sys.exit(1)
    print("🎉 全部通过 —— SDK 生命周期交回框架，代理缓存按实例隔离")


main()
