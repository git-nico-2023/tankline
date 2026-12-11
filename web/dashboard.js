"use strict";

const byId = (id) => document.getElementById(id);
const pumpButtons = [...document.querySelectorAll("[data-pump]")];
const levelButtons = [...document.querySelectorAll("[data-simulate]")];
const acknowledgeButton = byId("acknowledge-button");
const holdLevel = byId("hold-level");
const simulation = byId("simulation");
const eventList = byId("event-list");
const alertSummary = byId("alert-summary");
const chart = byId("level-chart");
const chartFrame = byId("chart-frame");
const clockTime = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit", second: "2-digit" });
const shortTime = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit" });

let status = null;
let connection = "pending";
let commandPending = false;
let pollTimer;
let pollController;
let history = [];
let eventSignature = "";

function setText(element, value) {
  if (element.textContent !== value) element.textContent = value;
}

function setTag(id, label, tone) {
  const element = byId(id);
  setText(element, label);
  element.dataset.tone = tone;
}

function percentText(value) {
  return Number.isFinite(value) ? `${Math.round(value)}%` : "—";
}

function renderControls() {
  const connected = connection === "live" || connection === "simulation";
  const enabled = connected && !commandPending;
  const pumpOn = connected ? status?.pump_on : null;
  const alarm = status?.alarm;
  const condition = status?.condition;
  const locked = Boolean(alarm) || ["pump_fault", "sensor_fault", "output_fault"].includes(condition);
  const selectedMode = connected && status?.mode === "auto" ? "auto" :
    pumpOn === true ? "on" : pumpOn === false ? "off" : null;

  pumpButtons.forEach((button) => {
    const action = button.dataset.pump;
    const blocked = action === "on" && (locked || condition === "high");
    button.disabled = !enabled || blocked;
    button.setAttribute("aria-pressed", String(action === selectedMode));
  });

  if (pumpOn === true) setTag("pump-status", "Relay on", "good");
  else if (pumpOn === false) setTag("pump-status", "Relay off", "neutral");
  else setTag("pump-status", "Unknown", "neutral");

  let description = "Waiting for the controller before enabling pump controls.";
  if (connection === "offline") description = "Pump controls are unavailable while the controller is offline.";
  else if (connected && alarm) description = "Resolve the alarm and acknowledge it before restarting the pump.";
  else if (connected && locked) description = "The controller is blocking a manual start while the system reports a fault.";
  else if (connected && condition === "high") description = "The tank is at the pump stop level. The relay is held off.";
  else if (connected && status.mode === "auto") {
    description = `Automatic mode starts filling at ${percentText(status.low_threshold)} and stops at ${percentText(status.high_threshold)}.`;
  } else if (connected) description = "Manual mode sets the relay directly. The controller continues to enforce safety limits.";
  setText(byId("pump-description"), description);

  const buzzer = connected ? status?.buzzer_on : null;
  setText(byId("buzzer-status"), buzzer === true ? "Sounding" : buzzer === false ? "Quiet" : "Unknown");
  acknowledgeButton.hidden = !alarm;
  acknowledgeButton.disabled = !enabled || !alarm;

  simulation.hidden = status?.simulated !== true;
  levelButtons.forEach((button) => { button.disabled = !enabled || simulation.hidden; });
  holdLevel.disabled = !enabled || simulation.hidden;
  holdLevel.dataset.held = String(status?.simulation_paused === true);
  setText(holdLevel, status?.simulation_paused === true ? "Resume level" : "Hold level");
}

