"""Cross-platform system CPU / GPU / memory metrics & boolean load-yield evaluation."""

from __future__ import annotations

import ast
from dataclasses import asdict, dataclass, field
import logging
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Mapping

log = logging.getLogger("astrbot_plugin_backend_keeper.metrics")

try:
    import psutil  # type: ignore
except Exception:  # pragma: no cover - fallback tested separately
    psutil = None  # type: ignore

_ALLOWED_VARS = {"cpu", "gpu", "mem", "memory"}
_ALLOWED_AST_NODES = (
    ast.Expression,
    ast.BoolOp,
    ast.And,
    ast.Or,
    ast.UnaryOp,
    ast.Not,
    ast.Name,
    ast.Load,
)


def _normalize_expr(expr: str) -> str:
    text = str(expr or "").strip()
    if not text:
        return ""
    text = text.replace("&&", " and ").replace("||", " or ")
    text = re.sub(r"(?<![=!<>])!(?!=)", " not ", text)
    text = re.sub(r"\b(cpu|gpu|mem|memory|and|or|not)\b", lambda m: m.group(1).lower(), text, flags=re.IGNORECASE)
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"\(\s+", "(", text)
    text = re.sub(r"\s+\)", ")", text)
    return text


def validate_boolean_expression(expr: str, configured: Mapping[str, bool] | None = None) -> tuple[str, set[str]]:
    """Validate a boolean expression over cpu/gpu/mem/memory using AST whitelist.

    Returns (normalized_expr, referenced_canonical_vars) where canonical vars are
    a subset of {"cpu", "gpu", "memory"}.
    """
    norm = _normalize_expr(expr)
    if not norm:
        raise ValueError("自定义布尔表达式不能为空（可用变量: cpu, gpu, mem）")
    if len(norm) > 200:
        raise ValueError("自定义布尔表达式长度不能超过 200 个字符")
    try:
        tree = ast.parse(norm, mode="eval")
    except SyntaxError as exc:
        raise ValueError(f"布尔表达式语法错误: {exc.msg}") from exc

    used: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED_AST_NODES):
            raise ValueError("布尔表达式仅允许使用变量 (cpu / gpu / mem)、括号与逻辑运算符 (and / or / not)")
        if isinstance(node, ast.Name):
            ident = node.id.lower()
            if ident not in _ALLOWED_VARS:
                raise ValueError(f"布尔表达式包含不支持的变量: {node.id}（仅支持 cpu / gpu / mem）")
            used.add("memory" if ident in ("mem", "memory") else ident)

    if not used:
        raise ValueError("布尔表达式至少需要引用一个指标（cpu / gpu / mem）")

    if configured is not None:
        labels = {"cpu": "CPU", "gpu": "GPU", "memory": "内存"}
        for var in sorted(used):
            if not configured.get(var, False):
                raise ValueError(f"布尔表达式引用了 {var}，请先设置 {labels[var]} 阈值")

    return norm, used


def _eval_ast(node: ast.AST, env: Mapping[str, bool]) -> bool:
    if isinstance(node, ast.Expression):
        return _eval_ast(node.body, env)
    if isinstance(node, ast.Name):
        key = "memory" if node.id.lower() in ("mem", "memory") else node.id.lower()
        return bool(env.get(key, False))
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return not _eval_ast(node.operand, env)
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            return all(_eval_ast(v, env) for v in node.values)
        if isinstance(node.op, ast.Or):
            return any(_eval_ast(v, env) for v in node.values)
    raise ValueError("不支持的表达式节点")


def eval_boolean_expression(expr: str, env: Mapping[str, bool]) -> bool:
    norm, _ = validate_boolean_expression(expr)
    tree = ast.parse(norm, mode="eval")
    return _eval_ast(tree, env)


@dataclass
class SystemMetrics:
    cpu_percent: float | None = None
    gpu_percent: float | None = None
    memory_percent: float | None = None
    memory_used_gb: float | None = None
    memory_total_gb: float | None = None
    timestamp: float = 0.0
    errors: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _read_gpu_macos() -> tuple[float | None, str | None]:
    try:
        raw = subprocess.check_output(
            ["ioreg", "-r", "-d", "1", "-w", "0", "-c", "IOAccelerator", "-a"],
            timeout=2.0,
            stderr=subprocess.DEVNULL,
        )
        items = plistlib.loads(raw)
    except Exception as exc:
        return None, str(exc)[:120]

    utils: list[float] = []
    if isinstance(items, list):
        for entry in items:
            if not isinstance(entry, Mapping):
                continue
            stats = entry.get("PerformanceStatistics")
            if not isinstance(stats, Mapping):
                continue
            val = stats.get("Device Utilization %")
            if val is None:
                val = stats.get("Renderer Utilization %")
            if val is not None:
                try:
                    utils.append(max(0.0, min(100.0, float(val))))
                except (TypeError, ValueError):
                    pass
    if not utils:
        return None, "未检测到 IOAccelerator GPU 利用率"
    return round(max(utils), 1), None


