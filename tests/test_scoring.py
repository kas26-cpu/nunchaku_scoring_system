import unittest

from nunchaku_score.protocol import AttackType, FLAG_TRANSPORT_ERROR, RawSample, Team
from nunchaku_score.scoring import ImpactDetector, ScoringConfig, ScoringEngine


class ScoringTests(unittest.TestCase):
    def setUp(self):
        self.config = ScoringConfig(
            simultaneous_window_ms=80,
            sensor_timing_uncertainty_ms=0,
            referee_vote_window_ms=100,
            sensor_health_timeout_ms=1_000,
            score_lockout_ms=10,
        )

    def _live_with_healthy_sensors(self):
        engine = ScoringEngine(self.config)
        engine.start(0)
        engine.register_sensor_seen(Team.RED, now_ms=1, raw=True, clock_synced=True)
        engine.register_sensor_seen(Team.BLUE, now_ms=1, raw=True, clock_synced=True)
        return engine

    @staticmethod
    def _keep_healthy(engine, now):
        engine.register_sensor_seen(Team.RED, now_ms=now, raw=True, clock_synced=True)
        engine.register_sensor_seen(Team.BLUE, now_ms=now, raw=True, clock_synced=True)

    def test_one_helmet_impact_awards_opponent(self):
        engine = self._live_with_healthy_sensors()
        engine.ingest_impact(Team.RED, 10, {"delta_g": 4.0})
        self._keep_healthy(engine, 111)
        engine.tick(111)
        self.assertEqual(engine.scores[Team.RED], 0)
        self.assertEqual(engine.scores[Team.BLUE], 3)
        self.assertEqual(engine.decisions[-1].authority, "sensor_auto")

    def test_head_impacts_inside_simultaneous_window_do_not_score(self):
        engine = self._live_with_healthy_sensors()
        engine.ingest_impact(Team.RED, 10)
        engine.ingest_impact(Team.BLUE, 80)  # 70 ms, therefore simultaneous
        self._keep_healthy(engine, 181)
        engine.tick(181)
        self.assertEqual(engine.scores[Team.RED], 0)
        self.assertEqual(engine.scores[Team.BLUE], 0)
        self.assertEqual(engine.decisions[-1].kind, "no_score")

    def test_earlier_head_impact_wins_outside_window(self):
        engine = self._live_with_healthy_sensors()
        engine.ingest_impact(Team.RED, 10)  # awards Blue if earliest
        engine.ingest_impact(Team.BLUE, 120)
        self._keep_healthy(engine, 221)
        engine.tick(221)
        self.assertEqual(engine.scores[Team.BLUE], 3)
        self.assertEqual(engine.scores[Team.RED], 0)

    def test_fallback_vote_uses_team_quorum_then_highest_attack(self):
        config = ScoringConfig(sensor_enabled=False, referee_vote_window_ms=100, score_lockout_ms=10)
        engine = ScoringEngine(config)
        engine.start(0)
        # This is the user's stated 2 body + 2 head case: four referees agree
        # on Red, and Head has priority even though it has only two votes.
        engine.ingest_referee_vote(1, Team.RED, AttackType.BODY, 1, now_ms=10)
        engine.ingest_referee_vote(2, Team.RED, AttackType.HEAD, 2, now_ms=20)
        engine.ingest_referee_vote(3, Team.RED, AttackType.BODY, 3, now_ms=30)
        engine.ingest_referee_vote(4, Team.RED, AttackType.HEAD, 4, now_ms=40)
        engine.tick(111)
        self.assertEqual(engine.scores[Team.RED], 3)
        self.assertEqual(engine.decisions[-1].points, 3)

    def test_fallback_does_not_let_higher_attack_overrule_team_without_quorum(self):
        config = ScoringConfig(sensor_enabled=False, referee_vote_window_ms=100, score_lockout_ms=10)
        engine = ScoringEngine(config)
        engine.start(0)
        engine.ingest_referee_vote(1, Team.RED, AttackType.LEG, 1, now_ms=10)
        engine.ingest_referee_vote(2, Team.RED, AttackType.LEG, 2, now_ms=20)
        engine.ingest_referee_vote(3, Team.RED, AttackType.LEG, 3, now_ms=30)
        engine.ingest_referee_vote(4, Team.BLUE, AttackType.HEAD, 4, now_ms=40)
        engine.tick(111)
        self.assertEqual(engine.scores[Team.RED], 1)
        self.assertEqual(engine.scores[Team.BLUE], 0)

    def test_duplicate_remote_retries_only_count_once(self):
        config = ScoringConfig(sensor_enabled=False, referee_vote_window_ms=100, score_lockout_ms=10)
        engine = ScoringEngine(config)
        engine.start(0)
        for _ in range(5):
            engine.ingest_referee_vote(1, Team.RED, AttackType.HEAD, 42, now_ms=10)
        engine.ingest_referee_vote(2, Team.RED, AttackType.HEAD, 43, now_ms=20)
        engine.ingest_referee_vote(3, Team.RED, AttackType.HEAD, 44, now_ms=30)
        engine.tick(111)
        self.assertEqual(engine.scores[Team.RED], 3)
        self.assertEqual(len(engine.decisions), 1)

    def test_remote_reboot_can_reuse_event_id(self):
        config = ScoringConfig(sensor_enabled=False, referee_vote_window_ms=10, score_lockout_ms=0)
        engine = ScoringEngine(config)
        engine.start(0)
        for controller_id in (1, 2, 3):
            engine.ingest_referee_vote(
                controller_id,
                Team.RED,
                AttackType.HEAD,
                1,
                boot_id=1,
                now_ms=float(controller_id),
            )
        engine.tick(11)

        for controller_id, event_id in ((1, 1), (2, 2), (3, 3)):
            engine.ingest_referee_vote(
                controller_id,
                Team.BLUE,
                AttackType.HEAD,
                event_id,
                boot_id=2,
                now_ms=20.0 + controller_id,
            )
        engine.tick(31)

        self.assertEqual(engine.scores[Team.RED], 3)
        self.assertEqual(engine.scores[Team.BLUE], 3)

    def test_transport_error_batch_resets_detector_without_an_impact(self):
        engine = ScoringEngine(ScoringConfig(sensor_enabled=False))
        engine.start(0)
        engine.ingest_raw_samples(
            Team.RED,
            (RawSample(0, 0, 10_240, 0, 0, 0, 0),),
            sample_period_us=10_000,
            now_ms=10,
            flags=FLAG_TRANSPORT_ERROR,
            clock_synced=True,
        )
        engine.ingest_raw_samples(
            Team.RED,
            (RawSample(0, 0, 10_240, 0, 0, 0, 10_000),),
            sample_period_us=10_000,
            now_ms=20,
            clock_synced=True,
        )

        self.assertIsNone(engine.current_exchange)
        self.assertEqual(engine._detectors[Team.RED].clean_samples_since_reset, 1)
        self.assertGreater(engine.sensors[Team.RED].error_until_ms, 20)

    def test_detector_requires_a_clean_baseline_before_detecting_impact(self):
        detector = ImpactDetector()
        config = ScoringConfig()
        for sample_index in range(9):
            detected, _ = detector.ingest(
                RawSample(0, 0, 2_048, 0, 0, 0, sample_index * 10_000),
                event_time_ms=sample_index * 10,
                config=config,
            )
            self.assertFalse(detected)

        detected, _ = detector.ingest(
            RawSample(0, 0, 10_240, 0, 0, 0, 90_000),
            event_time_ms=90,
            config=config,
        )
        self.assertTrue(detected)

    def test_sensor_conflict_with_opposite_referee_quorum_requires_review(self):
        engine = self._live_with_healthy_sensors()
        engine.ingest_impact(Team.RED, 10)  # automatic Blue head
        engine.ingest_referee_vote(1, Team.RED, AttackType.BODY, 1, now_ms=20)
        engine.ingest_referee_vote(2, Team.RED, AttackType.BODY, 2, now_ms=30)
        engine.ingest_referee_vote(3, Team.RED, AttackType.BODY, 3, now_ms=40)
        self._keep_healthy(engine, 111)
        engine.tick(111)
        self.assertEqual(engine.scores[Team.RED], 0)
        self.assertEqual(engine.scores[Team.BLUE], 0)
        self.assertEqual(engine.decisions[-1].kind, "review")

    def test_reset_returns_to_setup_for_a_new_match(self):
        engine = self._live_with_healthy_sensors()
        engine.manual_award(Team.RED, 2, "Test", now_ms=20)
        engine.reset_scores(now_ms=30)
        self.assertEqual(engine.phase.value, "setup")
        self.assertEqual(engine.scores[Team.RED], 0)
        engine.start(now_ms=1_000)
        self.assertEqual(engine.elapsed_ms(now_ms=1_000), 0)

    def test_match_finishes_when_configured_duration_expires(self):
        engine = ScoringEngine(ScoringConfig(match_duration_ms=180_000))
        engine.start(now_ms=1_000)
        engine.tick(now_ms=181_000)
        self.assertEqual(engine.phase.value, "finished")
        self.assertEqual(engine.remaining_ms(now_ms=200_000), 0)
