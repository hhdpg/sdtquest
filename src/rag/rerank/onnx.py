"""本地 ONNX cross-encoder 精排器（阶段 1）。

为什么走 ONNX 而不是 sentence-transformers：
    当前 Python 3.14 上 torch 体积大（>1GB）且版本敏感；精排只需前向推理，
    用 onnxruntime + tokenizers 即可，模型量化后可压到 200MB 级，CPU 可跑，
    Apple Silicon 原生执行。生产仍可切到独立 TEI 服务（HttpReranker），
    两者共用同一 `Reranker` 契约。

模型目录约定（推荐 bge-reranker-v2-m3 的 ONNX 导出）：
    <model_dir>/
    ├── model.onnx            # 或 model_quantized.onnx（自动优先）
    ├── tokenizer.json
    └── config.json           # 可选

懒加载：
    构造函数不读盘；首次 rerank 时才加载会话。模型缺失时抛
    `RerankerUnavailable`，调用方据此回退规则，不影响检索主链路。
"""

from __future__ import annotations

import asyncio
import math
from pathlib import Path
from typing import Callable, Sequence

from loguru import logger

from src.config import settings
from src.rag.rerank.base import (
    RerankCandidate,
    Reranker,
    RerankerUnavailable,
    RerankResult,
)

# 量化模型优先（体积小、CPU 快）；缺失回退全精度
_MODEL_CANDIDATES = ("model_quantized.onnx", "model_int8.onnx", "model.onnx")