def _read_gpu_nvidia_or_sysfs() -> tuple[float | None, str | None]:
    smi = shutil.which("nvidia-smi")
    if smi:
        try:
            out = subprocess.check_output(
                [smi, "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits"],
                text=True,
                timeout=2.0,
                stderr=subprocess.DEVNULL,
            )
            vals = []
            for line in out.splitlines():
                s = line.strip()
                if s:
                    vals.append(max(0.0, min(100.0, float(s))))
            if vals:
                return round(max(vals), 1), None
        except Exception as exc:
            return None, str(exc)[:120]

    drm = Path("/sys/class/drm")
    if drm.is_dir():
        vals = []
        for busy in drm.glob("card*/device/gpu_busy_percent"):
            try:
                vals.append(max(0.0, min(100.0, float(busy.read_text().strip()))))
            except Exception:
                pass
        if vals:
            return round(max(vals), 1), None
    return None, "当前环境无可用的 GPU 利用率探针"


def _read_cpu_fallback(prev_proc_stat: tuple[int, int] | None) -> tuple[float | None, tuple[int, int] | None, str | None]:
    if sys.platform.startswith("linux") and Path("/proc/stat").is_file():
        try:
            line = Path("/proc/stat").read_text(encoding="utf-8").splitlines()[0]
            nums = [int(x) for x in line.split()[1:]]
            idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
            total = sum(nums)
            if prev_proc_stat is None:
                return None, (total, idle), None
            dt = total - prev_proc_stat[0]
            di = idle - prev_proc_stat[1]
            if dt <= 0:
                return 0.0, (total, idle), None
            pct = max(0.0, min(100.0, (1.0 - di / dt) * 100.0))
            return round(pct, 1), (total, idle), None
        except Exception as exc:
            return None, prev_proc_stat, str(exc)[:120]

    if sys.platform == "darwin":
        try:
            out = subprocess.check_output(["top", "-l", "1", "-n", "0", "-s", "0"], text=True, timeout=3.0)
            m = re.search(r"CPU usage:\s*[\d.]+%\s*user,\s*[\d.]+%\s*sys,\s*([\d.]+)%\s*idle", out)
            if m:
                idle = float(m.group(1))
                return round(max(0.0, min(100.0, 100.0 - idle)), 1), prev_proc_stat, None
        except Exception as exc:
            return None, prev_proc_stat, str(exc)[:120]

    try:
        load1 = os.getloadavg()[0]
        cpus = os.cpu_count() or 1
        return round(min(100.0, max(0.0, (load1 / cpus) * 100.0)), 1), prev_proc_stat, None
    except Exception as exc:
        return None, prev_proc_stat, str(exc)[:120]


def _read_mem_fallback() -> tuple[float | None, float | None, float | None, str | None]:
    if sys.platform.startswith("linux") and Path("/proc/meminfo").is_file():
        try:
            info = {}
            for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
                k, _, rest = line.partition(":")
                parts = rest.strip().split()
                if parts:
                    info[k] = int(parts[0]) * 1024
            total = info.get("MemTotal", 0)
            avail = info.get("MemAvailable", info.get("MemFree", 0))
            if total > 0:
                used = max(0, total - avail)
                return (
                    round(used / total * 100.0, 1),
                    round(used / (1024 ** 3), 2),
                    round(total / (1024 ** 3), 2),
                    None,
                )
        except Exception as exc:
            return None, None, None, str(exc)[:120]

    if sys.platform == "darwin":
        try:
            total = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True, timeout=1.5).strip())
            vm = subprocess.check_output(["vm_stat"], text=True, timeout=1.5)
            m_page = re.search(r"page size of (\d+) bytes", vm)
            psize = int(m_page.group(1)) if m_page else 16384
            stats = {k: int(v) for k, v in re.findall(r'^"?([^":]+)"?:\s+(\d+)\.', vm, re.M)}
            used_pages = (
                stats.get("Pages active", 0)
                + stats.get("Pages wired down", 0)
                + stats.get("Pages occupied by compressor", 0)
            )
            used = used_pages * psize
            if total > 0:
                return (
                    round(min(100.0, used / total * 100.0), 1),
                    round(used / (1024 ** 3), 2),
                    round(total / (1024 ** 3), 2),
                    None,
                )
        except Exception as exc:
            return None, None, None, str(exc)[:120]

    return None, None, None, "无法获取内存占用"


