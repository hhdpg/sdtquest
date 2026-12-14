"""统一排序纯函数单测（#11）。"""

import math

import pytest

from src.rag.ranking import (
    DEFAULT_WEIGHTS,
    RankFeatures,
    RankingConfig,
    fuse_scores,
    load_ranking_config,
    normalize_ce,
    normalize_dense,
    normalize_rrf,
    normalize_rule,
)


class TestNormalizers:
    def test_rule_saturates_and_monotonic(self):
        assert normalize_rule(0, 10) == 0.0
        a = normalize_rule(5, 10)
        b = normalize_rule(50, 10)
        assert 0.0 < a < b < 1.0
        assert a == pytest.approx(5 / 15)     # keyword_score≈0.33
        assert b == pytest.approx(50 / 60)    # 强命中≈0.83

    def test_rule_negative_is_zero(self):
        assert normalize_rule(-3, 10) == 0.0

    def test_dense_threshold_maps_to_inverse_scale(self):
        # scale=2 → 确认阈值处 = 0.5
        assert normalize_dense(0.5, 0.5, 2.0) == pytest.approx(0.5)
        # 两倍阈值封顶
        assert normalize_dense(1.0, 0.5, 2.0) == 1.0
        assert normalize_dense(0.0, 0.5, 2.0) == 0.0

    def test_rrf_double_first_is_one(self):
        k = 60
        assert normalize_rrf(2 / (k + 1), k) == pytest.approx(1.0)
        assert normalize_rrf(1 / (k + 1), k) == pytest.approx(0.5)
        assert normalize_rrf(0, k) == 0.0

    def test_ce_clamped(self):
        assert normalize_ce(-1) == 0.0
        assert normalize_ce(2) == 1.0


class TestFuse:
    def _cfg(self, **over):
        weights = dict(DEFAULT_WEIGHTS)
        weights.update(over)
        return RankingConfig(weights=weights)

    def test_missing_ce_does_not_dilute(self):
        """缺 CE 时只对可用特征归一：总分不应被 0 的 CE 权重拉低。"""
        cfg = self._cfg()
        full = fuse_scores(
            RankFeatures(rule_raw=8, dense=0.6, ce=0.9, rrf=0.03), cfg, 0.5, 60,
        )
        no_ce = fuse_scores(
            RankFeatures(rule_raw=8, dense=0.6, ce=None, rrf=0.03), cfg, 0.5, 60,
        )
        # 带高 CE 更高；但无 CE 不会因为权重分母含 ce 而降到 0
        assert full > no_ce > 0

    def test_zero_features_is_zero(self):
        cfg = self._cfg()
        assert fuse_scores(RankFeatures(), cfg, 0.5, 60) == 0.0

    def test_weights_shift_order(self):
        """规则权重占优时规则分高的胜；CE 权重占优时 CE 高的胜。"""
        rule_heavy = RankingConfig(weights={"rule": 1.0, "dense": 0.0, "ce": 0.0, "rrf": 0.0})
        ce_heavy = RankingConfig(weights={"rule": 0.0, "dense": 0.0, "ce": 1.0, "rrf": 0.0})
        rule_card = RankFeatures(rule_raw=50, dense=0.1, ce=0.1, rrf=0.01)
        ce_card = RankFeatures(rule_raw=1, dense=0.1, ce=0.95, rrf=0.01)
        assert fuse_scores(rule_card, rule_heavy, 0.5, 60) > fuse_scores(ce_card, rule_heavy, 0.5, 60)
        assert fuse_scores(ce_card, ce_heavy, 0.5, 60) > fuse_scores(rule_card, ce_heavy, 0.5, 60)

    def test_score_bounded_zero_one(self):
        cfg = self._cfg()
        s = fuse_scores(RankFeatures(rule_raw=1e6, dense=1, ce=1, rrf=1), cfg, 0.4, 60)
        assert 0.0 <= s <= 1.0


class TestConfigLoad:
    def test_defaults_when_empty(self):
        cfg = load_ranking_config(None)
        assert cfg.mode == "unified"
        assert cfg.weights["rule"] == DEFAULT_WEIGHTS["rule"]
        assert math.isclose(cfg.rule_saturation_k, 10.0)

    def test_override_weights_and_mode(self):
        cfg = load_ranking_config({
            "mode": "legacy",
            "weights": {"rule": 0.6, "dense": 0.2, "ce": 0.15, "rrf": 0.05},
            "rule_saturation_k": 8,
        })
        assert cfg.mode == "legacy"
        assert cfg.weights["rule"] == 0.6
        assert cfg.rule_saturation_k == 8.0

    def test_bad_mode_falls_back(self):
        assert load_ranking_config({"mode": "shadow"}).mode == "unified"

    def test_bad_weight_ignored(self):
        cfg = load_ranking_config({"weights": {"rule": "abc", "unknown": 1}})
        assert cfg.weights["rule"] == DEFAULT_WEIGHTS["rule"]