class OnnxReranker(Reranker):
    """ONNX cross-encoder 精排器。

    Attributes:
        name: 固定 "onnx"
        model_dir: 模型目录
        max_length: 单对 (query, doc) 的最大 token 数
        batch_size: 单批推理条数
        doc_max_chars: 文档文本截断上限（避免长正文拖慢推理）
    """

    name = "onnx"

    def __init__(
        self,
        model_dir: str | Path | None = None,
        max_length: int | None = None,
        batch_size: int = 16,
        doc_max_chars: int | None = None,
        corpus_provider: Callable[[], list[dict]] | None = None,
    ):
        """
        初始化（不加载模型）。

        默认参数来自 settings（可经环境变量回滚）：
            · 文档用 title+body（原始卡片正文）+ anchors + detail 剩余预算；
            · max_length=256 / doc_max_chars=1000（实测窗口内可见完整细节）；
            · 送前 RERANKER_TOP_N 条候选（默认 15）。

        Args:
            model_dir: 模型目录；None 时取 `Settings.ONNX_RERANKER_MODEL`
            max_length: 截断长度
            batch_size: 批大小
            doc_max_chars: 文档截断字符数
            corpus_provider: 返回全库原始卡片的回调。传入后按 card_id 回查
                **原始卡片**构造文档——候选若来自 KnowledgeItem（content 已
                含 one_liner），直接用会让 body 失真、答案句尾被截掉，
                实测掉分（16→13）。生产接入务必传入。
        """
        self.model_dir = Path(model_dir or settings.ONNX_RERANKER_MODEL or "")
        self.max_length = int(max_length if max_length is not None else settings.RERANKER_MAX_LENGTH)
        self.batch_size = batch_size
        self.doc_max_chars = int(
            doc_max_chars if doc_max_chars is not None else settings.RERANKER_DOC_MAX_CHARS
        )
        self._corpus_provider = corpus_provider
        self._session = None
        self._tokenizer = None
        # 加载失败后是否「终态」（配置/文件层面的永久失败）。
        # 模型缺失/目录不对/文件损坏这类问题不会自愈，若不复用失败状态，
        # 每个请求都会重新尝试加载 561MB 并在 on 模式刷一条 WARNING。
        self._load_failed = False

    # ── 懒加载 ──────────────────────────────────────
    def _ensure_loaded(self) -> None:
        """加载 ONNX 会话与分词器；缺失时抛 RerankerUnavailable。"""
        if self._session is not None:
            return
        if self._load_failed:
            # 已判定永久失败：快速短路，不再重试读盘
            raise RerankerUnavailable("精排已判定不可用（模型缺失/损坏），跳过加载")
        if not self.model_dir or not self.model_dir.is_dir():
            self._load_failed = True
            raise RerankerUnavailable(f"ONNX 模型目录不存在: {self.model_dir}")

        model_path = next(
            (self.model_dir / n for n in _MODEL_CANDIDATES if (self.model_dir / n).exists()),
            None,
        )
        if model_path is None:
            self._load_failed = True
            raise RerankerUnavailable(
                f"未找到 ONNX 模型（期望 {_MODEL_CANDIDATES}）: {self.model_dir}"
            )
        tokenizer_path = self.model_dir / "tokenizer.json"
        if not tokenizer_path.exists():
            self._load_failed = True
            raise RerankerUnavailable(f"缺少 tokenizer.json: {self.model_dir}")

        import onnxruntime as ort
        from tokenizers import Tokenizer

        # 线程数受控：检索在线程池执行，避免抢占主循环
        so = ort.SessionOptions()
        so.intra_op_num_threads = 2
        so.inter_op_num_threads = 1
        try:
            self._session = ort.InferenceSession(
                str(model_path), sess_options=so, providers=["CPUExecutionProvider"]
            )
            self._tokenizer = Tokenizer.from_file(str(tokenizer_path))
        except Exception as exc:
            # 文件存在但解析/加载失败（损坏、版本不兼容）也是永久失败，
            # 否则每个请求都会重试读这 561MB。统一包装成 RerankerUnavailable，
            # 交给上层按「永久不可用」只告警一次并静默回退规则。
            self._load_failed = True
            self._session = None
            self._tokenizer = None
            raise RerankerUnavailable(
                f"ONNX 模型加载失败（文件损坏或版本不兼容）: {self.model_dir} | {exc}"
            ) from exc
        self._tokenizer.enable_truncation(max_length=self.max_length)
        self._tokenizer.enable_padding(length=None)

        logger.info(
            "ONNX 精排模型加载完成 | model={} | inputs={}",
            model_path.name, [i.name for i in self._session.get_inputs()],
        )

    # ── 文本构造 ────────────────────────────────────
    def _doc_text(self, card: dict) -> str:
        """
        把卡片拼成送进 cross-encoder 的文档文本。

        与建库向量化文本不同：cross-encoder 直接看「问题-文档」对。
        title+body 是主信号；anchors（同义词/别称）与 detail（长流程细节）
        补足 body 外的关键内容（190/248 张卡 title+body 超 400 字，19 张卡
        的 detail 最长 2217 字，旧 400 字窗口里完全不可见）。one_liner 不进
        文档（实测稀释相关性）。

        Args:
            card: 卡片 dict

        Returns:
            文档文本（按 doc_max_chars 截断）
        """
        budget = max(self.doc_max_chars, 0)
        parts = [str(card.get("title") or ""), str(card.get("body") or "")]
        anchors = card.get("anchors") or []
        if isinstance(anchors, (list, tuple)):
            anchors_text = "、".join(str(a) for a in anchors if a)
        else:
            anchors_text = str(anchors)
        if anchors_text:
            parts.append(anchors_text)
        detail = str(card.get("detail") or "")
        head = " ".join(p for p in parts if p).strip()
        if detail and len(head) < budget:
            # detail 只占用剩余预算：不让长详情挤掉 title/body/anchors
            remain = budget - len(head) - 1
            if remain > 0:
                head = f"{head} {detail[:remain]}"
        return head[:budget]

    # ── 推理 ────────────────────────────────────────
    def _score_batch_sync(self, query: str, docs: list[str]) -> list[float]:
        """
        同步批量打分（在线程池中调用）。

        Args:
            query: 用户问题
            docs: 文档文本列表

        Returns:
            每对的相关性分（sigmoid 后，0~1）
        """
        encs = self._tokenizer.encode_batch([(query, d) for d in docs])
        input_names = {i.name for i in self._session.get_inputs()}
        feed = {
            "input_ids": [e.ids for e in encs],
            "attention_mask": [e.attention_mask for e in encs],
        }
        if "token_type_ids" in input_names:
            feed["token_type_ids"] = [e.type_ids for e in encs]

        output = self._session.run(None, feed)[0]
        scores: list[float] = []
        for row in output:
            # 常见输出形状 [B,1] / [B]，取首元素后 sigmoid
            logit = float(row[0]) if hasattr(row, "__len__") else float(row)
            scores.append(1.0 / (1.0 + math.exp(-logit)))
        return scores

    async def rerank(
        self,
        query: str,
        candidates: Sequence[RerankCandidate],
        top_n: int,
    ) -> RerankResult:
        """
        对候选重新排序。

        模型/推理异常内部捕获并回退为「保持输入顺序、fallback=True」，
        不向上抛，保证检索主链路可用。

        Args:
            query: 用户问题
            candidates: 候选
            top_n: 返回条数

        Returns:
            RerankResult（backend="onnx"）
        """
        if not candidates:
            return RerankResult(ranked=[], backend=self.name, mode="on", threshold_hit=False)

        try:
            self._ensure_loaded()
            # 优先用全库原始卡片构造文档（与规则后端同口径）：候选若来自
            # KnowledgeItem，content 已含 one_liner，直接用会让 body 失真。
            by_cid: dict[str, dict] = {}
            if self._corpus_provider is not None:
                by_cid = {c.get("card_id"): c for c in self._corpus_provider()}
            docs = [self._doc_text(by_cid.get(c.card_id) or c.card) for c in candidates]
            scores: list[float] = []
            for start in range(0, len(docs), self.batch_size):
                batch = docs[start:start + self.batch_size]
                scores.extend(await asyncio.to_thread(self._score_batch_sync, query, batch))
        except RerankerUnavailable:
            raise
        except Exception as e:
            logger.error("ONNX 精排失败，回退输入顺序 | error={}", str(e))
            return RerankResult(
                ranked=[(c.card_id, 0.0) for c in candidates[:top_n]],
                backend=self.name, mode="on", fallback=True, error=str(e),
            )

        scored = sorted(
            zip((c.card_id for c in candidates), scores),
            key=lambda x: x[1],
            reverse=True,
        )
        return RerankResult(ranked=scored[:top_n], backend=self.name, mode="on")
