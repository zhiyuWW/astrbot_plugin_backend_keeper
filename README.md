# 后台服务保活管家 (`astrbot_plugin_backend_keeper`)

面向 [AstrBot](https://github.com/AstrBotDevs/AstrBot) 的本地辅助后端统一托管与保活插件。
适合管理本地反代、生图服务、TTS、STT 或任意常驻脚本，提供仪表盘可视化控制、异常退避拉起与**系统高负载自动卸载让路**能力。

## 主要特性

- **默认零内置**：不硬编码任何本机路径、端口或第三方服务，首次安装后注册表为空，所有后端均由用户手动配置。
- **统一托管与保活**：按配置周期巡检受管进程，支持 HTTP 健康探活与 TCP 端口检测；进程异常退出后按 `2 / 5 / 10 / 20 / 30s` 退避自动拉起；端口已被外部进程占用时不会重复启动。
- **高负载自动让路（CPU / GPU / 内存）**：
  - 针对内存或显存占用较高的本地模型服务（如本地 TTS / STT / 生图），可配置 CPU、GPU、内存阈值及三者间的布尔逻辑（`or`、`and` 或自定义布尔表达式，如 `(cpu and gpu) or mem`）。
  - 持续超标超过**卸载防抖时间**后，按进程组与子进程树彻底终止并释放内存，期间普通保活不会误拉起。
  - 每次尝试重新唤起前，结合**预估增量**（可手动填写，留空则自动使用上次卸载实测释放的增量）校验三阈值余量；余量持续满足并超过**恢复防抖时间**后才重新拉起。
  - 若唤起失败，保持让路状态并重置防抖，等待余量再次持续满足三阈值限制后再试。
- **AstrBot 仪表盘可视化面板**：实时显示系统 CPU / GPU / 内存占用与每个后端的运行状态、PID、运行时长、重启/让路次数、倒计时提示与尾部日志，支持在线增删改与一键启停。
- **安全鉴权与轻量依赖**：所有面板接口默认仅限 AstrBot 仪表盘管理员访问；核心逻辑基于 Python 标准库（可选安装 `psutil` 以增强资源采样与子进程树清理）。

## 安装

在 AstrBot 插件市场或插件管理页通过仓库地址安装：

```text
https://github.com/zhiyuWW/astrbot_plugin_backend_keeper
```

或手动克隆到 AstrBot 的 `data/plugins/` 目录后重载插件：

```bash
git clone https://github.com/zhiyuWW/astrbot_plugin_backend_keeper.git
```

## 使用与配置

### 1. 插件基础配置

在 AstrBot 插件配置页可调整：

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `check_interval_seconds` | `5` | 保活巡检与健康探测周期（2–60 秒） |
| `auto_start_on_load` | `true` | 插件加载时自动启动已勾选自启的后端 |
| `admin_panel_user_ids` | `""` | 额外允许访问面板的用户名（逗号分隔，通常留空） |

### 2. 添加受管后端

打开 AstrBot 仪表盘 → **插件** → **服务保活管家** → 点击右上角 **「+ 新增后端」** 填写配置并保存。

配置以原子写入方式保存在：

```text
<AstrBot 数据目录>/plugin_data/astrbot_plugin_backend_keeper/backends.json
```

`backends.json` 示例：

```json
{
  "version": 1,
  "backends": [
    {
      "id": "my_tts",
      "name": "本地语音合成后端",
      "description": "本地 TTS HTTP 服务（127.0.0.1:8000）",
      "command": ["/path/to/venv/bin/python", "/path/to/serve.py", "--port", "8000"],
      "cwd": "/path/to/tts_project",
      "env": {
        "PYTHONUNBUFFERED": "1"
      },
      "port": 8000,
      "health_url": "http://127.0.0.1:8000/health",
      "auto_start": true,
      "keep_alive": true,
      "load_yield": {
        "enabled": true,
        "logic": "custom",
        "expression": "(cpu and gpu) or mem",
        "cpu_threshold": 85.0,
        "gpu_threshold": 85.0,
        "memory_threshold": 88.0,
        "cpu_delta": null,
        "gpu_delta": null,
        "memory_delta": 25.0,
        "yield_debounce_seconds": 10.0,
        "recover_debounce_seconds": 20.0
      }
    }
  ]
}
```

### 3. `load_yield` 高负载让路字段说明

| 字段 | 说明 |
| --- | --- |
| `enabled` | 是否启用高负载自动让路 |
| `cpu_threshold` / `gpu_threshold` / `memory_threshold` | 触发让路的阈值（1–100%，`null` 表示不参与检测） |
| `logic` | 阈值组合逻辑：`or`（任一达标）/ `and`（全部已设达标）/ `custom`（自定义表达式） |
| `expression` | 当 `logic` 为 `custom` 时的布尔表达式，支持 `cpu`、`gpu`、`mem`、括号及 `and` / `or` / `not`（或 `&&` / `||` / `!`） |
| `cpu_delta` / `gpu_delta` / `memory_delta` | 唤起该后端的预估增量（0–100%，留空则自动使用上次卸载实测释放的差值） |
| `yield_debounce_seconds` | 高负载持续多久后执行卸载（0–3600 秒，默认 10 秒） |
| `recover_debounce_seconds` | 系统余量持续满足三阈值限制多久后重新拉起（0–3600 秒，默认 20 秒） |

### 4. 聊天指令

- `/bk status`：查看系统实时 CPU / GPU / 内存占用与所有受管后端状态
- `/bk start <id>`：启动或立即恢复指定后端
- `/bk stop <id>`：停止指定后端
- `/bk restart <id>`：重启指定后端

## 系统指标采集说明

- **CPU / 内存**：优先使用 `psutil`（CPU 采用采集器内部 `cpu_times()` 差值，避免与同进程其他轮询冲突）；无 `psutil` 时自动回退到系统命令（macOS `top` / `vm_stat`、Linux `/proc/stat` / `/proc/meminfo`）。
- **GPU**：macOS 通过 `ioreg` 读取 `IOAccelerator` 利用率；Linux 依次尝试 `nvidia-smi` 与 `/sys/class/drm/card*/device/gpu_busy_percent`。

## 开发与测试

```bash
python3 -m pytest -v tests/test_backend_keeper.py
node --check views/panel/app.js
```

## 开源协议

[MIT](LICENSE)
