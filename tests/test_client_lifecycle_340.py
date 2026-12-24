"""KiraAI 3.5.2 客户端生命周期适配（加速器不再接管 SDK 缓存）。

背景（issue #122）：
  v3.5.2 由框架按模型缓存客户端实例：首次受管调用 initialize()，配置更新时
  reload(model)，删除/禁用/卸载时 terminate() 并释放 SDK。
  旧版加速器 patch `_build_client` 并按 (base_url, api_key, headers) 跨模型共享
  AsyncOpenAI，会和框架生命周期冲突（关闭一个模型可能关掉其他模型的共享 SDK；
  卸载插件会关掉框架仍持有的客户端）。

本测试用真实 OpenAI SDK + 本地假 HTTP 服务（不联网）验证：
  · 插件初始化后不再包装 `_build_client`，也不持有 SDK 缓存；
  · v3.5.2：受管客户端 initialize 后多次 chat / stream 成功；
  · 两个模型共用同一上游：terminate 其中一个，另一个仍可调用；
  · 加速器流式代理在插件停用后变成纯透传（不再走旧引擎）；
  · 旧框架（无 initialize）：客户端仍可按原有方式工作。
"""
import asyncio
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

os.makedirs(os.environ.get("ACCEL_TEST_TMP", "/tmp/itest") + "/data", exist_ok=True)
os.chdir(os.environ.get("ACCEL_TEST_TMP", "/tmp/itest"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _env  # noqa: E402

FW = _env.framework()
if FW is None:
    _env.skip("需要 KiraAI 框架源码（设 KIRA_FW=/path/to/KiraAI）")
sys.path.insert(0, FW)
if _env.gen() != "3":
    _env.skip("3.x 生命周期测试")

from core.agent.message import OpenAIMessage                      # noqa: E402
from core.provider.llm_model import LLMRequest                    # noqa: E402
from core.provider.provider import BaseModelClient, ModelInfo, ModelType  # noqa: E402
from core.provider.openai_compatible import OpenAICompatibleLLMClient  # noqa: E402

main_mod = _env.load("main")
PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"  {'✓' if ok else '✗'} {name}" + (f"  [{detail}]" if detail else ""))


class FakeAPI(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        try:
            body = json.loads(raw or b"{}")
        except Exception:  # noqa: BLE001
            body = {}
        if body.get("stream"):
            chunks = [
                {"id": "1", "object": "chat.completion.chunk", "created": 0, "model": "m",
                 "choices": [{"index": 0, "delta": {"content": "o"}, "finish_reason": None}]},
                {"id": "1", "object": "chat.completion.chunk", "created": 0, "model": "m",
                 "choices": [{"index": 0, "delta": {"content": "k"}, "finish_reason": "stop"}]},
                {"id": "1", "object": "chat.completion.chunk", "created": 0, "model": "m",
                 "choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 2,
                                          "total_tokens": 5}},
            ]
            data = ("".join("data: " + json.dumps(c) + "\n\n" for c in chunks)
                    + "data: [DONE]\n\n").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        payload = {
            "id": "1", "object": "chat.completion", "created": 0, "model": "m",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        }
        data = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def model_info(port, model_id="m"):
    return ModelInfo(
        ModelType.LLM, model_id, "p", "P",
        provider_config={"api_key": "sk-x",
                         "base_url": f"http://127.0.0.1:{port}/v1"},
        model_config={},
    )


def request():
    return LLMRequest(messages=[OpenAIMessage(role="user", content="hi")])


async def calls(client, label):
    errors = []
    for i in range(2):
        try:
            resp = await client.chat(request())
            if getattr(resp, "text_response", "") != "ok":
                errors.append(f"chat#{i} bad body {resp!r}")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"chat#{i} {type(exc).__name__}: {exc}")
    for i in range(2):
        try:
            text = []
            async for chunk in client.chat_stream(request()):
                text.append(getattr(chunk, "delta_text", "") or "")
            if "".join(text) != "ok":
                errors.append(f"stream#{i} bad body {text!r}")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"stream#{i} {type(exc).__name__}: {exc}")
    check(f"{label}：chat×2 + stream×2 全成功", not errors, " / ".join(errors))


