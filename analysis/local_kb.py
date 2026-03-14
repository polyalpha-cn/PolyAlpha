"""
analysis/local_kb.py - 本地知识库检索接口（占位模块）

本模块提供「我的信息优势」的接入点。
当前支持两种后端（通过 config.kb.kb_type 切换）：
  - "json" : 读取本地 JSON 文件，简单关键词匹配
  - "chromadb" : 向量检索（需要 pip install chromadb sentence-transformers）

未来可扩展接入：
  - 本地爬虫结果目录
  - arXiv / GitHub 论文摘要库
  - 个人笔记（Obsidian、Notion 导出）
  - 实时新闻 RSS 摘要
"""

from __future__ import annotations

import json
import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Protocol

from config import AppConfig, CONFIG

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────
# 数据模型
# ─────────────────────────────────────────────

@dataclass
class KBEntry:
    """知识库单条记录"""
    doc_id: str
    content: str            # 文本内容
    source: str             # 来源（文件名、URL、笔记标题等）
    tags: list[str]         # 标签，用于快速过滤
    relevance_score: float  # 检索相关度分数（0.0 - 1.0）
    # 可选：对该条目所描述事件的主观判断（如"GPT-5已确认于2025Q2发布"）
    # 这是 TYPE-E 信息滞后分析的核心来源
    kb_verdict: str = ""


@dataclass
class KBSearchResult:
    """知识库检索结果"""
    query: str
    entries: list[KBEntry]

    @property
    def has_relevant_info(self) -> bool:
        return bool(self.entries)

    def format_for_llm(self) -> str:
        """
        将检索结果格式化为 LLM 可消费的文本块。
        若 entry 包含 kb_verdict（我们对该事件的主观判断），会单独高亮显示，
        供 LLM 在 TYPE-E 分析中参考。
        """
        if not self.entries:
            return "（本地知识库中无相关信息）"
        lines = ["【本地知识库参考信息（仅供辅助判断，需标注[知识库]来源）】"]
        for i, entry in enumerate(self.entries, 1):
            lines.append(
                f"\n[{i}] 来源：{entry.source}  相关度：{entry.relevance_score:.2f}"
                + (f"  【我的判断：{entry.kb_verdict}】" if entry.kb_verdict else "")
            )
            lines.append(entry.content[:800])  # 截断超长内容
        return "\n".join(lines)


# ─────────────────────────────────────────────
# 后端抽象接口
# ─────────────────────────────────────────────

class KBBackend(Protocol):
    """知识库后端协议（所有后端必须实现此接口）"""

    def search(self, query: str, top_k: int) -> list[KBEntry]:
        ...

    def is_available(self) -> bool:
        ...


# ─────────────────────────────────────────────
# JSON 后端（轻量级，无需额外依赖）
# ─────────────────────────────────────────────

class JsonKBBackend:
    """
    读取本地 JSON 文件作为知识库。

    JSON 格式示例（kb_entries.json）：
    [
      {
        "id": "001",
        "content": "GPT-5 于 2025 年 Q2 发布，能力提升显著…",
        "source": "my_notes/ai_updates.txt",
        "tags": ["AI", "OpenAI", "GPT"]
      },
      ...
    ]
    """

    def __init__(self, kb_path: str):
        self.kb_path = kb_path
        self._entries: list[dict] = []
        self._loaded = False

    def _load(self) -> None:
        if self._loaded:
            return
        if not os.path.exists(self.kb_path):
            logger.warning(
                f"知识库文件不存在：{self.kb_path}。"
                f"请创建该文件或修改 config.kb.kb_path。"
            )
            self._entries = []
            self._loaded = True
            return
        with open(self.kb_path, "r", encoding="utf-8") as f:
            self._entries = json.load(f)
        logger.info(f"已加载知识库：{len(self._entries)} 条记录 ({self.kb_path})")
        self._loaded = True

    def is_available(self) -> bool:
        return os.path.exists(self.kb_path)

    def search(self, query: str, top_k: int = 5, min_score: float = 0.0) -> list[KBEntry]:
        """
        关键词 + 二元组匹配检索。

        评分规则（归一化到 0-1）：
          - 单词命中：每个 query 词在 content 中出现 +1 分
          - 标签精确命中：每个 tag 完整出现在 query 中 +2 分
          - 标题/短语匹配奖励：query 连续二元组出现在 content 中 +1.5 分
        """
        self._load()
        if not self._entries:
            return []

        query_lower = query.lower()
        query_words = [w for w in query_lower.split() if len(w) > 1]
        query_bigrams = set(
            f"{query_words[i]} {query_words[i+1]}"
            for i in range(len(query_words) - 1)
        )
        query_word_set = set(query_words)
        scored: list[tuple[float, dict]] = []

        for entry in self._entries:
            content_lower = entry.get("content", "").lower()
            tags_lower = [t.lower() for t in entry.get("tags", [])]

            word_hits = sum(1 for w in query_word_set if w in content_lower)
            tag_hits = sum(2 for t in tags_lower if t in query_lower)
            bigram_hits = sum(1.5 for bg in query_bigrams if bg in content_lower)
            raw_score = word_hits + tag_hits + bigram_hits
            # 归一化：分母用 query 词数 + 二元组数
            norm = max(len(query_word_set) + len(query_bigrams) * 0.5, 1)
            score = raw_score / norm

            if score > min_score:
                scored.append((score, entry))

        scored.sort(key=lambda x: x[0], reverse=True)

        results = []
        for score, entry in scored[:top_k]:
            results.append(
                KBEntry(
                    doc_id=str(entry.get("id", "")),
                    content=entry.get("content", ""),
                    source=entry.get("source", "unknown"),
                    tags=entry.get("tags", []),
                    relevance_score=min(score, 1.0),
                    kb_verdict=entry.get("kb_verdict", ""),
                )
            )
        return results


