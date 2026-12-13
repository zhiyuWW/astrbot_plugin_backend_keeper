"""Admin-guarded Web API for astrbot_plugin_backend_keeper (pure stdlib)."""

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable, Mapping

from .supervisor import BackendSupervisor

log = logging.getLogger("astrbot_plugin_backend_keeper.panel_api")

PLUGIN_NAME = "astrbot_plugin_backend_keeper"
PREFIX = f"/{PLUGIN_NAME}/panel"


def ok(data: Any) -> dict[str, Any]:
    return {"status": "ok", "data": data}


def fail(code: str, message: str) -> dict[str, Any]:
    return {"status": "error", "code": str(code), "message": str(message), "data": {}}


def _parse_ids(raw: Any) -> set[str]:
    if isinstance(raw, (list, tuple, set)):
        return {str(x).strip() for x in raw if str(x).strip()}
    if isinstance(raw, str):
        return {p.strip() for p in raw.replace(";", ",").split(",") if p.strip()}
    return set()


def extract_host_admins(global_cfg: Any) -> set[str]:
    admins: set[str] = set()
    if not isinstance(global_cfg, Mapping):
        return admins
    dash = global_cfg.get("dashboard")
    if isinstance(dash, Mapping):
        uname = str(dash.get("username") or "").strip()
        if uname:
            admins.add(uname)
    admins.update(_parse_ids(global_cfg.get("admins_id")))
    return admins


class KeeperPanelAPI:
    def __init__(
        self,
        supervisor: BackendSupervisor,
        *,
        request_getter: Callable[[], Any],
        host_admins_getter: Callable[[], set[str]],
        extra_admins_getter: Callable[[], set[str]],
        body_getter: Callable[[], Awaitable[dict[str, Any]]],
    ) -> None:
        self.supervisor = supervisor
        self._request_getter = request_getter
        self._host_admins_getter = host_admins_getter
        self._extra_admins_getter = extra_admins_getter
        self._body_getter = body_getter

    def _check_admin(self) -> tuple[bool, dict[str, Any] | None]:
        req = self._request_getter()
        username = str(getattr(req, "username", "") or "").strip() if req is not None else ""
        if not username:
            return False, fail("unauthenticated", "请先登录 AstrBot 仪表盘。")
        extra = self._extra_admins_getter()
        if username in extra:
            return True, None
        admins = self._host_admins_getter()
        if not admins:
            return False, fail("admin_identity_unavailable", "无法确认 AstrBot 管理员身份，已拒绝访问。")
        if username not in admins:
            return False, fail("not_admin", "当前账号不是 AstrBot 管理员。")
        return True, None

    def _query_param(self, key: str, default: str = "") -> str:
        req = self._request_getter()
        if req is None:
            return default
        args = getattr(req, "args", None) or getattr(req, "query", None)
        if isinstance(args, Mapping):
            val = args.get(key)
            if isinstance(val, (list, tuple)):
                return str(val[0]) if val else default
            return str(val) if val is not None else default
        return default

    def web_api_specs(self) -> list[tuple[str, Callable[[], Awaitable[dict[str, Any]]], list[str], str]]:
        async def handle_overview() -> dict[str, Any]:
            allowed, err = self._check_admin()
            if not allowed:
                return err or fail("forbidden", "拒绝访问")
            await self.supervisor.refresh_metrics()
            for spec in self.supervisor.registry.list_specs():
                await self.supervisor.probe_one(spec.id)
            return ok(self.supervisor.overview())

        async def handle_action() -> dict[str, Any]:
            allowed, err = self._check_admin()
            if not allowed:
                return err or fail("forbidden", "拒绝访问")
            body = await self._body_getter()
            action = str(body.get("action") or "").strip().lower()
            bid = str(body.get("id") or "").strip().lower()
            try:
                if action == "start":
                    item = await self.supervisor.start_backend(bid)
                    return ok({"item": item, "overview": self.supervisor.overview()})
                if action == "stop":
                    item = await self.supervisor.stop_backend(bid)
                    return ok({"item": item, "overview": self.supervisor.overview()})
                if action == "restart":
                    item = await self.supervisor.restart_backend(bid)
                    return ok({"item": item, "overview": self.supervisor.overview()})
                if action == "keep_alive":
                    item = await self.supervisor.set_keep_alive(bid, bool(body.get("enabled")))
                    return ok({"item": item, "overview": self.supervisor.overview()})
                if action == "load_yield":
                    item = await self.supervisor.set_load_yield_enabled(bid, bool(body.get("enabled")))
                    return ok({"item": item, "overview": self.supervisor.overview()})
                if action == "start_all":
                    await self.supervisor.start_all()
                    return ok({"overview": self.supervisor.overview()})
                if action == "stop_all":
                    await self.supervisor.stop_all()
                    return ok({"overview": self.supervisor.overview()})
                return fail("invalid_action", f"不支持的操作: {action}")
            except KeyError as exc:
                return fail("not_found", str(exc))
            except Exception as exc:
                return fail("action_failed", str(exc))

        async def handle_save() -> dict[str, Any]:
            allowed, err = self._check_admin()
            if not allowed:
                return err or fail("forbidden", "拒绝访问")
            body = await self._body_getter()
            try:
                item = await self.supervisor.upsert_spec(body)
                return ok({"item": item, "overview": self.supervisor.overview()})
            except Exception as exc:
                return fail("invalid_backend", str(exc))

        async def handle_delete() -> dict[str, Any]:
            allowed, err = self._check_admin()
            if not allowed:
                return err or fail("forbidden", "拒绝访问")
            body = await self._body_getter()
            bid = str(body.get("id") or "").strip().lower()
            try:
                result = await self.supervisor.delete_spec(bid)
                return ok({**result, "overview": self.supervisor.overview()})
            except KeyError as exc:
                return fail("not_found", str(exc))
            except Exception as exc:
                return fail("delete_failed", str(exc))

        async def handle_logs() -> dict[str, Any]:
            allowed, err = self._check_admin()
            if not allowed:
                return err or fail("forbidden", "拒绝访问")
            bid = self._query_param("id").strip().lower()
            if not bid or self.supervisor.registry.get(bid) is None:
                return fail("not_found", "未找到指定后端")
            raw_lines = self._query_param("lines", "120")
            try:
                lines = int(raw_lines)
            except ValueError:
                lines = 120
            return ok({"id": bid, "text": self.supervisor.read_log_tail(bid, lines=lines)})

        return [
            (PREFIX + "/overview", handle_overview, ["GET"], "服务保活管家：读取状态概览"),
            (PREFIX + "/action", handle_action, ["POST"], "服务保活管家：启停重启与保活开关"),
            (PREFIX + "/save", handle_save, ["POST"], "服务保活管家：新增或更新受管后端"),
            (PREFIX + "/delete", handle_delete, ["POST"], "服务保活管家：删除受管后端"),
            (PREFIX + "/logs", handle_logs, ["GET"], "服务保活管家：查看后端日志"),
        ]


def register_web_api(context: Any, api: KeeperPanelAPI) -> int:
    registrar = getattr(context, "register_web_api", None)
    if not callable(registrar):
        return 0
    count = 0
    for route, handler, methods, desc in api.web_api_specs():
        try:
            registrar(route, handler, methods, desc)
            count += 1
        except Exception:
            log.exception("[backend-keeper] failed to register web api: %s", route)
    return count
