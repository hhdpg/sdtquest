"""检索配置版本校验单测（#8）。

配置文件是规则解释器的契约：旧版缺键会让规则 10 专属域整条静默失效，
所以版本必须显式受支持，而不是「能 load 就算过」。
"""

import pytest

from src.rag.card_scoring import (
    SUPPORTED_CONFIG_VERSIONS,
    assert_supported_version,
    config_version,
    load_config,
)


def test_shipped_config_version_supported():
    cfg_path = "config/retrieval.yaml"
    import yaml

    raw = yaml.safe_load(open(cfg_path, encoding="utf-8"))
    ver = assert_supported_version(raw, cfg_path)
    assert ver in SUPPORTED_CONFIG_VERSIONS


def test_load_config_rejects_missing_version(tmp_path):
    p = tmp_path / "r.yaml"
    p.write_text("thresholds:\n  keyword_score: 5.0\n", encoding="utf-8")
    with pytest.raises(ValueError, match="版本不受支持"):
        load_config(p)


def test_load_config_rejects_future_version(tmp_path):
    p = tmp_path / "r.yaml"
    p.write_text("version: 999\nthresholds: {}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="版本不受支持"):
        load_config(p)


def test_config_version_tolerates_garbage():
    assert config_version({}) == 0
    assert config_version({"version": "abc"}) == 0
    assert config_version({"version": "1"}) == 1
