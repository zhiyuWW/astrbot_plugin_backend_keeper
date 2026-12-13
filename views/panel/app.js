/* 后台服务保活管家前端（零外部依赖，通过 AstrBotPluginView SDK 通信） */
(function () {
  "use strict";

  var state = { overview: null, busy: false, activeLogId: "", editingId: "" };
  function $(id) { return document.getElementById(id); }

  function showBanner(text, kind) {
    var el = $("banner");
    if (!el) return;
    if (!text) { el.className = "banner"; el.textContent = ""; return; }
    el.textContent = text;
    el.className = "banner show " + (kind === "ok" ? "ok" : "err");
  }

  function unwrap(resp) {
    if (!resp || typeof resp !== "object") throw new Error("宿主返回空响应");
    if (resp.status === "error") throw new Error(resp.message || "接口返回错误");
    if (resp.status === "ok" && resp.data !== undefined) return resp.data;
    return resp;
  }

  async function apiGet(route, params) {
    var sdk = window.AstrBotPluginView;
    if (!sdk || typeof sdk.apiGet !== "function") {
      throw new Error("未检测到 AstrBotPluginView 页面桥接 SDK，请从 AstrBot 仪表盘打开此页面。");
    }
    return unwrap(await sdk.apiGet(route, params || {}));
  }

  async function apiPost(route, body) {
    var sdk = window.AstrBotPluginView;
    if (!sdk || typeof sdk.apiPost !== "function") {
      throw new Error("未检测到 AstrBotPluginView 页面桥接 SDK，请从 AstrBot 仪表盘打开此页面。");
    }
    return unwrap(await sdk.apiPost(route, body || {}));
  }

  function fmtUptime(sec) {
    var s = Number(sec) || 0;
    if (s <= 0) return "—";
    var h = Math.floor(s / 3600);
    var m = Math.floor((s % 3600) / 60);
    var r = s % 60;
    if (h > 0) return h + "h " + m + "m";
    if (m > 0) return m + "m " + r + "s";
    return r + "s";
  }

  function fmtCmd(cmd) {
    if (!Array.isArray(cmd)) return String(cmd || "");
    return cmd.map(function (arg) {
      return /\s/.test(arg) ? JSON.stringify(arg) : arg;
    }).join(" ");
  }

  function esc(text) {
    return String(text == null ? "" : text).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  function setMeter(textId, barId, pct, suffix) {
    var textEl = $(textId);
    var barEl = $(barId);
    if (!textEl || !barEl) return;
    if (pct == null || isNaN(Number(pct))) {
      textEl.textContent = "不支持";
      barEl.style.width = "0%";
      barEl.className = "meter-fill";
      return;
    }
    var v = Math.max(0, Math.min(100, Number(pct)));
    textEl.textContent = v.toFixed(1) + "%" + (suffix || "");
    barEl.style.width = v + "%";
    barEl.className = "meter-fill" + (v >= 85 ? " bad" : (v >= 70 ? " warn" : ""));
  }

  function fmtLoadYieldPolicy(ly) {
    if (!ly || !ly.enabled) return "未开启";
    var parts = [];
    if (ly.cpu_threshold != null) parts.push("CPU≥" + ly.cpu_threshold + "%");
    if (ly.gpu_threshold != null) parts.push("GPU≥" + ly.gpu_threshold + "%");
    if (ly.memory_threshold != null) parts.push("内存≥" + ly.memory_threshold + "%");
    if (!parts.length) return "已开启（未设阈值）";
    var logic = String(ly.logic || "or").toLowerCase();
    var rule;
    if (logic === "custom" && ly.expression) {
      rule = parts.join(", ") + " [" + ly.expression + "]";
    } else if (logic === "and") {
      rule = parts.join(" 且 ");
    } else {
      rule = parts.join(" 或 ");
    }
    var dParts = [];
    if (ly.cpu_delta != null) dParts.push("CPU+" + ly.cpu_delta + "%");
    if (ly.gpu_delta != null) dParts.push("GPU+" + ly.gpu_delta + "%");
    if (ly.memory_delta != null) dParts.push("内存+" + ly.memory_delta + "%");
    var dStr = dParts.length ? (" | 预估增量 " + dParts.join("/")) : " | 增量自动观测";
    return rule + dStr + "（卸载防抖 " + (ly.yield_debounce_seconds != null ? ly.yield_debounce_seconds : 10) + "s / 恢复防抖 " + (ly.recover_debounce_seconds != null ? ly.recover_debounce_seconds : 20) + "s）";
  }

  function renderMetrics(m) {
    m = m || {};
    setMeter("mCpuText", "mCpuBar", m.cpu_percent, "");
    setMeter("mGpuText", "mGpuBar", m.gpu_percent, "");
    var memSuffix = "";
    if (m.memory_used_gb != null && m.memory_total_gb != null) {
      memSuffix = " (" + m.memory_used_gb + " / " + m.memory_total_gb + " GB)";
    }
    setMeter("mMemText", "mMemBar", m.memory_percent, memSuffix);
  }

  function render(overview) {
    state.overview = overview;
    var sum = overview.summary || {};
    $("statTotal").textContent = String(sum.total != null ? sum.total : 0);
    $("statRunning").textContent = String(sum.running != null ? sum.running : 0);
    $("statHealthy").textContent = String(sum.healthy != null ? sum.healthy : 0);
    $("statKeepAlive").textContent = String(sum.keep_alive != null ? sum.keep_alive : 0);
    $("statYielded").textContent = String(sum.yielded != null ? sum.yielded : 0);
    renderMetrics(overview.system_metrics);

    var list = $("backendList");
    var items = Array.isArray(overview.backends) ? overview.backends : [];
    if (!items.length) {
      list.innerHTML = '<div class="empty">暂无受管后端，点击右上角「+ 新增后端」添加。</div>';
      return;
    }
    list.innerHTML = items.map(function (b) {
      var running = b.managed_running === true;
      var yielded = b.status === "yielded";
      var healthText = b.health_detail || (b.health_ok ? "正常" : "未运行");
      if (b.health_ms > 0) healthText += " · " + b.health_ms + "ms";
      var portText = b.port > 0 ? ("127.0.0.1:" + b.port + (b.port_open ? "（监听中）" : "（未监听）")) : "无固定端口";
      var ly = b.load_yield || {};
      var lyEnabled = Boolean(ly.enabled);
      var pendingNote = "";
      if (b.yield_pending_seconds > 0) {
        pendingNote = "系统高负载持续中，约 " + b.yield_pending_seconds + "s 后自动卸载让路";
      } else if (yielded && b.recover_blocked_reason) {
        pendingNote = "暂缓唤起（" + b.recover_blocked_reason + "）";
      } else if (yielded && b.recover_pending_seconds > 0) {
        pendingNote = "余量已满足增量与阈值限制，约 " + b.recover_pending_seconds + "s 后自动拉起恢复";
      }
      return [
        '<article class="svc-card" data-id="' + esc(b.id) + '">',
        '  <div class="svc-head">',
        '    <div class="svc-title">',
        '      <h2>' + esc(b.name) + '</h2>',
        '      <span class="code-tag">' + esc(b.id) + '</span>',
        (lyEnabled ? '<span class="code-tag">高负载让路</span>' : ""),
        '    </div>',
        '    <span class="pill ' + esc(b.status) + '">' + esc(b.status_label) + '</span>',
        '  </div>',
        (b.description ? '<p class="svc-desc">' + esc(b.description) + '</p>' : ""),
        '  <div class="meta-grid">',
        '    <div class="meta-item"><span>端口</span><strong>' + esc(portText) + '</strong></div>',
        '    <div class="meta-item"><span>健康探活</span><strong>' + esc(healthText) + '</strong></div>',
        '    <div class="meta-item"><span>PID / 运行时长</span><strong>' + (b.pid ? (b.pid + " · " + fmtUptime(b.uptime_seconds)) : "—") + '</strong></div>',
        '    <div class="meta-item"><span>保活重启 / 让路次数</span><strong>' + String(b.restart_count || 0) + ' / ' + String(b.yield_count || 0) + '</strong></div>',
        (lyEnabled ? ('    <div class="meta-item" style="grid-column: 1 / -1"><span>高负载让路策略</span><strong>' + esc(fmtLoadYieldPolicy(ly)) + '</strong></div>') : ""),
        '  </div>',
        (pendingNote ? '<div class="svc-warn">' + esc(pendingNote) + '</div>' : ""),
        (b.last_error ? ('<div class="' + (yielded ? 'svc-warn' : 'svc-err') + '">' + esc(b.last_error) + '</div>') : ""),
        '  <div class="svc-controls">',
        '    <div class="btn-group">',
        '      <button type="button" class="small primary" data-act="start" data-id="' + esc(b.id) + '"' + (running ? " disabled" : "") + '>' + (yielded ? "立即恢复" : "启动") + '</button>',
        '      <button type="button" class="small danger" data-act="stop" data-id="' + esc(b.id) + '"' + (!running && b.status !== "restarting" && !yielded ? " disabled" : "") + '>停止</button>',
        '      <button type="button" class="small" data-act="restart" data-id="' + esc(b.id) + '">重启</button>',
        '      <button type="button" class="small" data-act="logs" data-id="' + esc(b.id) + '">日志</button>',
        '      <button type="button" class="small" data-act="edit" data-id="' + esc(b.id) + '">编辑</button>',
        '      <button type="button" class="small danger" data-act="delete" data-id="' + esc(b.id) + '">删除</button>',
        '    </div>',
        '    <div class="toggle-group">',
        '      <label class="toggle-label"><input type="checkbox" data-ka-id="' + esc(b.id) + '"' + (b.keep_alive ? " checked" : "") + '> 异常自动保活</label>',
        '      <label class="toggle-label"><input type="checkbox" data-ly-id="' + esc(b.id) + '"' + (lyEnabled ? " checked" : "") + '> 高负载让路</label>',
        '    </div>',
        '  </div>',
        '</article>'
      ].join("\n");
    }).join("\n");
  }

  async function refresh(silent) {
    try {
      var data = await apiGet("panel/overview");
      render(data);
      if (!silent) showBanner("", "ok");
    } catch (err) {
      showBanner(err.message || String(err), "err");
    }
  }

  async function doAction(action, id, extra) {
    if (state.busy) return;
    state.busy = true;
    try {
      var payload = Object.assign({ action: action, id: id || "" }, extra || {});
      var res = await apiPost("panel/action", payload);
      if (res.overview) render(res.overview);
      showBanner("操作已执行：" + action + (id ? " (" + id + ")" : ""), "ok");
    } catch (err) {
      showBanner(err.message || String(err), "err");
      await refresh(true);
    } finally {
      state.busy = false;
    }
  }

  async function openLogs(id) {
    state.activeLogId = id;
    $("logTitle").textContent = "运行日志 · " + id;
    $("logBox").classList.remove("hidden");
    $("logContent").textContent = "加载日志中…";
    try {
      var res = await apiGet("panel/logs", { id: id, lines: 150 });
      $("logContent").textContent = res.text || "暂无日志";
    } catch (err) {
      $("logContent").textContent = "读取日志失败：" + (err.message || String(err));
    }
  }

  function syncExprVisibility() {
    var wrap = $("fLyExprWrap");
    if (!wrap) return;
    if ($("fLyLogic").value === "custom") {
      wrap.classList.remove("hidden");
    } else {
      wrap.classList.add("hidden");
    }
  }

  function openEditor(item, forceEnableLy) {
    state.editingId = item ? item.id : "";
    $("editorTitle").textContent = item ? ("编辑后端 · " + item.id) : "新增受管后端";
    $("fId").value = item ? item.id : "";
    $("fId").readOnly = Boolean(item);
    $("fName").value = item ? item.name : "";
    $("fDesc").value = item ? (item.description || "") : "";
    $("fCommand").value = item ? fmtCmd(item.command) : "";
    $("fCwd").value = item ? (item.cwd || "") : "";
    $("fPort").value = item ? String(item.port || 0) : "0";
    $("fHealthUrl").value = item ? (item.health_url || "") : "";
    var envObj = (item && item.env && typeof item.env === "object") ? item.env : {};
    $("fEnv").value = Object.keys(envObj).map(function (k) { return k + "=" + envObj[k]; }).join("\n");
    $("fAutoStart").checked = item ? Boolean(item.auto_start) : true;
    $("fKeepAlive").checked = item ? Boolean(item.keep_alive) : true;

    var ly = (item && item.load_yield) || {};
    $("fLyEnabled").checked = forceEnableLy ? true : Boolean(ly.enabled);
    $("fLyCpu").value = ly.cpu_threshold != null ? String(ly.cpu_threshold) : "";
    $("fLyGpu").value = ly.gpu_threshold != null ? String(ly.gpu_threshold) : "";
    $("fLyMem").value = ly.memory_threshold != null ? String(ly.memory_threshold) : "";
    $("fLyCpuDelta").value = ly.cpu_delta != null ? String(ly.cpu_delta) : "";
    $("fLyGpuDelta").value = ly.gpu_delta != null ? String(ly.gpu_delta) : "";
    $("fLyMemDelta").value = ly.memory_delta != null ? String(ly.memory_delta) : "";
    $("fLyLogic").value = ly.logic || "or";
    $("fLyExpr").value = ly.expression || "";
    $("fLyYieldDebounce").value = ly.yield_debounce_seconds != null ? String(ly.yield_debounce_seconds) : "10";
    $("fLyRecoverDebounce").value = ly.recover_debounce_seconds != null ? String(ly.recover_debounce_seconds) : "20";
    syncExprVisibility();

    $("editorBox").classList.remove("hidden");
    $("editorBox").scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  function parseEnvLines(text) {
    var out = {};
    String(text || "").split(/\r?\n/).forEach(function (line) {
      var s = line.trim();
      if (!s || s.startsWith("#")) return;
      var idx = s.indexOf("=");
      if (idx > 0) {
        out[s.slice(0, idx).trim()] = s.slice(idx + 1).trim();
      }
    });
    return out;
  }

  function parseOptNum(val) {
    var s = String(val || "").trim();
    return s === "" ? null : Number(s);
  }

  $("btnRefresh").addEventListener("click", function () { refresh(false); });
  $("btnStartAll").addEventListener("click", function () { doAction("start_all"); });
  $("btnStopAll").addEventListener("click", function () { if (confirm("确定停止所有受管后端服务吗？")) doAction("stop_all"); });
  $("btnAdd").addEventListener("click", function () { openEditor(null, false); });
  $("btnCloseEditor").addEventListener("click", function () { $("editorBox").classList.add("hidden"); });
  $("btnCloseLog").addEventListener("click", function () { $("logBox").classList.add("hidden"); state.activeLogId = ""; });
  $("btnRefreshLog").addEventListener("click", function () { if (state.activeLogId) openLogs(state.activeLogId); });
  $("fLyLogic").addEventListener("change", syncExprVisibility);

  $("backendList").addEventListener("click", function (ev) {
    var btn = ev.target.closest("button[data-act]");
    if (!btn) return;
    var act = btn.getAttribute("data-act");
    var id = btn.getAttribute("data-id");
    if (act === "start" || act === "stop" || act === "restart") {
      doAction(act, id);
    } else if (act === "logs") {
      openLogs(id);
    } else if (act === "edit") {
      var items = (state.overview && state.overview.backends) || [];
      var found = items.find(function (x) { return x.id === id; });
      if (found) openEditor(found, false);
    } else if (act === "delete") {
      if (!confirm("确定停止并删除受管后端 " + id + " 吗？")) return;
      apiPost("panel/delete", { id: id }).then(function (res) {
        if (res.overview) render(res.overview);
        showBanner("已删除后端：" + id, "ok");
      }).catch(function (err) { showBanner(err.message || String(err), "err"); });
    }
  });

  $("backendList").addEventListener("change", function (ev) {
    var kaChk = ev.target.closest("input[data-ka-id]");
    if (kaChk) {
      doAction("keep_alive", kaChk.getAttribute("data-ka-id"), { enabled: kaChk.checked });
      return;
    }
    var lyChk = ev.target.closest("input[data-ly-id]");
    if (lyChk) {
      var id = lyChk.getAttribute("data-ly-id");
      var items = (state.overview && state.overview.backends) || [];
      var found = items.find(function (x) { return x.id === id; });
      var ly = (found && found.load_yield) || {};
      var hasThreshold = ly.cpu_threshold != null || ly.gpu_threshold != null || ly.memory_threshold != null;
      if (lyChk.checked && !hasThreshold) {
        lyChk.checked = false;
        if (found) openEditor(found, true);
        showBanner("请先在下方设置至少一个 CPU / GPU / 内存阈值，再保存启用高负载让路。", "err");
        return;
      }
      doAction("load_yield", id, { enabled: lyChk.checked });
    }
  });

  $("backendForm").addEventListener("submit", async function (ev) {
    ev.preventDefault();
    try {
      var payload = {
        id: $("fId").value.trim(),
        name: $("fName").value.trim(),
        description: $("fDesc").value.trim(),
        command: $("fCommand").value.trim(),
        cwd: $("fCwd").value.trim(),
        port: Number($("fPort").value || 0),
        health_url: $("fHealthUrl").value.trim(),
        env: parseEnvLines($("fEnv").value),
        auto_start: $("fAutoStart").checked,
        keep_alive: $("fKeepAlive").checked,
        load_yield: {
          enabled: $("fLyEnabled").checked,
          logic: $("fLyLogic").value,
          expression: $("fLyExpr").value.trim(),
          cpu_threshold: parseOptNum($("fLyCpu").value),
          gpu_threshold: parseOptNum($("fLyGpu").value),
          memory_threshold: parseOptNum($("fLyMem").value),
          cpu_delta: parseOptNum($("fLyCpuDelta").value),
          gpu_delta: parseOptNum($("fLyGpuDelta").value),
          memory_delta: parseOptNum($("fLyMemDelta").value),
          yield_debounce_seconds: Number($("fLyYieldDebounce").value === "" ? 10 : $("fLyYieldDebounce").value),
          recover_debounce_seconds: Number($("fLyRecoverDebounce").value === "" ? 20 : $("fLyRecoverDebounce").value)
        }
      };
      var res = await apiPost("panel/save", payload);
      if (res.overview) render(res.overview);
      $("editorBox").classList.add("hidden");
      showBanner("已保存后端配置：" + payload.id + "（如需重启生效请点重启/启动）", "ok");
    } catch (err) {
      showBanner(err.message || String(err), "err");
    }
  });

  refresh(true);
  setInterval(function () { if (!document.hidden && !state.busy) refresh(true); }, 5000);
})();
