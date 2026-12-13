"""Process supervisor with health probing, backoff keep-alive, load-yield, and log tailing."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import signal
import socket
import ssl
import subprocess
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from .registry import BackendRegistry, BackendSpec
from .system_metrics import SystemMetrics, SystemMetricsCollector, evaluate_load_recovery, evaluate_load_yield

log = logging.getLogger("astrbot_plugin_backend_keeper.supervisor")

MAX_LOG_BYTES = 2 * 1024 * 1024
BACKOFF_STEPS = (2.0, 5.0, 10.0, 20.0, 30.0)

try:
    import psutil  # type: ignore
except Exception:  # pragma: no cover
    psutil = None  # type: ignore


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _probe_tcp(host: str, port: int, timeout: float = 1.5) -> bool:
    if port <= 0:
        return False
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _probe_http(url: str, timeout: float = 2.0) -> tuple[bool, int, int, str]:
    """Return (ok, http_status, latency_ms, detail). Never follows redirects, caps read."""
    started = time.monotonic()
    parsed = urllib.parse.urlsplit(url)
    handlers: list[Any] = [_NoRedirect()]
    if parsed.scheme == "https" and (parsed.hostname or "").lower() in {"127.0.0.1", "localhost", "::1"}:
        handlers.append(urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, method="GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            _ = resp.read(2048)
            ms = int((time.monotonic() - started) * 1000)
            code = int(getattr(resp, "status", 200))
            return (200 <= code < 400), code, ms, f"HTTP {code}"
    except urllib.error.HTTPError as exc:
        ms = int((time.monotonic() - started) * 1000)
        return False, int(exc.code), ms, f"HTTP {exc.code}"
    except Exception as exc:
        ms = int((time.monotonic() - started) * 1000)
        return False, 0, ms, str(exc)[:120]


def _collect_descendants(pid: int) -> list[Any]:
    if psutil is None:
        return []
    try:
        parent = psutil.Process(pid)
        return parent.children(recursive=True)
    except Exception:
        return []


def _estimate_proc_mem_percent(pid: int) -> float:
    if psutil is None:
        return 0.0
    try:
        parent = psutil.Process(pid)
        procs = [parent] + parent.children(recursive=True)
        rss = 0
        for p in procs:
            try:
                rss += int(p.memory_info().rss)
            except Exception:
                pass
        total = int(psutil.virtual_memory().total)
        if total <= 0:
            return 0.0
        return round(min(100.0, max(0.0, rss / total * 100.0)), 1)
    except Exception:
        return 0.0


@dataclass
class _RuntimeState:
    proc: subprocess.Popen[Any] | None = None
    log_fh: Any = None
    desired_running: bool = False
    started_at: float = 0.0
    last_exit_code: int | None = None
    last_exit_at: float = 0.0
    restart_count: int = 0
    consecutive_failures: int = 0
    next_restart_at: float = 0.0
    last_error: str = ""
    health_ok: bool | None = None
    health_code: int = 0
    health_ms: int = 0
    health_detail: str = ""
    health_checked_at: float = 0.0
    port_open: bool = False
    # High-load auto-yield runtime state
    yielded_by_load: bool = False
    yield_reason: str = ""
    recover_blocked_reason: str = ""
    yielded_at: float = 0.0
    yield_count: int = 0
    high_load_since: float = 0.0
    low_load_since: float = 0.0
    observed_cpu_delta: float = 0.0
    observed_gpu_delta: float = 0.0
    observed_memory_delta: float = 0.0


class BackendSupervisor:
    """Manages child processes for all registered backends with keep-alive & load-yield."""

    def __init__(
        self,
        registry: BackendRegistry,
        logs_dir: Path,
        *,
        check_interval: float = 5.0,
        metrics_collector: SystemMetricsCollector | None = None,
    ) -> None:
        self.registry = registry
        self.logs_dir = Path(logs_dir)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.check_interval = max(2.0, min(60.0, float(check_interval or 5.0)))
        self.metrics_collector = metrics_collector or SystemMetricsCollector(min_interval=1.5)
        self._last_metrics: SystemMetrics | None = None
        self._states: dict[str, _RuntimeState] = {}
        self._lock = asyncio.Lock()
        self._watchdog_task: asyncio.Task[Any] | None = None
        self._stopped = False
        for spec in self.registry.list_specs():
            self._states.setdefault(spec.id, _RuntimeState())

    def _state(self, backend_id: str) -> _RuntimeState:
        return self._states.setdefault(backend_id, _RuntimeState())

    def _effective_deltas(self, spec: BackendSpec, st: _RuntimeState) -> dict[str, float]:
        ly = spec.load_yield
        return {
            "cpu": round(float(ly.cpu_delta if ly.cpu_delta is not None else st.observed_cpu_delta), 1),
            "gpu": round(float(ly.gpu_delta if ly.gpu_delta is not None else st.observed_gpu_delta), 1),
            "memory": round(float(ly.memory_delta if ly.memory_delta is not None else st.observed_memory_delta), 1),
        }

    def _log_path(self, backend_id: str) -> Path:
        return self.logs_dir / f"{backend_id}.log"

    def _append_log_marker(self, backend_id: str, message: str) -> None:
        try:
            path = self._log_path(backend_id)
            self._rotate_log_if_needed(path)
            stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
            with open(path, "ab") as fh:
                fh.write(f"\n--- [{stamp}] {message} ---\n".encode("utf-8"))
        except OSError:
            pass

    def _rotate_log_if_needed(self, path: Path) -> None:
        try:
            if path.is_file() and path.stat().st_size > MAX_LOG_BYTES:
                bak = path.with_suffix(".log.1")
                if bak.exists():
                    bak.unlink()
                path.rename(bak)
        except OSError:
            pass

    async def start_watchdog(self, *, auto_start: bool = True) -> None:
        self._stopped = False
        if auto_start:
            for spec in self.registry.list_specs():
                if spec.auto_start:
                    try:
                        await self.start_backend(spec.id)
                    except Exception as exc:
                        log.warning("[backend-keeper] auto_start %s failed: %s", spec.id, exc)
        if self._watchdog_task is None or self._watchdog_task.done():
            self._watchdog_task = asyncio.create_task(self._watchdog_loop(), name="backend-keeper:watchdog")

    async def shutdown(self) -> None:
        self._stopped = True
        task = self._watchdog_task
        self._watchdog_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        for bid in list(self._states.keys()):
            try:
                await self.stop_backend(bid, preserve_desired=False)
            except Exception as exc:
                log.warning("[backend-keeper] shutdown stop %s failed: %s", bid, exc)

    def _is_proc_alive(self, st: _RuntimeState) -> bool:
        return st.proc is not None and st.proc.poll() is None

    def _close_log(self, st: _RuntimeState) -> None:
        if st.log_fh is not None:
            try:
                st.log_fh.close()
            except Exception:
                pass
            st.log_fh = None

    def _spawn_locked(self, spec: BackendSpec, st: _RuntimeState, *, reason: str = "start") -> None:
        if not spec.command:
            raise ValueError("启动命令为空")
        exe = spec.command[0]
        if os.path.sep in exe and not Path(exe).exists():
            raise FileNotFoundError(f"找不到可执行文件: {exe}")
        cwd = spec.cwd or None
        if cwd and not Path(cwd).is_dir():
            raise FileNotFoundError(f"找不到工作目录: {cwd}")
        env = os.environ.copy()
        env.update(spec.env)
        log_path = self._log_path(spec.id)
        self._rotate_log_if_needed(log_path)
        self._close_log(st)
        fh = open(log_path, "ab")
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
        fh.write(f"\n--- [{stamp}] {reason} {spec.id}: {spec.command} ---\n".encode("utf-8"))
        fh.flush()
        try:
            proc = subprocess.Popen(
                spec.command,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=fh,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except Exception:
            fh.close()
            raise
        st.proc = proc
        st.log_fh = fh
        st.started_at = time.time()
        st.last_error = ""
        st.next_restart_at = 0.0
        log.info("[backend-keeper] %s %s pid=%s", reason, spec.id, proc.pid)

    async def _terminate_proc_locked(self, st: _RuntimeState) -> None:
        """Cleanly terminate the managed process group and any escaped child processes."""
        proc = st.proc
        if proc is not None and proc.poll() is None:
            descendants = _collect_descendants(proc.pid)
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass
            for child in descendants:
                try:
                    if child.is_running():
                        child.terminate()
                except Exception:
                    pass

            for _ in range(25):
                if proc.poll() is not None:
                    break
                await asyncio.sleep(0.2)

            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=2.0)
                except Exception:
                    pass

            for child in descendants:
                try:
                    if child.is_running():
                        child.kill()
                except Exception:
                    pass
            st.last_exit_code = proc.returncode
            st.last_exit_at = time.time()
        st.proc = None
        self._close_log(st)
        st.health_ok = None
        st.health_code = 0

    async def start_backend(self, backend_id: str) -> dict[str, Any]:
        spec = self.registry.get(backend_id)
        if spec is None:
            raise KeyError(f"未找到后端: {backend_id}")
        async with self._lock:
            st = self._state(spec.id)
            st.desired_running = True
            st.yielded_by_load = False
            st.yield_reason = ""
            st.recover_blocked_reason = ""
            st.yielded_at = 0.0
            st.high_load_since = 0.0
            st.low_load_since = 0.0
            if self._is_proc_alive(st):
                pass
            else:
                if spec.port > 0 and await asyncio.to_thread(_probe_tcp, "127.0.0.1", spec.port, 0.8):
                    st.last_error = f"端口 {spec.port} 已被外部进程占用，未重复启动"
                else:
                    try:
                        self._spawn_locked(spec, st, reason="start")
                    except Exception as exc:
                        st.last_error = str(exc)
                        st.desired_running = False
                        raise
        await asyncio.sleep(0.4)
        await self.probe_one(spec.id)
        return self.snapshot_one(spec.id)

    async def stop_backend(self, backend_id: str, *, preserve_desired: bool = False) -> dict[str, Any]:
        spec = self.registry.get(backend_id)
        st = self._state(backend_id)
        async with self._lock:
            if not preserve_desired:
                st.desired_running = False
                st.next_restart_at = 0.0
                st.consecutive_failures = 0
                st.yielded_by_load = False
                st.yield_reason = ""
                st.recover_blocked_reason = ""
                st.yielded_at = 0.0
                st.high_load_since = 0.0
                st.low_load_since = 0.0
            await self._terminate_proc_locked(st)
            st.health_detail = "已停止"
        if spec is not None:
            await self.probe_one(spec.id)
            return self.snapshot_one(spec.id)
        return {"id": backend_id, "status": "stopped"}

    async def restart_backend(self, backend_id: str) -> dict[str, Any]:
        await self.stop_backend(backend_id, preserve_desired=False)
        return await self.start_backend(backend_id)

    async def set_keep_alive(self, backend_id: str, enabled: bool) -> dict[str, Any]:
        spec = self.registry.get(backend_id)
        if spec is None:
            raise KeyError(f"未找到后端: {backend_id}")
        spec.keep_alive = bool(enabled)
        self.registry.upsert(spec)
        return self.snapshot_one(spec.id)

    async def set_load_yield_enabled(self, backend_id: str, enabled: bool) -> dict[str, Any]:
        spec = self.registry.get(backend_id)
        if spec is None:
            raise KeyError(f"未找到后端: {backend_id}")
        raw = spec.to_dict()
        raw_ly = dict(raw.get("load_yield") or {})
        raw_ly["enabled"] = bool(enabled)
        raw["load_yield"] = raw_ly
        return await self.upsert_spec(raw)

    async def upsert_spec(self, raw: dict[str, Any]) -> dict[str, Any]:
        spec = BackendSpec.from_dict(raw)
        self.registry.upsert(spec)
        st = self._state(spec.id)
        st.high_load_since = 0.0
        st.low_load_since = 0.0
        if not spec.load_yield.enabled and st.yielded_by_load:
            st.yielded_by_load = False
            st.yield_reason = ""
            st.recover_blocked_reason = ""
        await self.probe_one(spec.id)
        return self.snapshot_one(spec.id)

    async def delete_spec(self, backend_id: str) -> dict[str, Any]:
        spec = self.registry.get(backend_id)
        if spec is None:
            raise KeyError(f"未找到后端: {backend_id}")
        await self.stop_backend(spec.id)
        self.registry.delete(spec.id)
        self._states.pop(spec.id, None)
        return {"deleted": spec.id}

    async def start_all(self) -> list[dict[str, Any]]:
        results = []
        for spec in self.registry.list_specs():
            try:
                results.append(await self.start_backend(spec.id))
            except Exception as exc:
                log.warning("[backend-keeper] start_all %s failed: %s", spec.id, exc)
                results.append(self.snapshot_one(spec.id))
        return results

    async def stop_all(self) -> list[dict[str, Any]]:
        results = []
        for spec in self.registry.list_specs():
            results.append(await self.stop_backend(spec.id))
        return results

    async def probe_one(self, backend_id: str) -> None:
        spec = self.registry.get(backend_id)
        if spec is None:
            return
        st = self._state(spec.id)
        port_open = await asyncio.to_thread(_probe_tcp, "127.0.0.1", spec.port, 1.0) if spec.port > 0 else False
        st.port_open = port_open
        if spec.health_url:
            ok, code, ms, detail = await asyncio.to_thread(_probe_http, spec.health_url, 2.0)
            st.health_ok = ok
            st.health_code = code
            st.health_ms = ms
            st.health_detail = detail
            st.health_checked_at = time.time()
        else:
            st.health_ok = port_open if spec.port > 0 else self._is_proc_alive(st)
            st.health_code = 0
            st.health_ms = 0
            st.health_detail = "端口监听中" if port_open else ("进程运行中" if self._is_proc_alive(st) else "未运行")
            st.health_checked_at = time.time()

    async def refresh_metrics(self, *, force: bool = False) -> SystemMetrics:
        snap = await asyncio.to_thread(self.metrics_collector.collect, force=force)
        self._last_metrics = snap
        return snap

    async def _watchdog_loop(self) -> None:
        while not self._stopped:
            try:
                await self.tick_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("[backend-keeper] watchdog tick error")
            await asyncio.sleep(self.check_interval)

    async def tick_once(self) -> None:
        now = time.time()
        specs = self.registry.list_specs()
        metrics: SystemMetrics | None = None
        if any(s.load_yield.enabled for s in specs):
            metrics = await self.refresh_metrics(force=True)

        for spec in specs:
            st = self._state(spec.id)
            async with self._lock:
                # 1. Reap exited managed process
                if st.proc is not None:
                    rc = st.proc.poll()
                    if rc is not None:
                        st.last_exit_code = rc
                        st.last_exit_at = now
                        st.proc = None
                        self._close_log(st)
                        if st.desired_running and spec.keep_alive and not st.yielded_by_load:
                            uptime = now - st.started_at if st.started_at else 0.0
                            if uptime >= 60.0:
                                st.consecutive_failures = 0
                            delay = BACKOFF_STEPS[min(st.consecutive_failures, len(BACKOFF_STEPS) - 1)]
                            st.consecutive_failures += 1
                            st.next_restart_at = now + delay
                            st.last_error = f"进程异常退出（code={rc}），将在 {int(delay)}s 后自动拉起"
                            log.warning("[backend-keeper] %s exited rc=%s; restart in %.1fs", spec.id, rc, delay)
                    elif st.started_at and (now - st.started_at) >= 60.0:
                        st.consecutive_failures = 0

                # 2. High-load auto-yield & headroom-checked recovery (reusing recover_debounce_seconds)
                if spec.load_yield.enabled and metrics is not None:
                    high_load, reason = evaluate_load_yield(spec.load_yield, metrics)
                    deltas = self._effective_deltas(spec, st)
                    if st.yielded_by_load:
                        can_recover, block_reason, _ = evaluate_load_recovery(spec.load_yield, metrics, deltas)
                        if not can_recover:
                            st.low_load_since = 0.0
                            st.recover_blocked_reason = block_reason
                            if high_load and reason:
                                st.yield_reason = reason
                        else:
                            st.high_load_since = 0.0
                            st.recover_blocked_reason = ""
                            if st.low_load_since <= 0.0:
                                st.low_load_since = now
                            if (now - st.low_load_since) >= spec.load_yield.recover_debounce_seconds:
                                st.low_load_since = 0.0
                                st.next_restart_at = 0.0
                                if not st.desired_running:
                                    st.yielded_by_load = False
                                    st.yield_reason = ""
                                elif st.proc is None:
                                    if spec.port > 0 and await asyncio.to_thread(_probe_tcp, "127.0.0.1", spec.port, 0.8):
                                        st.recover_blocked_reason = f"端口 {spec.port} 已有外部进程监听，等待重新检查"
                                        st.last_error = f"高负载恢复唤起失败：端口 {spec.port} 已有外部进程监听"
                                    else:
                                        try:
                                            self._spawn_locked(spec, st, reason="load-yield-recover")
                                            st.yielded_by_load = False
                                            st.yield_reason = ""
                                            st.recover_blocked_reason = ""
                                            st.restart_count += 1
                                        except Exception as exc:
                                            st.yielded_by_load = True
                                            st.low_load_since = 0.0
                                            st.recover_blocked_reason = f"上次唤起失败，等待余量重新满足限制: {exc}"
                                            st.last_error = f"高负载恢复拉起失败（等待余量重新满足三阈值限制）: {exc}"
                    else:
                        if self._is_proc_alive(st) or st.desired_running:
                            if high_load:
                                st.low_load_since = 0.0
                                if st.high_load_since <= 0.0:
                                    st.high_load_since = now
                                if (now - st.high_load_since) >= spec.load_yield.yield_debounce_seconds:
                                    before_metrics = metrics
                                    proc_mem_pct = _estimate_proc_mem_percent(st.proc.pid) if self._is_proc_alive(st) and st.proc is not None else 0.0
                                    st.high_load_since = 0.0
                                    st.low_load_since = 0.0
                                    st.yielded_by_load = True
                                    st.yield_reason = reason
                                    st.recover_blocked_reason = ""
                                    st.yielded_at = now
                                    st.yield_count += 1
                                    st.next_restart_at = 0.0
                                    st.consecutive_failures = 0
                                    self._append_log_marker(spec.id, f"load-yield unload {spec.id}: {reason}")
                                    await self._terminate_proc_locked(st)
                                    await asyncio.sleep(0.25)
                                    after_metrics = await self.refresh_metrics(force=True)
                                    if before_metrics.cpu_percent is not None and after_metrics.cpu_percent is not None:
                                        d_cpu = round(max(0.0, before_metrics.cpu_percent - after_metrics.cpu_percent), 1)
                                        if d_cpu > 0:
                                            st.observed_cpu_delta = d_cpu
                                    if before_metrics.gpu_percent is not None and after_metrics.gpu_percent is not None:
                                        d_gpu = round(max(0.0, before_metrics.gpu_percent - after_metrics.gpu_percent), 1)
                                        if d_gpu > 0:
                                            st.observed_gpu_delta = d_gpu
                                    d_mem = 0.0
                                    if before_metrics.memory_percent is not None and after_metrics.memory_percent is not None:
                                        d_mem = round(max(0.0, before_metrics.memory_percent - after_metrics.memory_percent), 1)
                                    d_mem = round(max(d_mem, proc_mem_pct), 1)
                                    if d_mem > 0:
                                        st.observed_memory_delta = d_mem
                                    st.health_detail = "高负载已卸载"
                                    st.last_error = f"系统高负载已自动卸载让路（{reason}）"
                                    log.info(
                                        "[backend-keeper] load-yield unloaded %s (%s, observed_deltas=cpu:%.1f%% gpu:%.1f%% mem:%.1f%%)",
                                        spec.id,
                                        reason,
                                        st.observed_cpu_delta,
                                        st.observed_gpu_delta,
                                        st.observed_memory_delta,
                                    )
                            else:
                                st.high_load_since = 0.0
                        else:
                            st.high_load_since = 0.0
                            st.low_load_since = 0.0
                else:
                    st.high_load_since = 0.0
                    st.low_load_since = 0.0
                    if st.yielded_by_load:
                        st.yielded_by_load = False
                        st.yield_reason = ""
                        st.recover_blocked_reason = ""

                # 3. Normal keep-alive restart (when load_yield is enabled, also check headroom & debounce on failure)
                if (
                    st.proc is None
                    and st.desired_running
                    and not st.yielded_by_load
                    and spec.keep_alive
                    and now >= st.next_restart_at
                ):
                    if spec.load_yield.enabled and metrics is not None:
                        deltas = self._effective_deltas(spec, st)
                        can_recover, block_reason, _ = evaluate_load_recovery(spec.load_yield, metrics, deltas)
                        if not can_recover:
                            st.yielded_by_load = True
                            st.low_load_since = 0.0
                            st.yield_reason = block_reason
                            st.recover_blocked_reason = block_reason
                            st.last_error = f"余量不足，暂不唤起（{block_reason}）"
                        else:
                            if spec.port > 0 and await asyncio.to_thread(_probe_tcp, "127.0.0.1", spec.port, 0.8):
                                st.yielded_by_load = True
                                st.low_load_since = 0.0
                                st.recover_blocked_reason = f"端口 {spec.port} 已有外部进程监听"
                                st.last_error = f"端口 {spec.port} 已有外部进程监听"
                            else:
                                try:
                                    self._spawn_locked(spec, st, reason="keep-alive-restart")
                                    st.restart_count += 1
                                except Exception as exc:
                                    st.yielded_by_load = True
                                    st.low_load_since = 0.0
                                    st.recover_blocked_reason = f"上次唤起失败，等待余量重新满足限制: {exc}"
                                    st.last_error = f"拉起失败（等待余量重新满足三阈值限制）: {exc}"
                    else:
                        if spec.port > 0 and await asyncio.to_thread(_probe_tcp, "127.0.0.1", spec.port, 0.8):
                            st.last_error = f"端口 {spec.port} 已有外部进程监听"
                        else:
                            try:
                                self._spawn_locked(spec, st, reason="keep-alive-restart")
                                st.restart_count += 1
                            except Exception as exc:
                                delay = BACKOFF_STEPS[min(st.consecutive_failures, len(BACKOFF_STEPS) - 1)]
                                st.consecutive_failures += 1
                                st.next_restart_at = now + delay
                                st.last_error = f"拉起失败: {exc}"
            await self.probe_one(spec.id)

    def read_log_tail(self, backend_id: str, lines: int = 80) -> str:
        path = self._log_path(backend_id)
        if not path.is_file():
            return "暂无运行日志。"
        cap = max(10, min(400, int(lines or 80)))
        try:
            with open(path, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - 65536))
                text = fh.read().decode("utf-8", "replace")
            rows = text.splitlines()
            return "\n".join(rows[-cap:]) or "暂无运行日志。"
        except OSError as exc:
            return f"读取日志失败: {exc}"

    def snapshot_one(self, backend_id: str) -> dict[str, Any]:
        spec = self.registry.get(backend_id)
        if spec is None:
            raise KeyError(f"未找到后端: {backend_id}")
        st = self._state(spec.id)
        alive = self._is_proc_alive(st)
        now = time.time()
        if alive:
            if st.health_ok is True:
                status = "healthy"
                status_label = "运行中 · 健康"
            elif st.started_at and (now - st.started_at) < 4.0:
                status = "starting"
                status_label = "启动中"
            else:
                status = "unhealthy"
                status_label = "运行中 · 探活异常"
        elif st.yielded_by_load:
            status = "yielded"
            status_label = "高负载让路 · 已卸载"
        elif st.port_open and (st.health_ok is True or not spec.health_url):
            status = "external"
            status_label = "外部进程运行中"
        elif st.desired_running and spec.keep_alive:
            status = "restarting"
            status_label = "异常退出 · 等待保活拉起"
        else:
            status = "stopped"
            status_label = "已停止"

        yield_pending_s = 0.0
        if spec.load_yield.enabled and not st.yielded_by_load and st.high_load_since > 0:
            yield_pending_s = round(max(0.0, spec.load_yield.yield_debounce_seconds - (now - st.high_load_since)), 1)
        recover_pending_s = 0.0
        if spec.load_yield.enabled and st.yielded_by_load and st.low_load_since > 0:
            recover_pending_s = round(max(0.0, spec.load_yield.recover_debounce_seconds - (now - st.low_load_since)), 1)

        return {
            **spec.to_dict(),
            "managed_running": alive,
            "desired_running": st.desired_running,
            "pid": st.proc.pid if alive and st.proc is not None else None,
            "status": status,
            "status_label": status_label,
            "uptime_seconds": int(max(0.0, now - st.started_at)) if alive and st.started_at else 0,
            "restart_count": st.restart_count,
            "last_exit_code": st.last_exit_code,
            "last_error": st.last_error,
            "port_open": st.port_open,
            "health_ok": st.health_ok,
            "health_code": st.health_code,
            "health_ms": st.health_ms,
            "health_detail": st.health_detail,
            "log_path": str(self._log_path(spec.id)),
            "yielded_by_load": st.yielded_by_load,
            "yield_reason": st.yield_reason,
            "recover_blocked_reason": st.recover_blocked_reason,
            "yield_count": st.yield_count,
            "yield_pending_seconds": yield_pending_s,
            "recover_pending_seconds": recover_pending_s,
            "effective_deltas": self._effective_deltas(spec, st),
            "observed_deltas": {
                "cpu": st.observed_cpu_delta,
                "gpu": st.observed_gpu_delta,
                "memory": st.observed_memory_delta,
            },
        }

    def overview(self) -> dict[str, Any]:
        items = [self.snapshot_one(spec.id) for spec in self.registry.list_specs()]
        metrics = self._last_metrics or self.metrics_collector.collect()
        self._last_metrics = metrics
        return {
            "plugin": "astrbot_plugin_backend_keeper",
            "version": "1.3.0",
            "check_interval_seconds": self.check_interval,
            "system_metrics": metrics.to_dict(),
            "summary": {
                "total": len(items),
                "running": sum(1 for i in items if i["status"] in ("healthy", "starting", "unhealthy", "external")),
                "healthy": sum(1 for i in items if i["status"] in ("healthy", "external")),
                "keep_alive": sum(1 for i in items if i["keep_alive"]),
                "yielded": sum(1 for i in items if i["status"] == "yielded"),
            },
            "backends": items,
            "timestamp": int(time.time()),
        }
