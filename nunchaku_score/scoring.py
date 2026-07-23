"""Deterministic, auditable scoring state machine.

No packet directly changes a score.  Sensor impacts and referee presses first
enter one ``Exchange``; the engine resolves that exchange after the configured
vote window and records one immutable decision.  This keeps retries, late
packets and conflicting evidence from silently changing the scoreboard.
"""

from __future__ import annotations

import math
import time
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any

from .protocol import AttackType, FLAG_SENSOR_READ_ERROR, FLAG_TRANSPORT_ERROR, RawSample, Team


SENSOR_QUALITY_ERROR_FLAGS = FLAG_SENSOR_READ_ERROR | FLAG_TRANSPORT_ERROR
IMPACT_WARMUP_SAMPLES = 10


class MatchPhase(str, Enum):
    SETUP = "setup"
    LIVE = "live"
    PAUSED = "paused"
    FINISHED = "finished"


def _now_ms() -> float:
    return time.monotonic() * 1000.0


def opponent(team: Team) -> Team:
    if team == Team.RED:
        return Team.BLUE
    if team == Team.BLUE:
        return Team.RED
    return Team.NONE


def team_name(team: Team | int) -> str:
    return "Red" if team == Team.RED else "Blue" if team == Team.BLUE else "Unknown"


def attack_name(attack: AttackType | int) -> str:
    return {
        AttackType.HEAD: "Đầu",
        AttackType.BODY: "Thân",
        AttackType.LEG: "Chân",
    }.get(attack, "Không rõ")


@dataclass
class ScoringConfig:
    # Timing and vote policy
    match_duration_ms: int = 180_000
    simultaneous_window_ms: int = 80
    referee_vote_window_ms: int = 650
    score_lockout_ms: int = 900
    referee_quorum: int = 3
    sensor_timing_uncertainty_ms: int = 5

    # Sensor authority and signal quality
    sensor_enabled: bool = True
    sensor_awards_opponent: bool = True
    require_synced_sensor_clock: bool = True
    sensor_health_timeout_ms: int = 600
    sensor_error_hold_ms: int = 1_500
    impact_delta_g_threshold: float = 3.0
    impact_max_gyro_dps: float = 150.0
    impact_refractory_ms: int = 450

    # Match presentation
    match_number: int = 1
    red_name: str = "Đội Đỏ"
    blue_name: str = "Đội Xanh"
    red_athlete_name: str = "Vận động viên Đỏ"
    blue_athlete_name: str = "Vận động viên Xanh"
    red_club_name: str = ""
    blue_club_name: str = ""
    round_name: str = "Hiệp 1"


@dataclass
class SensorHealth:
    wearer_team: Team
    last_seen_ms: float | None = None
    last_raw_ms: float | None = None
    error_until_ms: float = 0.0
    clock_synced: bool = False
    legacy_only: bool = False
    last_metrics: dict[str, float] = field(default_factory=dict)

    def is_healthy(self, now_ms: float, config: ScoringConfig) -> bool:
        if self.last_raw_ms is None:
            return False
        if self.legacy_only or self.last_raw_ms < now_ms - config.sensor_health_timeout_ms:
            return False
        if self.error_until_ms > now_ms:
            return False
        if config.require_synced_sensor_clock and not self.clock_synced:
            return False
        return True

    def status(self, now_ms: float, config: ScoringConfig) -> str:
        if self.last_seen_ms is None:
            return "offline"
        if self.legacy_only:
            return "legacy"
        if self.error_until_ms > now_ms:
            return "error"
        if self.last_raw_ms is None or self.last_raw_ms < now_ms - config.sensor_health_timeout_ms:
            return "offline"
        if config.require_synced_sensor_clock and not self.clock_synced:
            return "unsynced"
        return "healthy"


