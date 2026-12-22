"""逐个独立进程运行离线套件，避免共享 Bot 模块状态、回环服务和模拟时钟。"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from time import monotonic


def main():
    here = Path(__file__).resolve().parent
    suites = sorted(here.glob("selftest*.py"))
    failed = []
    env = dict(os.environ, PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    env.pop("PYTHONOPTIMIZE", None)
    for script in suites:
        start = monotonic()
        try:
            result = subprocess.run([sys.executable, str(script)], cwd=here.parent,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
                                    encoding="utf-8", errors="replace", timeout=300)
            if result.returncode:
                print(result.stdout[-4000:])
                failed.append(script.name)
        except subprocess.TimeoutExpired:
            print("超过单套 300 秒限制")
            failed.append(script.name)
        status = "FAIL" if script.name in failed else "PASS"
        print(f"{status}  {script.name}  {monotonic()-start:.1f}s", flush=True)
    print(f"{len(suites) - len(failed)}/{len(suites)} 套通过")
    return int(bool(failed) or not suites)


if __name__ == "__main__":
    sys.exit(main())
