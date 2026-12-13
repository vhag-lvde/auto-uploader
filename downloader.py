"""
Multi-Protocol Downloader for 1TamilMV Auto-Bot
===============================================
Supports:
1. Real-Debrid (`REAL_DEBRID_API`) instant magnet -> direct HTTP links (recommended for Koyeb/cloud!)
2. qBittorrent (`QBIT_HOST`)
3. aria2p RPC (`ARIA2_HOST`)
4. aria2c CLI (with live trackers & progress hooks)
5. Direct HTTP streaming (`requests` / `curl_cffi`) + `yt-dlp` fallback
"""

import asyncio
from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import re
import shutil
import time
from typing import Any, Callable
from urllib.parse import unquote, urlparse

import requests

from seedr_client import cleanup_seedr_cloud_sync, is_seedr_configured, seedr_fetch_direct_urls

try:
    from cloudscraper import create_scraper
except ImportError:
    create_scraper = None

try:
    from curl_cffi import requests as _cffi_requests
except ImportError:
    _cffi_requests = None

try:
    import aria2p
except ImportError:
    aria2p = None

try:
    import qbittorrentapi
except ImportError:
    qbittorrentapi = None

logger = logging.getLogger("tamilmv.downloader")

VIDEO_EXTENSIONS = {".mkv", ".mp4", ".avi", ".mov", ".webm", ".m4v", ".ts"}
ARCHIVE_EXTENSIONS = {".zip", ".rar", ".7z"}
ALLOWED_MEDIA_EXTENSIONS = VIDEO_EXTENSIONS | ARCHIVE_EXTENSIONS
_TRACKERS_CACHE: str | None = None


@dataclass
class DownloadResult:
    success: bool
    files: list[Path] = field(default_factory=list)
    backend: str = "none"
    resolved_url: str | None = None
    error: str | None = None


def collect_downloaded_files(output_dir: Path, max_file_mb: int = 2000) -> list[Path]:
    if not output_dir.exists():
        return []
    max_bytes = max_file_mb * 1024 * 1024 if max_file_mb > 0 else None
    found: list[Path] = []
    for p in output_dir.rglob("*"):
        if not p.is_file() or p.suffix.lower() not in ALLOWED_MEDIA_EXTENSIONS:
            continue
        sz = p.stat().st_size
        if sz <= 0 or (max_bytes and sz > max_bytes):
            continue
        found.append(p)
    found.sort(key=lambda x: x.stat().st_size, reverse=True)
    return found


def _fetch_trackers() -> str:
    global _TRACKERS_CACHE
    if _TRACKERS_CACHE is not None:
        return _TRACKERS_CACHE
    try:
        r = requests.get("https://ngosang.github.io/trackerslist/trackers_all_http.txt", timeout=6)
        if r.status_code == 200:
            t = ",".join(line.strip() for line in r.text.splitlines() if line.strip())
            if t:
                _TRACKERS_CACHE = t
                return t
    except Exception:
        pass
    _TRACKERS_CACHE = ""
    return ""


def _resolve_real_debrid_magnet(magnet: str) -> list[tuple[str, int]]:
    token = (os.getenv("REAL_DEBRID_API") or "").strip()
    if not token or not magnet.startswith("magnet:"):
        return []

    req_fn = create_scraper().request if create_scraper is not None else requests.request
    try:
        resp = req_fn(
            "POST",
            f"https://api.real-debrid.com/rest/1.0/torrents/addMagnet?auth_token={token}",
            data={"magnet": magnet},
            timeout=15,
        )
        if resp.status_code != 201:
            return []
        tid = resp.json()["id"]
    except Exception as exc:
        logger.warning("Real-Debrid addMagnet error: %s", exc)
        return []

    def _cleanup():
        try:
            req_fn("DELETE", f"https://api.real-debrid.com/rest/1.0/torrents/delete/{tid}?auth_token={token}", timeout=10)
        except Exception:
            pass

    try:
        sel = req_fn(
            "POST",
            f"https://api.real-debrid.com/rest/1.0/torrents/selectFiles/{tid}?auth_token={token}",
            data={"files": "all"},
            timeout=15,
        )
        if sel.status_code not in (202, 204):
            _cleanup()
            return []

        max_wait = int(os.getenv("RD_WAIT_SECONDS", "25") or "25")
        waited = 0.0
        info: dict = {}
        while waited <= max_wait:
            r_info = req_fn(
                "GET",
                f"https://api.real-debrid.com/rest/1.0/torrents/info/{tid}?auth_token={token}",
                timeout=15,
            )
            if r_info.status_code != 200:
                _cleanup()
                return []
            info = r_info.json()
            status = (info.get("status") or "").lower()
            if info.get("links"):
                break
            if status in {"magnet_error", "error", "virus", "dead"}:
                _cleanup()
                return []
            time.sleep(1.5)
            waited += 1.5

        links = info.get("links") or []
        if not links:
            _cleanup()
            return []

        resolved: list[tuple[str, int]] = []
        for link in links:
            un = req_fn(
                "POST",
                f"https://api.real-debrid.com/rest/1.0/unrestrict/link?auth_token={token}",
                data={"link": link},
                timeout=15,
            )
            if un.status_code == 200:
                d = un.json()
                dl_url = d.get("download")
                fbytes = int(d.get("filesize") or 0)
                fname = str(d.get("filename") or "")
                is_vid = Path(fname).suffix.lower() in VIDEO_EXTENSIONS
                if dl_url and (is_vid or len(links) == 1):
                    resolved.append((dl_url, fbytes))
        resolved.sort(key=lambda x: x[1], reverse=True)
        return resolved
    except Exception as exc:
        logger.warning("Real-Debrid unrestrict error: %s", exc)
        _cleanup()
        return []


