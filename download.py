"""Download / verify / install SnowLuma release archives.

SnowLuma publishes per-platform bundles on GitHub Releases:

    SnowLuma-<tag>-win-x64[-lite].zip
    SnowLuma-<tag>-linux-x64[-lite].tar.gz
    SnowLuma-<tag>-linux-arm64[-lite].tar.gz

``full`` bundles ship a Node runtime (``node.exe`` / ``node``), ``lite``
bundles do not and therefore require a system Node.js matching
``^24.22.1 || >=26.12.1``.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import tarfile
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional

import aiohttp

from .linux_tools import (
    install_linux_deps,
    missing_linux_deps,
    needs_sudo_password,
    privilege_mode,
    run_sudo,
)
from .utils import (
    DEFAULT_QQ_DEB_NAME,
    GITHUB_API,
    GITHUB_MIRRORS,
    IS_WINDOWS,
    SNOWLUMA_LATEST_DOWNLOAD,
    SNOWLUMA_RELEASE_BASE,
    archive_extension,
    find_node_executable,
    is_supported_node,
    make_ssl_context,
    node_version_text,
    node_version_tuple,
    platform_asset_key,
    release_asset_name,
    release_version_from_tag,
    shorten,
)

# Safe extraction limits: SnowLuma archives are ~100–120MB unpacked; refuse
# archives that would explode far beyond that.
MAX_ARCHIVE_MEMBERS = 20_000
MAX_UNPACKED_BYTES = 4 * 1024 * 1024 * 1024

# Linux QQ ships as an amd64 .deb next to the SnowLuma bundles.
QQ_DEB_RE = re.compile(r"^QQ[_-].*_(amd64|x86_64)_[^/]*\.deb$", re.IGNORECASE)

# A mirror that starts fast and then crawls can otherwise hold the install
# forever: aiohttp's sock_read timeout only fires when *no* bytes arrive, and
# the total timeout is unlimited. Abort any source that stays below this
# rolling speed after a short grace period and move to the next mirror.
MIN_DOWNLOAD_KBPS = 20.0
LOW_SPEED_GRACE_SECONDS = 15.0
SPEED_WINDOW_SECONDS = 8.0


class SnowLumaDownloadMixin:
    """Installing / upgrading SnowLuma from GitHub Releases."""

    # ------------------------------------------------------------------ #
    # Release metadata
    # ------------------------------------------------------------------ #

    async def _github_json(self, url: str) -> Any:
        ssl_ctx = make_ssl_context(strict=True)
        connector = aiohttp.TCPConnector(ssl=ssl_ctx)
        async with aiohttp.ClientSession(connector=connector) as session:
            async with session.get(
                url,
                timeout=aiohttp.ClientTimeout(total=25, sock_connect=10),
                headers={
                    "Accept": "application/vnd.github+json",
                    "User-Agent": "snowluma-go-plugin",
                },
            ) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"GitHub API HTTP {resp.status}")
                return await resp.json()

    async def list_releases(self, force: bool = False) -> List[Dict[str, Any]]:
        """List recent releases, annotating which ones ship our platform assets."""
        now = time.time()
        cached = getattr(self, "_releases_cache", None)
        if cached and not force and now - cached[0] < 600:
            return cached[1]

        out: List[Dict[str, Any]] = []
        try:
            data = await self._github_json(f"{GITHUB_API}/releases?per_page=30")
        except Exception as e:
            self._log(f"[releases] 拉取版本列表失败: {e}", "warning")
            return []

        if not isinstance(data, list):
            return []

        for rel in data:
            if not isinstance(rel, dict):
                continue
            tag = str(rel.get("tag_name") or "").strip()
            if not tag:
                continue
            assets = [str((a or {}).get("name") or "") for a in (rel.get("assets") or [])]
            # The repository also hosts regular plugin releases; keep the
            # version picker focused on SnowLuma mirror releases only.
            if not tag.lower().startswith("snowluma-") and not any(
                name.startswith("SnowLuma-") for name in assets
            ):
                continue
            full_name = release_asset_name(tag, "full") or ""
            lite_name = release_asset_name(tag, "lite") or ""
            out.append(
                {
                    "tag": tag,
                    "version": release_version_from_tag(tag),
                    "name": str(rel.get("name") or tag),
                    "published_at": str(rel.get("published_at") or ""),
                    "prerelease": bool(rel.get("prerelease")),
                    "body": shorten(str(rel.get("body") or ""), 500),
                    "has_full": bool(full_name) and full_name in assets,
                    "has_lite": bool(lite_name) and lite_name in assets,
                    "assets": assets,
                }
            )

        self._releases_cache = (now, out)
        return out

    async def _release_payload(self, version: str) -> Dict[str, Any]:
        """Return a GitHub release object for ``latest`` or an explicit tag.

        The mirror repository can also host regular plugin releases, so
        ``latest`` must not blindly trust ``/releases/latest``: pick the newest
        release that actually ships a SnowLuma bundle for this platform.
        """
        if version != "latest":
            return await self._github_json(f"{GITHUB_API}/releases/tags/{version}")

        data = await self._github_json(f"{GITHUB_API}/releases?per_page=30")
        if isinstance(data, list):
            key = platform_asset_key()
            if key:
                for rel in data:
                    if not isinstance(rel, dict):
                        continue
                    tag = str(rel.get("tag_name") or "")
                    names = {
                        str((a or {}).get("name") or "")
                        for a in (rel.get("assets") or [])
                        if isinstance(a, dict)
                    }
                    candidates = {
                        release_asset_name(tag, "full"),
                        release_asset_name(tag, "lite"),
                    }
                    if any(name and name in names for name in candidates):
                        return rel
        return await self._github_json(f"{GITHUB_API}/releases/latest")

    async def resolve_release(self, version: Optional[str] = None) -> Dict[str, Any]:
        """Resolve ``version`` (``latest`` or a tag) into a concrete asset."""
        version = str(version or "latest").strip() or "latest"

        flavor = str(self.plugin.config.get("release_flavor", "full") or "full").lower()
        result: Dict[str, Any] = {
            "tag": version,
            "flavor": flavor,
            "asset_name": None,
            "asset_url": None,
            "asset_size": 0,
            "published_at": "",
            "platform": platform_asset_key(),
        }

        try:
            data = await self._release_payload(version)
        except Exception as e:
            self._log(f"[releases] [warn] GitHub API 解析版本失败（{e}），回退直链", "warning")
            data = {}

        tag = str(data.get("tag_name") or version).strip() or version
        result["tag"] = tag
        result["published_at"] = str(data.get("published_at") or "")

        assets = [a for a in (data.get("assets") or []) if isinstance(a, dict)]
        desired = release_asset_name(tag, flavor)
        chosen: Optional[Dict[str, Any]] = None

        for asset in assets:
            if str(asset.get("name") or "") == desired:
                chosen = asset
                break

        if chosen is None and assets:
            # Requested flavor missing (e.g. only lite published): fall back to
            # the other flavor and tell the user.
            alternative = release_asset_name(tag, "lite" if flavor == "full" else "full")
            for asset in assets:
                if str(asset.get("name") or "") == alternative:
                    chosen = asset
                    result["flavor"] = "lite" if flavor == "full" else "full"
                    self._log(
                        f"[releases] [warn] 该版本没有 {flavor} 包，改用 {result['flavor']} 包",
                        "warning",
                    )
                    break

        if platform_asset_key() is None:
            raise RuntimeError(
                f"SnowLuma 没有当前平台（{os.name}/{os.uname().machine if hasattr(os, 'uname') else '?'}）的发行包"
            )

        if chosen is not None:
            result["asset_name"] = str(chosen.get("name"))
            result["asset_url"] = str(chosen.get("browser_download_url") or "")
            try:
                result["asset_size"] = int(chosen.get("size") or 0)
            except (TypeError, ValueError):
                result["asset_size"] = 0
        else:
            name = release_asset_name(tag, result["flavor"])
            result["asset_name"] = name
            result["asset_url"] = f"{SNOWLUMA_RELEASE_BASE}/{tag}/{name}"
            if assets:
                self._log(
                    f"[releases] [warn] 未在资产列表中找到 {name}，按命名规则拼出直链",
                    "warning",
                )
        return result

    # ------------------------------------------------------------------ #
    # Linux QQ package (shipped next to the SnowLuma bundles)
    # ------------------------------------------------------------------ #

    @staticmethod
    def _pick_qq_asset(release: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        assets = [a for a in (release.get("assets") or []) if isinstance(a, dict)]
        candidates = [
            a for a in assets if QQ_DEB_RE.match(str(a.get("name") or ""))
        ]
        if not candidates:
            candidates = [
                a
                for a in assets
                if str(a.get("name") or "").lower().endswith(".deb")
            ]
        if not candidates:
            return None
        for asset in candidates:
            if str(asset.get("name") or "") == DEFAULT_QQ_DEB_NAME:
                return asset
        return candidates[0]

    async def resolve_qq_package(self, version: Optional[str] = None) -> Dict[str, Any]:
        """Locate the Linux QQ ``.deb`` published with the mirror releases."""
        version = str(version or "latest").strip() or "latest"
        result: Dict[str, Any] = {
            "tag": version,
            "asset_name": DEFAULT_QQ_DEB_NAME,
            # GitHub redirects /releases/latest/download/<asset> to the newest
            # release; this still works when the metadata API is unreachable.
            "asset_url": f"{SNOWLUMA_LATEST_DOWNLOAD}/{DEFAULT_QQ_DEB_NAME}",
            "asset_size": 0,
        }
        try:
            if version == "latest":
                data = await self._github_json(f"{GITHUB_API}/releases?per_page=30")
                releases = data if isinstance(data, list) else []
            else:
                releases = [await self._github_json(f"{GITHUB_API}/releases/tags/{version}")]
        except Exception as e:
            self._log(f"[qq-install] [warn] 获取 QQ 安装包信息失败: {e}", "warning")
            return result

        for rel in releases:
            if not isinstance(rel, dict):
                continue
            asset = self._pick_qq_asset(rel)
            if asset is None:
                continue
            name = str(asset.get("name") or DEFAULT_QQ_DEB_NAME)
            rel_tag = str(rel.get("tag_name") or version)
            result.update(
                {
                    "tag": rel_tag,
                    "asset_name": name,
                    "asset_url": str(asset.get("browser_download_url") or "")
                    or f"{SNOWLUMA_RELEASE_BASE}/{rel_tag}/{name}",
                    "asset_size": int(asset.get("size") or 0),
                }
            )
            return result
        return result

    async def install_qq_package(self, sudo_password: str = "") -> Dict[str, Any]:
        """Download the Linux QQ deb from the mirror and install it with sudo."""
        if IS_WINDOWS:
            return {
                "ok": False,
                "message": "Linux QQ 安装包仅支持 Linux；Windows 请从官网安装 QQNT",
            }
        if privilege_mode() == "unavailable":
            return {
                "ok": False,
                "message": "当前用户不是 root，且系统未安装 sudo；请安装 sudo 或用 root 运行 AstrBot",
            }
        if not sudo_password and needs_sudo_password():
            return {"ok": False, "need_sudo": True, "message": "安装 QQ 需要 sudo 密码"}
        if getattr(self, "_qq_installing", False):
            return {"ok": False, "message": "已有 QQ 安装任务在进行"}
        self._qq_installing = True
        self._reset_qq_download_state()
        self.qq_download_state.update(
            {
                "downloading": True,
                "phase": "resolving",
                "message": "正在解析 QQ 安装包",
                "current_mirror": "GitHub API",
            }
        )
        try:
            resolved = await self.resolve_qq_package()
            name = str(resolved.get("asset_name") or DEFAULT_QQ_DEB_NAME)
            url = str(resolved.get("asset_url") or "")
            if not url:
                raise RuntimeError("无法解析 QQ 安装包下载地址")
            try:
                size = max(0, int(resolved.get("asset_size") or 0))
            except (TypeError, ValueError):
                size = 0

            downloads = self.persistent_dir / "downloads"
            downloads.mkdir(parents=True, exist_ok=True)
            deb = downloads / name
            try:
                if deb.exists():
                    deb.unlink()
            except Exception:
                pass

            prefixes = self._mirror_prefixes()
            self.qq_download_state.update(
                {
                    "phase": "downloading",
                    "message": f"正在下载 {name}",
                    "percent": 0,
                    "downloaded_mb": 0.0,
                    "speed_kbps": 0.0,
                    "total_mb": round(size / 1048576, 2) if size else 0.0,
                    "total_mirrors": len(prefixes),
                }
            )
            if size:
                self._log(
                    f"[qq-install] 开始下载 {name}（{round(size / 1048576, 1)}MB）"
                )
            else:
                self._log(f"[qq-install] 开始下载 {name}")
            downloaded = False
            for idx, prefix in enumerate(prefixes, 1):
                target = url if not prefix else f"{prefix.rstrip('/')}/{url}"
                label = prefix or "official"
                self.qq_download_state.update(
                    {
                        "current_index": idx,
                        "current_mirror": label,
                        "percent": 0,
                        "downloaded_mb": 0.0,
                        "speed_kbps": 0.0,
                    }
                )
                self._log(f"[qq-install] [{idx}/{len(prefixes)}] 尝试源: {label}")
                if await self._download_to_file(
                    target,
                    deb,
                    label,
                    idx,
                    len(prefixes),
                    expected_size=size,
                    state=self.qq_download_state,
                ):
                    downloaded = True
                    self._last_good_mirror = prefix
                    break
                try:
                    if deb.exists():
                        deb.unlink()
                except Exception:
                    pass
            if not downloaded:
                raise RuntimeError("QQ 安装包下载失败（所有下载源均失败）")

            self.qq_download_state.update(
                {"phase": "verifying", "message": "校验 QQ 安装包", "percent": 100}
            )
            try:
                with open(deb, "rb") as fh:
                    magic = fh.read(8)
            except OSError as e:
                raise RuntimeError(f"读取 QQ 安装包失败: {e}")
            if magic != b"!<arch>\n":
                raise RuntimeError("下载到的文件不是有效的 deb 安装包，请检查下载镜像")

            digest = self._sha256_file(deb)
            self._log(f"[qq-install] [ok] 下载完成（SHA256 {digest[:16]}…），开始安装")
            self.qq_download_state.update(
                {
                    "phase": "installing",
                    "message": "正在安装 QQ",
                    "percent": 100,
                    "current_mirror": "dpkg",
                }
            )

            code, output = await run_sudo(
                self.plugin, ["dpkg", "-i", str(deb)], sudo_password, timeout=600
            )
            if code != 0:
                self._log(
                    f"[qq-install] [warn] dpkg 返回 {code}，尝试自动补齐依赖: "
                    f"{shorten(str(output), 160)}",
                    "warning",
                )
                self.qq_download_state.update(
                    {"phase": "deps", "message": "正在补齐 QQ 依赖"}
                )
                _update_code, _update_out = await run_sudo(
                    self.plugin,
                    ["env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "update"],
                    sudo_password,
                    timeout=300,
                )
                code, output = await run_sudo(
                    self.plugin,
                    ["env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "install", "-f", "-y"],
                    sudo_password,
                    timeout=600,
                )
                if code != 0:
                    raise RuntimeError(
                        "QQ 安装包安装失败：" + shorten(str(output), 300)
                    )

            qq_info: Dict[str, Any] = {}
            try:
                qq_info = self.qq.detect(force=True)
            except Exception:
                qq_info = {}
            version = str(qq_info.get("version") or "")
            path = str(qq_info.get("path") or "")
            self._snapshot_ts = 0.0
            suffix = f"（{version}）" if version else ""
            self._log(f"[qq-install] [ok] Linux QQ 安装完成{suffix} {path}".strip())
            message = "Linux QQ 安装完成" + suffix
            if not qq_info.get("installed"):
                message += "，但未检测到可执行文件，可在配置里手动填写 QQ 路径"
            self.qq_download_state.update(
                {
                    "downloading": False,
                    "phase": "done",
                    "percent": 100,
                    "message": message,
                }
            )
            return {
                "ok": True,
                "message": message,
                "version": version,
                "path": path,
                "package": name,
            }
        except Exception as e:
            self._log(f"[qq-install] [err] {e}", "error")
            self.qq_download_state.update(
                {
                    "downloading": False,
                    "phase": "failed",
                    "message": str(e),
                }
            )
            return {"ok": False, "message": str(e)}
        finally:
            self._qq_installing = False
            self.qq_download_state["downloading"] = False

    # ------------------------------------------------------------------ #
    # Download
    # ------------------------------------------------------------------ #

    def _reset_download_state(self) -> None:
        self.download_state.update(
            {
                "downloading": False,
                "percent": 0,
                "downloaded_mb": 0.0,
                "total_mb": 0.0,
                "speed_kbps": 0.0,
                "current_mirror": "",
                "current_index": 0,
                "total_mirrors": 0,
                "phase": "idle",
                "message": "",
            }
        )

    def _reset_qq_download_state(self) -> None:
        self.qq_download_state.update(
            {
                "downloading": False,
                "percent": 0,
                "downloaded_mb": 0.0,
                "total_mb": 0.0,
                "speed_kbps": 0.0,
                "current_mirror": "",
                "current_index": 0,
                "total_mirrors": 0,
                "phase": "idle",
                "message": "",
            }
        )

    def _mirror_prefixes(self) -> List[str]:
        """Return download prefixes: user mirror, NapCat_Go order, official.

        The built-in candidates intentionally mirror the NapCat_Go plugin's
        list and order, so both plugins reach for the fastest mirror first.
        """
        user = str(self.plugin.config.get("download_mirror", "") or "").strip()
        prefixes: List[str] = []

        def add(prefix: str) -> None:
            normalized = prefix.rstrip("/") + "/" if prefix else ""
            if normalized and normalized not in prefixes:
                prefixes.append(normalized)

        # A mirror that worked for the previous install/update is the best
        # first guess for the next one (still only for this plugin process).
        add(str(getattr(self, "_last_good_mirror", "") or ""))
        if user:
            add(user)
        for mirror in GITHUB_MIRRORS:
            add(mirror)
        prefixes.append("")  # official last
        return prefixes

    async def _download_to_file(
        self,
        url: str,
        dest: Path,
        label: str,
        index: int,
        total: int,
        expected_size: int = 0,
        state: Optional[Dict[str, Any]] = None,
    ) -> bool:
        state = state if state is not None else self.download_state
        ssl_ctx = make_ssl_context(strict=(label == "official"))
        connector = aiohttp.TCPConnector(ssl=ssl_ctx)
        try:
            async with aiohttp.ClientSession(connector=connector) as session:
                async with session.get(
                    url,
                    timeout=aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=30),
                    headers={"User-Agent": "snowluma-go-plugin"},
                ) as resp:
                    if resp.status != 200:
                        self._log(f"[download] {label} HTTP {resp.status}，换下一个源")
                        return False
                    content_length = int(resp.content_length or 0)
                    # GitHub's asset metadata usually has the exact size even
                    # when a mirror omits Content-Length; use it so the UI
                    # doesn't sit at 0% for the whole download.
                    expected = content_length or max(0, int(expected_size or 0))
                    received = 0
                    started = time.time()
                    last_report = started
                    window_started = started
                    window_received = 0
                    with open(dest, "wb") as fh:
                        async for chunk in resp.content.iter_chunked(128 * 1024):
                            fh.write(chunk)
                            received += len(chunk)
                            now = time.time()
                            if now - last_report >= 0.4:
                                elapsed = max(0.001, now - started)
                                state.update(
                                    {
                                        "downloaded_mb": round(received / 1048576, 2),
                                        "speed_kbps": round(received / elapsed / 1024, 1),
                                        "current_mirror": label,
                                    }
                                )
                                if expected > 0:
                                    state["total_mb"] = round(expected / 1048576, 2)
                                    state["percent"] = min(99, received * 100 // expected)
                                last_report = now
                            if now - window_started >= SPEED_WINDOW_SECONDS:
                                window_speed = (received - window_received) / max(
                                    0.001, now - window_started
                                )
                                if now - started >= LOW_SPEED_GRACE_SECONDS and (
                                    window_speed / 1024 < MIN_DOWNLOAD_KBPS
                                ):
                                    self._log(
                                        f"[download] {label} 速度过低"
                                        f"（{window_speed / 1024:.1f}KB/s），换下一个源",
                                        "warning",
                                    )
                                    return False
                                window_started = now
                                window_received = received
                    if expected > 0 and received != expected:
                        self._log(
                            f"[download] {label} 大小不符（{received}/{expected}），丢弃",
                            "warning",
                        )
                        return False
                    return True
        except Exception as e:
            self._log(f"[download] {label} 下载失败: {shorten(str(e), 160)}")
            return False

    # ------------------------------------------------------------------ #
    # Install
    # ------------------------------------------------------------------ #

    async def install_release(
        self,
        version: Optional[str] = None,
        flavor: Optional[str] = None,
        sudo_password: str = "",
    ) -> bool:
        """Download and install a release into ``self.install_dir``.

        User state (``config/``, ``data/``, ``logs/`` …) is preserved: only the
        top-level entries shipped inside the new archive are replaced.
        """
        if getattr(self, "_downloading", False):
            self.download_state["message"] = "已有下载任务在进行"
            return False
        if await self.is_running_check_async():
            self._log("[install] [err] SnowLuma 正在运行，请先停止后再安装", "error")
            return False

        if flavor:
            flavor = flavor.lower()
            if flavor not in ("full", "lite"):
                flavor = "full"
            self.plugin.config["release_flavor"] = flavor

        self._downloading = True
        self._reset_download_state()
        self.download_state.update(
            {
                "downloading": True,
                "phase": "resolving",
                "message": "正在解析 SnowLuma 版本信息",
                "current_mirror": "GitHub API",
            }
        )

        staging: Optional[Path] = None
        archive: Optional[Path] = None
        try:
            resolved = await self.resolve_release(version or self.plugin.config.get("snowluma_version"))
            tag = resolved["tag"]
            asset_name = resolved.get("asset_name") or ""
            asset_url = resolved.get("asset_url") or ""
            if not asset_url:
                raise RuntimeError("无法解析下载地址")
            try:
                asset_size = max(0, int(resolved.get("asset_size") or 0))
            except (TypeError, ValueError):
                asset_size = 0

            self.download_state.update(
                {
                    "phase": "downloading",
                    "message": f"正在下载 {asset_name}",
                    "percent": 0,
                    "downloaded_mb": 0.0,
                    "speed_kbps": 0.0,
                    "total_mb": round(asset_size / 1048576, 2) if asset_size else 0.0,
                }
            )
            self._log(f"[install] 目标版本 {tag}（{self.download_state['message']}）")

            downloads = self.persistent_dir / "downloads"
            downloads.mkdir(parents=True, exist_ok=True)
            archive = downloads / asset_name
            if archive.exists():
                try:
                    archive.unlink()
                except Exception:
                    pass

            prefixes = self._mirror_prefixes()
            self.download_state["total_mirrors"] = len(prefixes)
            verified = False
            for idx, prefix in enumerate(prefixes, 1):
                url = asset_url if not prefix else f"{prefix.rstrip('/')}/{asset_url}"
                label = prefix or "official"
                self.download_state.update(
                    {
                        "current_index": idx,
                        "current_mirror": label,
                        "percent": 0,
                        "downloaded_mb": 0.0,
                        "speed_kbps": 0.0,
                    }
                )
                self._log(f"[download] [{idx}/{len(prefixes)}] 尝试源: {label}")
                if not await self._download_to_file(
                    url, archive, label, idx, len(prefixes), expected_size=asset_size
                ):
                    try:
                        if archive.exists():
                            archive.unlink()
                    except Exception:
                        pass
                    continue
                # A captive portal / mirror error page may still answer 200, so
                # validate every downloaded file before accepting a source.
                self.download_state.update({"phase": "verifying", "message": "校验压缩包", "percent": 100})
                if await self._verify_archive(archive):
                    verified = True
                    self._last_good_mirror = prefix
                    break
                try:
                    archive.unlink()
                except Exception:
                    pass
            if not verified:
                raise RuntimeError("所有下载源均失败或压缩包校验不通过")

            digest = self._sha256_file(archive)
            self._log(f"[download] [ok] 下载完成 {asset_name}（SHA256 {digest[:16]}…）")

            # Headless Linux needs Xvfb/fluxbox/x11vnc before the plugin can
            # ever show a QQ login window. Check right after the download and
            # install what is missing; without a sudo password we refuse rather
            # than leaving a half-working installation behind.
            if not IS_WINDOWS:
                missing = missing_linux_deps()
                if missing:
                    self.download_state.update({"phase": "deps", "message": "检查系统依赖"})
                    self._log(f"[install] 缺少系统依赖: {', '.join(missing)}")
                    if not sudo_password and needs_sudo_password():
                        raise RuntimeError(
                            "缺少系统依赖（"
                            + ", ".join(missing)
                            + "），且未提供 sudo 密码，已跳过安装"
                        )
                    self.download_state.update({"phase": "deps", "message": "安装系统依赖"})
                    deps = await install_linux_deps(self.plugin, sudo_password)
                    if not deps.get("ok"):
                        raise RuntimeError(
                            "系统依赖安装失败：" + str(deps.get("message") or "未知错误")
                        )
                    self._log("[install] 系统依赖已就绪")

            self.download_state.update({"phase": "extracting", "message": "解压安装包"})
            staging = self.persistent_dir / "downloads" / f".staging-{int(time.time())}"
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            staging.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(self._extract_archive, archive, staging)

            payload_root = self._locate_payload_root(staging)
            if payload_root is None:
                raise RuntimeError("压缩包内未找到 index.mjs，可能不是完整的 SnowLuma 发行包")

            self.download_state.update({"phase": "installing", "message": "写入安装目录"})
            await asyncio.to_thread(self._apply_payload, payload_root)

            # Remember the installed release metadata for the UI.
            release_meta = self.read_installed_release()
            installed_tag = str(release_meta.get("version") or tag)
            self.plugin.config["snowluma_version"] = tag
            raw = str(self.plugin.config.get("release_flavor", "full") or "full").lower()
            self.plugin.config["release_flavor"] = "lite" if raw == "lite" else "full"
            self._installed_version = installed_tag
            try:
                overrides = getattr(self.plugin, "_overrides", None)
                if isinstance(overrides, set):
                    overrides.update({"release_flavor", "snowluma_version"})
                self.plugin._save_config(self.plugin.config)
            except Exception:
                pass
            self._node_cache = None
            self._snapshot_ts = 0.0

            self.download_state.update({"phase": "done", "percent": 100, "message": "安装完成"})
            self._log(f"[install] [ok] SnowLuma {tag} 安装完成: {self.install_dir}")
            return True

        except Exception as e:
            self.download_state.update({"phase": "failed", "message": str(e)})
            self._log(f"[install] [err] 安装失败: {e}", "error")
            record = getattr(self, "_record_error", None)
            if callable(record):
                record(f"安装失败: {e}")
            return False
        finally:
            self._downloading = False
            self.download_state["downloading"] = False
            for path in (staging,):
                if path and path.exists():
                    shutil.rmtree(path, ignore_errors=True)

    # ------------------------------------------------------------------ #
    # Archive helpers (blocking; called via asyncio.to_thread)
    # ------------------------------------------------------------------ #

    @staticmethod
    def _sha256_file(path: Path) -> str:
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 256), b""):
                digest.update(chunk)
        return digest.hexdigest()

    async def _verify_archive(self, archive: Path) -> bool:
        def _check() -> bool:
            try:
                if archive.name.lower().endswith(".zip"):
                    with zipfile.ZipFile(archive) as zf:
                        bad = zf.testzip()
                        if bad is not None:
                            self._log(f"[install] [err] zip 内文件损坏: {bad}", "error")
                            return False
                        names = zf.namelist()
                else:
                    with tarfile.open(archive, "r:gz") as tf:
                        members = tf.getmembers()
                        if len(members) > MAX_ARCHIVE_MEMBERS:
                            self._log("[install] [err] 压缩包条目过多，拒绝解压", "error")
                            return False
                        total = sum(m.size for m in members if m.isfile())
                        if total > MAX_UNPACKED_BYTES:
                            self._log("[install] [err] 解压体积异常，拒绝解压", "error")
                            return False
                        names = [m.name for m in members]
                if not any(n.replace("\\", "/").endswith("index.mjs") for n in names):
                    self._log("[install] [err] 压缩包内没有 index.mjs", "error")
                    return False
                return True
            except Exception as e:
                self._log(f"[install] [err] 压缩包无效: {e}", "error")
                return False

        return await asyncio.to_thread(_check)

    def _extract_archive(self, archive: Path, target: Path) -> None:
        target.mkdir(parents=True, exist_ok=True)
        if archive.name.lower().endswith(".zip"):
            with zipfile.ZipFile(archive) as zf:
                for info in zf.infolist():
                    self._safe_zip_member(info, target, zf)
        else:
            with tarfile.open(archive, "r:gz") as tf:
                try:
                    tf.extractall(target, filter="data")  # Python 3.12+
                except TypeError:
                    for member in tf.getmembers():
                        if member.name.startswith(("/", "\\")) or ".." in Path(member.name).parts:
                            continue
                        tf.extract(member, target)
        # Ensure launcher / node are executable on POSIX.
        if not IS_WINDOWS:
            for path in target.rglob("*"):
                if path.is_file() and (path.name in ("launcher.sh", "node") or path.suffix == ".sh"):
                    try:
                        path.chmod(path.stat().st_mode | 0o555)
                    except Exception:
                        pass

    @staticmethod
    def _safe_zip_member(info: zipfile.ZipInfo, target: Path, zf: zipfile.ZipFile) -> None:
        name = info.filename.replace("\\", "/")
        if name.startswith("/") or ".." in Path(name).parts:
            return
        destination = target / name
        try:
            destination.resolve().relative_to(target.resolve())
        except Exception:
            return
        if name.endswith("/"):
            destination.mkdir(parents=True, exist_ok=True)
            return
        destination.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(info) as src, open(destination, "wb") as dst:
            shutil.copyfileobj(src, dst)

    @staticmethod
    def _locate_payload_root(staging: Path) -> Optional[Path]:
        def is_root(path: Path) -> bool:
            try:
                return (path / "index.mjs").is_file()
            except OSError:
                return False

        if is_root(staging):
            return staging
        try:
            children = [c for c in staging.iterdir() if c.is_dir()]
        except OSError:
            return None
        if len(children) == 1 and is_root(children[0]):
            return children[0]
        for child in children:
            if is_root(child):
                return child
        for child in children:
            try:
                for sub in child.iterdir():
                    if sub.is_dir() and is_root(sub):
                        return sub
            except OSError:
                continue
        return None

    def _apply_payload(self, payload_root: Path) -> None:
        """Move a fresh payload over the install dir, preserving user state."""
        self.install_dir.mkdir(parents=True, exist_ok=True)
        payload_names = {entry.name for entry in payload_root.iterdir()}

        # Remove what the new release ships plus what the previous release
        # declared, but never touch user-created files (config/, data/, logs/…).
        managed = set(payload_names)
        try:
            import json

            old_release = self.install_dir / "release.json"
            if old_release.is_file():
                with open(old_release, "r", encoding="utf-8-sig") as fh:
                    old_meta = json.load(fh)
                entries = old_meta.get("entries") if isinstance(old_meta, dict) else None
                if isinstance(entries, list):
                    managed.update(str(name).split("/")[0] for name in entries if name)
        except Exception:
            pass

        # Forget the old release.json's *contents* before deleting it; the new
        # payload supplies a fresh one.
        for entry in list(self.install_dir.iterdir()):
            if entry.name not in managed:
                continue
            try:
                if entry.is_dir():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink()
            except Exception as e:
                self._log(f"[install] [warn] 清理旧文件 {entry.name} 失败: {e}", "warning")

        for entry in payload_root.iterdir():
            destination = self.install_dir / entry.name
            try:
                if destination.exists():
                    if destination.is_dir():
                        shutil.rmtree(destination, ignore_errors=True)
                    else:
                        destination.unlink()
            except Exception:
                pass
            shutil.move(str(entry), str(destination))

        if not IS_WINDOWS:
            for path in self.install_dir.rglob("*"):
                if path.is_file() and (path.name in ("launcher.sh", "node") or path.suffix == ".sh"):
                    try:
                        path.chmod(path.stat().st_mode | 0o555)
                    except Exception:
                        pass

    # ------------------------------------------------------------------ #
    # Installed release info
    # ------------------------------------------------------------------ #

    def read_installed_release(self) -> Dict[str, Any]:
        data = {}
        path = self.install_dir / "release.json"
        if path.is_file():
            try:
                import json

                with open(path, "r", encoding="utf-8-sig") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict):
                    data.update(loaded)
            except Exception:
                pass
        if not data:
            pkg = self.install_dir / "package.json"
            if pkg.is_file():
                try:
                    import json

                    with open(pkg, "r", encoding="utf-8-sig") as fh:
                        loaded = json.load(fh)
                    if isinstance(loaded, dict):
                        data.update(
                            {
                                "version": loaded.get("version"),
                                "name": loaded.get("name"),
                                "target": None,
                            }
                        )
                except Exception:
                    pass
        return data

    # ------------------------------------------------------------------ #
    # Node runtime diagnostics
    # ------------------------------------------------------------------ #

    def resolve_node_runtime(self) -> Dict[str, Any]:
        bundled = None
        for candidate in (
            self.install_dir / ("node.exe" if IS_WINDOWS else "node"),
            self.install_dir / "bin" / "node",
        ):
            try:
                if candidate.is_file():
                    bundled = str(candidate)
                    break
            except OSError:
                continue
        system = find_node_executable(None)
        chosen = bundled or system
        version = node_version_tuple(chosen) if chosen else None
        return {
            "bundled": bundled,
            "system": system,
            "chosen": chosen,
            "version": version,
            "version_text": node_version_text(version),
            "supported": is_supported_node(version),
        }