# ─────────────────────────────────────────────
# ChromaDB 后端（向量检索，更高精度）
# ─────────────────────────────────────────────

class ChromaKBBackend:
    """
    使用 ChromaDB 进行向量相似度检索。
    需要：pip install chromadb sentence-transformers

    使用前请先构建索引：
        kb = ChromaKBBackend(persist_dir="./chroma_store", collection="poly_kb")
        kb.add_documents([{"id": "001", "content": "...", "source": "..."}])
    """

    def __init__(
        self,
        persist_dir: str,
        collection_name: str,
        distance_metric: str = "cosine",
        min_relevance: float = 0.40,
    ):
        self.persist_dir = persist_dir
        self.collection_name = collection_name
        self.distance_metric = distance_metric
        self.min_relevance = min_relevance
        self._collection = None

    def _get_collection(self):
        if self._collection is not None:
            return self._collection
        try:
            import chromadb
            from chromadb.utils import embedding_functions
        except ImportError:
            raise ImportError(
                "ChromaDB 未安装，请执行：pip install chromadb sentence-transformers"
            )
        client = chromadb.PersistentClient(path=self.persist_dir)
        ef = embedding_functions.SentenceTransformerEmbeddingFunction(
            # all-MiniLM-L6-v2 速度快、效果好，适合短文本语义检索
            model_name="all-MiniLM-L6-v2"
        )
        self._collection = client.get_or_create_collection(
            name=self.collection_name,
            embedding_function=ef,
            # cosine 距离对文本语义检索优于默认的 L2（欧氏距离）
            # 距离范围 0~2：0=完全相同，1=正交，2=完全相反
            metadata={"hnsw:space": self.distance_metric},
        )
        return self._collection

    def is_available(self) -> bool:
        try:
            import chromadb  # noqa: F401
            return os.path.exists(self.persist_dir)
        except ImportError:
            return False

    def search(self, query: str, top_k: int = 5, min_score: float = 0.0) -> list[KBEntry]:
        """
        向量相似度检索，自动过滤低相关度条目。

        cosine 距离公式：relevance = (2 - dist) / 2
          dist=0 → relevance=1.0（完全相同）
          dist=1 → relevance=0.5（正交，语义无关）
          dist=2 → relevance=0.0（完全相反）
        """
        collection = self._get_collection()
        # 多取一些再过滤，确保 top_k 个有效结果
        raw_results = collection.query(query_texts=[query], n_results=min(top_k * 2, 20))

        entries = []
        docs = raw_results.get("documents", [[]])[0]
        metas = raw_results.get("metadatas", [[]])[0]
        dists = raw_results.get("distances", [[]])[0]
        ids = raw_results.get("ids", [[]])[0]

        threshold = max(self.min_relevance, min_score)
        for doc_id, doc, meta, dist in zip(ids, docs, metas, dists):
            # cosine 距离范围 0~2，转换为相关度
            relevance = max(0.0, (2.0 - dist) / 2.0)
            if relevance < threshold:
                continue
            entries.append(
                KBEntry(
                    doc_id=doc_id,
                    content=doc,
                    source=meta.get("source", "unknown"),
                    tags=meta.get("tags", "").split(",") if meta.get("tags") else [],
                    relevance_score=relevance,
                    kb_verdict=meta.get("kb_verdict", ""),
                )
            )
            if len(entries) >= top_k:
                break

        return entries

    def add_documents(self, documents: list[dict]) -> None:
        """
        向知识库添加文档。

        documents 格式：
        [
          {
            "id": str,
            "content": str,          # 主要文本（会被向量化）
            "source": str,           # 来源标识
            "tags": list[str],       # 关键词标签
            "kb_verdict": str,       # 可选：对该事件的主观判断（TYPE-E 核心字段）
                                     # 示例："GPT-5已于2025-04确认发布，能力大幅超预期"
          },
          ...
        ]
        """
        collection = self._get_collection()
        collection.add(
            ids=[str(d["id"]) for d in documents],
            documents=[d["content"] for d in documents],
            metadatas=[
                {
                    "source": d.get("source", ""),
                    "tags": ",".join(d.get("tags", [])),
                    "kb_verdict": d.get("kb_verdict", ""),
                }
                for d in documents
            ],
        )
        logger.info(f"已向知识库添加 {len(documents)} 条文档")


