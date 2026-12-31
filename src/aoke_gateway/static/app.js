"use strict";

const $ = (id) => document.getElementById(id);
let token = "", connected = false, currentState = "stopped", busy = false, initialized = false;
let lastLogId = -1;
let configSignature = "", connectionFailed = false;
const stateLabels = {stopped: "已停止", starting: "启动中", running: "运行中", stopping: "停止中", error: "运行异常"};
const sourceLabels = {ok: ["采集正常", "good"], stale: ["数据超龄", "warn"], error: ["通信失败", "bad"], waiting: ["等待采集", "warn"], offline: ["未运行", "neutral"]};

function badge(element, text, tone) {
  element.textContent = text;
  element.className = `badge ${tone}`;
}

function showError(message) {
  $("error").textContent = message || "";
  $("error").hidden = !message;
}

function updateControls() {
  const active = ["starting", "running", "stopping"].includes(currentState);
  $("settings-fields").disabled = !connected || busy || active;
  $("start").disabled = !connected || busy || active;
  $("stop").disabled = !connected || busy || !["starting", "running"].includes(currentState);
  $("start").textContent = currentState === "starting" ? "正在启动…" : currentState === "running" ? "网关运行中" : currentState === "stopping" ? "正在停止…" : "启动网关";
  $("config-note").textContent = active ? "配置已锁定。修改前请停止网关，等待串口释放。" : "配置仅保留于本次服务进程，关闭后需重新填写。";
}

async function request(path, body) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 4000);
  try {
    const response = await fetch(path, {signal: controller.signal, cache: "no-store", ...(body === undefined ? {} : {
      method: "POST", headers: {"Content-Type": "application/json", "X-Gateway-Token": token}, body: JSON.stringify(body)
    })});
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || `请求失败：${response.status}`);
    return data;
  } finally {
    clearTimeout(timeout);
  }
}

function configFromForm() {
  return {sources: [1, 2].map((i) => ({port: $(`source-${i}`).value.trim(), tank_map: $(`map-${i}`).value.trim()})),
    modbus_port: $("modbus-port").value.trim(), modbus_unit: $("unit").value, modbus_baudrate: $("baudrate").value,
    modbus_parity: $("parity").value, modbus_stopbits: $("stopbits").value,
    aoke_timeout: $("timeout").value, poll_interval: $("poll").value, stale_after: $("stale").value};
}

function fillConfig(config) {
  if (!config) return;
  config.sources.forEach((source, i) => { $(`source-${i + 1}`).value = source.port; $(`map-${i + 1}`).value = source.tank_map; });
  for (const [key, id] of Object.entries({modbus_port: "modbus-port", modbus_unit: "unit", modbus_baudrate: "baudrate",
    modbus_parity: "parity", modbus_stopbits: "stopbits", aoke_timeout: "timeout", poll_interval: "poll", stale_after: "stale"})) $(id).value = config[key];
}

function renderTanks(tanks, unavailable = false) {
  const rows = new Map(tanks.map((tank) => [tank.tank, tank]));
  const fragment = document.createDocumentFragment();
  let validCount = 0;
  for (let i = 1; i <= 18; i++) {
    const tank = rows.get(i), valid = !unavailable && Boolean(tank?.valid);
    if (valid) validCount++;
    const tr = document.createElement("tr");
    const texts = [String(i).padStart(2, "0"), tank ? `控制台 ${tank.source} / ${tank.local_id} 号` : "待配置"];
    for (const text of texts) { const td = document.createElement("td"); td.textContent = text; tr.append(td); }
    for (let j = 0; j < 3; j++) {
      const td = document.createElement("td"), value = document.createElement("span"), address = document.createElement("span");
      value.className = `measurement${valid ? "" : " invalid-value"}`;
      value.textContent = valid ? Number(tank.values[j]).toLocaleString("zh-CN", {maximumSignificantDigits: 7, useGrouping: false}) : "--";
      value.title = valid ? String(tank.values[j]) : "485 输出 NaN 或网关未运行";
      address.className = "address"; address.textContent = String(30001 + (i - 1) * 6 + j * 2);
      td.append(value, address); tr.append(td);
    }
    const quality = document.createElement("td"), status = document.createElement("span");
    const reason = unavailable ? "服务已断连" : tank?.reason || "等待启动";
    badge(status, valid ? "有效" : reason, valid ? "good" : reason === "通信失败" || reason === "探棒故障" ? "bad" : "neutral");
    quality.append(status); tr.append(quality);
    const age = document.createElement("td"); age.className = "age";
    age.textContent = !unavailable && tank?.age != null ? `${tank.age.toFixed(1)} s` : "--";
    tr.append(age); fragment.append(tr);
  }
  $("tank-rows").replaceChildren(fragment);
  $("valid-count").textContent = `${validCount} / 18 有效`;
}

