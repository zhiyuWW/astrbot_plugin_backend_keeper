import asyncio
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.panel_api import KeeperPanelAPI, extract_host_admins
from core.registry import BackendRegistry, BackendSpec, LoadYieldConfig
from core.supervisor import BackendSupervisor
from core.system_metrics import SystemMetrics, evaluate_load_recovery, evaluate_load_yield, validate_boolean_expression


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _FakeCollector:
    def __init__(self, metrics: SystemMetrics) -> None:
        self.metrics = metrics

    def collect(self, *, force: bool = False) -> SystemMetrics:
        return self.metrics


class BackendKeeperTests(unittest.IsolatedAsyncioTestCase):
    async def test_registry_crud_and_supervisor_lifecycle_and_keepalive(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            port = _free_port()
            server_code = (
                "import http.server, socketserver, sys\n"
                "class H(http.server.BaseHTTPRequestHandler):\n"
                "    def do_GET(self):\n"
                "        self.send_response(200); self.end_headers(); self.wfile.write(b'ok')\n"
                "    def log_message(self, *a): pass\n"
                f"class S(socketserver.TCPServer): allow_reuse_address = True\nS(('127.0.0.1', {port}), H).serve_forever()\n"
            )
            script = root / "dummy_srv.py"
            script.write_text(server_code, encoding="utf-8")

            spec = BackendSpec(
                id="dummy_http",
                name="测试服务",
                command=[sys.executable, str(script)],
                cwd=str(root),
                port=port,
                health_url=f"http://127.0.0.1:{port}/health",
                auto_start=True,
                keep_alive=True,
            )
            reg = BackendRegistry(root / "backends.json", seed=[spec])
            sup = BackendSupervisor(reg, root / "logs", check_interval=2.0)
            try:
                snap = await sup.start_backend("dummy_http")
                self.assertTrue(snap["managed_running"])
                self.assertEqual(snap["status"], "healthy")
                first_pid = snap["pid"]
                self.assertIsNotNone(first_pid)

                os.kill(first_pid, 9)
                await asyncio.sleep(0.3)
                await sup.tick_once()
                sup._state("dummy_http").next_restart_at = 0.0
                await sup.tick_once()
                await asyncio.sleep(0.4)
                await sup.probe_one("dummy_http")
                snap2 = sup.snapshot_one("dummy_http")
                self.assertTrue(snap2["managed_running"])
                self.assertEqual(snap2["status"], "healthy")
                self.assertGreaterEqual(snap2["restart_count"], 1)
                self.assertNotEqual(snap2["pid"], first_pid)

                added = await sup.upsert_spec({
                    "id": "custom_worker",
                    "name": "自定义扩展",
                    "command": f"{sys.executable} -c \"import time; time.sleep(30)\"",
                    "port": 0,
                    "auto_start": False,
                    "keep_alive": False,
                })
                self.assertEqual(added["id"], "custom_worker")
                self.assertEqual(len(sup.overview()["backends"]), 2)
                await sup.delete_spec("custom_worker")
                self.assertEqual(len(sup.overview()["backends"]), 1)

                stopped = await sup.stop_backend("dummy_http")
                self.assertEqual(stopped["status"], "stopped")
                await sup.tick_once()
                self.assertEqual(sup.snapshot_one("dummy_http")["status"], "stopped")
            finally:
                await sup.shutdown()

    def test_ships_no_builtin_backends(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "backends.json"
            reg = BackendRegistry(path)
            self.assertEqual(reg.list_specs(), [])
            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(payload["backends"], [])

    def test_legacy_builtin_flag_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "backends.json"
            path.write_text(json.dumps({"version": 1, "backends": [{
                "id": "legacy_one",
                "name": "旧内置项",
                "command": ["/bin/true"],
                "builtin": True,
            }]}), encoding="utf-8")
            reg = BackendRegistry(path)
            self.assertEqual([s.id for s in reg.list_specs()], ["legacy_one"])
            self.assertNotIn("builtin", reg.list_specs()[0].to_dict())

    def test_load_yield_config_and_boolean_evaluation(self) -> None:
        with self.assertRaises(ValueError):
            LoadYieldConfig.from_dict({"enabled": True, "logic": "or"})

        with self.assertRaises(ValueError):
            LoadYieldConfig.from_dict({
                "enabled": True,
                "logic": "custom",
                "expression": "(cpu and gpu) or mem",
                "cpu_threshold": 80,
                "memory_threshold": 85,
            })

        with self.assertRaises(ValueError):
            validate_boolean_expression("__import__('os').system('echo hi')")

        cfg_or = LoadYieldConfig.from_dict({
            "enabled": True,
            "logic": "or",
            "cpu_threshold": 80,
            "gpu_threshold": 85,
            "memory_threshold": 90,
        })
        self.assertEqual(evaluate_load_yield(cfg_or, SystemMetrics(cpu_percent=82, gpu_percent=10, memory_percent=50))[0], True)
        self.assertEqual(evaluate_load_yield(cfg_or, SystemMetrics(cpu_percent=50, gpu_percent=10, memory_percent=50))[0], False)

        cfg_and = LoadYieldConfig.from_dict({
            "enabled": True,
            "logic": "and",
            "cpu_threshold": 80,
            "gpu_threshold": 85,
        })
        self.assertEqual(evaluate_load_yield(cfg_and, SystemMetrics(cpu_percent=90, gpu_percent=50))[0], False)
        self.assertEqual(evaluate_load_yield(cfg_and, SystemMetrics(cpu_percent=90, gpu_percent=90))[0], True)

        cfg_custom = LoadYieldConfig.from_dict({
            "enabled": True,
            "logic": "custom",
            "expression": "(CPU && GPU) || !mem",
            "cpu_threshold": 80,
            "gpu_threshold": 85,
            "memory_threshold": 90,
        })
        self.assertEqual(cfg_custom.expression, "(cpu and gpu) or not mem")
        self.assertEqual(evaluate_load_yield(cfg_custom, SystemMetrics(cpu_percent=90, gpu_percent=90, memory_percent=95))[0], True)
        self.assertEqual(evaluate_load_yield(cfg_custom, SystemMetrics(cpu_percent=10, gpu_percent=10, memory_percent=95))[0], False)
        self.assertEqual(evaluate_load_yield(cfg_custom, SystemMetrics(cpu_percent=10, gpu_percent=10, memory_percent=40))[0], True)

    async def test_load_yield_debounce_unload_and_auto_recover(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            port = _free_port()
            server_code = (
                "import http.server, socketserver\n"
                "class H(http.server.BaseHTTPRequestHandler):\n"
                "    def do_GET(self):\n"
                "        self.send_response(200); self.end_headers(); self.wfile.write(b'ok')\n"
                "    def log_message(self, *a): pass\n"
                f"class S(socketserver.TCPServer): allow_reuse_address = True\nS(('127.0.0.1', {port}), H).serve_forever()\n"
            )
            script = root / "dummy_tts.py"
            script.write_text(server_code, encoding="utf-8")

            spec = BackendSpec(
                id="dummy_tts",
                name="模拟 TTS",
                command=[sys.executable, str(script)],
                cwd=str(root),
                port=port,
                health_url=f"http://127.0.0.1:{port}/health",
                auto_start=True,
                keep_alive=True,
                load_yield=LoadYieldConfig(
                    enabled=True,
                    logic="custom",
                    expression="(cpu and gpu) or mem",
                    cpu_threshold=80.0,
                    gpu_threshold=85.0,
                    memory_threshold=90.0,
                    yield_debounce_seconds=0.35,
                    recover_debounce_seconds=0.35,
                ),
            )
            collector = _FakeCollector(SystemMetrics(cpu_percent=15.0, gpu_percent=10.0, memory_percent=50.0))
            reg = BackendRegistry(root / "backends.json", seed=[spec])
            sup = BackendSupervisor(reg, root / "logs", check_interval=2.0, metrics_collector=collector)
            try:
                snap = await sup.start_backend("dummy_tts")
                self.assertEqual(snap["status"], "healthy")
                pid1 = snap["pid"]

                # Spike shorter than yield_debounce_seconds -> should NOT unload
                collector.metrics = SystemMetrics(cpu_percent=92.0, gpu_percent=91.0, memory_percent=60.0)
                await sup.tick_once()
                self.assertEqual(sup.snapshot_one("dummy_tts")["status"], "healthy")
                self.assertGreater(sup.snapshot_one("dummy_tts")["yield_pending_seconds"], 0.0)

                # Brief drop resets high-load debounce timer
                collector.metrics = SystemMetrics(cpu_percent=20.0, gpu_percent=10.0, memory_percent=60.0)
                await sup.tick_once()
                self.assertEqual(sup.snapshot_one("dummy_tts")["yield_pending_seconds"], 0.0)

                # Sustained high load (memory >= 90%) triggers clean unload after debounce
                collector.metrics = SystemMetrics(cpu_percent=20.0, gpu_percent=10.0, memory_percent=93.0)
                await sup.tick_once()
                self.assertEqual(sup.snapshot_one("dummy_tts")["status"], "healthy")
                await asyncio.sleep(0.4)
                await sup.tick_once()

                yielded = sup.snapshot_one("dummy_tts")
                self.assertEqual(yielded["status"], "yielded")
                self.assertTrue(yielded["yielded_by_load"])
                self.assertFalse(yielded["managed_running"])
                self.assertFalse(yielded["port_open"])
                self.assertEqual(yielded["yield_count"], 1)
                self.assertIn("内存", yielded["yield_reason"])

                # Still high load -> remains yielded (normal keep-alive must NOT restart it)
                await sup.tick_once()
                self.assertEqual(sup.snapshot_one("dummy_tts")["status"], "yielded")

                # Low load shorter than recover_debounce_seconds -> remains yielded
                collector.metrics = SystemMetrics(cpu_percent=20.0, gpu_percent=10.0, memory_percent=55.0)
                await sup.tick_once()
                self.assertEqual(sup.snapshot_one("dummy_tts")["status"], "yielded")
                self.assertGreater(sup.snapshot_one("dummy_tts")["recover_pending_seconds"], 0.0)

                # Sustained low load -> auto recovers and restarts!
                await asyncio.sleep(0.4)
                await sup.tick_once()
                await asyncio.sleep(0.35)
                await sup.probe_one("dummy_tts")
                recovered = sup.snapshot_one("dummy_tts")
                self.assertEqual(recovered["status"], "healthy")
                self.assertFalse(recovered["yielded_by_load"])
                self.assertTrue(recovered["managed_running"])
                self.assertNotEqual(recovered["pid"], pid1)
                self.assertGreaterEqual(recovered["restart_count"], 1)
            finally:
                await sup.shutdown()

    async def test_load_yield_recovery_headroom_delta_and_shared_debounce(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            port = _free_port()
            server_code = (
                "import http.server, socketserver\n"
                "class H(http.server.BaseHTTPRequestHandler):\n"
                "    def do_GET(self):\n"
                "        self.send_response(200); self.end_headers(); self.wfile.write(b'ok')\n"
                "    def log_message(self, *a): pass\n"
                f"class S(socketserver.TCPServer): allow_reuse_address = True\nS(('127.0.0.1', {port}), H).serve_forever()\n"
            )
            script = root / "dummy_tts_delta.py"
            script.write_text(server_code, encoding="utf-8")

            spec = BackendSpec(
                id="dummy_tts_delta",
                name="增量测试 TTS",
                command=[sys.executable, str(script)],
                cwd=str(root),
                port=port,
                health_url=f"http://127.0.0.1:{port}/health",
                auto_start=True,
                keep_alive=True,
                load_yield=LoadYieldConfig(
                    enabled=True,
                    logic="or",
                    memory_threshold=80.0,
                    memory_delta=25.0,
                    yield_debounce_seconds=0.2,
                    recover_debounce_seconds=0.35,
                ),
            )
            collector = _FakeCollector(SystemMetrics(cpu_percent=10.0, gpu_percent=10.0, memory_percent=40.0))
            reg = BackendRegistry(root / "backends.json", seed=[spec])
            sup = BackendSupervisor(reg, root / "logs", check_interval=2.0, metrics_collector=collector)
            try:
                snap = await sup.start_backend("dummy_tts_delta")
                self.assertEqual(snap["status"], "healthy")

                # Trigger yield
                collector.metrics = SystemMetrics(cpu_percent=10.0, gpu_percent=10.0, memory_percent=85.0)
                await sup.tick_once()
                await asyncio.sleep(0.25)
                await sup.tick_once()
                self.assertEqual(sup.snapshot_one("dummy_tts_delta")["status"], "yielded")

                # Memory drops to 65% (< 80% threshold) BUT 65% + 25% delta = 90% >= 80% -> headroom NOT enough!
                collector.metrics = SystemMetrics(cpu_percent=10.0, gpu_percent=10.0, memory_percent=65.0)
                await sup.tick_once()
                await asyncio.sleep(0.4)
                await sup.tick_once()
                blocked = sup.snapshot_one("dummy_tts_delta")
                self.assertEqual(blocked["status"], "yielded")
                self.assertIn("增量25%", blocked["recover_blocked_reason"])
                self.assertEqual(blocked["recover_pending_seconds"], 0.0)

                # Memory drops to 50% (50% + 25% = 75% < 80%) -> headroom enough, starts debounce
                collector.metrics = SystemMetrics(cpu_percent=10.0, gpu_percent=10.0, memory_percent=50.0)
                await sup.tick_once()
                pending = sup.snapshot_one("dummy_tts_delta")
                self.assertEqual(pending["status"], "yielded")
                self.assertEqual(pending["recover_blocked_reason"], "")
                self.assertGreater(pending["recover_pending_seconds"], 0.0)

                # Headroom fluctuates back to insufficient (60% + 25% = 85%) -> resets debounce
                collector.metrics = SystemMetrics(cpu_percent=10.0, gpu_percent=10.0, memory_percent=60.0)
                await sup.tick_once()
                self.assertEqual(sup.snapshot_one("dummy_tts_delta")["recover_pending_seconds"], 0.0)

                # Sustained sufficient headroom -> recovers after recover_debounce_seconds
                collector.metrics = SystemMetrics(cpu_percent=10.0, gpu_percent=10.0, memory_percent=50.0)
                await sup.tick_once()
                await asyncio.sleep(0.4)
                await sup.tick_once()
                await asyncio.sleep(0.35)
                await sup.probe_one("dummy_tts_delta")
                recovered = sup.snapshot_one("dummy_tts_delta")
                self.assertEqual(recovered["status"], "healthy")
                self.assertFalse(recovered["yielded_by_load"])
            finally:
                await sup.shutdown()

    async def test_load_yield_recovery_failure_waits_for_headroom_and_debounce(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            missing_bin = root / "not_exist_bin"
            spec = BackendSpec(
                id="flaky_svc",
                name="唤起失败测试",
                command=[str(missing_bin)],
                cwd=str(root),
                port=0,
                auto_start=False,
                keep_alive=True,
                load_yield=LoadYieldConfig(
                    enabled=True,
                    logic="or",
                    memory_threshold=80.0,
                    memory_delta=10.0,
                    yield_debounce_seconds=0.1,
                    recover_debounce_seconds=0.35,
                ),
            )
            collector = _FakeCollector(SystemMetrics(cpu_percent=10.0, gpu_percent=10.0, memory_percent=50.0))
            reg = BackendRegistry(root / "backends.json", seed=[spec])
            sup = BackendSupervisor(reg, root / "logs", check_interval=2.0, metrics_collector=collector)
            try:
                st = sup._state("flaky_svc")
                st.desired_running = True
                st.yielded_by_load = True

                # Headroom ok -> wait debounce -> spawn fails -> stays yielded & resets debounce
                await sup.tick_once()
                await asyncio.sleep(0.4)
                await sup.tick_once()
                failed = sup.snapshot_one("flaky_svc")
                self.assertEqual(failed["status"], "yielded")
                self.assertTrue(failed["yielded_by_load"])
                self.assertIn("上次唤起失败", failed["recover_blocked_reason"])
                self.assertEqual(failed["recover_pending_seconds"], 0.0)

                # Fix command to a valid process, but headroom is now insufficient (75 + 10 >= 80) -> still blocked
                spec.command = [sys.executable, "-c", "import time; time.sleep(30)"]
                reg.upsert(spec)
                collector.metrics = SystemMetrics(cpu_percent=10.0, gpu_percent=10.0, memory_percent=75.0)
                await sup.tick_once()
                self.assertEqual(sup.snapshot_one("flaky_svc")["status"], "yielded")

                # Headroom returns to 50% -> must wait recover_debounce_seconds again before waking up
                collector.metrics = SystemMetrics(cpu_percent=10.0, gpu_percent=10.0, memory_percent=50.0)
                await sup.tick_once()
                self.assertEqual(sup.snapshot_one("flaky_svc")["status"], "yielded")
                self.assertGreater(sup.snapshot_one("flaky_svc")["recover_pending_seconds"], 0.0)
                await asyncio.sleep(0.4)
                await sup.tick_once()
                self.assertTrue(sup.snapshot_one("flaky_svc")["managed_running"])
            finally:
                await sup.shutdown()

    async def test_panel_api_admin_guard_fail_closed_and_load_yield_toggle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            spec = BackendSpec(
                id="svc_a",
                name="服务A",
                command=[sys.executable, "-c", "import time; time.sleep(10)"],
                load_yield=LoadYieldConfig(enabled=False, memory_threshold=88.0),
            )
            reg = BackendRegistry(root / "backends.json", seed=[spec])
            sup = BackendSupervisor(
                reg,
                root / "logs",
                metrics_collector=_FakeCollector(SystemMetrics(cpu_percent=10.0, gpu_percent=5.0, memory_percent=40.0)),
            )
            req_obj = type("Req", (), {"username": "", "args": {}})()
            body_box = {"data": {}}

            async def _get_body():
                return body_box["data"]

            api = KeeperPanelAPI(
                sup,
                request_getter=lambda: req_obj,
                host_admins_getter=lambda: extract_host_admins({"dashboard": {"username": "admin"}}),
                extra_admins_getter=set,
                body_getter=_get_body,
            )
            handlers = {route: fn for route, fn, _, _ in api.web_api_specs()}
            r1 = await handlers["/astrbot_plugin_backend_keeper/panel/overview"]()
            self.assertEqual(r1["status"], "error")
            self.assertEqual(r1["code"], "unauthenticated")

            req_obj.username = "guest"
            r2 = await handlers["/astrbot_plugin_backend_keeper/panel/overview"]()
            self.assertEqual(r2["code"], "not_admin")

            req_obj.username = "admin"
            r3 = await handlers["/astrbot_plugin_backend_keeper/panel/overview"]()
            self.assertEqual(r3["status"], "ok")
            self.assertEqual(r3["data"]["plugin"], "astrbot_plugin_backend_keeper")
            self.assertIn("system_metrics", r3["data"])

            body_box["data"] = {"action": "load_yield", "id": "svc_a", "enabled": True}
            r4 = await handlers["/astrbot_plugin_backend_keeper/panel/action"]()
            self.assertEqual(r4["status"], "ok")
            self.assertTrue(r4["data"]["item"]["load_yield"]["enabled"])


if __name__ == "__main__":
    unittest.main()
