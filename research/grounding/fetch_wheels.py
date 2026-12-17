"""从可达镜像分块下载 PyTorch CUDA wheel（pip 直连超时/0 字节时的替代方案）。

背景：本机 pip 从 download.pytorch.org 下载 2.5GB 的 Windows CUDA wheel 时
``ReadTimeoutError``；SJTU 镜像在并发占满带宽时也会出现 0 字节 wheel。
本脚本用 HTTP Range 多线程分块 + 续传 + sha256 校验，下载完成后本地 pip install。

用法：
  python research/grounding/fetch_wheels.py --out research/grounding/wheels
"""
from __future__ import annotations

import argparse
import hashlib
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from download_model import download_ranged  # noqa: E402

WHEELS = [
    {
        "name": "torch-2.6.0+cu124-cp312-cp312-win_amd64.whl",
        "url": "https://mirror.sjtu.edu.cn/pytorch-wheels/cu124/torch-2.6.0%2Bcu124-cp312-cp312-win_amd64.whl",
        "sha256": "3313061c1fec4c7310cf47944e84513dcd27b6173b72a349bb7ca68d0ee6e9c0",
        "size": 2532302369,
    },
    {
        "name": "torchvision-0.21.0+cu124-cp312-cp312-win_amd64.whl",
        "url": "https://mirror.sjtu.edu.cn/pytorch-wheels/cu124/torchvision-0.21.0%2Bcu124-cp312-cp312-win_amd64.whl",
        "sha256": "ec63c2ee792757492da40590e34b14f2fceda29050558c215f0c1f3b08149c0f",
        "size": None,  # 由 HEAD / 下载结果确定
    },
]


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 22), b""):
            h.update(b)
    return h.hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent / "wheels"))
    ap.add_argument("--conns", type=int, default=8)
    ap.add_argument("--only", default=None, help="只下某个 wheel（torch / torchvision）")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    import urllib.request

    for w in WHEELS:
        if args.only and args.only not in w["name"]:
            continue
        dest = out / w["name"]
        if dest.exists() and w["size"] and dest.stat().st_size == w["size"] and sha256(dest) == w["sha256"]:
            print(f"have {w['name']}", flush=True)
            continue
        size = w["size"]
        if not size:
            req = urllib.request.Request(w["url"], method="HEAD", headers={"User-Agent": "luozi-research/1.0"})
            with urllib.request.urlopen(req, timeout=30) as r:
                size = int(r.headers["Content-Length"])
            w["size"] = size
        print(f"download {w['name']} ({size/1e9:.2f} GB)", flush=True)
        download_ranged(w["url"], dest, size, conns=args.conns, chunk_mb=32)
        actual = sha256(dest)
        ok = actual == w["sha256"]
        print(f"sha256 {'OK' if ok else 'BAD'} {w['name']} ({actual[:16]}...)", flush=True)
        if not ok:
            dest.rename(dest.with_suffix(".bad"))
            return 1
    print("all wheels ready:", out, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
