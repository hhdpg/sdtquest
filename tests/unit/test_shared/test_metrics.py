"""指标注册表与 /metrics 端点测试。"""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.shared.metrics import inc, observe, render_prometheus, reset, set_gauge


@pytest.fixture(autouse=True)
def _clean_metrics():
    """每个用例前后清空，避免相互污染。"""
    reset()
    yield
    reset()


def test_counter_accumulates_by_label():
    inc("t_total", {"outcome": "hit"})
    inc("t_total", {"outcome": "hit"})
    inc("t_total", {"outcome": "miss"})
    out = render_prometheus()
    assert 't_total{outcome="hit"} 2' in out
    assert 't_total{outcome="miss"} 1' in out


def test_gauge_takes_latest_value():
    set_gauge("t_gauge", 1)
    set_gauge("t_gauge", 5)
    out = render_prometheus()
    assert "t_gauge 5" in out


def test_histogram_buckets_are_cumulative():
    observe("t_hist", 0.12)
    observe("t_hist", 3.4)
    out = render_prometheus()
    # 0.12 落在 0.25 桶，3.4 落在 5 桶
    assert 't_hist_bucket{le=0.25} 1' in out
    assert 't_hist_bucket{le=5} 2' in out
    assert 't_hist_bucket{le=+Inf} 2' in out
    assert "t_hist_count 2" in out
    assert "t_hist_sum 3.52" in out


def test_render_empty_when_no_metrics():
    assert render_prometheus() == ""


def test_metrics_endpoint_serves_prometheus_text():
    from src.api.routes.health import router

    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)

    inc("sdt_qa_answers_total", {"status": "success"})
    resp = client.get("/metrics")
    assert resp.status_code == 200
    assert "text/plain" in resp.headers["content-type"]
    assert 'sdt_qa_answers_total{status="success"} 1' in resp.text
