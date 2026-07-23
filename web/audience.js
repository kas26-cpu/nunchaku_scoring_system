const $ = (selector) => document.querySelector(selector);

function timer(milliseconds = 0) {
  const seconds = Math.max(0, Math.floor(milliseconds / 1000));
  return `${String(Math.floor(seconds / 60)).padStart(2, "0")}:${String(seconds % 60).padStart(2, "0")}`;
}

const ATTACK = { 1: "ĐÒN CHÂN +1", 2: "ĐÒN THÂN +2", 3: "ĐÒN ĐẦU +3" };

function athleteName(config, team) {
  return team === 1 ? config.red_athlete_name : config.blue_athlete_name;
}

function renderVotes(exchange, config) {
  const votes = exchange?.votes || {};
  $("#audience-vote-title").textContent = exchange ? "BIỂU QUYẾT PHA ĐANG XỬ LÝ" : "BIỂU QUYẾT TRỌNG TÀI";
  $("#audience-vote-grid").innerHTML = [1, 2, 3, 4].map((controller) => {
    const vote = votes[String(controller)];
    if (!vote) return `<div class="audience-vote"><strong>TT ${controller}</strong><span>CHỜ PHIẾU</span></div>`;
    const tone = vote.team === 1 ? "red-vote" : "blue-vote";
    return `<div class="audience-vote ${tone}"><strong>TT ${controller}</strong><span>${athleteName(config, vote.team).toUpperCase()}</span><em>${ATTACK[vote.attack]}</em></div>`;
  }).join("");
}

async function renderAudience() {
  try {
    const response = await fetch("/api/status", { cache: "no-store" });
    if (!response.ok) return;
    const state = await response.json();
    $("#audience-red-name").textContent = state.config.red_athlete_name.toUpperCase();
    $("#audience-blue-name").textContent = state.config.blue_athlete_name.toUpperCase();
    $("#audience-red-club").textContent = state.config.red_club_name;
    $("#audience-blue-club").textContent = state.config.blue_club_name;
    $("#audience-round").textContent = state.config.round_name.toUpperCase();
    $("#audience-red-score").textContent = state.scores.red;
    $("#audience-blue-score").textContent = state.scores.blue;
    $("#audience-timer").textContent = timer(state.remaining_ms);
    $("#audience-phase").textContent = ({ setup: "SẴN SÀNG", live: "ĐANG THI ĐẤU", paused: "TẠM DỪNG", finished: "KẾT THÚC" })[state.phase] || "";
    $("#audience-authority").textContent = state.sensor_auto_available ? "AUTO-SCORE CẢM BIẾN ĐẦU ĐANG HOẠT ĐỘNG" : "CHẤM ĐIỂM THEO QUORUM TRỌNG TÀI";
    const latest = state.decisions?.[0];
    $("#audience-last").textContent = latest
      ? (latest.kind === "award" || latest.kind === "manual" ? `${athleteName(state.config, latest.team).toUpperCase()} · ${ATTACK[latest.points] || `+${latest.points}`}` : latest.reason)
      : "Chờ quyết định đầu tiên";
    renderVotes(state.pending_exchange, state.config);
  } catch (_) { /* The display retains the last valid board during a transient reconnect. */ }
}

renderAudience();
window.setInterval(renderAudience, 250);