function renderLevel() {
  const connected = connection === "live" || connection === "simulation";
  const level = connected ? status?.level_percent : null;
  const hasLevel = Number.isFinite(level);
  const distance = connected ? status?.distance_cm : null;
  setText(byId("level-value"), hasLevel ? String(Math.round(level)) : "—");
  byId("level-unit").hidden = !hasLevel;
  setText(byId("distance-value"), Number.isFinite(distance) ? `${distance.toFixed(1)} cm` : "—");
  setText(byId("threshold-value"), percentText(status?.low_threshold));
  setText(byId("high-threshold-value"), percentText(status?.high_threshold));

  const tank = byId("tank-visual");
  tank.dataset.available = String(hasLevel);
  byId("tank-water").style.height = hasLevel ? `${Math.max(0, Math.min(100, level))}%` : "0%";
  const threshold = byId("tank-threshold");
  threshold.hidden = !Number.isFinite(status?.low_threshold);
  if (!threshold.hidden) threshold.style.bottom = `${status.low_threshold}%`;

  if (!connected) setTag("water-status", connection === "pending" ? "Waiting" : "Unavailable", "neutral");
  else if (!hasLevel) setTag("water-status", "No reading", "warning");
  else if (level <= status.low_threshold) setTag("water-status", "Low level", "warning");
  else if (level >= status.high_threshold) setTag("water-status", "At stop level", "good");
  else setTag("water-status", "Normal range", "good");

  const sampleTime = Date.parse(status?.sampled_at);
  let sampled = "Waiting for first reading";
  if (Number.isFinite(sampleTime)) {
    const label = connection === "offline" ? "Last received" : "Last sampled";
    sampled = `${label} ${clockTime.format(sampleTime)}`;
  } else if (connection === "offline") sampled = "Controller unreachable";
  setText(byId("last-sample"), sampled);
}

function renderAlerts() {
  let label = "Waiting";
  let message = "Waiting for controller status.";
  let tone = "neutral";
  if (connection === "offline") {
    label = "Offline";
    message = "Controller connection lost. Live readings and alerts are unavailable.";
    tone = "warning";
  } else if (status?.alarm) {
    label = "Alarm latched";
    message = status.alarm.message;
    tone = "danger";
  } else if (status) {
    const conditions = {
      normal: ["Clear", "No active alerts.", "good"],
      low: ["Low water", `Water has reached the ${percentText(status.low_threshold)} low level threshold.`, "warning"],
      high: ["Clear", `Water has reached the ${percentText(status.high_threshold)} pump stop level.`, "good"],
      sensor_fault: ["Sensor fault", "The controller cannot validate a water level reading.", "danger"],
      pump_fault: ["Pump fault", "The controller detected a pump safety fault.", "danger"],
      output_fault: ["Output fault", "The controller reported a relay or buzzer fault.", "danger"],
    };
    [label, message, tone] = conditions[status.condition] ?? [label, message, tone];
  }
  setTag("alert-status", label, tone);
  alertSummary.dataset.tone = tone;
  setText(alertSummary, message);
  byId("journal-warning").hidden = status?.journal_error !== true;

  const events = [...(status?.events ?? [])]
    .sort((first, second) => Date.parse(second.timestamp) - Date.parse(first.timestamp))
    .slice(0, 4);
  const signature = JSON.stringify(events);
  if (eventSignature === signature) return;
  eventSignature = signature;

  const elements = events.map((event) => {
    const item = document.createElement("li");
    item.dataset.kind = event.kind;
    const dot = document.createElement("span");
    dot.className = "event-dot";
    dot.setAttribute("aria-hidden", "true");
    const description = document.createElement("span");
    description.textContent = event.message;
    item.append(dot, description);

    const timestamp = Date.parse(event.timestamp);
    if (Number.isFinite(timestamp)) {
      const time = document.createElement("time");
      time.dateTime = event.timestamp;
      time.title = new Date(timestamp).toLocaleString();
      time.textContent = shortTime.format(timestamp);
      item.append(time);
    }
    return item;
  });
  eventList.replaceChildren(...elements);
}

function renderHistory() {
  history = (status?.history ?? [])
    .map((sample) => ({ ...sample, time: Date.parse(sample.timestamp) }))
    .filter((sample) => Number.isFinite(sample.time) && Number.isFinite(sample.level_percent))
    .sort((first, second) => first.time - second.time);
  const count = history.length;
  setText(byId("history-count"), count === 0 ? "No samples" : `${count} ${count === 1 ? "sample" : "samples"}`);
  byId("chart-empty").hidden = count > 0;
  let description = "Level history is waiting for readings.";
  if (count > 0) {
    const levels = history.map((sample) => sample.level_percent);
    description = `Lowest ${percentText(Math.min(...levels))}. Highest ${percentText(Math.max(...levels))}. Most recent ${percentText(levels.at(-1))}.`;
  }
  setText(byId("chart-summary"), description);
  drawChart();
}

