"""ChromaDB 向量存储封装模块

实现 VectorStore 接口，提供向量存储和检索功能。
"""

from pathlib import Path
from typing import Any

import chromadb
from chromadb.config import Settings as ChromaSettings
from loguru import logger

from src.config import settings
from src.domain.exceptions import VectorStoreError
from src.domain.models import KnowledgeItem

# 稀疏检索的放大系数与下限：Chroma 的 get 无相关度排序，
# 需要多取一些再本地按关键词覆盖数重排，否则精确命中会被字典序截断。
_SPARSE_FETCH_FACTOR = 5
_SPARSE_FETCH_MIN = 50


def _count_keyword_hits(keywords: list[str], item: KnowledgeItem) -> float:
    """
    统计卡片命中了多少个检索关键词，并按字段加权。

    Chroma 只保证「至少命中一个」，返回顺序与相关度无关；
    命中词越多、命中的字段越靠前（标题 > 锚点 > 正文），说明卡越贴合问题。

    Args:
        keywords: 检索关键词
        item: 命中的知识条目

    Returns:
        加权命中分（标题 3 / 锚点 2 / 正文 1）
    """
    title = item.title
    anchors = ",".join(item.tags)
    content = item.content
    score = 0.0
    for kw in keywords:
        if kw in title:
            score += 3.0
        elif kw in anchors:
            score += 2.0
        elif kw in content:
            score += 1.0
    return score