function renderSources(data) {
  for (let i = 1; i <= 2; i++) {
    const source = data.sources.find((item) => item.source === i), config = data.config?.sources[i - 1];
    const [text, tone] = sourceLabels[source?.status || "offline"];
    badge($(`source-status-${i}`), text, tone);
    $(`source-port-${i}`).textContent = config?.port || "未配置";
    $(`source-port-${i}`).title = config?.port || "";
    const age = source?.age != null ? ` · 距成功采集 ${source.age.toFixed(1)} s` : "";
    $(`source-detail-${i}`).textContent = source?.status === "error" ? source.error : source?.status === "offline" || !source ? "等待启动采集" : `本轮返回 ${source.present.length} 罐${age}`;
    $(`source-time-${i}`).textContent = `控制台时间 ${source?.sampled_at || "--"}`;
  }
  $("output-port").textContent = data.config?.modbus_port || "未配置";
  const running = data.state === "running" && data.output.connected;
  badge($("output-status"), running ? "串口已打开" : "未运行", running ? "good" : "neutral");
  $("output-detail").textContent = running ? `站号 ${data.config.modbus_unit} · ${data.config.modbus_baudrate} / 8${data.config.modbus_parity}${data.config.modbus_stopbits} · 仅 04` : "等待启动从站";
  $("output-time").textContent = `接收片段 ${data.output.rx_chunks} / 发送报文 ${data.output.tx_packets}`;
  $("output-time").title = data.output.last_tx ? `最近发送 ${new Date(data.output.last_tx * 1000).toLocaleString("zh-CN")}` : "尚无发送报文；仅串口打开不能证明主站通信正常";
}

function renderLogs(logs) {
  const newest = logs.at(-1)?.id ?? 0;
  if (newest === lastLogId) return;
  lastLogId = newest;
  if (!logs.length) {
    const empty = document.createElement("p");
    empty.className = "log-empty";
    empty.textContent = "启动网关后，将在这里显示采集结果和异常原因。";
    $("logs").replaceChildren(empty);
    return;
  }
  const fragment = document.createDocumentFragment();
  for (const entry of logs) {
    const line = document.createElement("div"), time = document.createElement("time"), level = document.createElement("span"), message = document.createElement("span");
    line.className = `log-line ${entry.level.toLowerCase()}`;
    time.textContent = new Date(entry.time * 1000).toLocaleTimeString("zh-CN", {hour12: false});
    level.className = "log-level"; level.textContent = entry.level;
    message.textContent = entry.message;
    line.append(time, level, message); fragment.append(line);
  }
  const previousScroll = $("logs").scrollTop;
  $("logs").replaceChildren(fragment);
  $("logs").scrollTop = $("follow-log").checked ? $("logs").scrollHeight : previousScroll;
}

async function poll() {
  try {
    const data = await request("/api/state");
    if (token && token !== data.token) { initialized = false; lastLogId = -1; }
    token = data.token;
    connected = true; currentState = data.state;
    const signature = JSON.stringify(data.config);
    if (!initialized || (["starting", "running", "stopping"].includes(data.state) && signature !== configSignature)) fillConfig(data.config);
    initialized = true; configSignature = signature;
    if (connectionFailed) { showError(""); connectionFailed = false; }
    badge($("connection"), "本机服务已连接", "good");
    $("clock").textContent = new Date(data.server_time * 1000).toLocaleTimeString("zh-CN", {hour12: false});
    badge($("gateway-state"), stateLabels[data.state] || data.state, data.state === "running" ? "good" : data.state === "error" ? "bad" : "neutral");
    renderSources(data); renderTanks(data.tanks); renderLogs(data.logs);
    const socketMode = data.config?.sources.some((source) => source.port.startsWith("socket://"));
    $("data-origin").textContent = socketMode ? "当前使用 Socket 测试通道 · 非现场实测 · 页面每秒刷新" : "读取网关实际缓存 · 源值未换算 · 页面每秒刷新";
    if (data.error) showError(data.error);
  } catch (error) {
    connected = false;
    connectionFailed = true;
    badge($("connection"), "与本机服务连接中断", "bad");
    badge($("gateway-state"), "状态未知", "warn");
    for (const id of ["source-status-1", "source-status-2", "output-status"]) badge($(id), "状态未知", "warn");
    for (const id of ["source-detail-1", "source-detail-2", "output-detail"]) $(id).textContent = "与服务断连，无法确认当前运行状态";
    renderTanks([], true);
    showError("页面无法连接本机服务。请检查启动网页的终端；服务恢复后页面会自动重连。");
  }
  updateControls();
}

async function refreshPorts() {
  try {
    const {ports} = await request("/api/ports");
    const options = ports.map((port) => { const option = document.createElement("option"); option.value = port.device; option.label = port.description; return option; });
    $("port-list").replaceChildren(...options);
    $("port-note").textContent = ports.length ? `发现 ${ports.length} 个端口；可选择，也可手动填写。请核对是否为实际适配器。` : "未发现串口。接入适配器后刷新；虚拟测试可手动填写 socket:// 地址。";
  } catch (error) { $("port-note").textContent = `读取串口失败：${error.message}`; }
}

$("example-maps").addEventListener("click", () => {
  $("map-1").value = Array.from({length: 9}, (_, i) => `${i + 1}:${i + 1}`).join(",");
  $("map-2").value = Array.from({length: 9}, (_, i) => `${i + 1}:${i + 10}`).join(",");
});
$("config-form").addEventListener("submit", async (event) => {
  event.preventDefault(); busy = true; updateControls(); showError("");
  try { await request("/api/start", configFromForm()); await poll(); }
  catch (error) { showError(error.message); }
  finally { busy = false; updateControls(); }
});
$("stop").addEventListener("click", async () => {
  busy = true; updateControls(); showError("");
  try { await request("/api/stop", {}); await poll(); }
  catch (error) { showError(error.message); }
  finally { busy = false; updateControls(); }
});
$("refresh-ports").addEventListener("click", refreshPorts);
renderTanks([]);
refreshPorts();
(async function loop() { await poll(); setTimeout(loop, 1000); })();