async def main():
    print("#" * 70)
    print("# 3.5.2 客户端生命周期（框架管理 SDK；插件不再缓存/关闭）")
    print("#" * 70)
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeAPI)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    lifecycle = hasattr(BaseModelClient, "initialize")
    orig_build = OpenAICompatibleLLMClient._build_client
    plugin = None
    try:
        plugin = main_mod.AcceleratorPlugin(ctx=None, cfg={})
        plugin.patches.uninstall_all()
        plugin._install_stream_engine()
        check("插件不再接管 _build_client",
              OpenAICompatibleLLMClient._build_client is orig_build)
        check("插件不再持有 SDK 缓存",
              not hasattr(plugin, "_client_cache")
              and not hasattr(plugin, "_install_client_cache"))

        if lifecycle:
            print("\n[1] v3.5.2：受管客户端 initialize 后多次调用")
            c1 = OpenAICompatibleLLMClient(model_info(port, "m1"))
            await c1.initialize()
            await calls(c1, "受管客户端")

            print("\n[2] 加速器流式代理 + 受管客户端")
            proxy = plugin._stream_wrap_client(c1)
            try:
                r1 = await proxy.chat(request())
                r2 = await proxy.chat(request())
                ok = (getattr(r1, "text_response", "") == "ok"
                      and getattr(r2, "text_response", "") == "ok")
                detail = f"{getattr(r1, 'text_response', None)!r}/{getattr(r2, 'text_response', None)!r}"
            except Exception as exc:  # noqa: BLE001
                ok = False
                detail = f"{type(exc).__name__}: {exc}"
            check("代理 chat×2 全部成功", ok, detail)

            print("\n[3] 两个模型共用同一上游：terminate 一个不影响另一个")
            c2 = OpenAICompatibleLLMClient(model_info(port, "m2"))
            await c2.initialize()
            await c1.terminate()
            try:
                resp = await c2.chat(request())
                ok = getattr(resp, "text_response", "") == "ok"
                detail = repr(getattr(resp, "text_response", None))
            except Exception as exc:  # noqa: BLE001
                ok = False
                detail = f"{type(exc).__name__}: {exc}"
            check("关闭 m1 后 m2 仍可调用", ok, detail)
            await c2.terminate()

            print("\n[4] 插件停用后旧代理纯透传（不走旧引擎）")
            c3 = OpenAICompatibleLLMClient(model_info(port, "m3"))
            await c3.initialize()
            proxy3 = plugin._stream_wrap_client(c3)

            def _boom(_req):
                raise AssertionError("旧引擎不应被调用")

            proxy3._engine_factory = _boom
            plugin._terminated = True
            try:
                resp = await proxy3.chat(request())
                ok = getattr(resp, "text_response", "") == "ok"
                detail = repr(getattr(resp, "text_response", None))
            except Exception as exc:  # noqa: BLE001
                ok = False
                detail = f"{type(exc).__name__}: {exc}"
            check("停用后代理走原 chat（引擎未调用）", ok, detail)
            plugin._terminated = False
            await c3.terminate()

            print("\n[5] 插件 terminate 不关闭框架客户端")
            c4 = OpenAICompatibleLLMClient(model_info(port, "m4"))
            await c4.initialize()
            await plugin.terminate()
            try:
                resp = await c4.chat(request())
                ok = getattr(resp, "text_response", "") == "ok"
                detail = repr(getattr(resp, "text_response", None))
            except Exception as exc:  # noqa: BLE001
                ok = False
                detail = f"{type(exc).__name__}: {exc}"
            check("terminate 后框架客户端仍可调用", ok, detail)
            await c4.terminate()
        else:
            print("\n[1] 旧框架（无 initialize）：客户端按原有方式工作")
            client = OpenAICompatibleLLMClient(model_info(port))
            await calls(client, "旧框架客户端")

            print("\n[2] 旧框架：代理 chat 正常")
            proxy = plugin._stream_wrap_client(client)
            resp = await proxy.chat(request())
            check("代理 chat 成功", getattr(resp, "text_response", "") == "ok",
                  repr(getattr(resp, "text_response", None)))

            print("\n[3] 插件 terminate 后客户端仍可用")
            await plugin.terminate()
            resp = await client.chat(request())
            check("terminate 后客户端仍可调用",
                  getattr(resp, "text_response", "") == "ok",
                  repr(getattr(resp, "text_response", None)))
    finally:
        try:
            if plugin is not None:
                plugin.patches.uninstall_all()
        except Exception:  # noqa: BLE001
            pass
        server.shutdown()

    print("\n" + "=" * 58)
    print(f"通过 {len(PASS)}  失败 {len(FAIL)}")
    if FAIL:
        print("失败项:")
        for x in FAIL:
            print("   ✗", x)
        sys.exit(1)
    print("🎉 全部通过 —— 客户端生命周期与框架对齐")


asyncio.run(main())