function drawChart() {
  const { width, height } = chartFrame.getBoundingClientRect();
  if (width < 60 || height < 60) return;
  const ratio = Math.min(devicePixelRatio || 1, 3);
  chart.width = Math.round(width * ratio);
  chart.height = Math.round(height * ratio);
  const context = chart.getContext("2d");
  if (!context) return;
  context.scale(ratio, ratio);

  const left = 37;
  const right = width - 8;
  const top = 10;
  const bottom = height - 23;
  const y = (value) => bottom - (Math.max(0, Math.min(100, value)) / 100) * (bottom - top);
  context.font = "10px system-ui, sans-serif";
  context.fillStyle = "#5d6f68";
  context.textAlign = "right";
  context.textBaseline = "middle";
  [100, 75, 50, 25, 0].forEach((mark) => {
    context.strokeStyle = "#e6ede8";
    context.beginPath();
    context.moveTo(left, y(mark));
    context.lineTo(right, y(mark));
    context.stroke();
    context.fillText(`${mark}%`, left - 7, y(mark));
  });

  if (!history.length) return;
  if (Number.isFinite(status?.low_threshold)) {
    context.strokeStyle = "#b67a37";
    context.setLineDash([4, 4]);
    context.beginPath();
    context.moveTo(left, y(status.low_threshold));
    context.lineTo(right, y(status.low_threshold));
    context.stroke();
    context.setLineDash([]);
  }

  const firstTime = history[0].time;
  const finalTime = history.at(-1).time;
  const x = (time) => firstTime === finalTime ? (left + right) / 2 :
    left + (time - firstTime) / (finalTime - firstTime) * (right - left);
  const points = history.map((sample) => [x(sample.time), y(sample.level_percent)]);
  const [startX, startY] = points[0];
  const [endX, endY] = points.at(-1);

  if (points.length > 1) {
    const fill = context.createLinearGradient(0, top, 0, bottom);
    fill.addColorStop(0, "#07977936");
    fill.addColorStop(1, "#07977908");
    context.fillStyle = fill;
    context.beginPath();
    context.moveTo(startX, startY);
    points.slice(1).forEach(([pointX, pointY]) => context.lineTo(pointX, pointY));
    context.lineTo(endX, bottom);
    context.lineTo(startX, bottom);
    context.closePath();
    context.fill();

    context.strokeStyle = "#087e6c";
    context.lineWidth = 2;
    context.lineJoin = "round";
    context.beginPath();
    context.moveTo(startX, startY);
    points.slice(1).forEach(([pointX, pointY]) => context.lineTo(pointX, pointY));
    context.stroke();
  }

  context.fillStyle = "#087e6c";
  context.beginPath();
  context.arc(endX, endY, 3.25, 0, 2 * Math.PI);
  context.fill();

  context.fillStyle = "#5d6f68";
  context.textBaseline = "alphabetic";
  const format = finalTime - firstTime < 120_000 ? clockTime : shortTime;
  if (firstTime !== finalTime) {
    context.textAlign = "left";
    context.fillText(format.format(firstTime), left, height - 3);
  }
  context.textAlign = firstTime === finalTime ? "center" : "right";
  context.fillText(format.format(finalTime), endX, height - 3);
}

function render() {
  const connectionLabels = { pending: "Connecting", simulation: "Simulation", live: "Controller online", offline: "Offline" };
  byId("connection").dataset.state = connection;
  setText(byId("connection-label"), connectionLabels[connection]);
  renderControls();
  renderLevel();
  renderAlerts();
  renderHistory();
}

function update(data) {
  status = data;
  connection = status.simulated ? "simulation" : "live";
  render();
}

