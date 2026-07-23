const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => [...document.querySelectorAll(selector)];

let latest = null;
let pollTimer = null;

const TEAM = { 1: "Đỏ", 2: "Xanh" };
const ATTACK = { 1: "Chân +1", 2: "Thân +2", 3: "Đầu +3" };
const PHASE = { setup: "THIẾT LẬP", live: "ĐANG THI ĐẤU", paused: "TẠM DỪNG", finished: "KẾT THÚC" };

function escapeHtml(value = "") {
  return String(value).replace(/[&<>'"]/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", "'": "&#039;", '"': "&quot;" })[char]);
}

function formatTimer(milliseconds = 0) {
  const seconds = Math.max(0, Math.floor(milliseconds / 1000));
  const minutes = Math.floor(seconds / 60);
  return `${String(minutes).padStart(2, "0")}:${String(seconds % 60).padStart(2, "0")}`;
}

function athleteName(config, team) {
  return team === 1 ? config.red_athlete_name : config.blue_athlete_name;
}

function awardLabel(decision, config) {
  const attack = ATTACK[decision.points] || `+${decision.points}`;
  return `${athleteName(config, decision.team)} · ${attack}`;
}

function formatAge(milliseconds) {
  if (milliseconds === null || milliseconds === undefined) return "chưa thấy";
  if (milliseconds < 1000) return `${milliseconds} ms`;
  return `${(milliseconds / 1000).toFixed(1)} s`;
}

function toast(message, type = "") {
  const element = document.createElement("div");
  element.className = `toast ${type}`;
  element.textContent = message;
  $("#toast-region").append(element);
  window.setTimeout(() => element.remove(), 4300);
}

async function request(url, options = {}) {
  const response = await fetch(url, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  const content = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(content.error || `HTTP ${response.status}`);
  return content;
}

async function action(name, payload = {}) {
  try {
    const status = await request(`/api/action/${encodeURIComponent(name)}`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
    render(status);
    return status;
  } catch (error) {
    toast(error.message, "error");
    throw error;
  }
}

async function refreshStatus() {
  try {
    render(await request("/api/status"));
  } catch (error) {
    $("#serial-chip").textContent = "● Mất kết nối phần mềm";
    $("#serial-chip").classList.remove("online");
  }
}

function batteryLabel(batteryMv, batteryPercent) {
  if (batteryMv === null || batteryMv === undefined) return "Chưa đo";
  const percent = batteryPercent === null || batteryPercent === undefined ? "?" : `${batteryPercent}%`;
  return `${percent} · ${(Number(batteryMv) / 1000).toFixed(2)} V`;
}

function sensorCard(team, data, telemetry) {
  const state = data?.status || "offline";
  const metrics = data?.metrics || {};
  const battery = telemetry || {};
  return `
    <div class="sensor-title"><span>Cảm biến ${TEAM[team]}</span><span class="sensor-state">${escapeHtml(state)}</span></div>
    <div class="metric-line"><span>Lần cuối</span><strong>${formatAge(data?.last_seen_ago_ms)}</strong></div>
    <div class="metric-line"><span>Δ gia tốc</span><strong>${Number(metrics.delta_g || 0).toFixed(2)} g</strong></div>
    <div class="metric-line"><span>Gyro</span><strong>${Number(metrics.gyro_dps || 0).toFixed(0)} °/s</strong></div>
    <div class="metric-line"><span>PIN 1S</span><strong>${batteryLabel(battery.battery_mv, battery.battery_percent)}</strong></div>
    <div class="metric-line"><span>Clock</span><strong>${data?.clock_synced ? "SYNC" : "CHƯA SYNC"}</strong></div>`;
}

function resizeCanvas(canvas) {
  const bounds = canvas.getBoundingClientRect();
  const ratio = Math.min(window.devicePixelRatio || 1, 2);
  const width = Math.max(1, Math.round(bounds.width));
  const height = Math.max(1, Math.round(bounds.height));
  if (canvas.width !== width * ratio || canvas.height !== height * ratio) {
    canvas.width = width * ratio;
    canvas.height = height * ratio;
  }
  const context = canvas.getContext("2d");
  context.setTransform(ratio, 0, 0, ratio, 0, 0);
  return { context, width, height };
}

function drawTelemetryChart(canvas, telemetry, metric, minimum, suffix) {
  const { context, width, height } = resizeCanvas(canvas);
  context.clearRect(0, 0, width, height);
  const datasets = [
    { points: telemetry?.red?.history || [], color: "#ff4a5e" },
    { points: telemetry?.blue?.history || [], color: "#3b8cff" },
  ];
  const values = datasets.flatMap((dataset) => dataset.points.map((point) => Number(point[metric] || 0)));
  if (!values.length) {
    context.fillStyle = "#7d8aa6";
    context.font = "12px system-ui, sans-serif";
    context.textAlign = "center";
    context.fillText("Chờ dữ liệu từ sensor", width / 2, height / 2);
    return;
  }

  const left = 42;
  const right = 10;
  const top = 12;
  const bottom = 22;
  const chartWidth = Math.max(1, width - left - right);
  const chartHeight = Math.max(1, height - top - bottom);
  const allPoints = datasets.flatMap((dataset) => dataset.points);
  const firstAt = Math.min(...allPoints.map((point) => Number(point.at_ms || 0)));
  const latestAt = Math.max(...allPoints.map((point) => Number(point.at_ms || 0)));
  const span = Math.max(1000, latestAt - firstAt);
  const maximum = Math.max(minimum, ...values) * 1.14;

  context.font = "10px system-ui, sans-serif";
  context.textAlign = "right";
  context.lineWidth = 1;
  for (let line = 0; line <= 3; line += 1) {
    const ratio = line / 3;
    const y = top + chartHeight * ratio;
    const value = maximum * (1 - ratio);
    context.strokeStyle = "rgba(147, 161, 189, 0.16)";
    context.beginPath();
    context.moveTo(left, y);
    context.lineTo(width - right, y);
    context.stroke();
    context.fillStyle = "#7886a3";
    context.fillText(`${value.toFixed(maximum < 10 ? 1 : 0)}${suffix}`, left - 6, y + 3);
  }

  for (const dataset of datasets) {
    if (!dataset.points.length) continue;
    context.strokeStyle = dataset.color;
    context.lineWidth = 2;
    context.lineJoin = "round";
    context.lineCap = "round";
    context.beginPath();
    dataset.points.forEach((point, index) => {
      const x = left + (Number(point.at_ms || firstAt) - firstAt) / span * chartWidth;
      const y = top + (1 - Number(point[metric] || 0) / maximum) * chartHeight;
      if (index === 0) context.moveTo(x, y);
      else context.lineTo(x, y);
    });
    context.stroke();
  }

  context.fillStyle = "#7886a3";
  context.textAlign = "left";
  context.fillText(`${Math.round(span / 1000)} giây`, left, height - 6);
  context.textAlign = "right";
  context.fillText("hiện tại", width - right, height - 6);
}

function renderTelemetry(telemetry) {
  drawTelemetryChart($("#delta-chart"), telemetry, "delta_g", 1, " g");
  drawTelemetryChart($("#gyro-chart"), telemetry, "gyro_dps", 25, "");
  const redPoints = telemetry?.red?.history?.length || 0;
  const bluePoints = telemetry?.blue?.history?.length || 0;
  $("#telemetry-state").textContent = redPoints || bluePoints
    ? `Đỏ ${redPoints} · Xanh ${bluePoints} mẫu`
    : "Đang chờ dữ liệu";
}

function renderDevices(devices = []) {
  const container = $("#device-list");
  container.innerHTML = devices.map((device) => {
    const online = device.status === "online";
    const meta = online
      ? `${device.rssi ?? "?"} dBm · ${batteryLabel(device.battery_mv, device.battery_percent)}`
      : "Chưa có tín hiệu";
    return `<div class="device-card ${online ? "online" : ""}">
      <i class="device-dot"></i><div><div class="device-name">${escapeHtml(device.label)}</div>
      <div class="device-meta">${escapeHtml(meta)}</div></div></div>`;
  }).join("");
}

function renderVotes(pending) {
  const matrix = $("#vote-matrix");
  const votes = pending?.votes || {};
  matrix.innerHTML = [1, 2, 3, 4].map((controller) => {
    const vote = votes[String(controller)];
    if (!vote) return `<div class="vote-cell"><strong>TRỌNG TÀI ${controller}</strong><span>Chờ phiếu</span></div>`;
    const klass = vote.team === 1 ? "red-vote" : "blue-vote";
    return `<div class="vote-cell ${klass}"><strong>TRỌNG TÀI ${controller}</strong><span>${TEAM[vote.team]} · ${ATTACK[vote.attack]}</span></div>`;
  }).join("");
  $("#pending-age").textContent = pending ? `Pha đang mở · ${pending.age_ms} ms` : "Chưa có pha";
}

function renderDecisions(decisions = [], config = {}) {
  const container = $("#decision-list");
  if (!decisions.length) {
    container.innerHTML = '<div class="empty-state">Chưa có quyết định nào. Mọi điểm, bỏ điểm và review sẽ xuất hiện ở đây.</div>';
    return;
  }
  container.innerHTML = decisions.map((decision) => {
    const scoreText = decision.kind === "award" || decision.kind === "manual"
      ? awardLabel(decision, config)
      : decision.kind === "review" ? "CẦN REVIEW" : decision.kind === "undo" ? "ĐÃ HOÀN" : "KHÔNG ĐIỂM";
    const teamClass = decision.team === 1 ? "red" : decision.team === 2 ? "blue" : "neutral";
    const authority = decision.authority?.replaceAll("_", " ") || "";
    return `<div class="decision-row ${escapeHtml(decision.kind)}">
      <span class="decision-time">${escapeHtml(authority.toUpperCase())}</span>
      <div class="decision-message">${escapeHtml(decision.reason)}<small>${decision.undone ? "Đã được hoàn tác" : "Đã ghi vào audit"}</small></div>
      <strong class="decision-score ${teamClass}">${escapeHtml(scoreText)}</strong>
    </div>`;
  }).join("");
}

function render(status) {
  latest = status;
  const { config, scores, phase, sensors, serial, telemetry } = status;
  $("#red-athlete-name").textContent = config.red_athlete_name;
  $("#blue-athlete-name").textContent = config.blue_athlete_name;
  $("#red-club-name").textContent = config.red_club_name || "RED CORNER";
  $("#blue-club-name").textContent = config.blue_club_name || "BLUE CORNER";
  $("#round-name").textContent = config.round_name.toUpperCase();
  $("#red-score").textContent = scores.red;
  $("#blue-score").textContent = scores.blue;
  $("#match-timer").textContent = formatTimer(status.remaining_ms);
  $("#sensor-enabled").checked = Boolean(config.sensor_enabled);
  $("#record-raw").checked = Boolean(status.record_raw);

  const phaseChip = $("#phase-chip");
  phaseChip.textContent = PHASE[phase] || phase;
  phaseChip.className = `status-chip ${phase === "live" ? "success" : phase === "paused" ? "warning" : phase === "finished" ? "danger" : "neutral"}`;
  $("#start-button").textContent = phase === "paused" ? "Tiếp tục" : "Bắt đầu";
  $("#pause-button").disabled = phase !== "live";
  $("#finish-button").disabled = !["live", "paused"].includes(phase);

  const authorityChip = $("#authority-chip");
  authorityChip.textContent = status.sensor_auto_available ? "SENSOR AUTO" : "REFEREE FALLBACK";
  authorityChip.className = `status-chip ${status.sensor_auto_available ? "success" : "warning"}`;
  $("#authority-title").textContent = status.sensor_auto_available ? "Auto-score đòn đầu đang sẵn sàng" : "Đòn đầu dùng cơ chế fallback";
  $("#authority-description").textContent = status.sensor_auto_available
    ? "Cả hai cảm biến raw hợp lệ. Laptop sẽ so thời điểm va chạm trong cửa sổ an toàn; remote vẫn chấm thân/chân."
    : "Một hoặc cả hai cảm biến không đủ điều kiện, hoặc quản lý đã tắt auto-score. Đòn đầu cần quorum 3/4 trọng tài.";
  $("#sensor-red-card").className = `sensor-card ${sensors.red?.status || "offline"}`;
  $("#sensor-blue-card").className = `sensor-card ${sensors.blue?.status || "offline"}`;
  $("#sensor-red-card").innerHTML = sensorCard(1, sensors.red, telemetry?.red);
  $("#sensor-blue-card").innerHTML = sensorCard(2, sensors.blue, telemetry?.blue);
  renderTelemetry(telemetry);

  const serialChip = $("#serial-chip");
  serialChip.textContent = serial.connected ? `● Gateway ${serial.port} · ${serial.frames_received} frame` : "● Gateway chưa kết nối";
  serialChip.classList.toggle("online", Boolean(serial.connected));
  $("#serial-connect").textContent = serial.connected ? "Ngắt kết nối" : "Kết nối";
  renderDevices(status.devices);
  renderVotes(status.pending_exchange);
  renderDecisions(status.decisions, config);
  const roster = Array.isArray(status.roster) ? status.roster : [];
  const matchSelect = $("#roster-match");
  const currentMatch = String(config.match_number || "");
  matchSelect.innerHTML = roster.length
    ? roster.map((entry) => `<option value="${entry.match_number}">Trận ${entry.match_number}</option>`).join("")
    : '<option value="">Chưa có danh sách</option>';
  matchSelect.value = currentMatch;
  $("#roster-status").textContent = roster.length
    ? `${roster.length} cặp · Trận ${config.match_number}`
    : `${config.red_athlete_name} · ${config.blue_athlete_name}`;

  const last = status.decisions?.[0];
  $("#last-decision").textContent = last
    ? (last.kind === "award" || last.kind === "manual" ? `${awardLabel(last, config)} · ${last.reason}` : last.reason)
    : phase === "live" ? "Chờ tín hiệu đầu tiên" : "Chờ bắt đầu trận đấu";
}

async function refreshPorts() {
  try {
    const { ports } = await request("/api/ports");
    const select = $("#port-select");
    const existing = select.value;
    if (!ports.length) {
      select.innerHTML = '<option value="">Không phát hiện cổng (cài pyserial nếu cần)</option>';
      return;
    }
    select.innerHTML = ports.map((port) => `<option value="${escapeHtml(port.device)}">${escapeHtml(port.device)} — ${escapeHtml(port.description)}</option>`).join("");
    if ([...select.options].some((option) => option.value === existing)) select.value = existing;
  } catch (error) {
    toast(error.message, "error");
  }
}

function fillSettings(config) {
  const form = $("#settings-form");
  for (const [key, value] of Object.entries(config)) {
    const input = form.elements.namedItem(key);
    if (!input) continue;
    if (input.type === "checkbox") input.checked = Boolean(value);
    else input.value = value;
  }
  form.elements.namedItem("match_duration_seconds").value = Math.round(config.match_duration_ms / 1000);
}

function settingsPayload() {
  const form = $("#settings-form");
  const numeric = ["simultaneous_window_ms", "referee_vote_window_ms", "score_lockout_ms", "sensor_health_timeout_ms", "impact_delta_g_threshold", "impact_max_gyro_dps", "impact_refractory_ms", "sensor_timing_uncertainty_ms"];
  const payload = {};
  for (const key of numeric) payload[key] = Number(form.elements.namedItem(key).value);
  payload.match_duration_ms = Number(form.elements.namedItem("match_duration_seconds").value) * 1000;
  for (const key of ["red_athlete_name", "red_club_name", "blue_athlete_name", "blue_club_name", "round_name"]) payload[key] = form.elements.namedItem(key).value.trim();
  for (const key of ["sensor_awards_opponent", "require_synced_sensor_clock"]) payload[key] = form.elements.namedItem(key).checked;
  return payload;
}

function bindEvents() {
  $("#start-button").addEventListener("click", () => action("start"));
  $("#pause-button").addEventListener("click", () => action("pause"));
  $("#reset-button").addEventListener("click", async () => {
    if (window.confirm("Tạo trận mới và đặt lại bảng điểm? Lịch sử trận trước vẫn còn trong SQLite.")) await action("reset");
  });
  $("#finish-button").addEventListener("click", async () => {
    if (window.confirm("Kết thúc trận đấu? Tín hiệu tiếp theo sẽ không được tính.")) await action("finish");
  });
  $("#close-project-button").addEventListener("click", () => $("#project-close-dialog").showModal());
  $("#cancel-project-close").addEventListener("click", () => $("#project-close-dialog").close());
  $("#keep-project-open").addEventListener("click", () => $("#project-close-dialog").close());
  $("#confirm-project-close").addEventListener("click", async () => {
    try {
      await request("/api/project/close", { method: "POST", body: "{}" });
      if (pollTimer !== null) window.clearInterval(pollTimer);
      $("#project-close-dialog").close();
      $("#project-closed").hidden = false;
    } catch (error) {
      toast(error.message, "error");
    }
  });
  $("#sensor-enabled").addEventListener("change", (event) => action("settings", { sensor_enabled: event.target.checked }));
  $("#record-raw").addEventListener("change", (event) => action("record_raw", { enabled: event.target.checked }));
  $("#import-athletes").addEventListener("click", async () => {
    const file = $("#athlete-csv").files?.[0];
    if (!file) {
      toast("Chọn tệp CSV trước", "error");
      return;
    }
    try {
      const csv = await file.text();
      const status = await request("/api/athletes/import", {
        method: "POST",
        body: JSON.stringify({ csv }),
      });
      render(status);
      toast("Đã nhập vận động viên", "success");
    } catch (error) {
      toast(error.message, "error");
    }
  });
  $("#download-athlete-template").addEventListener("click", () => {
    window.location.href = "/api/athletes/template.csv";
  });
  $("#roster-match").addEventListener("change", async (event) => {
    if (!event.target.value) return;
    try {
      render(await action("select_match", { match_number: Number(event.target.value) }));
      toast(`Đã chọn trận số ${event.target.value}`, "success");
    } catch (error) {
      toast(error.message, "error");
    }
  });
  $("#audience-button").addEventListener("click", () => window.open("/audience.html", "nunchaku-audience"));
  $("#settings-button").addEventListener("click", () => {
    if (latest) fillSettings(latest.config);
    $("#settings-dialog").showModal();
  });
  $("#close-settings").addEventListener("click", () => $("#settings-dialog").close());
  $("#cancel-settings").addEventListener("click", () => $("#settings-dialog").close());
  $("#settings-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    try {
      await action("settings", settingsPayload());
      $("#settings-dialog").close();
      toast("Đã lưu thiết lập", "success");
    } catch (_) { /* request already showed the error */ }
  });
  $("#refresh-ports").addEventListener("click", refreshPorts);
  $("#serial-connect").addEventListener("click", async () => {
    try {
      if (latest?.serial?.connected) {
        await request("/api/serial/disconnect", { method: "POST", body: "{}" }).then(render);
      } else {
        const port = $("#port-select").value;
        if (!port) throw new Error("Chọn cổng Serial của Gateway trước");
        const status = await request("/api/serial/connect", {
          method: "POST",
          body: JSON.stringify({ port, baud: Number($("#baud-select").value) }),
        });
        render(status); toast("Đã kết nối Gateway", "success");
      }
    } catch (error) { toast(error.message, "error"); }
  });
  $("#manual-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const team = Number($("input[name='manual-team']:checked").value);
    const points = Number($("input[name='manual-points']:checked").value);
    const reason = $("#manual-reason").value.trim();
    try {
      await action("manual_award", { team, points, reason });
      $("#manual-reason").value = "";
      toast("Đã ghi quyết định thủ công", "success");
    } catch (_) { /* request already showed error */ }
  });
  $("#undo-button").addEventListener("click", async () => {
    if (window.confirm("Hoàn tác điểm chính thức gần nhất? Thao tác được ghi audit.")) await action("undo");
  });
  $("#export-button").addEventListener("click", async () => {
    try {
      const result = await request("/api/export", { method: "POST", body: "{}" });
      window.location.assign(result.download);
    } catch (error) { toast(error.message, "error"); }
  });
  $$('[data-sim-impact]').forEach((button) => button.addEventListener("click", () => action("simulate_sensor", { wearer_team: Number(button.dataset.simImpact) })));
  $("#sim-vote").addEventListener("click", () => action("simulate_vote", {
    controller_id: Number($("#sim-controller").value), team: Number($("#sim-team").value), attack: Number($("#sim-attack").value), event_id: Date.now(),
  }));
}

async function boot() {
  bindEvents();
  await Promise.all([refreshPorts(), refreshStatus()]);
  pollTimer = window.setInterval(refreshStatus, 250);
  window.addEventListener("resize", () => { if (latest) renderTelemetry(latest.telemetry); });
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refreshStatus(); });
}

boot();