def _parse_size_token_bytes(token: str) -> int:
    m = re.match(r"(\d+(?:\.\d+)?)\s*(GiB|GB|MiB|MB|KiB|KB|B)", (token or "").strip(), re.IGNORECASE)
    if not m:
        return 0
    val = float(m.group(1))
    u = m.group(2).lower()
    if u.startswith("g"):
        return int(val * 1024 * 1024 * 1024)
    if u.startswith("m"):
        return int(val * 1024 * 1024)
    if u.startswith("k"):
        return int(val * 1024)
    return int(val)


async def _emit_progress(progress_cb: Callable[[dict], Any] | None, payload: dict) -> None:
    if not progress_cb:
        return
    try:
        res = progress_cb(payload)
        if asyncio.iscoroutine(res):
            await res
    except Exception:
        pass


def _emit_progress_threadsafe(
    progress_cb: Callable[[dict], Any] | None,
    loop: asyncio.AbstractEventLoop | None,
    payload: dict,
) -> None:
    if not progress_cb:
        return
    try:
        if loop and loop.is_running() and asyncio.iscoroutinefunction(progress_cb):
            asyncio.run_coroutine_threadsafe(progress_cb(payload), loop)
    except Exception:
        pass


def _http_stream_download_sync(
    url: str,
    output_dir: Path,
    max_file_mb: int = 2000,
    progress_cb: Callable[[dict], Any] | None = None,
    loop: asyncio.AbstractEventLoop | None = None,
) -> DownloadResult:
    output_dir.mkdir(parents=True, exist_ok=True)
    max_bytes = max_file_mb * 1024 * 1024 if max_file_mb > 0 else None
    headers = {"User-Agent": "Mozilla/5.0"}

    def _run_sess(sess):
        try:
            with sess.get(url, headers=headers, stream=True, timeout=60, allow_redirects=True) as resp:
                resp.raise_for_status()
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if "text/html" in ctype:
                    return DownloadResult(success=False, backend="http_stream", resolved_url=url, error="HTML returned instead of media.")

                clen = resp.headers.get("Content-Length")
                total_bytes = int(clen) if (clen and str(clen).isdigit()) else 0
                if max_bytes and total_bytes > max_bytes:
                    return DownloadResult(
                        success=False,
                        backend="size_limit",
                        resolved_url=url,
                        error=f"File exceeds {max_file_mb} MB limit",
                    )

                cd = resp.headers.get("Content-Disposition") or ""
                m_cd = re.search(r'filename\*?=(?:UTF-8\'\')?["\']?([^"\';\r\n]+)', cd, re.I)
                fname = Path(unquote(m_cd.group(1).strip())).name if m_cd else (unquote(Path(urlparse(str(resp.url)).path).name) or "movie.mkv")
                dest = output_dir / fname

                total = 0
                start_ts = time.monotonic()
                last_emit = 0.0
                with open(dest, "wb") as f:
                    for chunk in resp.iter_content(chunk_size=1024 * 1024):
                        if not chunk:
                            continue
                        total += len(chunk)
                        if max_bytes and total > max_bytes:
                            raise ValueError(f"Exceeded {max_file_mb} MB limit")
                        f.write(chunk)
                        now = time.monotonic()
                        if progress_cb and (now - last_emit >= 2.5 or (total_bytes and total >= total_bytes)):
                            last_emit = now
                            speed = total / max(0.01, now - start_ts)
                            pct = (total * 100.0 / total_bytes) if total_bytes else 0.0
                            _emit_progress_threadsafe(
                                progress_cb,
                                loop,
                                {"current": total, "total": total_bytes, "percent": pct, "speed_bps": speed},
                            )

                if dest.exists() and dest.stat().st_size > 0:
                    return DownloadResult(success=True, files=[dest], backend="http_stream", resolved_url=url)
                return DownloadResult(success=False, backend="http_stream", resolved_url=url, error="Empty file.")
        finally:
            sess.close()

    try:
        return _run_sess(requests.Session())
    except Exception as exc:
        last_err = str(exc)

    if _cffi_requests is not None:
        try:
            return _run_sess(_cffi_requests.Session(impersonate="chrome"))
        except Exception as exc:
            last_err = str(exc)

    return DownloadResult(success=False, backend="http_stream", resolved_url=url, error=last_err)


