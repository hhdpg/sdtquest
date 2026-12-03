"""知识正文分块。

把卡片的 detail（或 detail 为空时的 body）切成适合向量化的块。
块是检索的最小单元，但判定仍以整卡为单位（见 retriever 聚合）。

切块策略（标题优先 + 超长再切）:
    1. 按 Markdown 标题（## / ### / ####）切成小节，标题行随所属正文；
    2. 小节 ≤ max_chars → 直接成块；
    3. 小节超长 → 按空行切段落，段落仍超长 → 按句号/分号切句；
    4. 相邻块保留 overlap 字尾，避免切断跨块事实；
    5. 每块记录标题路径，回填时给 Prompt 标出处。

为什么不用固定字数滑窗:
    detail 是按标题组织的业务说明，标题就是天然的语义边界。
    固定滑窗会把「规则」和「例外」切成两块各说一半，长知识反而更难答。
"""

from dataclasses import dataclass

# 默认块长与重叠：500 字接近中文一段说明的合理长度；
# 80 字重叠约为 1~2 句，够接住跨块的连续事实，又不会让相邻块过于相似。
DEFAULT_MAX_CHARS = 500
DEFAULT_OVERLAP = 80

# 切句优先级：先按句末标点，再退回分号/换行
_SENTENCE_ENDS = ("。", "！", "？", "；", "\n")


@dataclass
class Chunk:
    """一个正文块。"""

    text: str
    title: str = ""      # 标题路径，如「审批规则 › 超时与驳回」
    index: int = 0       # 块序号（从 0 开始）


def _split_sections(text: str) -> list[tuple[str, str]]:
    """
    按 Markdown 标题切小节。

    Args:
        text: 原始正文

    Returns:
        [(标题路径, 正文)] 列表；无标题时返回 [("", 全文)]
    """
    lines = text.split("\n")
    sections: list[tuple[str, str]] = []
    # 标题栈：记录各级标题，用于拼「A › B」这种路径
    hierarchy: list[tuple[int, str]] = []
    buf: list[str] = []
    current_title = ""

    def flush() -> None:
        nonlocal buf, current_title
        body = "\n".join(buf).strip()
        if body:
            sections.append((current_title, body))
        buf = []

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("#"):
            hashes = len(stripped) - len(stripped.lstrip("#"))
            heading = stripped[hashes:].strip()
            if heading:
                flush()
                # 弹出同级或更深的标题，保持栈内层级递增
                while hierarchy and hierarchy[-1][0] >= hashes:
                    hierarchy.pop()
                hierarchy.append((hashes, heading))
                current_title = " › ".join(h for _, h in hierarchy)
                continue
        buf.append(line)

    flush()
    if not sections:
        return [("", text.strip())]
    return sections


def _split_long(text: str, max_chars: int) -> list[str]:
    """
    把超长文本切成 ≤ max_chars 的片段。

    先按空行切段落；单段仍超长再按句末标点切句；
    极端情况（无标点长串）最后硬切，保证有界。
    """
    if len(text) <= max_chars:
        return [text]

    # 步骤 1：按空行切段落
    paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
    if len(paragraphs) <= 1:
        # 无明显段落，按行切
        paragraphs = [p.strip() for p in text.split("\n") if p.strip()]

    # 步骤 2：把段落/句子装进 ≤ max_chars 的块（短段落要合并，不能一段一块）
    units: list[str] = []
    for para in paragraphs:
        if len(para) <= max_chars:
            units.append(para)
        else:
            units.extend(_split_sentences(para))

    pieces: list[str] = []
    current = ""
    for unit in units:
        # 单句本身超长，先硬切
        while len(unit) > max_chars:
            if current:
                pieces.append(current)
                current = ""
            pieces.append(unit[:max_chars])
            unit = unit[max_chars:]
        if not unit:
            continue
        if not current:
            current = unit
        elif len(current) + len(unit) + 1 <= max_chars:
            # 用换行连接，保留原来的分行结构；同段落内句号已在 unit 末尾
            current += ("\n" if current.endswith("。") or current.endswith("\n") else "") + unit
        else:
            pieces.append(current)
            current = unit
    if current:
        pieces.append(current)
    return pieces


def _split_sentences(text: str) -> list[str]:
    """按句末标点切句，保留标点。"""
    sentences: list[str] = []
    buf = ""
    for ch in text:
        buf += ch
        if ch in _SENTENCE_ENDS:
            sentences.append(buf)
            buf = ""
    if buf:
        sentences.append(buf)
    return sentences


def chunk_text(
    text: str,
    max_chars: int = DEFAULT_MAX_CHARS,
    overlap: int = DEFAULT_OVERLAP,
) -> list[Chunk]:
    """
    把正文切成带标题路径的块。

    Args:
        text: 正文（detail，或 detail 为空时用 body）
        max_chars: 单块目标长度上限
        overlap: 相邻块共享的字数（防止跨块事实被切断）

    Returns:
        Chunk 列表；空输入返回空列表
    """
    if not text or not text.strip():
        return []

    chunks: list[Chunk] = []
    index = 0

    for title, section in _split_sections(text):
        pieces = _split_long(section, max_chars)
        # overlap 只在同一小节内生效：跨小节携带上一节尾部会串味
        # （如「企微授权」块混进「月结账号」的内容）。切到新小节时重置。
        prev_in_section = ""
        for piece in pieces:
            piece = piece.strip()
            if not piece:
                continue
            if prev_in_section and overlap > 0 and len(prev_in_section) > overlap:
                piece = f"{prev_in_section[-overlap:]}{piece}"
            chunks.append(Chunk(text=piece, title=title, index=index))
            prev_in_section = piece
            index += 1

    return chunks