# ─────────────────────────────────────────────
# OpenClaw 知识库后端（直连 ~/.openclaw/workspace/knowledge_bases/）
# ─────────────────────────────────────────────

class OpenclawKBBackend:
    """
    直连 ~/.openclaw/workspace/knowledge_bases/ 的向量知识库后端。

    与 kb_engine.py 共享同一套 ChromaDB 数据库（collection="knowledge"）
    和 embedding 模型（BAAI/bge-small-zh-v1.5），保证检索结果一致。

    特性：
      - 自动发现 kb_root 下所有子库（ai_research、personal 等）
      - 跨库搜索：取各库 top_k 结果后全局排序，返回最优片段
      - 优雅降级：模型/ChromaDB 不可用时返回空结果，不阻塞主流程
    """

    COLLECTION_NAME = "knowledge"

    def __init__(
        self,
        kb_root: str,
        kb_names: Optional[list] = None,
        model_name: str = "BAAI/bge-small-zh-v1.5",
        score_threshold: float = 0.30,
        top_k: int = 5,
    ):
        self.kb_root = Path(kb_root)
        self.kb_names = kb_names or []       # 空列表 = 自动发现所有子库
        self.model_name = model_name
        self.score_threshold = score_threshold
        self.top_k = top_k
        self._model = None
        self._chroma_clients: dict = {}

    # ── 依赖管理 ──────────────────────────────────

    def _ensure_venv(self) -> None:
        """将 OpenClaw 自带 venv 加入 sys.path（若 chromadb/sentence-transformers 未全局安装）"""
        venv_site = self.kb_root / "venv/lib/python3.9/site-packages"
        if venv_site.exists() and str(venv_site) not in sys.path:
            sys.path.insert(0, str(venv_site))

    def _get_model(self):
        if self._model is not None:
            return self._model
        self._ensure_venv()
        try:
            from sentence_transformers import SentenceTransformer
            logger.info(f"[OpenclawKB] 加载 embedding 模型: {self.model_name}")
            self._model = SentenceTransformer(self.model_name)
            logger.info("[OpenclawKB] 模型加载完毕")
        except ImportError:
            raise ImportError(
                "sentence-transformers 未安装，请执行: pip install sentence-transformers"
            )
        return self._model

    def _get_chroma_client(self, kb_name: str):
        if kb_name in self._chroma_clients:
            return self._chroma_clients[kb_name]
        self._ensure_venv()
        import chromadb
        chroma_path = self.kb_root / kb_name / "chroma_db"
        self._chroma_clients[kb_name] = chromadb.PersistentClient(path=str(chroma_path))
        return self._chroma_clients[kb_name]

    # ── 子库发现 ──────────────────────────────────

    def _discover_kb_names(self) -> list:
        """自动发现 kb_root 下所有含 chroma_db 的子目录（排除 venv）"""
        if not self.kb_root.exists():
            return []
        return [
            d.name
            for d in self.kb_root.iterdir()
            if d.is_dir() and (d / "chroma_db").exists() and d.name != "venv"
        ]

    def _active_kb_names(self) -> list:
        return self.kb_names if self.kb_names else self._discover_kb_names()

    # ── 公共接口 ──────────────────────────────────

    def is_available(self) -> bool:
        if not self.kb_root.exists():
            return False
        return bool(self._active_kb_names())

    def search(self, query: str, top_k: int = 5, min_score: float = 0.0) -> list[KBEntry]:
        """
        跨库语义检索：对所有子库并行查询，按相关度全局排序返回 top_k 条。

        :param query:     检索查询文本
        :param top_k:     最多返回条目数
        :param min_score: 额外相关度下限（与 score_threshold 取最大值）
        :return:          KBEntry 列表（按相关度降序）
        """
        try:
            model = self._get_model()
        except Exception as e:
            logger.error(f"[OpenclawKB] 模型加载失败，跳过知识库检索: {e}")
            return []

        query_embedding = model.encode([query], show_progress_bar=False).tolist()
        threshold = max(self.score_threshold, min_score)

        all_hits: list[tuple[float, KBEntry]] = []

        for kb_name in self._active_kb_names():
            try:
                client = self._get_chroma_client(kb_name)
                import chromadb
                collection = client.get_or_create_collection(
                    name=self.COLLECTION_NAME,
                    embedding_function=None,            # 与 kb_engine.py 保持一致
                    metadata={"hnsw:space": "cosine"},
                )
                total = collection.count()
                if total == 0:
                    logger.debug(f"[OpenclawKB] 子库 {kb_name} 为空，跳过")
                    continue

                results = collection.query(
                    query_embeddings=query_embedding,
                    n_results=min(top_k * 2, total),   # 多取再过滤
                    include=["documents", "metadatas", "distances"],
                )

                for doc, meta, dist in zip(
                    results["documents"][0],
                    results["metadatas"][0],
                    results["distances"][0],
                ):
                    score = 1.0 - dist  # cosine distance → similarity
                    if score < threshold:
                        continue

                    title = meta.get("title") or meta.get("source", "")
                    source_label = f"[{kb_name}] {title}" if title else f"[{kb_name}]"
                    entry = KBEntry(
                        doc_id=f"{kb_name}:{meta.get('source','')}:{meta.get('chunk_index',0)}",
                        content=doc,
                        source=source_label,
                        tags=[t for t in [meta.get("type", ""), kb_name] if t],
                        relevance_score=round(min(max(score, 0.0), 1.0), 4),
                        kb_verdict=meta.get("kb_verdict", ""),
                    )
                    all_hits.append((score, entry))

            except Exception as e:
                logger.warning(f"[OpenclawKB] 搜索子库 {kb_name} 失败: {e}")
                continue

        # 全局排序，返回 top_k
        all_hits.sort(key=lambda x: x[0], reverse=True)
        results_out = [entry for _, entry in all_hits[:top_k]]

        if results_out:
            kb_list = ", ".join(self._active_kb_names())
            logger.info(
                f"[OpenclawKB] 跨库检索命中 {len(results_out)} 条"
                f"（覆盖子库: {kb_list}）: \"{query[:50]}…\""
            )
        return results_out


