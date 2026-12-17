"""通过 hf-mirror 并行分块下载 HF 模型（无 huggingface_hub 依赖的备用下载器）。

用法（在 luozi 根目录）：
  python research/grounding/download_model.py --repo Qwen/Qwen3-VL-2B-Instruct \
      --out research/grounding/models/Qwen3-VL-2B-Instruct --conns 6

为什么需要它：本机直连 huggingface.co 超时；hf-mirror.com 可用但单连接约
2.5-5 MB/s，多连接可到 ~5.4 MB/s（实测见 docs/GROUNDING_MODELS.md）。
脚本会：1) 读 API 列出全部文件；2) 小文件直接下载；3) 大权重用 HTTP Range
多线程分块下载 + 失败重试；4) 校验文件大小与 LFS sha256（若 API 提供）。
"""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

UA = {"User-Agent": "luozi-research/1.0"}


def http_json(url: str, timeout: float = 30.0):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def download_file(url: str, dest: Path, size: int | None = None, retries: int = 12) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    for attempt in range(1, retries + 1):
        try:
            have = tmp.stat().st_size if tmp.exists() else 0
            if size is not None and have == size:
                os.replace(tmp, dest)
                return
            headers = dict(UA)
            if have:
                headers["Range"] = f"bytes={have}-"
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=60) as r:
                mode = "ab" if have and r.status == 206 else "wb"
                if mode == "wb":
                    have = 0
                with open(tmp, mode) as f:
                    while True:
                        chunk = r.read(1 << 20)
                        if not chunk:
                            break
                        f.write(chunk)
                        have += len(chunk)
            if size is None or tmp.stat().st_size == size:
                os.replace(tmp, dest)
                return
            raise IOError(f"size mismatch: got {tmp.stat().st_size}, expected {size}")
        except Exception as exc:  # noqa: BLE001
            print(f"  retry {attempt}/{retries} {dest.name}: {exc}", flush=True)
            time.sleep(min(2 * attempt, 12))
    raise RuntimeError(f"failed to download {url}")


def download_ranged(url: str, dest: Path, size: int, conns: int, chunk_mb: int = 32,
                    retries: int = 12) -> None:
    """把大文件切成 chunk，多线程 Range 下载，每个 chunk 独立重试/续传。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    chunk = chunk_mb * 1024 * 1024
    parts_dir = dest.with_suffix(dest.suffix + ".parts")
    parts_dir.mkdir(exist_ok=True)
    ranges: list[tuple[int, int, Path]] = []
    for i, start in enumerate(range(0, size, chunk)):
        end = min(start + chunk, size) - 1
        ranges.append((start, end, parts_dir / f"{i:04d}.part"))
    todo = [r for r in ranges if not (r[2].exists() and r[2].stat().st_size == r[1] - r[0] + 1)]
    total = size
    done = total - sum(r[1] - r[0] + 1 for r in todo)
    lock = threading.Lock()
    t0 = time.time()
    last = [t0]

    def fetch(rng):
        nonlocal done
        start, end, path = rng
        want = end - start + 1
        for attempt in range(1, retries + 1):
            have = path.stat().st_size if path.exists() else 0
            if have == want:
                return
            try:
                req = urllib.request.Request(
                    url, headers={**UA, "Range": f"bytes={start + have}-{end}"})
                with urllib.request.urlopen(req, timeout=90) as r:
                    if r.status not in (200, 206):
                        raise IOError(f"HTTP {r.status}")
                    with open(path, "ab" if have else "wb") as f:
                        while True:
                            b = r.read(1 << 20)
                            if not b:
                                break
                            f.write(b)
                            with lock:
                                done += len(b)
                                now = time.time()
                                if now - last[0] >= 10:
                                    last[0] = now
                                    sp = done / 1e6 / (now - t0)
                                    print(f"  {dest.name}: {done/1e9:.2f}/{total/1e9:.2f} GB "
                                          f"({done/1e6:.0f} MB, {sp:.2f} MB/s)", flush=True)
                if path.stat().st_size == want:
                    return
                raise IOError(f"short read {path.stat().st_size}/{want}")
            except Exception as exc:  # noqa: BLE001
                print(f"  retry chunk {path.name} try {attempt}: {exc}", flush=True)
                time.sleep(min(2 * attempt, 10))
        raise RuntimeError(f"chunk failed: {path.name}")

    with concurrent.futures.ThreadPoolExecutor(max(conns, len(todo))) as ex:
        list(ex.map(fetch, todo))
    tmp = dest.with_suffix(dest.suffix + ".assembling")
    with open(tmp, "wb") as out:
        for _, _, p in ranges:
            with open(p, "rb") as f:
                while True:
                    b = f.read(1 << 20)
                    if not b:
                        break
                    out.write(b)
    if tmp.stat().st_size != size:
        raise RuntimeError(f"assembled size {tmp.stat().st_size} != {size}")
    os.replace(tmp, dest)
    for _, _, p in ranges:
        p.unlink(missing_ok=True)
    try:
        parts_dir.rmdir()
    except OSError:
        pass
    print(f"  DONE {dest.name}: {size/1e9:.2f} GB in {time.time()-t0:.0f}s", flush=True)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(1 << 22)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--endpoint", default="https://hf-mirror.com")
    ap.add_argument("--conns", type=int, default=6)
    ap.add_argument("--chunk-mb", type=int, default=32)
    ap.add_argument("--skip", nargs="*", default=["pytorch_model.bin", "*.gguf", "*.onnx", "*.msgpack", "*.h5"])
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    meta = http_json(f"{args.endpoint}/api/models/{args.repo}?blobs=true")
    (out / "_hf_meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    files = meta.get("siblings", [])
    import fnmatch
    todo = []
    for s in files:
        name = s["rfilename"]
        if any(fnmatch.fnmatch(name, pat) for pat in args.skip if pat):
            print("skip", name)
            continue
        todo.append(s)
    print(f"{args.repo}: {len(todo)} files; total {sum((s.get('size') or 0) for s in todo)/1e9:.2f} GB", flush=True)
    t0 = time.time()
    # 先小后大；大文件分块并发
    for s in sorted(todo, key=lambda x: x.get("size") or 0):
        name, size = s["rfilename"], s.get("size")
        url = f"{args.endpoint}/{args.repo}/resolve/main/{name}"
        dest = out / name
        if size is None:
            # HEAD 拿长度
            try:
                req = urllib.request.Request(url, headers=UA, method="HEAD")
                with urllib.request.urlopen(req, timeout=30) as r:
                    size = int(r.headers.get("Content-Length") or 0)
            except Exception:  # noqa: BLE001
                size = None
        if dest.exists() and (size is None or dest.stat().st_size == size):
            print(f"have {name} ({size})", flush=True)
            continue
        print(f"get  {name} ({size/1e6 if size else '?'} MB)", flush=True)
        if size and size > 64 * 1024 * 1024:
            download_ranged(url, dest, size, conns=args.conns, chunk_mb=args.chunk_mb)
        else:
            download_file(url, dest, size)
    # 校验 LFS sha256
    bad = []
    for s in todo:
        lfs = s.get("lfs") or {}
        expected = lfs.get("sha256") or lfs.get("oid")
        if expected and (out / s["rfilename"]).exists():
            actual = sha256(out / s["rfilename"])
            ok = actual == expected
            print(f"sha256 {'OK ' if ok else 'BAD'} {s['rfilename']}", flush=True)
            if not ok:
                bad.append(s["rfilename"])
    print(f"all done in {time.time()-t0:.0f}s; bad={bad}", flush=True)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