async def _download_with_aria2_cli(
    uri: str,
    output_dir: Path,
    max_file_mb: int = 2000,
    timeout: int = 3600,
    progress_cb: Callable[[dict], Any] | None = None,
) -> DownloadResult:
    aria2_bin = shutil.which("aria2c")
    if not aria2_bin:
        return DownloadResult(success=False, backend="aria2c_missing", error="aria2c not installed.")

    cmd_args = [
        aria2_bin,
        "--allow-overwrite=true",
        "--auto-file-renaming=true",
        "--continue=true",
        "--max-connection-per-server=10",
        "--split=10",
        "--min-split-size=10M",
        "--check-certificate=false",
        "--content-disposition-default-utf8=true",
        f"--summary-interval={3 if progress_cb else 0}",
        "--dir",
        str(output_dir),
    ]
    if uri.startswith("magnet:") or uri.lower().endswith(".torrent"):
        bt_stop = int(os.getenv("TORRENT_STOP_TIMEOUT", "45"))
        cmd_args.extend([
            "--seed-ratio=0",
            "--seed-time=0",
            "--bt-enable-lpd=true",
            "--bt-detach-seed-only=true",
            f"--bt-stop-timeout={bt_stop}",
            "--peer-id-prefix=-qB4520-",
            "--peer-agent=qBittorrent/4.5.2",
        ])
        trackers = await asyncio.to_thread(_fetch_trackers)
        if trackers:
            cmd_args.append(f"--bt-tracker={trackers}")

    cmd_args.append(uri)
    proc = await asyncio.create_subprocess_exec(
        *cmd_args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out_lines: list[str] = []

    async def _read_out():
        if not proc.stdout:
            return
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            out_lines.append(line)
            if len(out_lines) > 40:
                out_lines.pop(0)
            m = re.search(
                r"(\d+(?:\.\d+)?(?:GiB|MiB|KiB|GB|MB|KB|B))/(\d+(?:\.\d+)?(?:GiB|MiB|KiB|GB|MB|KB|B))\((\d+)%\).*?DL:([^\s\]]+)(?:.*?ETA:([^\s\]]+))?",
                line,
                re.I,
            )
            if m and progress_cb:
                await _emit_progress(
                    progress_cb,
                    {
                        "current": _parse_size_token_bytes(m.group(1)),
                        "total": _parse_size_token_bytes(m.group(2)),
                        "percent": float(m.group(3)),
                        "speed_bps": float(_parse_size_token_bytes(m.group(4))),
                        "eta": m.group(5) or "",
                    },
                )

    async def _read_err():
        if not proc.stderr:
            return ""
        return (await proc.stderr.read()).decode("utf-8", errors="replace")

    try:
        _, stderr_txt = await asyncio.wait_for(asyncio.gather(_read_out(), _read_err()), timeout=timeout)
        await proc.wait()
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return DownloadResult(success=False, backend="aria2c", resolved_url=uri, error="aria2c timed out.")

    files = collect_downloaded_files(output_dir, max_file_mb=max_file_mb)
    if (proc.returncode or 0) == 0 and files:
        return DownloadResult(success=True, files=files, backend="aria2c", resolved_url=uri)

    # Clean up oversized files if aria2c downloaded > limit
    max_bytes = max_file_mb * 1024 * 1024
    for p in list(output_dir.rglob("*")):
        if p.is_file() and max_file_mb > 0 and p.stat().st_size > max_bytes:
            p.unlink(missing_ok=True)
            return DownloadResult(success=False, backend="size_limit", resolved_url=uri, error=f"File exceeds {max_file_mb} MB")

    err_msg = (stderr_txt or "\n".join(out_lines) or f"aria2c exited {proc.returncode}").strip()[-400:]
    return DownloadResult(success=False, files=files, backend="aria2c", resolved_url=uri, error=err_msg)


async def download_magnet_or_torrent(
    uri: str,
    output_dir: Path,
    max_file_mb: int = 2000,
    timeout: int = 3600,
    progress_cb: Callable[[dict], Any] | None = None,
) -> DownloadResult:
    output_dir.mkdir(parents=True, exist_ok=True)
    loop = asyncio.get_running_loop()

    # 1. Real-Debrid instant HTTP unrestrict if configured
    if uri.startswith("magnet:") and os.getenv("REAL_DEBRID_API"):
        rd_links = await asyncio.to_thread(_resolve_real_debrid_magnet, uri)
        for direct_url, fbytes in rd_links:
            if max_file_mb > 0 and fbytes > max_file_mb * 1024 * 1024:
                continue
            if shutil.which("aria2c"):
                res = await _download_with_aria2_cli(direct_url, output_dir, max_file_mb=max_file_mb, timeout=timeout, progress_cb=progress_cb)
                if res.success:
                    res.backend = "real_debrid+aria2c"
                    return res
            res = await asyncio.to_thread(_http_stream_download_sync, direct_url, output_dir, max_file_mb, progress_cb, loop)
            if res.success:
                res.backend = "real_debrid+http"
                return res

    # 2. Seedr.cc cloud torrent leech (free 2GB) if configured
    if uri.startswith("magnet:") and is_seedr_configured():
        seedr_lock, seedr_items, seedr_err = await seedr_fetch_direct_urls(uri, max_file_mb=max_file_mb)
        if seedr_lock is not None:
            try:
                for direct_url, _, _ in seedr_items:
                    if shutil.which("aria2c"):
                        res = await _download_with_aria2_cli(direct_url, output_dir, max_file_mb=max_file_mb, timeout=timeout, progress_cb=progress_cb)
                        if res.success:
                            res.backend = "seedr+aria2c"
                            return res
                    res = await asyncio.to_thread(_http_stream_download_sync, direct_url, output_dir, max_file_mb, progress_cb, loop)
                    if res.success:
                        res.backend = "seedr+http"
                        return res
            finally:
                await asyncio.to_thread(cleanup_seedr_cloud_sync)
                seedr_lock.release()
        elif seedr_err:
            logger.warning("Seedr.cc magnet failed: %s", seedr_err)

    # 3. Optional qBittorrent
    qbit_host = os.getenv("QBIT_HOST")
    if qbit_host and qbittorrentapi is not None:
        try:
            qbit_port = int(os.getenv("QBIT_PORT", "8080"))
            qbit_user = os.getenv("QBIT_USER", "admin")
            qbit_pass = os.getenv("QBIT_PASS", "adminadmin")
            tag = f"tmv_{output_dir.name}"

            def _add():
                c = qbittorrentapi.Client(host=qbit_host, port=qbit_port, username=qbit_user, password=qbit_pass)
                c.auth_log_in()
                c.torrents_add(urls=uri, save_path=str(output_dir), tags=tag, ratio_limit=0, seeding_time_limit=0)
                return c

            qb = await asyncio.to_thread(_add)
            elapsed = 0
            while elapsed < timeout:
                infos = await asyncio.to_thread(qb.torrents_info, tag=tag)
                if infos:
                    t = infos[0]
                    await _emit_progress(
                        progress_cb,
                        {
                            "current": int(getattr(t, "completed", 0) or 0),
                            "total": int(getattr(t, "total_size", 0) or 0),
                            "percent": float(getattr(t, "progress", 0.0) or 0.0) * 100.0,
                            "speed_bps": float(getattr(t, "dlspeed", 0) or 0),
                            "eta": int(getattr(t, "eta", 0) or 0),
                        },
                    )
                    if t.progress >= 1.0 or t.state in {"uploading", "stalledUP", "pausedUP", "stoppedUP"}:
                        files = collect_downloaded_files(output_dir, max_file_mb=max_file_mb)
                        await asyncio.to_thread(qb.torrents_delete, delete_files=False, torrent_hashes=t.hash)
                        return DownloadResult(success=bool(files), files=files, backend="qbittorrent", resolved_url=uri)
                await asyncio.sleep(4)
                elapsed += 4
        except Exception as exc:
            logger.warning("qBittorrent fallback failed: %s", exc)

    # 3. aria2c CLI P2P fallback
    return await _download_with_aria2_cli(uri, output_dir, max_file_mb=max_file_mb, timeout=timeout, progress_cb=progress_cb)