def _cpu_pct_from_times(prev: Any, curr: Any) -> float | None:
    try:
        prev_idle = float(getattr(prev, "idle", 0.0)) + float(getattr(prev, "iowait", 0.0))
        curr_idle = float(getattr(curr, "idle", 0.0)) + float(getattr(curr, "iowait", 0.0))
        prev_total = sum(float(x) for x in prev)
        curr_total = sum(float(x) for x in curr)
    except Exception:
        return None
    dt = curr_total - prev_total
    di = curr_idle - prev_idle
    if dt <= 0.0:
        return None
    return round(max(0.0, min(100.0, (1.0 - di / dt) * 100.0)), 1)


class SystemMetricsCollector:
    """Collects CPU, GPU, and memory usage with short-window caching."""

    def __init__(self, *, min_interval: float = 1.5) -> None:
        self.min_interval = max(0.0, float(min_interval))
        self._lock = threading.Lock()
        self._last: SystemMetrics | None = None
        self._prev_cpu_times: Any = None
        self._prev_proc_stat: tuple[int, int] | None = None
        if psutil is not None:
            try:
                self._prev_cpu_times = psutil.cpu_times()
            except Exception:
                pass
        else:
            _, self._prev_proc_stat, _ = _read_cpu_fallback(None)

    def collect(self, *, force: bool = False) -> SystemMetrics:
        with self._lock:
            return self._collect_locked(force=force)

    def _collect_locked(self, *, force: bool = False) -> SystemMetrics:
        now = time.time()
        if not force and self._last is not None and (now - self._last.timestamp) < self.min_interval:
            return self._last

        errors: dict[str, str] = {}
        cpu_pct: float | None = None
        mem_pct: float | None = None
        mem_used_gb: float | None = None
        mem_total_gb: float | None = None
        gpu_pct: float | None = None

        if psutil is not None:
            try:
                curr_times = psutil.cpu_times()
                if self._prev_cpu_times is None:
                    self._prev_cpu_times = curr_times
                    time.sleep(0.15)
                    curr_times = psutil.cpu_times()
                pct = _cpu_pct_from_times(self._prev_cpu_times, curr_times)
                if pct is None:
                    time.sleep(0.15)
                    curr_times = psutil.cpu_times()
                    pct = _cpu_pct_from_times(self._prev_cpu_times, curr_times)
                self._prev_cpu_times = curr_times
                cpu_pct = pct if pct is not None else 0.0
            except Exception as exc:
                errors["cpu"] = str(exc)[:120]
            try:
                vm = psutil.virtual_memory()
                mem_pct = round(max(0.0, min(100.0, float(vm.percent))), 1)
                mem_total_gb = round(vm.total / (1024 ** 3), 2)
                mem_used_gb = round(max(0, vm.total - vm.available) / (1024 ** 3), 2)
            except Exception as exc:
                errors["memory"] = str(exc)[:120]
        else:
            cpu_pct, self._prev_proc_stat, cpu_err = _read_cpu_fallback(self._prev_proc_stat)
            if cpu_err:
                errors["cpu"] = cpu_err
            mem_pct, mem_used_gb, mem_total_gb, mem_err = _read_mem_fallback()
            if mem_err:
                errors["memory"] = mem_err

        if sys.platform == "darwin":
            gpu_pct, gpu_err = _read_gpu_macos()
        else:
            gpu_pct, gpu_err = _read_gpu_nvidia_or_sysfs()
        if gpu_err:
            errors["gpu"] = gpu_err

        snap = SystemMetrics(
            cpu_percent=cpu_pct,
            gpu_percent=gpu_pct,
            memory_percent=mem_pct,
            memory_used_gb=mem_used_gb,
            memory_total_gb=mem_total_gb,
            timestamp=now,
            errors=errors,
        )
        self._last = snap
        return snap


