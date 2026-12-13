"""Backend service specification & atomic JSON persistence (pure stdlib)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any, Mapping

from .system_metrics import validate_boolean_expression

log = logging.getLogger("astrbot_plugin_backend_keeper.registry")

ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")
VALID_LOAD_LOGIC = {"or", "and", "custom"}


def _parse_threshold(raw: Any, label: str) -> float | None:
    if raw is None or raw == "":
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} 阈值必须为 1-100 的数字或留空") from exc
    if not (1.0 <= val <= 100.0):
        raise ValueError(f"{label} 阈值必须在 1-100 之间")
    return round(val, 1)


def _parse_delta(raw: Any, label: str) -> float | None:
    if raw is None or raw == "":
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} 预估增量必须为 0-100 的数字或留空") from exc
    if not (0.0 <= val <= 100.0):
        raise ValueError(f"{label} 预估增量必须在 0-100 之间")
    return round(val, 1)


def _parse_debounce(raw: Any, label: str, default: float) -> float:
    if raw is None or raw == "":
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} 必须为 0-3600 的数字（秒）") from exc
    if not (0.0 <= val <= 3600.0):
        raise ValueError(f"{label} 必须在 0-3600 秒之间")
    return round(val, 1)


@dataclass
class LoadYieldConfig:
    enabled: bool = False
    logic: str = "or"  # "or" | "and" | "custom"
    expression: str = ""
    cpu_threshold: float | None = None
    gpu_threshold: float | None = None
    memory_threshold: float | None = None
    cpu_delta: float | None = None
    gpu_delta: float | None = None
    memory_delta: float | None = None
    yield_debounce_seconds: float = 10.0
    recover_debounce_seconds: float = 20.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> "LoadYieldConfig":
        if not isinstance(raw, Mapping):
            return cls()
        enabled = bool(raw.get("enabled", False))
        logic = str(raw.get("logic") or "or").strip().lower()
        if logic not in VALID_LOAD_LOGIC:
            raise ValueError("高负载组合逻辑仅支持 or / and / custom")
        expression = str(raw.get("expression") or "").strip()
        cpu_t = _parse_threshold(raw.get("cpu_threshold"), "CPU")
        gpu_t = _parse_threshold(raw.get("gpu_threshold"), "GPU")
        mem_t = _parse_threshold(raw.get("memory_threshold"), "内存")
        cpu_d = _parse_delta(raw.get("cpu_delta"), "CPU")
        gpu_d = _parse_delta(raw.get("gpu_delta"), "GPU")
        mem_d = _parse_delta(raw.get("memory_delta"), "内存")
        yield_deb = _parse_debounce(raw.get("yield_debounce_seconds"), "高负载让路防抖时间", 10.0)
        recover_deb = _parse_debounce(raw.get("recover_debounce_seconds"), "恢复拉起防抖时间", 20.0)

        configured = {
            "cpu": cpu_t is not None,
            "gpu": gpu_t is not None,
            "memory": mem_t is not None,
        }
        if enabled and not any(configured.values()):
            raise ValueError("启用高负载自动让路时，请至少设置一个阈值（CPU / GPU / 内存）")

        if logic == "custom":
            if enabled or expression:
                norm_expr, _ = validate_boolean_expression(
                    expression,
                    configured=configured if enabled else None,
                )
                expression = norm_expr
        elif expression:
            norm_expr, _ = validate_boolean_expression(expression)
            expression = norm_expr

        return cls(
            enabled=enabled,
            logic=logic,
            expression=expression,
            cpu_threshold=cpu_t,
            gpu_threshold=gpu_t,
            memory_threshold=mem_t,
            cpu_delta=cpu_d,
            gpu_delta=gpu_d,
            memory_delta=mem_d,
            yield_debounce_seconds=yield_deb,
            recover_debounce_seconds=recover_deb,
        )


@dataclass
class BackendSpec:
    id: str
    name: str
    description: str = ""
    command: list[str] = field(default_factory=list)
    cwd: str = ""
    env: dict[str, str] = field(default_factory=dict)
    port: int = 0
    health_url: str = ""
    auto_start: bool = True
    keep_alive: bool = True
    load_yield: LoadYieldConfig = field(default_factory=LoadYieldConfig)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "BackendSpec":
        bid = str(raw.get("id") or "").strip().lower()
        if not ID_PATTERN.fullmatch(bid):
            raise ValueError("后端 ID 仅支持 2-48 位小写字母、数字、下划线或连字符，且须以字母或数字开头")
        name = str(raw.get("name") or "").strip()[:80]
        if not name:
            raise ValueError("后端名称不能为空")
        description = str(raw.get("description") or "").strip()[:300]
        raw_cmd = raw.get("command")
        if isinstance(raw_cmd, str):
            import shlex
            command = [p for p in shlex.split(raw_cmd) if p]
        elif isinstance(raw_cmd, list):
            command = [str(x).strip() for x in raw_cmd if str(x).strip()]
        else:
            command = []
        if not command:
            raise ValueError("启动命令不能为空")
        cwd = str(raw.get("cwd") or "").strip()
        raw_env = raw.get("env")
        env: dict[str, str] = {}
        if isinstance(raw_env, Mapping):
            for k, v in raw_env.items():
                ks = str(k or "").strip()
                if ks and "=" not in ks and "\n" not in ks and "\r" not in ks:
                    env[ks] = str(v if v is not None else "")
        try:
            port = int(raw.get("port") or 0)
        except (TypeError, ValueError):
            raise ValueError("端口必须为 0-65535 整数")
        if not (0 <= port <= 65535):
            raise ValueError("端口必须为 0-65535 整数")
        health_url = str(raw.get("health_url") or "").strip()
        if health_url and not (health_url.startswith("http://") or health_url.startswith("https://")):
            raise ValueError("健康检查地址必须以 http:// 或 https:// 开头")
        load_yield = LoadYieldConfig.from_dict(raw.get("load_yield"))
        return cls(
            id=bid,
            name=name,
            description=description,
            command=command,
            cwd=cwd,
            env=env,
            port=port,
            health_url=health_url,
            auto_start=bool(raw.get("auto_start", True)),
            keep_alive=bool(raw.get("keep_alive", True)),
            load_yield=load_yield,
        )


class BackendRegistry:
    """Atomic JSON registry of managed backend specifications.

    The plugin ships NO built-in backends: a fresh install starts with an empty
    registry and every service is added manually (panel UI or backends.json).
    'seed' exists only for tests.
    """

    def __init__(self, file_path: Path, *, seed: list[BackendSpec] | None = None) -> None:
        self.file_path = Path(file_path)
        self._seed = list(seed or [])
        self._specs: dict[str, BackendSpec] = {}
        self.load_or_init()

    def load_or_init(self) -> None:
        if not self.file_path.is_file():
            self._specs = {spec.id: spec for spec in self._seed}
            self.save()
            return
        try:
            raw = json.loads(self.file_path.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            backup = self.file_path.with_name(f"{self.file_path.name}.broken-{int(time.time())}")
            try:
                self.file_path.replace(backup)
                log.warning("[backend-keeper] backends.json 无法解析（%s），已备份到 %s", exc, backup)
            except OSError:
                log.warning("[backend-keeper] backends.json 无法解析（%s），备份失败", exc)
            self._specs = {spec.id: spec for spec in self._seed}
            self.save()
            return
        items = raw.get("backends") if isinstance(raw, dict) else raw
        loaded: dict[str, BackendSpec] = {}
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, Mapping):
                    continue
                try:
                    spec = BackendSpec.from_dict(item)
                except Exception as exc:
                    log.warning("[backend-keeper] 跳过无效后端配置 %r: %s", item.get("id"), exc)
                    continue
                loaded[spec.id] = spec
        self._specs = loaded

    def save(self) -> None:
        self.file_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "backends": [spec.to_dict() for spec in self._specs.values()],
        }
        raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(prefix=".backends-", suffix=".tmp", dir=str(self.file_path.parent))
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw)
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, self.file_path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def list_specs(self) -> list[BackendSpec]:
        return list(self._specs.values())

    def get(self, backend_id: str) -> BackendSpec | None:
        return self._specs.get(str(backend_id or "").strip().lower())

    def upsert(self, spec: BackendSpec) -> BackendSpec:
        self._specs[spec.id] = spec
        self.save()
        return spec

    def delete(self, backend_id: str) -> bool:
        bid = str(backend_id or "").strip().lower()
        if bid not in self._specs:
            return False
        del self._specs[bid]
        self.save()
        return True