@dataclass
class ImpactDetector:
    previous_accel_g: float | None = None
    last_impact_ms: float = -1e12
    clean_samples_since_reset: int = 0

    def reset_baseline(self) -> None:
        """Discard continuity assumptions after a gap or an invalid raw batch."""

        self.previous_accel_g = None
        self.clean_samples_since_reset = 0

    def ingest(
        self,
        sample: RawSample,
        *,
        event_time_ms: float,
        config: ScoringConfig,
    ) -> tuple[bool, dict[str, float]]:
        accel_g = math.sqrt(sample.ax**2 + sample.ay**2 + sample.az**2) / 2048.0
        gyro_dps = math.sqrt(sample.gx**2 + sample.gy**2 + sample.gz**2) / 65.5
        delta_g = 0.0 if self.previous_accel_g is None else abs(accel_g - self.previous_accel_g)
        self.previous_accel_g = accel_g
        self.clean_samples_since_reset += 1

        detected = (
            self.clean_samples_since_reset >= IMPACT_WARMUP_SAMPLES
            and delta_g >= config.impact_delta_g_threshold
            and gyro_dps <= config.impact_max_gyro_dps
            and event_time_ms - self.last_impact_ms >= config.impact_refractory_ms
        )
        if detected:
            self.last_impact_ms = event_time_ms
        return detected, {"accel_g": accel_g, "delta_g": delta_g, "gyro_dps": gyro_dps}


@dataclass(frozen=True)
class ImpactCandidate:
    wearer_team: Team
    score_team: Team
    impact_time_ms: float
    metrics: dict[str, float]


@dataclass(frozen=True)
class RefereeVote:
    controller_id: int
    target_team: Team
    attack: AttackType
    boot_id: int
    event_id: int
    at_ms: float


@dataclass
class Exchange:
    id: str
    opened_at_ms: float
    authority_at_open: str
    health_was_auto: bool
    sensor_candidates: list[ImpactCandidate] = field(default_factory=list)
    votes: dict[int, RefereeVote] = field(default_factory=dict)
    ignored_votes: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class Decision:
    id: str
    at_ms: float
    kind: str  # award | no_score | review | manual | undo
    team: Team | None
    points: int
    reason: str
    authority: str
    exchange_id: str | None
    evidence: dict[str, Any] = field(default_factory=dict)
    undone: bool = False

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "at_ms": round(self.at_ms, 1),
            "kind": self.kind,
            "team": int(self.team) if self.team is not None else None,
            "team_name": team_name(self.team) if self.team is not None else None,
            "points": self.points,
            "reason": self.reason,
            "authority": self.authority,
            "exchange_id": self.exchange_id,
            "evidence": self.evidence,
            "undone": self.undone,
        }


