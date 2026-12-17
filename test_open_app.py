"""Launch an installed app by name without coordinate clicks (real test)."""
from __future__ import annotations

import sys
import time

from executor import WindowsActionExecutor


def main() -> int:
    name = sys.argv[1] if len(sys.argv) > 1 else "MiniMax Code"
    ex = WindowsActionExecutor()
    result = ex.run("open_app", {"name": name})
    print(result, flush=True)
    time.sleep(1.5)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
