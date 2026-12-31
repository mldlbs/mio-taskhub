"""流式下载 + 边下边算 sha256 + 重试；只在校验通过后 rename 成最终文件。"""
import hashlib
import os
import time
import urllib.request
from collections.abc import Callable
from pathlib import Path


class DownloadError(RuntimeError):
    """下载或校验失败。"""


def sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _direct_opener():
    """不走代理的 opener（ProxyHandler({})）；MIO_UPDATE_USE_PROXY=1 时用默认。"""
    if (os.environ.get("MIO_UPDATE_USE_PROXY") or "").strip().lower() in ("1", "true", "yes"):
        return urllib.request.build_opener()
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _default_opener(url: str, timeout: float = 60.0):
    """返回 bytes 迭代器；读取结束/异常时确保关闭响应（防 socket 泄漏）。

    不走代理——本机 WinINET/env 代理常是死的，会直接导致下载失败。
    """
    # Accept: api.github.com 资产端点必须带 octet-stream 才会 302 到 CDN
    # （否则返回元数据/断连）；对 github.com/CDN 直链无副作用。
    req = urllib.request.Request(url, headers={  # noqa: S310
        "User-Agent": "mio-taskhub-updater",
        "Accept": "application/octet-stream",
    })
    resp = _direct_opener().open(req, timeout=timeout)

    def gen():
        try:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    return
                yield chunk
        finally:
            resp.close()

    return gen()


def download(url: str, dest, sha256: str | None = None, size: int | None = None,
             opener: Callable | None = None, retries: int = 3,
             progress: Callable[[int, int], None] | None = None) -> Path:
    """下载 url → dest。边下边算 sha256，匹配后 rename .part→dest。

    opener(url) 返回 bytes 的迭代器。失败重试 retries 次。
    """
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.parent / (dest.name + ".part")
    opener = opener or _default_opener
    want = (sha256 or "").lower()
    last_err = None

    for attempt in range(1, retries + 1):
        h = hashlib.sha256()
        done = 0
        try:
            if part.exists():
                part.unlink()
            with open(part, "wb") as f:
                for chunk in opener(url):
                    if not chunk:
                        continue
                    f.write(chunk)
                    h.update(chunk)
                    done += len(chunk)
                    if progress:
                        progress(done, size or 0)
            if size and done != size:
                raise DownloadError("size mismatch: got %d want %d" % (done, size))
            if want and h.hexdigest() != want:
                raise DownloadError("sha256 mismatch")
            os.replace(part, dest)          # 同卷 replace，原子
            return dest
        except Exception as e:
            last_err = e
            try:
                if part.exists():
                    part.unlink()
            except OSError:
                pass
            if attempt < retries:
                time.sleep(0.5 * attempt)
    raise DownloadError("download failed after %d attempts: %s" % (retries, last_err))
