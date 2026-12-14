"""LLM 客户端工厂与运行时供应商管理

负责按 provider 创建 LLM 客户端与配套资源，并支持运行时切换。

设计要点
--------
1. **LLM 与向量索引必须成对切换**：本地用 bge-m3(1024 维)、远程用
   embedding-3，两者语义空间不同，向量库不能混用。因此切换 provider 时，
   客户端、Embedding 服务、Chroma 集合三者一起换。
2. **切换不重建已有对象**：已创建的服务实例持有 manager 引用，
   每次问答从 manager 取当前 provider，避免重建 QAService。
3. **配置是重启后的默认值**：LLM_PROVIDER 决定启动时用哪个；
   运行时切换只影响当前进程，重启后仍是配置值（可通过写 .env 固化）。
"""

from dataclasses import dataclass

from loguru import logger

from src.config import settings
from src.domain.exceptions import LLMServiceError

SUPPORTED_PROVIDERS = ("local", "glm")

# 场景预设：把「对话 provider + embedding provider」两个正交开关收成一个
# 用户可理解的选择。LLMProviderManager.embedding_provider 是实例属性（可变），
# 所以预设能在运行期把二者一起切过去，无需重启。
PRESETS: dict[str, dict[str, str]] = {
    # 省心：全部走本地。无外网依赖、零 API 费用；需要本机 Ollama 就绪。
    "省心": {"provider": "local", "embedding_provider": "local"},
    # 高质（当前默认形态）：对话走 GLM 免费模型，embedding 仍用本地 bge-m3——
    # 能力更强且无需为 GLM 单独建索引；Ollama 只需活着跑 embedding。
    "高质": {"provider": "glm", "embedding_provider": "local"},
    # 兜底：全部走 GLM。本机 Ollama 整体不可用时的退路；embedding-3 计费，
    # 且必须已建 GLM 专用集合（向量量纲与本地不同，不能复用本地索引）。
    "兜底": {"provider": "glm", "embedding_provider": "glm"},
}


@dataclass
class ProviderBundle:
    """
    一个 provider 对应的完整运行资源。

    Attributes:
        provider: 供应商标识（local / glm）
        llm: 对话用 LLM 客户端
        embedding: 与该 provider 配套的 Embedding 服务
        collection: 该 provider 使用的 Chroma 集合名
        model: 当前对话模型名，便于展示
    """

    provider: str
    llm: object
    embedding: object
    collection: str
    model: str


def default_collection_for(provider: str) -> str:
    """
    返回 provider 的**默认** Chroma 集合名（未切换版本时的兜底）。

    不同 embedding 模型的向量维度/语义空间不通用，必须各用各的集合，
    否则会因维度不一致直接报错，或检索到语义错乱的结果。

    Args:
        provider: local / glm

    Returns:
        默认集合名
    """
    if provider == "glm":
        return settings.CHROMA_COLLECTION_GLM
    return settings.CHROMA_COLLECTION


def collection_for(provider: str) -> str:
    """
    返回 provider 当前生效的 Chroma 集合名（versioned + 指针）。

    blue-green 切换：构建脚本会建 ``knowledge_base__v<时间戳>`` 这样的新
    集合，并把指针（data/active_kb.json）切过去。这里优先读指针，
    指针缺失时回退默认集合名，保证未切换版本的部署行为不变。

    注意：进程内若已通过 ``LLMProviderManager.set_active_collection`` 覆盖了
    内存指针，则以内存为准——检索器据此实现「不重启热切换」。本函数只反映
    磁盘指针，供脚本/启动阶段使用。

    Args:
        provider: local / glm

    Returns:
        集合名
    """
    from src.rag.kb_pointer import active_collection

    return active_collection(provider, default_collection_for(provider))


def build_bundle(provider: str) -> ProviderBundle:
    """
    按 provider 构建客户端与 embedding。

    Args:
        provider: local / glm

    Returns:
        ProviderBundle

    Raises:
        LLMServiceError: provider 不支持
    """
    from src.rag.embedding import EmbeddingService

    if provider == "local":
        from src.llm.client import OllamaClient

        llm = OllamaClient()
        return ProviderBundle(
            provider="local",
            llm=llm,
            embedding=EmbeddingService(client=llm, add_query_prefix=True),
            collection=collection_for("local"),
            model=settings.OLLAMA_MODEL,
        )

    if provider == "glm":
        from src.llm.glm_client import GLMClient

        llm = GLMClient()
        return ProviderBundle(
            provider="glm",
            llm=llm,
            embedding=EmbeddingService(client=llm, add_query_prefix=False),
            collection=collection_for("glm"),
            model=settings.GLM_MODEL,
        )

    raise LLMServiceError(
        f"不支持的 LLM_PROVIDER={provider}，可选: {', '.join(SUPPORTED_PROVIDERS)}"
    )


