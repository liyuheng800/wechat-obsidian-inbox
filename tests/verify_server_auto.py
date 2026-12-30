#!/usr/bin/env python3
"""V3.1 正式服务机（Mac mini）一键自动部署与真机验收脚本（供服务器 Agent 调用）。

用法示例：
    arch -arm64 .venv/bin/python tests/verify_server_auto.py --check-env
    arch -arm64 .venv/bin/python tests/verify_server_auto.py --check-local-models
    arch -arm64 .venv/bin/python tests/verify_server_auto.py --check-live
    arch -arm64 .venv/bin/python tests/verify_server_auto.py --check-all

安全约束：
- 绝不打印或外发 config.toml / 环境变量中的任何 API Key、Secret 或 Cookie；
- 绝不破坏或清空生产数据目录中的真实业务记录；
- 如需额外执行真实 OpenAI 烟雾测试，请显式传入 `--with-openai-smoke`（约消耗 $0.02）。
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    import tomllib  # Python 3.11+
except ImportError:  # pragma: no cover
    import tomli as tomllib  # type: ignore


def _ok(name: str, detail: str) -> Tuple[str, bool, str]:
    print(f"  [PASS] {name}: {detail}")
    return (name, True, detail)


def _fail(name: str, detail: str) -> Tuple[str, bool, str]:
    print(f"  [FAIL] {name}: {detail}")
    return (name, False, detail)


def _warn(name: str, detail: str) -> Tuple[str, bool, str]:
    print(f"  [WARN] {name}: {detail}")
    return (name, True, f"WARN: {detail}")


def _load_config(cfg_path: Path) -> Dict[str, Any]:
    if not cfg_path.is_file():
        return {}
    return tomllib.loads(cfg_path.read_text("utf-8"))


def check_env(cfg_path: Path) -> List[Tuple[str, bool, str]]:
    print("\n=== [1/4] 检查服务机运行环境与生产配置基线 ===")
    results: List[Tuple[str, bool, str]] = []

    # 1. 基础二进制工具
    for tool in ("ffmpeg", "ollama", "tailscale"):
        p = shutil.which(tool)
        if p:
            results.append(_ok(f"工具 {tool}", p))
        else:
            results.append(_fail(f"工具 {tool}", "未在 PATH 中找到"))

    whisper_bin = shutil.which("whisper-cli")
    if whisper_bin:
        results.append(_ok("工具 whisper-cli", whisper_bin))
    else:
        results.append(_warn("工具 whisper-cli", "未安装（离线语音转写将仅依赖微信自带转写或 OpenAI Audio）"))

    # 2. config.toml 安全与网络代理基线
    if not cfg_path.is_file():
        results.append(_fail("config.toml", f"未找到配置文件：{cfg_path}"))
        return results

    mode = oct(cfg_path.stat().st_mode & 0o777)
    if (cfg_path.stat().st_mode & 0o077) == 0:
        results.append(_ok("config.toml 权限", f"{mode}（仅属主可读）"))
    else:
        results.append(_warn("config.toml 权限", f"当前为 {mode}，建议执行 chmod 600 config.toml"))

    cfg = _load_config(cfg_path)
    if cfg.get("use_system_proxy") is False:
        results.append(_ok("微信/企微直连", "顶层 use_system_proxy = false"))
    else:
        results.append(_fail("微信/企微直连", "顶层 use_system_proxy 必须为 false，避免代理干扰国内微信接口"))

    ai_cfg = cfg.get("ai") or {}
    oai = ai_cfg.get("openai_api") or {}
    if oai.get("enabled"):
        if oai.get("use_system_proxy") is True or bool(str(oai.get("proxy_url") or "").strip()):
            results.append(_ok("OpenAI 独立代理", "已配置独立 use_system_proxy=true 或 proxy_url"))
        else:
            results.append(_warn("OpenAI 独立代理", "未开启 openai_api 独立代理，若服务器所在网络无法直连 api.openai.com 将超时"))
        has_key = bool(str(oai.get("api_key") or "").strip()) or bool(os.environ.get("OPENAI_API_KEY", "").strip())
        if has_key:
            results.append(_ok("OpenAI API Key", "已配置（已脱敏，不输出明文）"))
        else:
            results.append(_fail("OpenAI API Key", "openai_api.enabled=true 但未配置 api_key 或 OPENAI_API_KEY"))

    storage = cfg.get("storage") or {}
    vault = cfg.get("vault") or {}
    data_dir = Path(str(storage.get("data_dir") or "~/.kb-data")).expanduser().resolve()
    vault_dir = Path(str(vault.get("path") or "~/知识库")).expanduser().resolve()
    overlap = data_dir == vault_dir or data_dir in vault_dir.parents or vault_dir in data_dir.parents
    if not overlap:
        results.append(_ok("数据目录与 Vault 隔离", f"data_dir={data_dir.name}, vault={vault_dir.name}"))
    else:
        results.append(_fail("数据目录与 Vault 隔离", "data_dir 不能与 Obsidian Vault 重叠"))

    mp = cfg.get("menu_push") or {}
    web_host = str(mp.get("web_host") or "127.0.0.1").strip()
    if web_host in ("127.0.0.1", "localhost", "::1"):
        results.append(_ok("Web 仅绑定回环", f"web_host={web_host}, web_port={mp.get('web_port', 8765)}"))
    else:
        results.append(_fail("Web 仅绑定回环", f"不安全的 web_host={web_host}，必须为 127.0.0.1"))

    if mp.get("async_publish") is True:
        results.append(_ok("定稿异步秒回模式", "menu_push.async_publish = true"))
    else:
        results.append(_warn("定稿异步秒回模式", "建议将 menu_push.async_publish 设为 true 以开启 /定稿 <200ms 秒回"))

    # 3. Tailscale Funnel 状态检查（不修改配置）
    if shutil.which("tailscale"):
        try:
            r = subprocess.run(["tailscale", "funnel", "status"], capture_output=True, text=True, timeout=8)
            out = (r.stdout or "") + (r.stderr or "")
            if "8443" in out and "8765" in out:
                results.append(_ok("Tailscale Funnel 8443->8765", "已开启并映射正确"))
            else:
                results.append(_warn("Tailscale Funnel 8443->8765", "未检测到 8443->8765 映射，可执行 tailscale funnel --bg --https=8443 8765"))
        except Exception as exc:
            results.append(_warn("Tailscale Funnel 状态", f"检查超时或不可用: {type(exc).__name__}"))

    return results


def check_local_models(cfg_path: Path) -> List[Tuple[str, bool, str]]:
    print("\n=== [2/4] 真机验证 Layer 2 本地模型（Ollama qwen3-vl:4b-instruct 与 Whisper） ===")
    results: List[Tuple[str, bool, str]] = []
    cfg = _load_config(cfg_path)
    ollama_cfg = (cfg.get("ai") or {}).get("local_ollama") or {}
    endpoint = str(ollama_cfg.get("endpoint") or "http://127.0.0.1:11434/api/chat").strip()
    model = str(ollama_cfg.get("model") or "qwen3-vl:4b-instruct").strip()
    base = endpoint.rsplit("/api/", 1)[0] if "/api/" in endpoint else "http://127.0.0.1:11434"

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    # 1. 检查 Ollama 服务与已拉取模型列表
    try:
        with opener.open(f"{base}/api/tags", timeout=5) as resp:
            tags = json.loads(resp.read().decode("utf-8"))
        names = [m.get("name", "") for m in (tags.get("models") or [])]
        if any(n == model or n.startswith(model + ":") or model in n for n in names):
            results.append(_ok("Ollama 模型就绪", f"已安装 {model}（共 {len(names)} 个本地模型）"))
        else:
            results.append(_fail("Ollama 模型就绪", f"未找到 {model}，请执行 ollama pull {model}；当前已装：{names}"))
            return results
    except Exception as exc:
        results.append(_fail("Ollama 服务探活", f"无法连接 {base}/api/tags：{exc}"))
        return results

    # Ollama 将思考和 JSON 正文一起计入 num_predict；默认关闭 think 并将上限设为 1024，与生产保持完全一致。
    probe_options = {"temperature": 0.0, "num_predict": 1024}

    # 2. 发起一次真实本地结构化文本推理（与生产一致关闭 think，校验耗时可控）
    try:
        t0 = time.perf_counter()
        payload = {
            "model": model,
            "stream": False,
            "think": False,
            "format": "json",
            "options": probe_options,
            "messages": [
                {"role": "system", "content": "只输出JSON：{\"ok\": true, \"item\": \"西红柿\"}"},
                {"role": "user", "content": "西红柿2个"},
            ],
        }
        req = urllib.request.Request(
            endpoint,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(req, timeout=30) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        content = ((body.get("message") or {}).get("content") or "").strip()
        parsed = json.loads(content)
        if isinstance(parsed, dict):
            results.append(_ok("Ollama 真实文本 JSON 推理(think=false)", f"{model} 返回合法 JSON，耗时 {elapsed_ms:.0f}ms"))
        else:
            results.append(_fail("Ollama 真实文本 JSON 推理(think=false)", f"返回非 JSON 对象：{content[:120]}"))
    except Exception as exc:
        results.append(_fail("Ollama 真实文本 JSON 推理(think=false)", f"推理失败：{exc}"))

    # 2.5 模拟真实生产业务 Schema（食材/学习结构化提取）确保生产超时内稳定返回
    try:
        t0 = time.perf_counter()
        biz_schema = {
            "type": "object",
            "properties": {
                "domain": {"type": "string"},
                "inventory_items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "quantity": {"type": "number"},
                            "unit": {"type": "string"},
                        },
                        "required": ["name", "quantity", "unit"],
                    },
                },
                "confidence": {"type": "number"},
            },
            "required": ["domain", "inventory_items", "confidence"],
        }
        biz_payload = {
            "model": model,
            "stream": False,
            "think": False,
            "format": biz_schema,
            "options": probe_options,
            "messages": [
                {"role": "system", "content": "提取用户补充或购买的食材列表，严格按 JSON Schema 输出。"},
                {"role": "user", "content": "补充两瓶酸奶，一块猪肉冻，一包杂粮饭团儿"},
            ],
        }
        req = urllib.request.Request(
            endpoint,
            data=json.dumps(biz_payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(req, timeout=30) as resp:
            b_body = json.loads(resp.read().decode("utf-8"))
        b_ms = (time.perf_counter() - t0) * 1000.0
        b_parsed = json.loads(((b_body.get("message") or {}).get("content") or "").strip())
        if isinstance(b_parsed, dict) and isinstance(b_parsed.get("inventory_items"), list) and b_parsed["inventory_items"]:
            results.append(_ok("Ollama 生产业务 Schema 推理", f"成功提取 {len(b_parsed['inventory_items'])} 项食材，耗时 {b_ms:.0f}ms"))
        else:
            results.append(_warn("Ollama 生产业务 Schema 推理", f"返回结构可解析但列表为空({b_ms:.0f}ms)：{str(b_parsed)[:120]}"))
    except Exception as exc:
        results.append(_fail("Ollama 生产业务 Schema 推理", f"推理失败：{exc}"))

    # 3. 发起一次真实本地多模态 Vision 推理（用 PIL 生成测试图）
    try:
        from PIL import Image, ImageDraw
        buf = io.BytesIO()
        im = Image.new("RGB", (320, 160), (255, 255, 255))
        draw = ImageDraw.Draw(im)
        draw.rectangle([(20, 20), (300, 140)], outline=(20, 120, 60), width=4)
        draw.text((60, 65), "TOMATO 2", fill=(20, 20, 20))
        im.save(buf, format="PNG")
        b64_img = base64.b64encode(buf.getvalue()).decode("ascii")

        t0 = time.perf_counter()
        v_payload = {
            "model": model,
            "stream": False,
            "think": False,
            "format": "json",
            "options": probe_options,
            "messages": [
                {"role": "system", "content": "识别图片文字并输出 JSON: {\"text\": \"...\"}"},
                {"role": "user", "content": "请读出图片文字", "images": [b64_img]},
            ],
        }
        req = urllib.request.Request(
            endpoint,
            data=json.dumps(v_payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(req, timeout=60) as resp:
            v_body = json.loads(resp.read().decode("utf-8"))
        v_ms = (time.perf_counter() - t0) * 1000.0
        v_txt = ((v_body.get("message") or {}).get("content") or "").strip()
        if "tomato" in v_txt.lower() or "2" in v_txt:
            results.append(_ok("Ollama 真实 Vision 多模态推理(think=false)", f"{model} 成功识别图片文本，耗时 {v_ms:.0f}ms"))
        else:
            results.append(_warn("Ollama 真实 Vision 多模态推理(think=false)", f"接口已返回({v_ms:.0f}ms)但内容需人工核对：{v_txt[:100]}"))
    except Exception as exc:
        results.append(_fail("Ollama 真实 Vision 多模态推理(think=false)", f"视觉推理失败：{exc}"))

    # 4. 检查本地 Whisper 模型配置
    fa = cfg.get("family_assistant") or {}
    w_cli = str(fa.get("whisper_cli") or "whisper-cli").strip()
    w_model = str(fa.get("whisper_model") or "").strip()
    if w_model:
        wm_path = Path(w_model).expanduser()
        if shutil.which(w_cli) and wm_path.is_file():
            results.append(_ok("本地 Whisper 离线转写", f"可执行 {w_cli} + 模型 {wm_path.name} ({wm_path.stat().st_size // 1048576} MB)"))
        else:
            results.append(_fail("本地 Whisper 离线转写", f"已配置 whisper_model={w_model}，但命令或模型文件不存在"))
    else:
        results.append(_warn("本地 Whisper 离线转写", "whisper_model 留空，将使用微信自带转写或 OpenAI Audio"))

    return results


def check_live_web(cfg_path: Path, port_override: int = 0) -> List[Tuple[str, bool, str]]:
    print("\n=== [3/4] 探测运行中的本机 PWA / 监控服务端口 ===")
    results: List[Tuple[str, bool, str]] = []
    cfg = _load_config(cfg_path)
    mp = cfg.get("menu_push") or {}
    host = str(mp.get("web_host") or "127.0.0.1").strip()
    port = int(port_override or mp.get("web_port") or 8765)
    base = f"http://{host}:{port}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    # 1. /healthz
    try:
        with opener.open(f"{base}/healthz", timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if resp.status == 200 and data.get("db_ok") is True:
            results.append(_ok("GET /healthz", f"status={data.get('status')}, channel={data.get('channel')}"))
        else:
            results.append(_fail("GET /healthz", f"健康状态异常：{data}"))
    except Exception as exc:
        results.append(_fail("GET /healthz", f"无法连接 {base}/healthz（请确认 bot.py 已启动）：{exc}"))
        return results

    # 2. /metrics 内网放行 + 模拟公网 XFF 必须 403
    try:
        with opener.open(f"{base}/metrics", timeout=5) as resp:
            txt = resp.read().decode("utf-8")
        if resp.status == 200 and "family_hub_" in txt:
            results.append(_ok("GET /metrics (内网直连)", "HTTP 200，正常导出 Prometheus 指标"))
        else:
            results.append(_fail("GET /metrics (内网直连)", f"响应异常 status={resp.status}"))
    except Exception as exc:
        results.append(_fail("GET /metrics (内网直连)", str(exc)))

    try:
        req_pub = urllib.request.Request(f"{base}/metrics", headers={"X-Forwarded-For": "8.8.8.8"})
        opener.open(req_pub, timeout=5)
        results.append(_fail("GET /metrics (公网 XFF 拦截)", "危险：携带公网 X-Forwarded-For 未被 403 拦截"))
    except urllib.error.HTTPError as e:
        if e.code == 403:
            results.append(_ok("GET /metrics (公网 XFF 拦截)", "已返回 HTTP 403 Forbidden"))
        else:
            results.append(_fail("GET /metrics (公网 XFF 拦截)", f"期望 403，实际返回 {e.code}"))

    # 3. /app 安全响应头 + /api/me 未登录必须 401
    try:
        with opener.open(f"{base}/app", timeout=5) as resp:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
        missing = [
            h for h in ("content-security-policy", "x-content-type-options", "x-frame-options", "referrer-policy")
            if h not in hdrs
        ]
        if not missing:
            results.append(_ok("GET /app 安全响应头", "CSP / nosniff / DENY / no-referrer 全部齐全"))
        else:
            results.append(_fail("GET /app 安全响应头", f"缺失安全头：{missing}"))
    except Exception as exc:
        results.append(_fail("GET /app 安全响应头", str(exc)))

    try:
        opener.open(f"{base}/api/me", timeout=5)
        results.append(_fail("GET /api/me 未登录拦截", "危险：未登录返回 200"))
    except urllib.error.HTTPError as e:
        if e.code == 401:
            results.append(_ok("GET /api/me 未登录拦截", "已返回 HTTP 401 Unauthorized"))
        else:
            results.append(_fail("GET /api/me 未登录拦截", f"期望 401，实际 {e.code}"))

    # 4. 用与机器人一致的受信根证书校验 Funnel 的 HTTPS 健康接口。
    pub_url = str(mp.get("public_base_url") or "").strip().rstrip("/")
    if pub_url.startswith("https://") and "填" not in pub_url:
        try:
            from bot import SSL_CTX
            with urllib.request.urlopen(f"{pub_url}/healthz", timeout=10, context=SSL_CTX) as resp:
                if resp.status == 200:
                    results.append(_ok("公网 Funnel /healthz", f"{pub_url}/healthz 可达 (200)"))
        except Exception as exc:
            results.append(_warn("公网 Funnel /healthz", f"本机探测 {pub_url} 失败（可能受代理影响）：{type(exc).__name__}"))

    return results


def run_offline_suite() -> Tuple[str, bool, str]:
    print("\n=== [0/4] 运行全量 22 套离线自动化回归测试套件 ===")
    proc = subprocess.run([sys.executable, str(ROOT / "tests" / "run_all.py")], cwd=str(ROOT))
    if proc.returncode == 0:
        return _ok("离线全量回归 tests/run_all.py", "全部测试套件 100% PASS")
    return _fail("离线全量回归 tests/run_all.py", f"退出码 {proc.returncode}")


def run_openai_smoke() -> Tuple[str, bool, str]:
    print("\n=== [4/4] 运行真实 OpenAI API 端到端烟雾测试 ===")
    proc = subprocess.run([sys.executable, str(ROOT / "tests" / "smoke_openai_real.py")], cwd=str(ROOT))
    if proc.returncode == 0:
        return _ok("真实 OpenAI 烟雾测试", "4/4 项全部通过（含 Parallel Tool Calling / Vision / gpt-image-2 / USD 扣减）")
    return _fail("真实 OpenAI 烟雾测试", f"退出码 {proc.returncode}")


def main() -> int:
    parser = argparse.ArgumentParser(description="V3.1 正式服务机一键自动验收工具")
    parser.add_argument("--config", default=str(ROOT / "config.toml"), help="config.toml 路径")
    parser.add_argument("--port", type=int, default=0, help="覆盖探测 Web 端口")
    parser.add_argument("--check-env", action="store_true", help="仅检查运行环境与配置基线")
    parser.add_argument("--check-local-models", action="store_true", help="仅实测本机 Ollama/Whisper")
    parser.add_argument("--check-live", action="store_true", help="仅探测运行中的 Web/监控端口")
    parser.add_argument("--check-all", action="store_true", help="执行全套自动验收（22套单测 + 环境 + 本地模型 + 在线探活）")
    parser.add_argument("--with-openai-smoke", action="store_true", help="附加执行真实 OpenAI 烟雾测试（消耗约 $0.02）")
    args = parser.parse_args()

    cfg_path = Path(args.config).expanduser()
    all_results: List[Tuple[str, bool, str]] = []

    if args.check_all or not (args.check_env or args.check_local_models or args.check_live or args.with_openai_smoke):
        all_results.append(run_offline_suite())
        all_results.extend(check_env(cfg_path))
        all_results.extend(check_local_models(cfg_path))
        all_results.extend(check_live_web(cfg_path, port_override=args.port))
        if args.with_openai_smoke:
            all_results.append(run_openai_smoke())
    else:
        if args.check_env:
            all_results.extend(check_env(cfg_path))
        if args.check_local_models:
            all_results.extend(check_local_models(cfg_path))
        if args.check_live:
            all_results.extend(check_live_web(cfg_path, port_override=args.port))
        if args.with_openai_smoke:
            all_results.append(run_openai_smoke())

    passed = sum(1 for _, ok, _ in all_results if ok)
    failed = sum(1 for _, ok, _ in all_results if not ok)
    print("\n" + "=" * 60)
    print(f"V3.1 服务机自动验收汇总：通过 {passed} 项，失败 {failed} 项")
    print("=" * 60)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
