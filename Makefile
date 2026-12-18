# Makefile for dingtalk-qa-bot

.PHONY: install run dev test lint format build-index clean push facts coverage eval eval-gate ab-rerank check-monitoring regression

# 安装依赖
install:
	uv sync

# 开发模式运行(热重载)。8000 常被其他服务占用，机器人用 8010。
# 运营面板随应用一起启动：http://localhost:8010/ops
dev:
	uv run uvicorn "src.main:create_app" --factory --reload --host 0.0.0.0 --port 8010

# 生产模式运行
run:
	uv run uvicorn "src.main:create_app" --factory --host 0.0.0.0 --port 8010

# 运行所有测试
test:
	uv run pytest tests/ -v --cov=src

# 运行单元测试
test-unit:
	uv run pytest tests/unit/ -v

# 代码检查
lint:
	uv run ruff check src/
	uv run mypy src/

# 代码格式化
format:
	uv run ruff format src/ tests/

# 构建卡片向量索引（默认本地；可选 provider=glm 或 all）
# 用法: make build-index              → 本地 bge-m3
#       make build-index provider=glm → 远程 GLM embedding-3
#       make build-index provider=all → 两份都建
build-index:
	uv run scripts/build_index.py --provider $(or $(provider),local)

# 抽取前后端代码事实（菜单路径/页面/按钮/权限点/接口/报错文案）
# 仓库位置可用环境变量覆盖：SDT_FE_ROOT / SDT_BE_ROOT
facts:
	uv run scripts/extract_code_facts.py

# 路由 × 卡片覆盖率盘点（补卡优先级依据）
coverage:
	uv run scripts/route_coverage.py

# 真实问答集回归（打印 Top-1 / Recall@k / MRR / 误确认 / 延迟）
# 用法: make eval              → 本地 bge-m3
#       make eval provider=glm → 远程 GLM embedding-3
eval:
	uv run scripts/eval_real.py --provider $(or $(provider),local) --verbose

# 发布门禁：指标不达标返回非 0（供 CI 调用）
eval-gate:
	uv run scripts/eval_real.py --provider $(or $(provider),local)

# 监控配置自检（YAML/指标名一致性；装了 promtool 则额外语法+告警单元测试）
check-monitoring:
	uv run scripts/check_monitoring.py

# rerank AB 对比（同一候选池上 rule vs onnx）
# 前提：装可选依赖 `uv sync --extra rerank`，并准备 ONNX 模型目录
# 用法: make ab-rerank                    → 默认 data/models/bge-reranker-v2-m3
#       make ab-rerank model=/path/to/dir
ab-rerank:
	uv run scripts/ab_rerank.py --provider $(or $(provider),local) \
		--onnx-model $(or $(model),data/models/bge-reranker-v2-m3) --verbose

# 回归一键门禁（P2-2）：卡片校验 → 建索引 → 真实集 → 全量卡片召回
# 用法: make regression              → 默认 local
#       make regression provider=glm → GLM embedding
# 每步任一步失败即退出非 0；全量召回报告带日期备份（card_test_report_<date>.json）
regression:
	@set -e; \
	echo "== 1/4 validate_cards =="; \
	uv run scripts/validate_cards.py; \
	echo "== 2/4 build_index =="; \
	uv run scripts/build_index.py --provider $(or $(provider),local); \
	echo "== 3/4 eval_real =="; \
	uv run scripts/eval_real.py --provider $(or $(provider),local); \
	echo "== 4/4 test_all_cards =="; \
	uv run scripts/test_all_cards.py --phase test; \
	cp data/backup/card_test_report.json data/backup/card_test_report_$$(date +%Y%m%d_%H%M%S).json; \
	echo "✅ regression 全部通过"

# 清理临时文件
clean:
	find . -type d -name "__pycache__" -exec rm -rf {} +
	find . -type f -name "*.pyc" -delete
	find . -type f -name "*.pyo" -delete
	find . -type d -name "*.egg-info" -exec rm -rf {} +
	rm -rf .pytest_cache
	rm -rf .coverage
	rm -rf htmlcov/

# 推送到 GitHub
push:
	@./scripts/git-push.sh $(MSG)