class CommandError extends Error {}

async function request(path, body, controller = new AbortController()) {
  const timeout = setTimeout(() => controller.abort(), 5000);
  try {
    const options = { signal: controller.signal, cache: "no-store" };
    if (body !== null) {
      options.method = "POST";
      options.headers = { "Content-Type": "application/json" };
      options.body = JSON.stringify(body);
    }
    const response = await fetch(path, options);
    const payload = await response.json();
    if (!response.ok) throw new CommandError(payload.error || `The controller returned ${response.status}.`);
    if (typeof payload?.simulated !== "boolean") throw new Error("Unexpected controller response");
    return payload;
  } finally {
    clearTimeout(timeout);
  }
}

function schedulePoll(delay = 2000) {
  clearTimeout(pollTimer);
  pollTimer = setTimeout(refresh, delay);
}

async function refresh() {
  if (commandPending) return;
  const activeRequest = new AbortController();
  pollController = activeRequest;
  try {
    const data = await request("/api/status", null, activeRequest);
    if (pollController === activeRequest) update(data);
  } catch {
    if (pollController === activeRequest) {
      connection = "offline";
      render();
    }
  } finally {
    if (pollController === activeRequest) {
      pollController = null;
      schedulePoll();
    }
  }
}

async function sendCommand(path, body, feedbackId, successMessage) {
  if (commandPending || !["live", "simulation"].includes(connection)) return;
  clearTimeout(pollTimer);
  const activePoll = pollController;
  pollController = null;
  activePoll?.abort();
  commandPending = true;
  const feedback = byId(feedbackId);
  feedback.hidden = true;
  renderControls();

  try {
    update(await request(path, body));
    feedback.dataset.tone = "good";
    setText(feedback, successMessage);
  } catch (error) {
    if (!(error instanceof CommandError)) {
      connection = "offline";
      render();
    }
    feedback.dataset.tone = "danger";
    setText(feedback, error instanceof CommandError ? error.message : "The controller did not confirm the command. Check the current state after reconnecting.");
  } finally {
    feedback.hidden = false;
    commandPending = false;
    renderControls();
    schedulePoll(0);
  }
}

pumpButtons.forEach((button) => {
  button.addEventListener("click", () => {
    const messages = {
      auto: "Automatic mode selected.",
      on: "Manual on command accepted.",
      off: "Manual off command accepted.",
    };
    const action = button.dataset.pump;
    sendCommand("/api/pump", { action }, "command-feedback", messages[action]);
  });
});

acknowledgeButton.addEventListener("click", async () => {
  await sendCommand("/api/alarm", { action: "acknowledge" }, "alarm-feedback", "Alarm acknowledged. Pump remains in manual off.");
  if (acknowledgeButton.hidden && document.activeElement === document.body) alertSummary.focus({ preventScroll: true });
});

levelButtons.forEach((button) => {
  button.addEventListener("click", () => {
    const levels = {
      low: Math.max(0, status.low_threshold - 10),
      normal: (status.low_threshold + status.high_threshold) / 2,
      high: 100,
    };
    const level = levels[button.dataset.simulate];
    sendCommand("/api/simulation", { level_percent: level }, "simulation-feedback", `Simulated water level set to ${percentText(level)}.`);
  });
});

holdLevel.addEventListener("click", () => {
  const hold = status.simulation_paused !== true;
  sendCommand("/api/simulation", { no_rise: hold }, "simulation-feedback", hold ? "Simulated water level held." : "Simulated water level resumed.");
});

const navigation = [...document.querySelectorAll(".side-nav a")];
function setCurrentSection() {
  const section = ["#history", "#alerts"].includes(location.hash) ? location.hash : "#overview";
  navigation.forEach((link) => {
    if (link.hash === section) link.setAttribute("aria-current", "location");
    else link.removeAttribute("aria-current");
  });
}

window.addEventListener("hashchange", setCurrentSection);
setCurrentSection();
new ResizeObserver(drawChart).observe(chartFrame);
refresh();
