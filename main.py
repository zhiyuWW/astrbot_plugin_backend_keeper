"""AstrBot Plugin: 后台服务保活管家 (astrbot_plugin_backend_keeper)."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

from .core.panel_api import KeeperPanelAPI, _parse_ids, extract_host_admins, register_web_api
from .core.registry import BackendRegistry
from .core.supervisor import BackendSupervisor

log = logging.getLogger("astrbot_plugin_backend_keeper")
PLUGIN_NAME = "astrbot_plugin_backend_keeper"


def _data_dir() -> Path:
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path  # type: ignore
        return Path(str(get_astrbot_data_path())) / "plugin_data" / PLUGIN_NAME
    except Exception:
        return Path.home() / ".astrbot" / "data" / "plugin_data" / PLUGIN_NAME


def _panel_request() -> Any:
    try:
        from astrbot.api.web import request as host_request  # type: ignore
        return host_request
    except Exception:
        return None


async def _panel_json_body() -> dict[str, Any]:
    try:
        from astrbot.api.web import request as host_request  # type: ignore
        data = await host_request.json(default={})
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


@register(
    PLUGIN_NAME,
    "zhiyuWW",
    "统一托管与保活本地辅助后端（支持高负载自动让路卸载与空闲恢复）",
    "1.3.0",
)
class BackendKeeperPlugin(Star):
    def __init__(self, context: Context, config: Any = None) -> None:
        super().__init__(context)
        self.config = config if isinstance(config, dict) else {}
        data_root = _data_dir()
        self.registry = BackendRegistry(data_root / "backends.json")
        interval = float(self.config.get("check_interval_seconds", 5) or 5)
        self.supervisor = BackendSupervisor(
            self.registry,
            data_root / "logs",
            check_interval=interval,
        )
        self.panel_api = KeeperPanelAPI(
            self.supervisor,
            request_getter=_panel_request,
            host_admins_getter=self._host_admins,
            extra_admins_getter=lambda: _parse_ids(self.config.get("admin_panel_user_ids", "")),
            body_getter=_panel_json_body,
        )
        registered = register_web_api(context, self.panel_api)
        log.info("[backend-keeper] initialized (web_api=%d, backends=%d)", registered, len(self.registry.list_specs()))
        self._boot_task: asyncio.Task[Any] | None = None
        try:
            loop = asyncio.get_running_loop()
            auto_start = bool(self.config.get("auto_start_on_load", True))
            self._boot_task = loop.create_task(self.supervisor.start_watchdog(auto_start=auto_start))
        except RuntimeError:
            pass

    def _host_admins(self) -> set[str]:
        getter = getattr(self.context, "get_config", None)
        if not callable(getter):
            return set()
        try:
            return extract_host_admins(getter())
        except Exception:
            return set()

    async def initialize(self) -> None:
        if self._boot_task is None:
            auto_start = bool(self.config.get("auto_start_on_load", True))
            await self.supervisor.start_watchdog(auto_start=auto_start)

    async def terminate(self) -> None:
        if self._boot_task is not None and not self._boot_task.done():
            self._boot_task.cancel()
        await self.supervisor.shutdown()
        log.info("[backend-keeper] terminated cleanly")

    @filter.command("bk")
    async def cmd_bk(self, event: AstrMessageEvent):
        """后台服务保活管家指令：/bk [status|start|stop|restart] [id]"""
        text = (event.message_str or "").strip()
        parts = text.split()
        sub = parts[1].lower() if len(parts) >= 2 else "status"
        bid = parts[2].lower() if len(parts) >= 3 else ""
        if sub == "status":
            await self.supervisor.refresh_metrics()
            for spec in self.registry.list_specs():
                await self.supervisor.probe_one(spec.id)
            ov = self.supervisor.overview()
            m = ov.get("system_metrics") or {}
            cpu_s = f"{m['cpu_percent']:.1f}%" if m.get("cpu_percent") is not None else "—"
            gpu_s = f"{m['gpu_percent']:.1f}%" if m.get("gpu_percent") is not None else "—"
            mem_s = f"{m['memory_percent']:.1f}%" if m.get("memory_percent") is not None else "—"
            lines = [
                f"后台服务保活管家（运行 {ov['summary']['running']}/{ov['summary']['total']} | CPU {cpu_s} / GPU {gpu_s} / 内存 {mem_s}）"
            ]
            for b in ov["backends"]:
                ka = "保活开" if b["keep_alive"] else "保活关"
                ly = b.get("load_yield") or {}
                ly_tag = " | 高负载让路开" if ly.get("enabled") else ""
                lines.append(f"- {b['name']} ({b['id']}): {b['status_label']} | 端口 {b['port']} | {ka}{ly_tag}")
            yield event.plain_result("\n".join(lines))
            return
        if sub in ("start", "stop", "restart") and bid:
            try:
                if sub == "start":
                    item = await self.supervisor.start_backend(bid)
                elif sub == "stop":
                    item = await self.supervisor.stop_backend(bid)
                else:
                    item = await self.supervisor.restart_backend(bid)
                yield event.plain_result(f"{item['name']} ({item['id']}) -> {item['status_label']}")
            except Exception as exc:
                yield event.plain_result(f"操作失败：{exc}")
            return
        yield event.plain_result("用法：/bk status | /bk start <id> | /bk stop <id> | /bk restart <id>")