# ─────────────────────────────────────────────
# 统一知识库检索器
# ─────────────────────────────────────────────

class LocalKnowledgeBase:
    """
    统一的知识库检索入口，根据配置自动选择后端。
    ArbitrageEngine 通过此类进行知识库查询，无需关心后端实现。
    """

    def __init__(self, cfg: AppConfig = CONFIG):
        self.cfg = cfg
        self._backend: Optional[KBBackend] = None

    def _get_backend(self) -> KBBackend:
        if self._backend is not None:
            return self._backend

        kb_type = self.cfg.kb.kb_type

        if kb_type == "openclaw":
            # 优先使用 OpenClaw 本地知识库（~/.openclaw/workspace/knowledge_bases/）
            self._backend = OpenclawKBBackend(
                kb_root=os.path.expanduser(self.cfg.kb.openclaw_kb_root),
                kb_names=self.cfg.kb.openclaw_kb_names or None,
                model_name=self.cfg.kb.openclaw_model_name,
                score_threshold=self.cfg.kb.openclaw_score_threshold,
                top_k=self.cfg.kb.top_k,
            )
        elif kb_type == "chromadb":
            self._backend = ChromaKBBackend(
                persist_dir=self.cfg.kb.chroma_persist_dir,
                collection_name=self.cfg.kb.chroma_collection_name,
                distance_metric=self.cfg.kb.chroma_distance_metric,
                min_relevance=self.cfg.kb.chroma_min_relevance,
            )
        else:
            # JSON 轻量后端
            self._backend = JsonKBBackend(kb_path=self.cfg.kb.kb_path)

        return self._backend

    def search(self, query: str) -> KBSearchResult:
        """
        对知识库执行检索。

        :param query: 检索查询（市场问题 + 关键词）
        :return: KBSearchResult，包含相关条目列表
        """
        backend = self._get_backend()
        if not backend.is_available():
            logger.debug(f"知识库后端不可用（{self.cfg.kb.kb_type}），返回空结果")
            return KBSearchResult(query=query, entries=[])

        try:
            entries = backend.search(query, top_k=self.cfg.kb.top_k)
            if entries:
                logger.info(f'知识库检索命中 {len(entries)} 条："{query[:50]}…"')
            return KBSearchResult(query=query, entries=entries)
        except Exception as e:
            logger.error(f"知识库检索失败: {e}")
            return KBSearchResult(query=query, entries=[])
