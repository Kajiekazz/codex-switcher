"""Bounded GitHub-only downloads with verified resume and an independent API route."""
from __future__ import annotations

import concurrent.futures
import http.client
import json
from pathlib import Path
import re
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from .update_release import (API, MANIFEST, MAX_MANIFEST, SITE, UpdateError, verified_manifest,
                             verify_package)

_HOSTS = {"github.com", "api.github.com", "release-assets.githubusercontent.com",
          "objects.githubusercontent.com", "github-releases.githubusercontent.com"}


class Cancelled(UpdateError):
    pass


def _url(url):
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.hostname not in _HOSTS or parsed.port not in (None, 443)
            or parsed.username or parsed.password or parsed.fragment):
        raise UpdateError("更新线路未通过校验。")
    return url


class _Redirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return super().redirect_request(request, fp, code, msg, headers, _url(newurl))


def _open(url, headers, timeout=16):
    request = urllib.request.Request(_url(url), headers={"User-Agent": "CodexSwitcher-Updater/1",
                                     "Accept-Encoding": "identity", **headers})
    return urllib.request.build_opener(_Redirect()).open(request, timeout=timeout)


def _asset_url(metadata, name):
    for item in metadata.get("assets", []):
        number = item.get("id")
        if (item.get("name") == name and item.get("state") == "uploaded"
                and type(number) is int and number > 0):
            return f"{API}/releases/assets/{number}"
    return None


def check_release(*, opener=_open, keys=None):
    """Prefer latest/download, even when API quotas are exhausted. Never use an
    unsigned API version or arbitrary URL from release notes as a fallback."""
    accept = {"Accept": "application/octet-stream"}
    try:
        with opener(f"{SITE}/releases/latest/download/{MANIFEST}", accept) as f:
            raw = f.read(MAX_MANIFEST + 1)
    except (OSError, http.client.HTTPException, ValueError):
        try:
            with opener(API + "/releases/latest", {"Accept": "application/vnd.github+json"}) as f:
                release = json.loads(f.read(512 * 1024))
            url = _asset_url(release, MANIFEST)
            if not url or release["draft"] or release["prerelease"]:
                raise UpdateError("当前发布尚未提供签名更新，请查看 GitHub 发布页。")
            with opener(url, accept) as f:
                raw = f.read(MAX_MANIFEST + 1)
        except (OSError, http.client.HTTPException, KeyError, AttributeError, TypeError, ValueError, RecursionError) as exc:
            raise UpdateError("暂时无法检查更新，请检查网络或稍后重试。") from exc
    return verified_manifest(raw, keys=keys), raw


def _range(response, start, size):
    value = response.headers.get("Content-Range", "")
    m = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", value)
    return m and int(m[1]) == start and int(m[3]) == size and start <= int(m[2]) < size


def _cancelled(cancel):
    if cancel.is_set():
        raise Cancelled("已取消更新。")


class PackageDownload:
    def __init__(self, opener=_open):
        self.open = opener

    def _routes(self, asset, cancel):
        # These are two fixed transports for one signed file, never a mirror
        # chosen by the remote browser. A failed probe is not a hard failure.
        direct = f"{SITE}/releases/download/v{asset['version']}/{asset['name']}"
        def probe(api):
            url = direct
            if api:
                try:
                    with self.open(f"{API}/releases/tags/v{asset['version']}",
                                   {"Accept": "application/vnd.github+json"}, timeout=4) as f:
                        metadata = json.loads(f.read(512 * 1024))
                    url = _asset_url(metadata, asset["name"])
                except (OSError, http.client.HTTPException, KeyError, ValueError, AttributeError, TypeError, UpdateError, RecursionError):
                    return None
            if not url:
                return None
            _cancelled(cancel)
            start = time.monotonic()
            try:
                with self.open(url, {"Accept": "application/octet-stream", "Range": "bytes=0-65535"},
                               timeout=5) as f:
                    count = len(f.read(65536))
                score = count / max(.01, time.monotonic() - start)
            except (OSError, http.client.HTTPException, ValueError, UpdateError):
                score = 0
            return score, ("GitHub API" if api else "GitHub"), url

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = [item for item in pool.map(probe, (False, True)) if item]
        return sorted(results, key=lambda r: -r[0])

    def download(self, asset, target: Path, cancel, progress):
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_file():
            try:
                verify_package(target, asset)
                progress(asset["size"], 0, "已下载")
                return
            except UpdateError:
                target.unlink()
        part = target.with_suffix(".part")
        marker = target.with_suffix(".resume")
        # Hash, size and ETag identify the bytes, even for a republished tag.
        identity = (asset["id"] + "/" + asset["sha256"] + "/" + str(asset["size"]) + "\n")
        _cancelled(cancel)
        routes = self._routes(asset, cancel)
        bad_file = False
        for attempt in range(2):
            for _, name, url in routes:
                _cancelled(cancel)
                try:
                    self._read(url, name, asset["size"], identity, part, marker, cancel, progress)
                    _cancelled(cancel)
                    try:
                        verify_package(part, asset)
                    except UpdateError:
                        part.unlink(missing_ok=True)
                        marker.unlink(missing_ok=True)
                        bad_file = True
                        continue
                    part.replace(target)
                    marker.unlink(missing_ok=True)
                    return
                except urllib.error.HTTPError as exc:
                    if exc.code in (412, 416):
                        marker.unlink(missing_ok=True)
                except (OSError, http.client.HTTPException, ValueError):
                    continue
            if not attempt:
                cancel.wait(1)
        if bad_file:
            raise UpdateError("安装包校验失败，已丢弃文件。请稍后重新检查更新。")
        raise UpdateError("下载未完成，请检查网络和磁盘空间后重试。")

    def _read(self, url, name, size, identity, part, marker, cancel, progress):
        headers = {"Accept": "application/octet-stream"}
        start = 0
        tag = ""
        if part.is_file() and marker.is_file() and marker.stat().st_size < 1024:
            saved = marker.read_text(encoding="utf8")
            tag = saved[len(identity):] if saved.startswith(identity) else ""
            if re.fullmatch(r'"[\x21\x23-\x7e]{1,250}"', tag) and 0 < part.stat().st_size < size:
                start = part.stat().st_size
                headers.update({"Range": f"bytes={start}-", "If-Range": tag})
        with self.open(url, headers) as response:
            etag = response.headers.get("ETag", "")
            if response.status == 206:
                if not start or etag != tag or not _range(response, start, size):
                    marker.unlink(missing_ok=True)
                    raise ValueError("invalid partial response")
            elif response.status == 200:
                start = 0
            else:
                raise ValueError("unexpected download response")
            length = response.headers.get("Content-Length")
            if length is not None and int(length) != size-start:
                raise ValueError("length mismatch")
            began = time.monotonic()
            count = start
            progress(count, 0, name)
            with part.open("ab" if start else "wb") as out:
                marker.write_text(identity + etag, encoding="utf8")
                while count < size:
                    _cancelled(cancel)
                    data = response.read(min(size - count, 256 * 1024))
                    if not data:
                        raise ValueError("short download")
                    out.write(data)
                    count += len(data)
                    progress(count, int((count-start)/max(.1, time.monotonic()-began)), name)
                if response.read(1):
                    marker.unlink(missing_ok=True)
                    raise ValueError("long download")
