const $ = (selector) => document.querySelector(selector);

function timer(milliseconds = 0) {
  const seconds = Math.max(0, Math.floor(milliseconds / 1000));
  return `${String(Math.floor(seconds / 60)).padStart(2, "0")}:${String(seconds % 60).padStart(2, "0")}`;
}

async function renderAudience() {
  try {
    const response = await fetch("/api/status", { cache: "no-store" });
    if (!response.ok) return;
    const state = await response.json();
    $("#audience-red-name").textContent = state.config.red_name.toUpperCase();
    $("#audience-blue-name").textContent = state.config.blue_name.toUpperCase();
    $("#audience-round").textContent = state.config.round_name.toUpperCase();
    $("#audience-red-score").textContent = state.scores.red;
    $("#audience-blue-score").textContent = state.scores.blue;
    $("#audience-timer").textContent = timer(state.elapsed_ms);
    $("#audience-phase").textContent = ({ setup: "SẴN SÀNG", live: "ĐANG THI ĐẤU", paused: "TẠM DỪNG", finished: "KẾT THÚC" })[state.phase] || "";
    $("#audience-authority").textContent = state.sensor_auto_available ? "AUTO-SCORE CẢM BIẾN ĐẦU ĐANG HOẠT ĐỘNG" : "CHẤM ĐIỂM THEO QUORUM TRỌNG TÀI";
    const latest = state.decisions?.[0];
    $("#audience-last").textContent = latest
      ? (latest.kind === "award" || latest.kind === "manual" ? `${latest.team_name.toUpperCase()} +${latest.points}` : latest.reason)
      : "Chờ quyết định đầu tiên";
  } catch (_) { /* The display retains the last valid board during a transient reconnect. */ }
}

renderAudience();
window.setInterval(renderAudience, 250);
