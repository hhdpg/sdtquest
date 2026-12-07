# 运营监控（12b）

给答疑机器人接上 **Prometheus 抓取 → 告警规则 → Alertmanager → 钉钉** 的标准监控栈。
应用侧已在 `GET /metrics` 暴露 Prometheus 文本指标（见 `src/shared/metrics.py`），
这里只加配置与部署，**不改业务代码**。

## 目录

| 文件 | 作用 |
|---|---|
| `prometheus.yml` | 抓取目标与频率（默认抓宿主机 `8010/metrics`） |
| `rules.yml` | 告警规则（见下表） |
| `alertmanager.yml` | 告警分组/路由/抑制 + 钉钉接收器 |
| `docker-compose.yml` | 一键起 Prometheus/Alertmanager/钉钉适配器 |

## 告警规则一览

| 告警 | 条件 | 级别 | 含义 |
|---|---|---|---|
| BotDown | `up{job="sdt-qa-bot"}==0` 持续 2m | critical | 服务/指标端点不可达 |
| IndexInconsistent | `sdt_index_consistent{provider="local"}==0` 5m | critical | 索引与卡片不一致，答旧口径 |
| IndexEmpty | `sdt_index_vectors{provider="local"}==0` 5m | critical | 索引为空 |
| LLMErrorRateHigh | `increase(sdt_llm_errors_total[5m])>20` 2m | critical | LLM 错误偏多 |
| LLMDegegratedFrequent | `increase(sdt_llm_degraded_total[10m])>5` 5m | warning | 频繁降级为卡原文 |
| NoMatchRateHigh | 未命中占比 >40% 10m | warning | 知识覆盖/检索异常 |
| QaSlow | 问答 p95 >30s 10m | warning | 用户等待过长 |
| RerankFallingBack | 精排回退 >5 次/10m 5m | warning | 精排失效（仍可答） |
| RedisFallback | Redis 回退 >0 10m 5m | critical | 多副本会丢会话/去重 |
| QueueDropping | 队列丢弃 >0 5m 2m | warning | 用户消息被丢 |
| RetrievalSlow | 检索 p95 >3s 10m | warning | 检索变慢 |

## 启动

```bash
# 1. 机器人先跑起来（默认 8010 端口）
make run

# 2. 起监控栈
cd monitoring
export DINGTALK_TOKEN=<你的钉钉群机器人 access_token>
docker compose up -d

# 3. 打开
#    Prometheus:  http://localhost:9090
#    Alertmanager: http://localhost:9093
```

## 钉钉通知怎么配

1. 钉钉群 → 群设置 → 机器人 → 添加「自定义」机器人，拿 **Webhook 地址**里的 `access_token`。
2. 设 `DINGTALK_TOKEN=<token>` 再 `docker compose up`；
   `docker-compose.yml` 里 `--ding.profile=sdt=...` 的 `sdt` 与 `alertmanager.yml`
   中 `http://webhook:8060/dingtalk/sdt/send` 的路径对应，改一处要一起改。
3. 可选：钉钉机器人「安全设置」用「自定义关键词」，关键词填 `告警`（告警标题含该词即可通过）。

## 注意事项

- **`/metrics` 无鉴权**：Prometheus 与机器人在同内网/同机抓取即可；
  不要把 `8010/metrics` 暴露公网。这与 P0-3 鉴权是同一件事的另一面。
- **指标进程内、重启清零**：Prometheus 自己持久化时间序列，不受影响；
  但计数类告警用 `increase()` 看速率，不要看绝对值。
- **多副本**：`prometheus.yml` 的 `targets` 列多个实例地址，Prometheus 会按
  `instance` 标签区分；建议每个实例都部署在能内网访问的位置。
- **无 GPU/低并发场景**：精排（rerank）默认 off，`sdt_rerank_*` 不会增长，
  RerankFallingBack 不会误报。