def evaluate_load_yield(cfg: Any, metrics: SystemMetrics) -> tuple[bool, str]:
    """Evaluate whether system metrics exceed the configured load-yield policy.

    cfg must expose: enabled, logic, expression, cpu_threshold,
    gpu_threshold, memory_threshold.
    """
    if not getattr(cfg, "enabled", False):
        return False, ""

    checks: dict[str, tuple[bool, str]] = {}
    if cfg.cpu_threshold is not None:
        val = metrics.cpu_percent
        hit = val is not None and val >= cfg.cpu_threshold
        label = f"CPU {val:.1f}%≥{cfg.cpu_threshold:g}%" if hit else ""
        checks["cpu"] = (hit, label)
    if cfg.gpu_threshold is not None:
        val = metrics.gpu_percent
        hit = val is not None and val >= cfg.gpu_threshold
        label = f"GPU {val:.1f}%≥{cfg.gpu_threshold:g}%" if hit else ""
        checks["gpu"] = (hit, label)
    if cfg.memory_threshold is not None:
        val = metrics.memory_percent
        hit = val is not None and val >= cfg.memory_threshold
        label = f"内存 {val:.1f}%≥{cfg.memory_threshold:g}%" if hit else ""
        checks["memory"] = (hit, label)

    if not checks:
        return False, ""

    logic = str(getattr(cfg, "logic", "or") or "or").lower()
    hit_labels = [lbl for hit, lbl in checks.values() if hit and lbl]

    if logic == "and":
        triggered = all(hit for hit, _ in checks.values())
        return triggered, (" 且 ".join(hit_labels) if triggered else "")

    if logic == "custom":
        env = {k: hit for k, (hit, _) in checks.items()}
        try:
            triggered = eval_boolean_expression(getattr(cfg, "expression", ""), env)
        except Exception as exc:
            log.warning("[backend-keeper] 自定义高负载表达式求值失败: %s", exc)
            return False, ""
        if triggered:
            reason = " / ".join(hit_labels) if hit_labels else f"满足条件({cfg.expression})"
            return True, reason
        return False, ""

    triggered = any(hit for hit, _ in checks.values())
    return triggered, (" / ".join(hit_labels) if triggered else "")


def evaluate_load_recovery(
    cfg: Any,
    metrics: SystemMetrics,
    deltas: Mapping[str, float] | None = None,
) -> tuple[bool, str, SystemMetrics]:
    """Check whether headroom is sufficient to wake up a backend with estimated deltas.

    Returns (can_recover, blocked_reason, projected_metrics).
    """
    if not getattr(cfg, "enabled", False):
        return True, "", metrics

    d_cpu = max(0.0, float((deltas or {}).get("cpu", 0.0) or 0.0))
    d_gpu = max(0.0, float((deltas or {}).get("gpu", 0.0) or 0.0))
    d_mem = max(0.0, float((deltas or {}).get("memory", 0.0) or 0.0))

    proj_cpu = round(min(100.0, metrics.cpu_percent + d_cpu), 1) if metrics.cpu_percent is not None else None
    proj_gpu = round(min(100.0, metrics.gpu_percent + d_gpu), 1) if metrics.gpu_percent is not None else None
    proj_mem = round(min(100.0, metrics.memory_percent + d_mem), 1) if metrics.memory_percent is not None else None

    projected = SystemMetrics(
        cpu_percent=proj_cpu,
        gpu_percent=proj_gpu,
        memory_percent=proj_mem,
        memory_used_gb=metrics.memory_used_gb,
        memory_total_gb=metrics.memory_total_gb,
        timestamp=metrics.timestamp,
        errors=dict(metrics.errors),
    )

    would_trigger, _ = evaluate_load_yield(cfg, projected)
    if not would_trigger:
        return True, "", projected

    parts: list[str] = []
    if cfg.cpu_threshold is not None and metrics.cpu_percent is not None and proj_cpu is not None and proj_cpu >= cfg.cpu_threshold:
        if d_cpu > 0:
            parts.append(f"CPU {metrics.cpu_percent:.1f}%+增量{d_cpu:g}%={proj_cpu:.1f}%≥{cfg.cpu_threshold:g}%")
        else:
            parts.append(f"CPU {metrics.cpu_percent:.1f}%≥{cfg.cpu_threshold:g}%")
    if cfg.gpu_threshold is not None and metrics.gpu_percent is not None and proj_gpu is not None and proj_gpu >= cfg.gpu_threshold:
        if d_gpu > 0:
            parts.append(f"GPU {metrics.gpu_percent:.1f}%+增量{d_gpu:g}%={proj_gpu:.1f}%≥{cfg.gpu_threshold:g}%")
        else:
            parts.append(f"GPU {metrics.gpu_percent:.1f}%≥{cfg.gpu_threshold:g}%")
    if cfg.memory_threshold is not None and metrics.memory_percent is not None and proj_mem is not None and proj_mem >= cfg.memory_threshold:
        if d_mem > 0:
            parts.append(f"内存 {metrics.memory_percent:.1f}%+增量{d_mem:g}%={proj_mem:.1f}%≥{cfg.memory_threshold:g}%")
        else:
            parts.append(f"内存 {metrics.memory_percent:.1f}%≥{cfg.memory_threshold:g}%")

    logic = str(getattr(cfg, "logic", "or") or "or").lower()
    sep = " 且 " if logic == "and" else " / "
    reason = sep.join(parts) if parts else f"预计唤起后仍满足高负载条件({getattr(cfg, 'expression', '') or logic})"
    return False, reason, projected