class ScoringEngine:
    """Domain model for one match.  It deliberately has no UI or I/O code."""

    def __init__(self, config: ScoringConfig | None = None) -> None:
        self.config = config or ScoringConfig()
        self.phase = MatchPhase.SETUP
        self.scores: dict[Team, int] = {Team.RED: 0, Team.BLUE: 0}
        self.sensors = {
            Team.RED: SensorHealth(Team.RED),
            Team.BLUE: SensorHealth(Team.BLUE),
        }
        self._detectors = {Team.RED: ImpactDetector(), Team.BLUE: ImpactDetector()}
        self.current_exchange: Exchange | None = None
        self.lockout_until_ms = 0.0
        self.decisions: list[Decision] = []
        self.activity: deque[dict[str, Any]] = deque(maxlen=250)
        self.seen_referee_events: deque[tuple[int, int, int]] = deque(maxlen=512)
        self._seen_referee_event_set: set[tuple[int, int, int]] = set()
        self.match_started_at_ms: float | None = None
        self.paused_at_ms: float | None = None
        self.finished_at_ms: float | None = None
        self.accumulated_pause_ms = 0.0

    # ---- Match controls -------------------------------------------------

    def start(self, now_ms: float | None = None) -> None:
        now_ms = _now_ms() if now_ms is None else now_ms
        if self.phase in (MatchPhase.LIVE, MatchPhase.FINISHED):
            return
        if self.phase == MatchPhase.PAUSED and self.paused_at_ms is not None:
            self.accumulated_pause_ms += now_ms - self.paused_at_ms
            self.paused_at_ms = None
        elif self.match_started_at_ms is None:
            self.match_started_at_ms = now_ms
        self.phase = MatchPhase.LIVE
        self._log("match_started", now_ms, "Trận đấu đang diễn ra")

    def pause(self, now_ms: float | None = None) -> None:
        now_ms = _now_ms() if now_ms is None else now_ms
        if self.phase != MatchPhase.LIVE:
            return
        self.phase = MatchPhase.PAUSED
        self.paused_at_ms = now_ms
        self.current_exchange = None
        self._log("match_paused", now_ms, "Tạm dừng trận đấu")

    def finish(self, now_ms: float | None = None) -> None:
        now_ms = _now_ms() if now_ms is None else now_ms
        if self.phase == MatchPhase.FINISHED:
            return
        self.phase = MatchPhase.FINISHED
        self.finished_at_ms = now_ms
        self.current_exchange = None
        self._log("match_finished", now_ms, "Kết thúc trận đấu")

    def reset_scores(self, now_ms: float | None = None) -> None:
        now_ms = _now_ms() if now_ms is None else now_ms
        self.scores = {Team.RED: 0, Team.BLUE: 0}
        self.decisions.clear()
        self.current_exchange = None
        self.lockout_until_ms = 0.0
        self.match_started_at_ms = None
        self.paused_at_ms = None
        self.finished_at_ms = None
        self.accumulated_pause_ms = 0.0
        self.phase = MatchPhase.SETUP
        self._log("scores_reset", now_ms, "Đặt lại bảng điểm")

    def set_config(self, changes: dict[str, Any], now_ms: float | None = None) -> dict[str, Any]:
        now_ms = _now_ms() if now_ms is None else now_ms
        allowed = set(asdict(self.config))
        applied: dict[str, Any] = {}
        for key, value in changes.items():
            if key not in allowed:
                continue
            old = getattr(self.config, key)
            if isinstance(old, bool):
                value = bool(value)
            elif isinstance(old, int):
                value = int(value)
            elif isinstance(old, float):
                value = float(value)
            elif isinstance(old, str):
                value = str(value)
            self._validate_config_value(key, value)
            setattr(self.config, key, value)
            applied[key] = value
        if applied:
            self._log("settings_changed", now_ms, "Cập nhật thiết lập", applied)
        return applied

    @staticmethod
    def _validate_config_value(key: str, value: Any) -> None:
        limits: dict[str, tuple[float, float]] = {
            "match_duration_ms": (10_000, 3_600_000),
            "simultaneous_window_ms": (0, 1_000),
            "referee_vote_window_ms": (100, 3_000),
            "score_lockout_ms": (0, 10_000),
            "referee_quorum": (1, 4),
            "sensor_timing_uncertainty_ms": (0, 1_000),
            "sensor_health_timeout_ms": (100, 10_000),
            "sensor_error_hold_ms": (100, 60_000),
            "impact_delta_g_threshold": (0.1, 30),
            "impact_max_gyro_dps": (1, 3_000),
            "impact_refractory_ms": (0, 10_000),
        }
        if key in limits:
            lower, upper = limits[key]
            if not lower <= value <= upper:
                raise ValueError(f"{key} must be between {lower} and {upper}")
        elif key == "match_number":
            if not isinstance(value, int) or value < 1:
                raise ValueError("match_number must be a positive integer")
        elif key in ("red_name", "blue_name", "round_name", "red_athlete_name", "blue_athlete_name"):
            if not value.strip() or len(value) > 24:
                raise ValueError(f"{key} must contain 1–24 characters")
        elif key in ("red_club_name", "blue_club_name") and len(value) > 48:
            raise ValueError(f"{key} must contain at most 48 characters")

    # ---- Health and raw sensor data ------------------------------------

    def register_sensor_seen(
        self,
        wearer_team: Team,
        *,
        now_ms: float | None = None,
        raw: bool,
        flags: int = 0,
        clock_synced: bool | None = None,
    ) -> None:
        now_ms = _now_ms() if now_ms is None else now_ms
        if wearer_team not in self.sensors:
            return
        health = self.sensors[wearer_team]
        health.last_seen_ms = now_ms
        if raw:
            health.last_raw_ms = now_ms
            health.legacy_only = False
        elif health.last_raw_ms is None:
            health.legacy_only = True
        if flags & SENSOR_QUALITY_ERROR_FLAGS:
            was_degraded = health.error_until_ms > now_ms
            health.error_until_ms = now_ms + self.config.sensor_error_hold_ms
            if not was_degraded:
                detail = "lỗi I²C" if flags & FLAG_SENSOR_READ_ERROR else "mất mẫu/truyền"
                self._log("sensor_error", now_ms, f"Cảm biến {team_name(wearer_team)} báo {detail}")
        if clock_synced is not None:
            health.clock_synced = clock_synced

    def ingest_raw_samples(
        self,
        wearer_team: Team,
        samples: tuple[RawSample, ...],
        *,
        sample_period_us: int,
        now_ms: float | None = None,
        received_at_ms: float | None = None,
        flags: int = 0,
        clock_synced: bool | None = None,
    ) -> None:
        """Process raw MPU samples and create impact candidates if warranted."""

        now_ms = _now_ms() if now_ms is None else now_ms
        received_at_ms = now_ms if received_at_ms is None else received_at_ms
        if wearer_team not in self._detectors:
            return
        health = self.sensors[wearer_team]
        stale_before_batch = (
            health.last_raw_ms is None
            or received_at_ms - health.last_raw_ms > self.config.sensor_health_timeout_ms
        )
        self.register_sensor_seen(
            wearer_team,
            now_ms=received_at_ms,
            raw=True,
            flags=flags,
            clock_synced=clock_synced,
        )
        detector = self._detectors[wearer_team]
        if flags & SENSOR_QUALITY_ERROR_FLAGS:
            detector.reset_baseline()
            return
        if stale_before_batch:
            detector.reset_baseline()
        # A packet is emitted only after its batch fills.  Place samples at
        # their estimated capture moments relative to its Gateway receipt.
        last_index = len(samples) - 1
        for index, sample in enumerate(samples):
            sample_time_ms = now_ms - (last_index - index) * sample_period_us / 1000.0
            detected, metrics = detector.ingest(sample, event_time_ms=sample_time_ms, config=self.config)
            self.sensors[wearer_team].last_metrics = metrics
            if detected:
                self.ingest_impact(wearer_team, sample_time_ms, metrics)

    def ingest_impact(
        self,
        wearer_team: Team,
        impact_time_ms: float | None = None,
        metrics: dict[str, float] | None = None,
    ) -> None:
        """Add a detected head-impact candidate.

        ``wearer_team`` is intentionally distinct from ``score_team``. For a
        sensor mounted on a helmet, an impact on Red normally awards Blue.
        """

        impact_time_ms = _now_ms() if impact_time_ms is None else impact_time_ms
        if self.phase != MatchPhase.LIVE:
            self._log("ignored_sensor", impact_time_ms, "Va chạm bị bỏ qua khi trận không chạy")
            return
        if impact_time_ms < self.lockout_until_ms:
            self._log("ignored_sensor", impact_time_ms, "Va chạm nằm trong thời gian chống lặp")
            return
        if wearer_team not in (Team.RED, Team.BLUE):
            return
        exchange = self._open_exchange(impact_time_ms)
        score_team = opponent(wearer_team) if self.config.sensor_awards_opponent else wearer_team
        exchange.sensor_candidates.append(
            ImpactCandidate(wearer_team, score_team, impact_time_ms, metrics or {})
        )
        self._log(
            "sensor_impact",
            impact_time_ms,
            f"Phát hiện va chạm trên mũ {team_name(wearer_team)}",
            {"score_team": int(score_team), "metrics": metrics or {}},
        )

    def set_sensor_clock_synced(self, wearer_team: Team, synced: bool) -> None:
        if wearer_team in self.sensors:
            self.sensors[wearer_team].clock_synced = synced

    def sensor_authority(self, now_ms: float) -> tuple[bool, str]:
        if not self.config.sensor_enabled:
            return False, "sensor_disabled"
        unavailable = [
            team_name(team)
            for team, health in self.sensors.items()
            if not health.is_healthy(now_ms, self.config)
        ]
        if unavailable:
            return False, "sensor_fallback:" + ",".join(unavailable)
        return True, "sensor_auto"

    # ---- Referee events -------------------------------------------------

    def ingest_referee_vote(
        self,
        controller_id: int,
        target_team: Team,
        attack: AttackType,
        event_id: int,
        *,
        boot_id: int = 0,
        pressed: bool = True,
        now_ms: float | None = None,
    ) -> None:
        now_ms = _now_ms() if now_ms is None else now_ms
        event_key = (controller_id, boot_id, event_id)
        if event_key in self._seen_referee_event_set:
            self._log("duplicate_remote", now_ms, "Bỏ qua retry remote trùng", {"controller": controller_id})
            return
        self._remember_remote_event(event_key)
        if not pressed:
            return
        if self.phase != MatchPhase.LIVE:
            self._log("ignored_remote", now_ms, "Phiếu trọng tài bị bỏ qua khi trận không chạy")
            return
        if now_ms < self.lockout_until_ms:
            self._log("ignored_remote", now_ms, "Phiếu trọng tài nằm trong thời gian chống lặp")
            return
        if controller_id not in (1, 2, 3, 4):
            self._log("invalid_remote", now_ms, "ID remote không hợp lệ", {"controller": controller_id})
            return
        if target_team not in (Team.RED, Team.BLUE) or attack not in (
            AttackType.HEAD,
            AttackType.BODY,
            AttackType.LEG,
        ):
            self._log("invalid_remote", now_ms, "Phiếu trọng tài không hợp lệ")
            return

        exchange = self._open_exchange(now_ms)
        if controller_id in exchange.votes:
            exchange.ignored_votes.append({"controller": controller_id, "reason": "first_vote_wins"})
            self._log("ignored_remote", now_ms, "Mỗi trọng tài chỉ có phiếu đầu tiên trong một pha")
            return
        exchange.votes[controller_id] = RefereeVote(controller_id, target_team, attack, boot_id, event_id, now_ms)
        self._log(
            "referee_vote",
            now_ms,
            f"TT {controller_id}: {team_name(target_team)} – {attack_name(attack)}",
            {"controller": controller_id, "team": int(target_team), "attack": int(attack)},
        )

    # ---- Resolution -----------------------------------------------------

    def tick(self, now_ms: float | None = None) -> None:
        now_ms = _now_ms() if now_ms is None else now_ms
        if self.phase == MatchPhase.LIVE and self.remaining_ms(now_ms) <= 0:
            self.finish(now_ms)
            return
        exchange = self.current_exchange
        if exchange is None or self.phase != MatchPhase.LIVE:
            return
        if now_ms < exchange.opened_at_ms + self.config.referee_vote_window_ms:
            return
        self._resolve_exchange(exchange, now_ms)
        self.current_exchange = None
        self.lockout_until_ms = now_ms + self.config.score_lockout_ms

    def _open_exchange(self, now_ms: float) -> Exchange:
        if self.current_exchange is None:
            auto, authority = self.sensor_authority(now_ms)
            self.current_exchange = Exchange(
                id=uuid.uuid4().hex[:12],
                opened_at_ms=now_ms,
                authority_at_open=authority,
                health_was_auto=auto,
            )
            self._log("exchange_open", now_ms, "Mở pha chấm điểm", {"authority": authority})
        return self.current_exchange

    def _resolve_exchange(self, exchange: Exchange, now_ms: float) -> None:
        auto_now, current_authority = self.sensor_authority(now_ms)
        auto_head = exchange.health_was_auto and auto_now
        authority = "sensor_auto" if auto_head else current_authority
        sensor_result = self._sensor_result(exchange) if auto_head else ("none", None, "")
        referee_result = self._referee_result(exchange, allow_head=not auto_head)

        evidence = self._exchange_evidence(exchange, sensor_result, referee_result, authority)
        sensor_kind, sensor_team, sensor_reason = sensor_result
        referee_kind, referee_team, referee_points, referee_reason = referee_result

        if auto_head and sensor_kind == "winner":
            if referee_kind == "winner" and referee_team != sensor_team:
                self._record_decision(
                    now_ms,
                    kind="review",
                    team=None,
                    points=0,
                    reason="Sensor đầu và quorum thân/chân chỉ hai đội khác nhau",
                    authority=authority,
                    exchange_id=exchange.id,
                    evidence=evidence,
                )
            else:
                self._record_decision(
                    now_ms,
                    kind="award",
                    team=sensor_team,
                    points=3,
                    reason=sensor_reason,
                    authority=authority,
                    exchange_id=exchange.id,
                    evidence=evidence,
                )
            return

        if auto_head and sensor_kind == "simultaneous":
            if referee_kind == "winner":
                self._record_decision(
                    now_ms,
                    kind="award",
                    team=referee_team,
                    points=referee_points,
                    reason=f"{referee_reason}; đòn đầu đồng thời không tính",
                    authority="referee_body_leg",
                    exchange_id=exchange.id,
                    evidence=evidence,
                )
            elif referee_kind == "conflict":
                self._record_decision(
                    now_ms,
                    kind="review",
                    team=None,
                    points=0,
                    reason="Đòn đầu đồng thời và phiếu trọng tài mâu thuẫn",
                    authority=authority,
                    exchange_id=exchange.id,
                    evidence=evidence,
                )
            else:
                self._record_decision(
                    now_ms,
                    kind="no_score",
                    team=None,
                    points=0,
                    reason="Hai đòn đầu đồng thời trong cửa sổ an toàn",
                    authority=authority,
                    exchange_id=exchange.id,
                    evidence=evidence,
                )
            return

        if referee_kind == "winner":
            self._record_decision(
                now_ms,
                kind="award",
                team=referee_team,
                points=referee_points,
                reason=referee_reason,
                authority="referee_fallback" if not auto_head else "referee_body_leg",
                exchange_id=exchange.id,
                evidence=evidence,
            )
        elif referee_kind == "conflict":
            self._record_decision(
                now_ms,
                kind="review",
                team=None,
                points=0,
                reason="Hai đội cùng đạt quorum trọng tài",
                authority=authority,
                exchange_id=exchange.id,
                evidence=evidence,
            )
        else:
            explanation = "Không đủ 3/4 phiếu trọng tài"
            if auto_head and sensor_kind == "none":
                explanation = "Không có va chạm đầu hợp lệ và không đủ phiếu thân/chân"
            self._record_decision(
                now_ms,
                kind="no_score",
                team=None,
                points=0,
                reason=explanation,
                authority=authority,
                exchange_id=exchange.id,
                evidence=evidence,
            )

    def _sensor_result(self, exchange: Exchange) -> tuple[str, Team | None, str]:
        first_by_wearer: dict[Team, ImpactCandidate] = {}
        for candidate in exchange.sensor_candidates:
            previous = first_by_wearer.get(candidate.wearer_team)
            if previous is None or candidate.impact_time_ms < previous.impact_time_ms:
                first_by_wearer[candidate.wearer_team] = candidate
        candidates = sorted(first_by_wearer.values(), key=lambda item: item.impact_time_ms)
        if not candidates:
            return "none", None, ""
        if len(candidates) == 1:
            candidate = candidates[0]
            return "winner", candidate.score_team, f"Va chạm đầu trên mũ {team_name(candidate.wearer_team)}"

        first, second = candidates[0], candidates[1]
        delta = abs(second.impact_time_ms - first.impact_time_ms)
        safety_window = self.config.simultaneous_window_ms + 2 * self.config.sensor_timing_uncertainty_ms
        if delta <= safety_window:
            return "simultaneous", None, f"Hai va chạm đầu cách {delta:.1f} ms"
        return "winner", first.score_team, f"Va chạm đầu nhanh hơn {delta:.1f} ms"

    def _referee_result(
        self, exchange: Exchange, *, allow_head: bool
    ) -> tuple[str, Team | None, int, str]:
        by_team: dict[Team, list[RefereeVote]] = {Team.RED: [], Team.BLUE: []}
        for vote in exchange.votes.values():
            if vote.attack == AttackType.HEAD and not allow_head:
                continue
            by_team[vote.target_team].append(vote)
        winners = [team for team, votes in by_team.items() if len(votes) >= self.config.referee_quorum]
        if len(winners) > 1:
            return "conflict", None, 0, ""
        if not winners:
            return "none", None, 0, ""
        team = winners[0]
        points = max(int(vote.attack) for vote in by_team[team])
        return "winner", team, points, f"Quorum {len(by_team[team])}/4 trọng tài – {attack_name(AttackType(points))}"

    def _exchange_evidence(
        self,
        exchange: Exchange,
        sensor_result: tuple[str, Team | None, str],
        referee_result: tuple[str, Team | None, int, str],
        authority: str,
    ) -> dict[str, Any]:
        return {
            "authority": authority,
            "sensor_candidates": [
                {
                    "wearer_team": int(candidate.wearer_team),
                    "score_team": int(candidate.score_team),
                    "impact_time_ms": round(candidate.impact_time_ms, 2),
                    "metrics": candidate.metrics,
                }
                for candidate in exchange.sensor_candidates
            ],
            "referee_votes": [
                {
                    "controller": vote.controller_id,
                    "team": int(vote.target_team),
                    "attack": int(vote.attack),
                    "boot_id": vote.boot_id,
                    "event_id": vote.event_id,
                }
                for vote in exchange.votes.values()
            ],
            "sensor_result": sensor_result[0],
            "referee_result": referee_result[0],
        }

    # ---- Operator actions / audit --------------------------------------

    def manual_award(
        self,
        team: Team,
        points: int,
        reason: str,
        *,
        now_ms: float | None = None,
    ) -> None:
        now_ms = _now_ms() if now_ms is None else now_ms
        if team not in (Team.RED, Team.BLUE) or points not in (1, 2, 3):
            raise ValueError("Manual score must target Red/Blue with 1, 2 or 3 points")
        if not reason.strip():
            raise ValueError("A reason is required for a manual score")
        self._record_decision(
            now_ms,
            kind="manual",
            team=team,
            points=points,
            reason=reason.strip(),
            authority="operator",
            exchange_id=None,
            evidence={},
        )

    def undo_last_award(self, *, now_ms: float | None = None, reason: str = "Hoàn tác bởi quản lý") -> bool:
        now_ms = _now_ms() if now_ms is None else now_ms
        for decision in reversed(self.decisions):
            if decision.kind in ("award", "manual") and not decision.undone and decision.team is not None:
                decision.undone = True
                self.scores[decision.team] = max(0, self.scores[decision.team] - decision.points)
                self._record_decision(
                    now_ms,
                    kind="undo",
                    team=decision.team,
                    points=0,
                    reason=reason,
                    authority="operator",
                    exchange_id=decision.exchange_id,
                    evidence={"reversed_decision": decision.id},
                    mutate_score=False,
                )
                return True
        return False

    def _record_decision(
        self,
        at_ms: float,
        *,
        kind: str,
        team: Team | None,
        points: int,
        reason: str,
        authority: str,
        exchange_id: str | None,
        evidence: dict[str, Any],
        mutate_score: bool = True,
    ) -> Decision:
        decision = Decision(uuid.uuid4().hex[:12], at_ms, kind, team, points, reason, authority, exchange_id, evidence)
        self.decisions.append(decision)
        if mutate_score and kind in ("award", "manual") and team is not None:
            self.scores[team] += points
        self._log("decision", at_ms, reason, decision.public())
        return decision

    def _remember_remote_event(self, event_key: tuple[int, int, int]) -> None:
        if len(self.seen_referee_events) == self.seen_referee_events.maxlen:
            stale = self.seen_referee_events.popleft()
            self._seen_referee_event_set.discard(stale)
        self.seen_referee_events.append(event_key)
        self._seen_referee_event_set.add(event_key)

    def _log(self, kind: str, at_ms: float, message: str, details: dict[str, Any] | None = None) -> None:
        self.activity.append(
            {
                "id": uuid.uuid4().hex[:10],
                "at_ms": round(at_ms, 1),
                "kind": kind,
                "message": message,
                "details": details or {},
            }
        )

    # ---- UI projection --------------------------------------------------

    def elapsed_ms(self, now_ms: float | None = None) -> float:
        now_ms = _now_ms() if now_ms is None else now_ms
        if self.match_started_at_ms is None:
            return 0.0
        if self.phase == MatchPhase.PAUSED and self.paused_at_ms is not None:
            endpoint = self.paused_at_ms
        elif self.phase == MatchPhase.FINISHED and self.finished_at_ms is not None:
            endpoint = self.finished_at_ms
        else:
            endpoint = now_ms
        return max(0.0, endpoint - self.match_started_at_ms - self.accumulated_pause_ms)

    def remaining_ms(self, now_ms: float | None = None) -> float:
        return max(0.0, self.config.match_duration_ms - self.elapsed_ms(now_ms))

    def status(self, now_ms: float | None = None) -> dict[str, Any]:
        now_ms = _now_ms() if now_ms is None else now_ms
        self.tick(now_ms)
        auto, authority = self.sensor_authority(now_ms)
        exchange = self.current_exchange
        return {
            "phase": self.phase.value,
            "scores": {"red": self.scores[Team.RED], "blue": self.scores[Team.BLUE]},
            "elapsed_ms": round(self.elapsed_ms(now_ms)),
            "remaining_ms": round(self.remaining_ms(now_ms)),
            "match_duration_ms": self.config.match_duration_ms,
            "config": asdict(self.config),
            "sensor_authority": authority,
            "sensor_auto_available": auto,
            "sensors": {
                team_name(team).lower(): {
                    "status": health.status(now_ms, self.config),
                    "last_seen_ago_ms": None if health.last_seen_ms is None else max(0, round(now_ms - health.last_seen_ms)),
                    "clock_synced": health.clock_synced,
                    "metrics": health.last_metrics,
                }
                for team, health in self.sensors.items()
            },
            "pending_exchange": None
            if exchange is None
            else {
                "id": exchange.id,
                "age_ms": round(now_ms - exchange.opened_at_ms),
                "authority": exchange.authority_at_open,
                "votes": {
                    str(controller): {
                        "team": int(vote.target_team),
                        "attack": int(vote.attack),
                    }
                    for controller, vote in exchange.votes.items()
                },
                "sensor_candidates": len(exchange.sensor_candidates),
            },
            "decisions": [decision.public() for decision in self.decisions[-40:]][::-1],
            "activity": list(self.activity)[-80:][::-1],
        }