class LLMProviderManager:
    """
    LLM 供应商管理器。

    持有各 provider 的资源，并按需切换当前生效的一个。
    使用懒加载：只有真正被选用的 provider 才会初始化客户端。

    Attributes:
        current: 当前生效的 provider 标识
    """

    def __init__(self, default_provider: str | None = None):
        """
        初始化管理器。

        Args:
            default_provider: 启动时使用的对话 provider，默认取 LLM_PROVIDER
        """
        provider = (default_provider or settings.LLM_PROVIDER).lower().strip()
        if provider not in SUPPORTED_PROVIDERS:
            logger.warning(
                "LLM_PROVIDER 配置无效，回退到 local | configured={}", provider
            )
            provider = "local"

        # Embedding 独立选型：与对话模型解耦，决定向量集合与相似度阈值。
        # 默认跟随对话 provider；显式配 EMBEDDING_PROVIDER 可混搭
        # （如对话 GLM glm-4-flash 免费 + embedding 本地 bge-m3 零成本）。
        emb_provider = (settings.EMBEDDING_PROVIDER or provider).lower().strip()
        if emb_provider not in SUPPORTED_PROVIDERS:
            logger.warning(
                "EMBEDDING_PROVIDER 配置无效，回退到对话 provider | configured={}",
                emb_provider,
            )
            emb_provider = provider

        self.current = provider
        self.embedding_provider = emb_provider
        self._bundles: dict[str, ProviderBundle] = {}
        # 内存覆盖的集合名（blue-green 热切换用）：provider → collection。
        # 有值时优先于指针文件/默认名，使在线进程不重启即可切到新集合。
        self._collection_override: dict[str, str] = {}
        logger.info(
            "LLMProviderManager 初始化 | chat={} | embedding={}",
            provider, emb_provider,
        )

    @property
    def bundle(self) -> ProviderBundle:
        """当前对话 provider 的资源（懒加载）"""
        if self.current not in self._bundles:
            self._bundles[self.current] = build_bundle(self.current)
        return self._bundles[self.current]

    @property
    def llm(self):
        """当前对话客户端"""
        return self.bundle.llm

    @property
    def _embedding_bundle(self) -> ProviderBundle:
        """embedding provider 的资源（懒加载，与对话 provider 解耦）"""
        if self.embedding_provider not in self._bundles:
            self._bundles[self.embedding_provider] = build_bundle(self.embedding_provider)
        return self._bundles[self.embedding_provider]

    @property
    def embedding(self):
        """当前 Embedding 服务（按 embedding_provider，不随对话切换）"""
        return self._embedding_bundle.embedding

    @property
    def collection(self) -> str:
        """
        当前向量集合名（按 embedding_provider）。

        优先级：内存覆盖（热切换）> 磁盘指针 > 默认集合名。
        """
        return self.collection_of(self.embedding_provider)

    def collection_of(self, provider: str) -> str:
        """
        指定 provider 的当前集合名（不改变运行状态）。

        `/api/llm/presets` 需要预先说明「切过去会用哪个集合、里面已建了多少条」，
        不能为了预览而改动当前状态，故单独暴露此方法。

        Args:
            provider: embedding provider（local / glm）

        Returns:
            该 provider 的集合名
        """
        prov = (provider or self.embedding_provider).lower().strip()
        if prov in self._collection_override:
            return self._collection_override[prov]
        return collection_for(prov)

    def set_embedding_provider(self, provider: str) -> str:
        """
        运行期切换 embedding provider（决定向量集合与相似度阈值量纲）。

        预设切换需要它：此前 embedding_provider 只能由 EMBEDDING_PROVIDER
        在启动时决定，运行期无法改，导致「省心 ↔ 高质」无法一键切换。

        Args:
            provider: local / glm

        Returns:
            切换前使用的 embedding provider

        Raises:
            LLMServiceError: provider 不支持
        """
        target = (provider or "").lower().strip()
        if target not in SUPPORTED_PROVIDERS:
            raise LLMServiceError(
                f"不支持的 embedding provider={target}，可选: {', '.join(SUPPORTED_PROVIDERS)}"
            )
        old = self.embedding_provider
        self.embedding_provider = target
        if old != target:
            logger.info("embedding provider 已切换 | {} -> {}", old, target)
        return old

    @property
    def current_preset(self) -> str:
        """
        当前状态命中的预设名；不对应任何预设时返回空串。

        用于前端把「对话 provider + embedding provider」两个开关回显成
        一个已选中的场景卡片。
        """
        for name, spec in PRESETS.items():
            if (
                spec["provider"] == self.current
                and spec["embedding_provider"] == self.embedding_provider
            ):
                return name
        return ""

    def switch_preset(self, preset: str) -> dict[str, str]:
        """
        按场景预设同时切换对话与 embedding provider。

        embedding 没变时不会有任何副作用；对话 provider 走 `switch`，
        保证与单独的 `/api/llm/switch` 行为一致（校验 + 缓存 bundle）。

        Args:
            preset: PRESETS 中的场景名

        Returns:
            该预设的 {provider, embedding_provider}

        Raises:
            LLMServiceError: 预设不存在或 provider 不可用
        """
        spec = PRESETS.get(preset)
        if spec is None:
            raise LLMServiceError(
                f"未知场景 preset={preset}，可选: {', '.join(PRESETS)}"
            )
        self.switch(spec["provider"])
        self.set_embedding_provider(spec["embedding_provider"])
        return dict(spec)

    def set_active_collection(self, collection: str, provider: str | None = None) -> None:
        """
        把（指定的）embedding provider 当前集合切换到 collection（仅改内存）。

        blue-green 热切换的「切换」动作：检索器每次取 ``collection`` 会读到
        新值，自动换上对应集合的 store。不写磁盘指针——磁盘指针由构建脚本
        写，重启后仍生效；这里只负责「本进程立即生效」。

        Args:
            collection: 目标集合名
            provider: 指定 provider，默认当前 embedding provider
        """
        prov = (provider or self.embedding_provider).lower().strip()
        old = self.collection if prov == self.embedding_provider else "?"
        self._collection_override[prov] = collection
        logger.info(
            "集合已热切换 | provider={} | {} -> {}", prov, old, collection,
        )

    def get_bundle(self, provider: str) -> ProviderBundle:
        """获取指定 provider 的资源（懒加载，不改变当前）"""
        if provider not in SUPPORTED_PROVIDERS:
            raise LLMServiceError(
                f"不支持的 provider={provider}，可选: {', '.join(SUPPORTED_PROVIDERS)}"
            )
        if provider not in self._bundles:
            self._bundles[provider] = build_bundle(provider)
        return self._bundles[provider]

    def switch(self, provider: str) -> ProviderBundle:
        """
        切换当前 provider。

        Args:
            provider: 目标 provider

        Returns:
            切换后的资源

        Raises:
            LLMServiceError: provider 不支持
        """
        target = provider.lower().strip()
        b = self.get_bundle(target)
        old = self.current
        self.current = target
        logger.info(
            "LLM provider 已切换 | {} -> {} | model={} | collection={}",
            old, target, b.model, b.collection,
        )
        return b

    def describe(self) -> dict:
        """返回当前状态摘要，供接口展示"""
        from src.rag.store_provider import get_store_provider

        chat_bundle = self.bundle
        emb_collection = self.collection
        # 只读探测 embedding 集合已有多少条，便于判断是否已建索引。
        # 经唯一入口取 store，与检索器共用同一客户端。
        try:
            count = get_store_provider().count(emb_collection)
        except Exception as e:  # 探测失败不应影响主流程
            logger.warning(
                "统计向量集合失败 | collection={} | error={}", emb_collection, e
            )
            count = -1

        # 预警：索引为空则检索必然失败；GLM 未配 key 则调用必然失败
        warnings: list[str] = []
        if count == 0:
            warnings.append(
                f"当前索引 {emb_collection} 为空，问答将检索不到知识，"
                f"请执行 scripts/build_index.py --provider {self.embedding_provider}"
            )
        if self.current == "glm" and not settings.GLM_API_KEY:
            warnings.append("GLM_API_KEY 未配置，调用会失败")

        return {
            "provider": self.current,
            "model": chat_bundle.model,
            "embedding_provider": self.embedding_provider,
            "embedding_model": settings.GLM_EMBEDDING_MODEL
            if self.embedding_provider == "glm"
            else settings.OLLAMA_EMBEDDING_MODEL,
            "collection": emb_collection,
            "document_count": count,
            "supported": list(SUPPORTED_PROVIDERS),
            "preset": self.current_preset,
            "presets": list(PRESETS),
            "ready": not warnings,
            "warnings": warnings,
        }