class ChromaVectorStore:
    """
    ChromaDB 向量存储

    实现 VectorStore 接口，封装 ChromaDB 操作。

    Attributes:
        persist_dir: 持久化目录
        collection_name: 集合名称
        client: ChromaDB 客户端
        collection: 当前集合
    """

    def __init__(
        self,
        persist_dir: str | None = None,
        collection_name: str | None = None,
    ):
        """
        初始化 ChromaDB 向量存储

        Args:
            persist_dir: 持久化目录，默认从配置读取
            collection_name: 集合名称，默认从配置读取
        """
        self.persist_dir = persist_dir or settings.CHROMA_PERSIST_DIR
        self.collection_name = collection_name or settings.CHROMA_COLLECTION

        # 确保目录存在
        Path(self.persist_dir).mkdir(parents=True, exist_ok=True)

        # 创建客户端
        self.client = chromadb.PersistentClient(
            path=self.persist_dir,
            settings=ChromaSettings(
                anonymized_telemetry=False,
                allow_reset=True,
            ),
        )

        # 获取或创建集合
        self.collection = self.client.get_or_create_collection(
            name=self.collection_name,
            metadata={"hnsw:space": "cosine"},  # 使用余弦相似度
        )

        logger.info(
            "ChromaVectorStore 初始化 | persist_dir={} | collection={}",
            self.persist_dir, self.collection_name
        )

    async def add(self, items: list[KnowledgeItem]) -> None:
        """
        添加知识文档到向量库

        Args:
            items: 知识条目列表

        Raises:
            VectorStoreError: 添加失败
        """
        if not items:
            return

        try:
            ids = [item.id for item in items]
            documents = [item.to_document_string() for item in items]
            metadatas = [item.get_metadata() for item in items]

            # 集合由外部 embedding（bge-m3, 1024 维）创建，
            # 若缺少 embedding 而交给 ChromaDB 默认函数（384 维）会触发维度冲突，
            # 因此这里要求调用方先向量化，避免静默写入错误维度的数据。
            embeddings = [item.embedding for item in items]
            if any(e is None for e in embeddings):
                raise VectorStoreError(
                    "知识条目缺少 embedding，请先调用向量化（embed_documents）后再写入"
                )

            self.collection.add(
                ids=ids,
                documents=documents,
                metadatas=metadatas,
                embeddings=embeddings,
            )

            logger.info(
                "添加文档到向量库 | count={} | total={}",
                len(items), self.collection.count()
            )
        except VectorStoreError:
            raise
        except Exception as e:
            logger.error("添加文档失败 | error={}", str(e))
            raise VectorStoreError(f"添加文档失败: {e}") from e

    async def add_with_embeddings(
        self,
        items: list[KnowledgeItem],
        embeddings: list[list[float]],
    ) -> None:
        """
        使用预计算的 embedding 添加文档

        Args:
            items: 知识条目列表
            embeddings: 对应的向量列表

        Raises:
            VectorStoreError: 添加失败
        """
        if not items or not embeddings:
            return

        if len(items) != len(embeddings):
            raise VectorStoreError("文档数量与向量数量不匹配")

        try:
            ids = [item.id for item in items]
            documents = [item.to_document_string() for item in items]
            metadatas = [item.get_metadata() for item in items]

            self.collection.add(
                ids=ids,
                documents=documents,
                metadatas=metadatas,
                embeddings=embeddings,
            )

            logger.info(
                "添加文档到向量库（带 embedding） | count={} | total={}",
                len(items), self.collection.count()
            )
        except Exception as e:
            logger.error("添加文档失败 | error={}", str(e))
            raise VectorStoreError(f"添加文档失败: {e}") from e

    async def add_views(
        self,
        views: list,
        embeddings: list[list[float]],
    ) -> None:
        """
        写入多视角向量（一卡多向量）。

        与 add() 的区别：
            · 主键用 view.vector_id（``{card_id}#{view}[#cN]``），不是 card_id；
            · document 只存该视图块的文本，不存整卡正文——正文由检索层
              按 card_id 从磁盘回填，避免向量库与展示文本漂移。

        Args:
            views: CardView 列表
            embeddings: 与 views 一一对应的向量

        Raises:
            VectorStoreError: 写入失败
        """
        if not views or not embeddings:
            return
        if len(views) != len(embeddings):
            raise VectorStoreError("视图数量与向量数量不匹配")

        try:
            self.collection.add(
                ids=[v.vector_id for v in views],
                documents=[v.text for v in views],
                metadatas=[v.metadata for v in views],
                embeddings=embeddings,
            )
            logger.info(
                "写入多视角向量 | views={} | total={}",
                len(views), self.collection.count(),
            )
        except Exception as e:
            logger.error("写入多视角向量失败 | error={}", str(e))
            raise VectorStoreError(f"写入多视角向量失败: {e}") from e

    async def search(
        self,
        query: list[float],
        top_k: int = 5,
        threshold: float = 0.0,
        filters: dict[str, Any] | None = None,
    ) -> list[KnowledgeItem]:
        """
        按向量检索相似文档

        Args:
            query: 查询向量
            top_k: 返回结果数量
            threshold: 相似度阈值（余弦相似度，0-1）
            filters: 元数据过滤条件

        Returns:
            按相似度排序的知识条目列表

        Raises:
            VectorStoreError: 检索失败
        """
        if not query:
            return []

        scored = await self.search_scored(
            query=query,
            top_k=top_k,
            threshold=threshold,
            filters=filters,
        )
        return [item for item, _ in scored]

    async def search_scored(
        self,
        query: list[float],
        top_k: int = 5,
        threshold: float = 0.0,
        filters: dict[str, Any] | None = None,
    ) -> list[tuple[KnowledgeItem, float]]:
        """
        按向量检索相似文档，并返回相似度分数。

        与 search() 的区别在于保留每条结果的余弦相似度（0-1），
        供上层做阈值判断与融合排序。

        Args:
            query: 查询向量
            top_k: 返回结果数量
            threshold: 相似度阈值（余弦相似度，0-1）
            filters: 元数据过滤条件

        Returns:
            (知识条目, 相似度分数) 列表，按相似度降序

        Raises:
            VectorStoreError: 检索失败
        """
        if not query:
            return []

        try:
            where_filter = self._build_where_filter(filters) if filters else None

            results = self.collection.query(
                query_embeddings=[query],
                n_results=top_k,
                where=where_filter,
                include=["documents", "metadatas", "distances"],
            )

            scored: list[tuple[KnowledgeItem, float]] = []
            if results and results["ids"] and results["ids"][0]:
                for i, doc_id in enumerate(results["ids"][0]):
                    # ChromaDB 返回余弦距离，相似度 = 1 - 距离
                    distance = results["distances"][0][i] if results["distances"] else 0.0
                    similarity = 1.0 - distance

                    if similarity < threshold:
                        continue

                    metadata = results["metadatas"][0][i] if results["metadatas"] else {}
                    document = results["documents"][0][i] if results["documents"] else ""

                    item = self._metadata_to_item(doc_id, metadata, document)
                    scored.append((item, similarity))

            logger.debug(
                "向量检索完成 | top_k={} | threshold={} | found={}",
                top_k, threshold, len(scored)
            )
            return scored

        except Exception as e:
            logger.error("向量检索失败 | error={}", str(e))
            raise VectorStoreError(f"向量检索失败: {e}") from e

    async def search_by_keywords(
        self,
        keywords: list[str],
        top_k: int = 5,
        filters: dict[str, Any] | None = None,
    ) -> list[KnowledgeItem]:
        """
        按关键词做字面量检索（稀疏检索）。

        使用 ChromaDB 的 where_document $contains 在文档正文中匹配关键词，
        不依赖 embedding，因此不会与 bge-m3 的向量维度产生冲突。

        注意排序：`collection.get` 不支持相关度排序，结果按内部存储顺序
        （实测为 card_id 字典序）返回。若直接把 top_k 交给 get，长问题里
        排在后面的精确命中会被截掉（如搜「体积」时 sdt-* 卡片全部丢失）。
        因此这里先放大召回，再按「命中的关键词个数」重排后截断。

        Args:
            keywords: 关键词列表，多个关键词以 OR 关系匹配
            top_k: 返回结果数量
            filters: 元数据过滤条件

        Returns:
            命中的知识条目列表，按关键词覆盖数降序
        """
        clean_keywords = [k.strip() for k in keywords if k and k.strip()]
        if not clean_keywords:
            return []

        try:
            document_filter: dict[str, Any]
            if len(clean_keywords) == 1:
                document_filter = {"$contains": clean_keywords[0]}
            else:
                document_filter = {
                    "$or": [{"$contains": k} for k in clean_keywords]
                }

            where_meta = self._build_where_filter(filters) if filters else None

            # 放大召回再自行排序（有界放大，避免全表扫描）：
            # Chroma 的 get 没有相关度排序，截断发生在排序之前。
            fetch_limit = max(top_k * _SPARSE_FETCH_FACTOR, _SPARSE_FETCH_MIN)

            # 注意: 文档内字面匹配属于 where_document，元数据过滤属于 where，
            # 二者是并列参数，不能混在同一个 where 条件里。
            results = self.collection.get(
                where=where_meta,
                where_document=document_filter,
                limit=fetch_limit,
                include=["documents", "metadatas"],
            )

            items: list[KnowledgeItem] = []
            if results and results["ids"]:
                for i, doc_id in enumerate(results["ids"]):
                    metadata = results["metadatas"][i] if results["metadatas"] else {}
                    document = results["documents"][i] if results["documents"] else ""
                    items.append(self._metadata_to_item(doc_id, metadata, document))

            hit_count = {
                it.id: _count_keyword_hits(clean_keywords, it) for it in items
            }
            items.sort(key=lambda it: hit_count[it.id], reverse=True)

            # 多视角索引下同一张卡有多个视图块，字面命中会重复出现。
            # 按 card_id 去重（保留命中分最高的那条），否则 top_k 会被
            # 一张长卡的多个块占满，其它卡进不来。
            deduped: list[KnowledgeItem] = []
            seen_cards: set[str] = set()
            for it in items:
                if it.id in seen_cards:
                    continue
                seen_cards.add(it.id)
                deduped.append(it)
            items = deduped[:top_k]

            logger.debug(
                "关键词检索完成 | keywords={} | fetched={} | cards={} | returned={}",
                clean_keywords, len(hit_count), len(seen_cards), len(items),
            )
            return items

        except Exception as e:
            logger.error("关键词检索失败 | error={}", str(e))
            raise VectorStoreError(f"关键词检索失败: {e}") from e

    async def delete_by_card(self, card_id: str) -> int:
        """
        删除某张卡的所有视图向量。

        多视角索引下，一张卡在库里有多条记录（qa/summary/detail#cN），
        主键形如 ``{card_id}#view[#cN]``，单删 card_id 删不到任何东西。
        这里按 metadata.card_id 精确过滤，一次删掉该卡全部视图。

        Args:
            card_id: 卡片 ID

        Returns:
            实际删除的视图条数

        Raises:
            VectorStoreError: 删除失败
        """
        if not card_id:
            return 0
        try:
            existing = self.collection.get(
                where={"card_id": {"$eq": card_id}},
                include=[],
            )
            ids = (existing or {}).get("ids") or []
            if not ids:
                logger.info("按卡删除：无匹配视图 | card_id={}", card_id)
                return 0
            self.collection.delete(ids=ids)
            logger.info("按卡删除视图 | card_id={} | count={}", card_id, len(ids))
            return len(ids)
        except Exception as e:
            logger.error("按卡删除失败 | card_id={} | error={}", card_id, str(e))
            raise VectorStoreError(f"按卡删除失败: {e}") from e

    async def delete(self, ids: list[str]) -> None:
        """
        删除指定文档

        Args:
            ids: 文档 ID 列表

        Raises:
            VectorStoreError: 删除失败
        """
        if not ids:
            return

        try:
            self.collection.delete(ids=ids)
            logger.info("删除文档 | count={}", len(ids))
        except Exception as e:
            logger.error("删除文档失败 | error={}", str(e))
            raise VectorStoreError(f"删除文档失败: {e}") from e

    async def clear(self) -> None:
        """
        清空向量库

        Raises:
            VectorStoreError: 清空失败
        """
        try:
            # 删除并重新创建集合
            self.client.delete_collection(self.collection_name)
            self.collection = self.client.get_or_create_collection(
                name=self.collection_name,
                metadata={"hnsw:space": "cosine"},
            )
            logger.info("向量库已清空")
        except Exception as e:
            logger.error("清空向量库失败 | error={}", str(e))
            raise VectorStoreError(f"清空向量库失败: {e}") from e

    async def count(self) -> int:
        """
        获取文档总数

        Returns:
            文档数量
        """
        try:
            return self.collection.count()
        except Exception as e:
            logger.error("获取文档数量失败 | error={}", str(e))
            return 0

    def _build_where_filter(
        self,
        filters: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        """
        构建 ChromaDB 的 where 过滤条件

        Args:
            filters: 过滤条件字典

        Returns:
            ChromaDB where 条件
        """
        if not filters:
            return None

        # 简单转换：{"type": "button"} -> {"type": {"$eq": "button"}}
        where_clauses = []
        for key, value in filters.items():
            if isinstance(value, list):
                # 多值过滤：{"tags": ["tag1", "tag2"]}
                where_clauses.append({key: {"$in": value}})
            else:
                where_clauses.append({key: {"$eq": value}})

        if len(where_clauses) == 1:
            return where_clauses[0]
        elif len(where_clauses) > 1:
            return {"$and": where_clauses}

        return None

    def _metadata_to_item(
        self,
        doc_id: str,
        metadata: dict,
        document: str,
    ) -> KnowledgeItem:
        """
        将元数据转换为 KnowledgeItem

        多视角索引下 doc_id 是视图 id（``{card_id}#{view}[#cN]``），
        而卡片身份必须仍是 card_id——聚合与磁盘回填都依赖它。
        因此优先用 metadata.card_id，缺失时回退 doc_id（兼容旧单向量库）。

        Args:
            doc_id: 向量库主键（视图 id 或旧 card_id）
            metadata: 元数据字典
            document: 文档内容（视图块文本）

        Returns:
            KnowledgeItem 对象
        """
        from src.domain.enums import KnowledgeType

        item_type = KnowledgeType.MANUAL
        raw_type = metadata.get("type")
        if raw_type:
            # 多视角 metadata 存的是卡型（task/rule/...），需经 TYPE_MAP 映射
            # 回 KnowledgeType；旧单向量库存的是 KnowledgeType 值，直接转换。
            # 注意不能用 `TYPE_MAP.get(raw, KnowledgeType(raw))`——Python 会
            # 先求值默认参数，对 "task" 等卡型直接抛 ValueError。
            try:
                from scripts.card_loader import TYPE_MAP

                if raw_type in TYPE_MAP:
                    item_type = TYPE_MAP[raw_type]
                else:
                    item_type = KnowledgeType(raw_type)
            except (ValueError, ImportError):
                item_type = KnowledgeType.MANUAL

        tags_str = metadata.get("tags", "")
        tags = tags_str.split(",") if tags_str else []

        card_id = metadata.get("card_id") or doc_id
        view = metadata.get("view", "")
        chunk_index = metadata.get("chunk_index", -1)

        return KnowledgeItem(
            id=card_id,
            type=item_type,
            title=metadata.get("title", ""),
            content=document,
            page_name=metadata.get("page_name") or None,
            page_path=metadata.get("page_path") or None,
            source_file=metadata.get("source_file") or None,
            tags=tags,
            module=metadata.get("module") or None,
            view=view,
            chunk_index=int(chunk_index) if chunk_index is not None else -1,
        )
