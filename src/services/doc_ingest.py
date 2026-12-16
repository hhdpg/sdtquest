"""文档摄入核心：把 docx / pdf / md / txt 转成「分节草稿素材」。

为什么放在 src 而不是 scripts：
    运营面板（/ops）要在运行时解析上传文档，src 不能反向依赖 scripts（历史
    上 scripts/card_loader 就吃过这个亏）。本模块只做纯转换与分节，不写
    data/cards、不碰向量库；产出仍进审核队列，由人工审核后才入库。

支持格式（2026-12 需求）：
    · .docx / .doc —— pandoc 转 Markdown（服务器必须装 pandoc）
    · .pdf        —— pypdf 抽文本，编号行提升为标题后按节切分
    · .md / .txt  —— 直接读文本

安全边界（与补卡草稿一致）：
    · 只产出「素材」：one_liner / body 里的业务结论仍由人工补全；
      导入生成的草稿沿用【待补】占位符，绝不让机器代写业务事实。
    · 上传文件落在 data/ingest/<upload_id>/，7 天后由 purge_old 清理；
      .gitignore 已排除该目录（手册可能含内部信息）。

典型用法:
    >>> parsed = parse_document("手册.docx", data)
    >>> drafts = [build_draft(s, filename=parsed.filename, module="订单") for s in parsed.sections]
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from loguru import logger

# 支持的扩展名（.markdown 与 .md 等价）
SUPPORTED_EXTS = {".docx", ".doc", ".pdf", ".md", ".markdown", ".txt"}

# 单节最大字符数。
# 之前取 700，低于卡片实际的承载能力：body 摘要层 800 字 + detail 详情层
# 8000 字（见 card_validation），现有卡最长已到 1514 字。700 会让一份结构
# 清晰的手册（例如「操作步骤」1068 字）被硬拆成数片，表格还会被拦腰截断。
# 取 2000：手册一个 H2 节通常就是这个量级，能整节落成一张卡；真超长的
# 才按段落兜底切（且表格块不可分割，见 _split_by_paragraphs）。
MAX_SECTION_CHARS = 2000
# 过短的节（封面残留、单行标题）直接丢弃。
# 取值偏小是刻意的：导入草稿要按标题分卡，合并不同主题（「新建订单」和
# 「常见问题」）会丢标题、把不同知识揉进一张卡；宁可留给人工判断。
MIN_SECTION_CHARS = 30
# 单文件大小上限（MB）：手册通常 <20MB，截住误传的大文件
DEFAULT_MAX_MB = 20
# 预览截断长度
PREVIEW_CHARS = 200
# 上传目录保留天数
UPLOAD_RETAIN_DAYS = 7

# 需要整节丢弃的章节标题（大小写不敏感）
DROP_SECTION_PATTERNS = (
    r"^目\s*录$",
    r"^修订(记录|历史)$",
    r"^版本(记录|历史|说明)$",
    r"^文档(修订|变更)",
    r"^前\s*言$",
    r"^声\s*明$",
    r"^版权",
    r"^change\s*log$",
    r"^revision\s*history$",
)

# 封面类内容特征：命中任一且内容很短，整节丢弃
COVER_PATTERNS = (
    r"版权\s*所有",
    r"未经.*授权",
    r"©\s*copyright",
    r"confidential",
)

# 正文噪声行
NOISE_LINE_PATTERNS = (
    r"^\s*第\s*\d+\s*页\s*(共\s*\d+\s*页)?\s*$",
    r"^\s*Page\s+\d+\s*(of\s+\d+)?\s*$",
    r"^\s*[\-_=]{3,}\s*$",
    r"^\s*内部资料.*$",
    r"^\s*机密.*$",
    r"^\s*版权所有.*$",
)

# 伪标题识别：Word/PDF 里常见纯文本编号标题（"一、"、"1.1"）
PSEUDO_HEADING_PATTERNS: tuple[tuple[re.Pattern[str], int], ...] = (
    (re.compile(r"^第[一二三四五六七八九十百]+[章篇]\s*"), 1),
    (re.compile(r"^[一二三四五六七八九十]+\s*[、.．]\s*"), 2),
    (re.compile(r"^（[一二三四五六七八九十]+）\s*"), 2),
    (re.compile(r"^\(\s*[一二三四五六七八九十]+\s*\)\s*"), 2),
    (re.compile(r"^\d+\.\d+\.\d+\s+"), 4),
    (re.compile(r"^\d+\.\d+\s+"), 3),
    (re.compile(r"^\d+\s*[、．]\s*"), 2),
)

PSEUDO_HEADING_EXCLUDE = (r"^\|", r"^\+", r"^[-*+]\s", r"^>", r"^\s*$")
PSEUDO_HEADING_MAX_LEN = 50

# 章节编号前缀（「一、」「1.2」「（一）」）：进 title/source_ref 前剥离。
# Word 标题样式里的编号不会被 promote_pseudo_headings 去掉，这里统一处理，
# 否则草稿标题会写成「一、新建订单」，业务问法里不会这么问。
_NUMBERING_RE = re.compile(
    r"^(?:第[一二三四五六七八九十百\d]+[章篇节]|[一二三四五六七八九十]+\s*[、.．]"
    r"|[（(][一二三四五六七八九十\d]+[）)]|\d+(?:\.\d+)*\s*[、.．]?)\s*"
)


def strip_numbering(title: str) -> str:
    """
    去掉章节标题前的编号（「二、批量导入」→「批量导入」）。

    Args:
        title: 标题文本

    Returns:
        去编号后的标题；去掉后为空时原样返回
    """
    cleaned = _NUMBERING_RE.sub("", (title or "").strip()).strip()
    return cleaned or (title or "").strip()


class DocIngestError(Exception):
    """文档解析失败（格式不支持、缺依赖、文件损坏等）。"""


@dataclass
class Section:
    """一个待生成草稿的文档节。"""

    index: int
    title: str
    text: str
    suggested_type: str = "task"

    def preview(self) -> str:
        """前 PREVIEW_CHARS 字的预览（换行压成空格）。"""
        flat = re.sub(r"\s+", " ", self.text).strip()
        return flat[:PREVIEW_CHARS] + ("…" if len(flat) > PREVIEW_CHARS else "")


@dataclass
class ParsedDoc:
    """一次解析的结果（可序列化，供上传会话持久化）。"""

    upload_id: str
    filename: str
    sections: list[Section] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def char_count(self) -> int:
        return sum(len(s.text) for s in self.sections)

    def to_dict(self) -> dict:
        return {
            "upload_id": self.upload_id,
            "filename": self.filename,
            "warnings": list(self.warnings),
            "sections": [asdict(s) for s in self.sections],
        }

    @classmethod
    def from_dict(cls, data: dict) -> "ParsedDoc":
        return cls(
            upload_id=str(data.get("upload_id") or ""),
            filename=str(data.get("filename") or ""),
            sections=[Section(**s) for s in (data.get("sections") or [])],
            warnings=list(data.get("warnings") or []),
        )


# ── 清洗 ────────────────────────────────────────────
def clean_markdown(text: str) -> str:
    """
    清洗 pandoc / pypdf 输出的文本。

    去页码、页眉页脚残留、分隔线、机密声明，压缩连续空行，清理无显示价值
    的矢量图引用。

    Args:
        text: 原始文本

    Returns:
        清洗后的文本
    """
    kept: list[str] = []
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped:
            if kept and kept[-1] == "":
                continue
            kept.append("")
            continue
        if any(re.match(p, stripped, re.IGNORECASE) for p in NOISE_LINE_PATTERNS):
            continue
        if stripped.startswith("|"):
            kept.append(re.sub(r" {2,}", " ", stripped))
            continue
        kept.append(line.rstrip())

    result = "\n".join(kept)
    result = re.sub(r"\n{3,}", "\n\n", result)
    # emf/wmf 是 Word 矢量图，多数无显示价值且体积大
    result = re.sub(
        r"!\[\]\([^)]*\.(emf|wmf)[^)]*\)(\{[^}]*\})?", "", result, flags=re.IGNORECASE,
    )
    return result.strip()


def promote_pseudo_headings(markdown: str) -> str:
    """
    把纯文本编号标题（"一、"、"1.1"）提升为 Markdown 标题。

    仅在满足全部条件时提升：上一行为空、行首匹配编号、长度不超过阈值、
    不在表格块内、不以句号/感叹号/问号结尾。

    Args:
        markdown: 清洗后的文本

    Returns:
        标题已提升的文本
    """
    lines = markdown.split("\n")
    out: list[str] = []
    in_table = False

    for i, line in enumerate(lines):
        stripped = line.strip()
        if re.match(r"^\+[-=+]+\+?\s*$", stripped):
            in_table = not in_table if stripped.startswith("+---") else in_table
        if re.match(r"^\+[-=+]+\+\s*$", stripped):
            in_table = False

        prev_blank = (i == 0) or (not lines[i - 1].strip())
        ends_sentence = bool(re.search(r"[。！？；;]\s*$", stripped))

        if (
            prev_blank
            and not in_table
            and stripped
            and not any(re.match(p, stripped) for p in PSEUDO_HEADING_EXCLUDE)
            and len(stripped) <= PSEUDO_HEADING_MAX_LEN
            and not ends_sentence
        ):
            for pattern, level in PSEUDO_HEADING_PATTERNS:
                if pattern.match(stripped):
                    text = pattern.sub("", stripped).strip() or stripped
                    out.append("")
                    out.append("#" * level + " " + text)
                    break
            else:
                out.append(line)
        else:
            out.append(line)

    result = "\n".join(out)
    return re.sub(r"\n{3,}", "\n\n", result).strip()


def is_droppable_section(title: str, content: str = "") -> bool:
    """
    判断整节是否应丢弃（目录/修订记录/封面/版权页）。

    Args:
        title: 节标题
        content: 节内容（用于识别封面）

    Returns:
        是否丢弃
    """
    leaf = title.split(" > ")[-1].strip()
    if any(re.match(p, leaf, re.IGNORECASE) for p in DROP_SECTION_PATTERNS):
        return True
    if len(content) < 600:
        head = content[:600]
        if any(re.search(p, head, re.IGNORECASE) for p in COVER_PATTERNS):
            return True
    return False


# ── 分节 ────────────────────────────────────────────
def _is_table_line(line: str) -> bool:
    """
    判断一行是否为「表格行」。

    pandoc 的 pipe_tables 被关掉了（转换命令用 markdown-pipe_tables 的对侧），
    表格以缩进对齐的纯文本呈现：列用多空格分隔，首行是列名，第二行是
    ``---- ----`` 分隔线。这里用「行首有 ≥2 个空格」或「整行是连字符分隔线」
    识别，配合 _split_by_paragraphs 把整张表当作不可分割单元。

    Args:
        line: 文本行

    Returns:
        True 表示属于表格行
    """
    stripped = line.strip()
    if not stripped:
        return False
    if re.match(r"^[-=](\s*[-=]){2,}$", stripped):
        return True
    return bool(re.match(r"^\s{2,}\S", line))


def _table_blocks(paragraphs: list[str]) -> list[bool]:
    """
    标记每个段落是否属于表格块。

    表格在 pandoc 输出里是「每行一个段落」——行与行之间有空行。若按普通
    段落切分会把一张表拦腰截断（表头在一张卡、数据行在另一张卡，两张都
    读不通）。这里把**相邻的表格段落**归为一个整体，切分时不可分割。

    判定方式：连续出现「表格行段落」且中间只隔空行的段落，视为同一张表；
    遇到第一行非表格则表格结束。

    Args:
        paragraphs: 按 \\n\\n 切出的段落列表

    Returns:
        与 paragraphs 等长的布尔列表，True 表示该段属于表格块
    """
    flags: list[bool] = []
    for para in paragraphs:
        first_line = para.split("\n", 1)[0]
        flags.append(_is_table_line(first_line))
    return flags


def _split_by_paragraphs(content: str, max_chars: int, overlap_ratio: float = 0.1) -> list[str]:
    """
    按段落边界把超长内容切块。

    规则：
    - 连续的表格段落作为一个不可分割的整体，整块要么全部进当前块，要么
      整体另起一块（绝不拦腰截断）；
    - 普通段落按预算装箱；
    - 单个段落自身超长时才按行硬切（表格行除外，表格单元格极短，正常不会
      超长到这一步）；
    - overlap_ratio 在现场默认 0：表格块重叠会把「数据行」重复进下一张卡，
      反而更乱；普通段落的重叠也不利于「一张卡一个主题」，故默认关闭，
      需要时显式传入。

    Args:
        content: 待切分文本
        max_chars: 单块上限
        overlap_ratio: 重叠比例（0 = 不重叠，推荐）

    Returns:
        切分后的文本块列表
    """
    if len(content) <= max_chars:
        return [content]

    paragraphs = content.split("\n\n")
    flags = _table_blocks(paragraphs)

    # 把相邻的表格段落合并成一个整体单元，普通段落各自成单元
    units: list[tuple[str, bool]] = []  # (文本, 是否表格块)
    buf: list[str] = []
    for para, is_tbl in zip(paragraphs, flags):
        if is_tbl:
            buf.append(para)
            continue
        if buf:
            units.append(("\n\n".join(buf), True))
            buf = []
        units.append((para, False))
    if buf:
        units.append(("\n\n".join(buf), True))

    chunks: list[str] = []
    current = ""

    def _flush() -> None:
        nonlocal current
        if current.strip():
            chunks.append(current)
        current = ""

    for text, is_tbl in units:
        # 单块本身超预算：表格块原样保留（宁可超长也不拦腰截断，超长由
        # body/detail 分层承接）；普通超长段落逐行硬切，避免单块过大——
        # 否则一张 5000 字的段落会整段塞进一张卡，失去分节的兜底意义。
        if len(text) > max_chars:
            _flush()
            if is_tbl:
                chunks.append(text)
                continue
            line_buf = ""
            for line in text.split("\n"):
                if len(line_buf) + len(line) + 1 > max_chars and line_buf:
                    chunks.append(line_buf)
                    line_buf = line
                else:
                    line_buf = f"{line_buf}\n{line}" if line_buf else line
            if line_buf.strip():
                chunks.append(line_buf)
            continue

        if len(current) + len(text) + (2 if current else 0) > max_chars:
            _flush()
            if overlap_ratio > 0 and chunks:
                tail_len = int(max_chars * overlap_ratio)
                current = chunks[-1][-tail_len:] + "\n\n" + text
            else:
                current = text
        else:
            current = f"{current}\n\n{text}" if current else text

    _flush()
    return chunks


def _merge_small_sections(
    sections: list[tuple[str, str]], min_chars: int, max_chars: int,
) -> list[tuple[str, str]]:
    """合并过小的节到前一节（不超过 max_chars * 1.5）。"""
    if not sections:
        return []
    merged: list[tuple[str, str]] = []
    for title, content in sections:
        if len(content) >= min_chars or not merged:
            merged.append((title, content))
            continue
        prev_title, prev_content = merged[-1]
        if len(prev_content) + len(content) <= max_chars * 1.5:
            merged[-1] = (prev_title, f"{prev_content}\n\n{content}")
        else:
            merged.append((title, content))
    return merged


def _split_at_level(
    markdown: str, prefix: str, levels: tuple[int, ...],
) -> list[tuple[str, str]]:
    """在指定标题层级处切分，返回 [(标题路径, 内容), ...]。"""
    lines = markdown.split("\n")
    sections: list[tuple[str, str]] = []
    hierarchy: dict[int, str] = {}
    buffer: list[str] = []
    is_first = True
    heading_re = re.compile(r"^(#{1,6})\s+(.+)$")

    def flush() -> None:
        nonlocal buffer, is_first
        content = "\n".join(buffer).strip()
        if not content or is_first:
            buffer = []
            is_first = False
            return
        # 节自身的标题行已作为 title 记录，正文里不再重复（否则 body 开头
        # 永远带一个「## 一、新建订单」，既占字数也让草稿看起来没清理）。
        # 只剩标题行的节（如文档大标题）没有正文，直接丢弃。
        first, _, rest = content.partition("\n")
        if heading_re.match(first.strip()):
            content = rest.strip()
        if not content:
            buffer = []
            return
        parts = [prefix] if prefix else []
        for lvl in sorted(hierarchy):
            if hierarchy[lvl]:
                parts.append(hierarchy[lvl])
        deduped = [p for i, p in enumerate(parts) if i == 0 or p != parts[i - 1]]
        sections.append((" > ".join(deduped), content))
        buffer = []

    for line in lines:
        m = heading_re.match(line)
        if m and len(m.group(1)) in levels:
            flush()
            lvl = len(m.group(1))
            hierarchy[lvl] = m.group(2).strip()
            for deeper in [k for k in hierarchy if k > lvl]:
                del hierarchy[deeper]
            buffer = [line]
        else:
            m_any = heading_re.match(line)
            if m_any and not is_first:
                lvl = len(m_any.group(1))
                if lvl >= max(levels, default=1):
                    hierarchy[lvl] = m_any.group(2).strip()
                    for deeper in [k for k in hierarchy if k > lvl]:
                        del hierarchy[deeper]
            buffer.append(line)

    flush()
    if not sections and markdown.strip():
        return [(prefix, markdown.strip())]
    return sections


def split_by_sections(
    markdown: str,
    doc_name: str,
    max_chars: int = MAX_SECTION_CHARS,
    min_chars: int = MIN_SECTION_CHARS,
) -> list[tuple[str, str]]:
    """
    按标题层级把文本拆成若干节。

    先在一/二级标题粗切，超长节继续用更深层级细分，仍超长按段落兜底切，
    最后合并过小碎片。

    Args:
        markdown: 清洗后的文本
        doc_name: 文档名（作为标题路径前缀）
        max_chars: 单节最大字符数
        min_chars: 单节最小字符数，低于则与前节合并

    Returns:
        [(节标题路径, 节内容), ...]
    """
    sections = _split_at_level(markdown, doc_name, levels=(1, 2))
    sections = [(t, c) for t, c in sections if not is_droppable_section(t, c)]

    for level in (3, 4, 5, 6):
        refined: list[tuple[str, str]] = []
        for title, content in sections:
            if len(content) <= max_chars:
                refined.append((title, content))
                continue
            subs = _split_at_level(content, title, levels=(level,))
            refined.extend(subs if len(subs) > 1 else [(title, content)])
        sections = refined

    fragmented: list[tuple[str, str]] = []
    for title, content in sections:
        if len(content) <= max_chars:
            fragmented.append((title, content))
            continue
        chunks = _split_by_paragraphs(content, max_chars)
        if len(chunks) == 1:
            fragmented.append((title, content))
            continue
        for i, chunk in enumerate(chunks, 1):
            fragmented.append((f"{title} ({i})", chunk))

    return _merge_small_sections(fragmented, min_chars, max_chars)


# ── 格式转换 ────────────────────────────────────────
def _read_text_upload(filename: str, data: bytes) -> str:
    """md / txt：按 UTF-8 解码，失败回退 GB18030（国内 Windows 手册常见）。"""
    for enc in ("utf-8", "utf-8-sig", "gb18030"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    raise DocIngestError(f"{filename} 不是可识别的文本编码（试过 UTF-8 / GB18030）")


def _convert_docx(filename: str, data: bytes, work_dir: Path) -> str:
    """
    docx/doc：先用 pandoc 转 Markdown，再清洗。

    Args:
        filename: 原文件名（仅用于错误提示与临时文件后缀）
        data: 文件字节
        work_dir: 落临时文件的目录（解析结束由调用方清理）

    Returns:
        Markdown 文本

    Raises:
        DocIngestError: pandoc 缺失或转换失败
    """
    pandoc = shutil.which("pandoc")
    if not pandoc:
        raise DocIngestError(
            "服务器未安装 pandoc，暂时无法解析 Word 文档；"
            "请安装（brew install pandoc / apt install pandoc）或改用 .md/.txt 导入"
        )
    src = work_dir / f"upload{Path(filename).suffix.lower()}"
    src.write_bytes(data)
    try:
        proc = subprocess.run(
            [pandoc, str(src), "-t", "markdown-pipe_tables", "--wrap=none"],
            capture_output=True, text=True, timeout=180, check=False,
        )
    except subprocess.TimeoutExpired as e:
        raise DocIngestError("pandoc 转换超时（>3 分钟），请拆分文档后重试") from e
    if proc.returncode != 0:
        raise DocIngestError(f"pandoc 转换失败：{(proc.stderr or '').strip()[:300]}")
    return proc.stdout


def _convert_pdf(filename: str, data: bytes) -> str:
    """
    pdf：用 pypdf 逐页抽文本，拼接后交给编号行提升。

    扫描版 PDF（纯图片）抽不出文字，这里明确报错，避免产出一堆空节。

    Args:
        filename: 原文件名
        data: 文件字节

    Returns:
        抽取的纯文本

    Raises:
        DocIngestError: 依赖缺失、文件损坏或抽不出文本（扫描版）
    """
    import io

    try:
        from pypdf import PdfReader
    except ImportError as e:  # pragma: no cover - 依赖缺失属部署问题
        raise DocIngestError("缺少 pypdf 依赖，无法解析 PDF（uv sync 后重试）") from e

    try:
        reader = PdfReader(io.BytesIO(data))
        pages = [(page.extract_text() or "").strip() for page in reader.pages]
    except Exception as e:
        raise DocIngestError(f"PDF 解析失败：{type(e).__name__} {str(e)[:200]}") from e

    text = "\n\n".join(p for p in pages if p)
    if len(text) < MIN_SECTION_CHARS:
        raise DocIngestError(
            "PDF 未抽出可用文字（可能是扫描件/纯图片），请改用可复制文本的 PDF 或 Word 原件"
        )
    return text


# ── 卡型推断 ────────────────────────────────────────
_TYPE_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("flow", ("流程", "步骤流转", "审批流", "生命周期")),
    ("trouble", ("常见问题", "faq", "报错", "异常", "故障", "排障")),
    ("glossary", ("字段", "术语", "名词", "字段说明", "含义")),
    ("rule", ("注意", "限制", "约束", "规则", "规范", "要求")),
    ("state", ("状态", "状态机", "状态流转")),
)


def suggest_type(title: str) -> str:
    """
    按标题猜卡型（仅作草稿初值，人工可在审核页改）。

    匹配整个标题路径而不只是叶标题：手册常把「常见问题」放在章节名、
    具体问题放在子标题（「常见问题 > 为什么提示地址不规范」），只看叶子
    会被「规范」错判成 rule。类型按优先级排列，trouble/flow 先于 rule。

    Args:
        title: 节标题路径

    Returns:
        七类卡型之一
    """
    whole = title.lower()
    for card_type, words in _TYPE_HINTS:
        if any(w in whole for w in words):
            return card_type
    return "task"


def _sections_from_text(text: str, doc_name: str) -> list[Section]:
    """清洗 + 提升伪标题 + 分节 → Section 列表。"""
    cleaned = promote_pseudo_headings(clean_markdown(text))
    raw = split_by_sections(cleaned, doc_name)
    out: list[Section] = []
    for idx, (title, content) in enumerate(raw):
        if is_droppable_section(title, content) or len(content) < MIN_SECTION_CHARS:
            continue
        out.append(Section(
            index=len(out),
            title=title,
            text=content,
            suggested_type=suggest_type(title),
        ))
    return out


def parse_document(
    filename: str,
    data: bytes,
    *,
    max_mb: int | None = None,
    keep_dir: str | Path | None = None,
) -> ParsedDoc:
    """
    解析上传文档为分节素材（不写 data/cards）。

    Args:
        filename: 原文件名（决定格式）
        data: 文件字节
        max_mb: 大小上限（MB），None 取 DEFAULT_MAX_MB
        keep_dir: 给了则把原文件存进该目录（上传会话持久化用）

    Returns:
        ParsedDoc（含 upload_id / sections / warnings）

    Raises:
        DocIngestError: 格式不支持、超限、缺依赖或内容为空
    """
    ext = Path(filename or "").suffix.lower()
    if ext not in SUPPORTED_EXTS:
        raise DocIngestError(
            f"不支持的文件类型 {ext or '（无后缀）'}；"
            f"支持 {', '.join(sorted(SUPPORTED_EXTS))}"
        )
    limit = (max_mb or DEFAULT_MAX_MB) * 1024 * 1024
    if len(data) > limit:
        raise DocIngestError(f"文件过大（{len(data) / 1024 / 1024:.1f}MB），上限 {limit // 1024 // 1024}MB")
    if not data:
        raise DocIngestError("文件为空")

    upload_id = uuid.uuid4().hex
    safe_name = sanitize_filename(Path(filename).stem) + ext
    warnings: list[str] = []

    work_dir = Path(keep_dir) / upload_id if keep_dir else Path("data/ingest") / upload_id
    work_dir.mkdir(parents=True, exist_ok=True)
    try:
        if ext in (".md", ".markdown", ".txt"):
            text = _read_text_upload(safe_name, data)
        elif ext in (".docx", ".doc"):
            text = _convert_docx(safe_name, data, work_dir)
        else:  # .pdf
            text = _convert_pdf(safe_name, data)

        sections = _sections_from_text(text, Path(safe_name).stem)
        if not sections:
            raise DocIngestError(
                "没有解析出可用的章节（内容过短或全是目录/封面），请检查文档内容"
            )

        (work_dir / "source").write_bytes(data)
        parsed = ParsedDoc(
            upload_id=upload_id, filename=safe_name,
            sections=sections, warnings=warnings,
        )
        (work_dir / "sections.json").write_text(
            json.dumps(parsed.to_dict(), ensure_ascii=False), encoding="utf-8",
        )
        logger.info(
            "文档解析完成 | file={} | sections={} | chars={}",
            safe_name, len(sections), parsed.char_count,
        )
        return parsed
    finally:
        # docx 的临时转换件用完即删（原文件已另存为 source）
        for tmp in work_dir.glob("upload.*"):
            try:
                tmp.unlink()
            except OSError:
                pass


def load_parsed(upload_id: str, keep_dir: str | Path | None = None) -> ParsedDoc | None:
    """
    读取一次上传会话的解析结果（供「生成草稿」二次请求使用）。

    Args:
        upload_id: 上传会话 ID
        keep_dir: 上传根目录（缺省 data/ingest）

    Returns:
        ParsedDoc；会话不存在/已过期返回 None
    """
    if not re.fullmatch(r"[0-9a-f]{32}", upload_id or ""):
        return None
    path = Path(keep_dir or "data/ingest") / upload_id / "sections.json"
    if not path.exists():
        return None
    try:
        return ParsedDoc.from_dict(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError, TypeError) as e:
        logger.warning("上传会话读取失败 | id={} | error={}", upload_id, str(e))
        return None


def purge_old(keep_dir: str | Path | None = None, days: int = UPLOAD_RETAIN_DAYS) -> int:
    """
    清理过期的上传会话目录。

    Args:
        keep_dir: 上传根目录（缺省 data/ingest）
        days: 保留天数

    Returns:
        删除的目录数
    """
    root = Path(keep_dir or "data/ingest")
    if not root.is_dir():
        return 0
    cutoff = datetime.now() - timedelta(days=days)
    removed = 0
    for d in root.iterdir():
        if not d.is_dir():
            continue
        try:
            mtime = datetime.fromtimestamp(d.stat().st_mtime)
        except OSError:
            continue
        if mtime >= cutoff:
            continue
        try:
            shutil.rmtree(d)
            removed += 1
        except OSError as e:
            logger.debug("清理上传目录失败 | dir={} | error={}", d, str(e))
    return removed


def sanitize_filename(name: str) -> str:
    """把文件名转成安全片段（去路径穿越与非法字符）。"""
    name = re.sub(r"[\\/:*?\"<>|]", "_", name or "")
    name = re.sub(r"\s+", "_", name.strip())
    return name[:80] or "untitled"


# ── 草稿素材 ────────────────────────────────────────
def _body_and_detail(text: str, limit: int = MAX_SECTION_CHARS) -> tuple[str, str]:
    """
    把节正文拆成 (body, detail)。

    body 是摘要层（上限 800），detail 是详情层。节正文 ≤ 800 时全部进 body；
    超出时前 800 进 body、全文进 detail，避免被校验拦下或语义稀释。

    Args:
        text: 节正文
        limit: body 切分点

    Returns:
        (body, detail)；detail 为空串表示无需下沉
    """
    text = text.strip()
    if len(text) <= 800:
        return text, ""
    return text[:800].rstrip(), text


# 正文分句里提取锚点时，只采纳含这些业务动作词的短句。
# 没有动作词的短句（举例名词、免责声明）当锚点会污染召回。
_ACTION_WORDS = (
    "新建", "创建", "下单", "导入", "导出", "查询", "配置", "设置", "开通",
    "登录", "审批", "取消", "删除", "修改", "上传", "下载", "打印", "校验",
    "提示", "报错", "失败", "权限", "规则", "流程", "限制", "上限", "批量",
)

# 否定/反例引导词：紧跟其后的引号短语是「不要这样」的示例，不是用户问法。
_NEGATION_WORDS = ("禁止", "不要", "不能", "避免", "勿", "不得", "除外")


def suggest_anchors(title: str, text: str, limit: int = 6) -> list[str]:
    """
    为导入草稿生成锚点：标题 + 正文里的业务短语，至少 3 条。

    只从原文提取（不生成新词），保证锚点是文档里真实出现的说法；
    凑不够 3 条时用标题切分补齐，避免草稿通过时被「anchors≥3」拦下。

    Args:
        title: 节叶标题
        text: 节正文
        limit: 锚点上限

    Returns:
        去重后的锚点列表（≥ min(3, 可用)）
    """
    from src.services.card_form import auto_anchors

    out: list[str] = auto_anchors(title, "")

    def _push(item: str) -> None:
        item = item.strip().strip("「」『』：:，,。；;！!？?")
        # 短句可能从「点击『新建订单」这种半截引号开始，从开引号处截取
        for opener in ("「", "『", "“", '"'):
            if opener in item:
                item = item.split(opener, 1)[1].strip().strip("「」『』：:，,。；;！!？?")
                break
        item = item[:20]
        if 2 <= len(item) and item not in out and len(out) < limit:
            out.append(item)

    # 正文里出现的引号短语（「新建订单」按钮名、「地址填写不规范」报错原文）
    # 最像用户问法，优先采纳；但「禁止使用「某某大厦」」这类被否定词引导的
    # 反例不是用户问法，跳过。
    for m in re.finditer(r"(.{0,4})[「『\"“]([^「」『』\"”]{2,12})[」』\"”]", text):
        if any(w in m.group(1) for w in _NEGATION_WORDS):
            continue
        _push(m.group(2))
    # 再按分句取短句，但只采纳含业务动作词的——否则「某某大厦」这类正文
    # 举例名词会被误当成问法锚点，污染召回。
    if len(out) < 3:
        for clause in re.split(r"[，。；！？\n）」]", text):
            if any(w in clause for w in _ACTION_WORDS):
                _push(clause)
    # 仍不足：只用标题本身，以及含动作词的标题派生问法。
    # 不做「怎么X」这种无条件拼接——「怎么常见问题」不像任何真实问法。
    if len(out) < 3:
        for extra in (title, f"{title}怎么操作", f"{title}在哪里"):
            _push(extra)
    return out


def section_leaf_title(section: Section) -> str:
    """
    取节的叶标题（去编号、去「(2)」分片后缀），作为草稿的问题/标题。

    导入草稿的 question 必须是「问题文本」而不是「文件名 > 章节路径」：
    审核页的 form_to_card 会用 question 生成 anchors，路径会被误当成问法。

    Args:
        section: 解析出的节

    Returns:
        干净的叶标题
    """
    leaf = strip_numbering(section.title.split(" > ")[-1].strip())
    leaf = re.sub(r"\s*\(\d+\)$", "", leaf).strip()
    return leaf or "未命名章节"


def build_draft(
    section: Section,
    *,
    filename: str,
    module: str = "",
    owner: str = "",
    related: list[str] | None = None,
) -> dict:
    """
    把一节素材转成卡片 dict（占位符形态，供 ReviewQueue 存储）。

    只填「能从文档客观取得」的字段：title（节叶标题）、body/detail（节正文）、
    anchors（标题切片）、module/owner（审核人填）、source_ref（文件#节路径）。
    one_liner 一律留【待补】——业务结论必须人工写定，这是全项目一致的边界。

    Args:
        section: 解析出的节
        filename: 源文件名
        module: 业务模块（审核人填，可为空 → 收纳到 _drafts）
        owner: 负责人（可为空）
        related: 关联 card_id（同一手册的各节互相关联，避免「孤立卡」校验失败）

    Returns:
        卡片 dict（含 card_id / type / title / body / detail / anchors / module /
        source_ref / owner / verified_at / expires_at 占位）
    """
    from src.services.card_form import guess_card_id

    title = section_leaf_title(section)[:40]
    body, detail = _body_and_detail(section.text)
    anchors = suggest_anchors(title, section.text)

    # 来源路径去掉文件名前缀（文件名已在 source_ref 前面单独出现）
    doc_stem = Path(filename).stem
    path = section.title
    if path.startswith(doc_stem):
        path = path[len(doc_stem):].lstrip(" >").strip()
    path = " > ".join(strip_numbering(p) for p in path.split(" > ")) or title

    card: dict = {
        "card_id": guess_card_id(title, module=module, card_type=section.suggested_type),
        "type": section.suggested_type,
        "title": title,
        "one_liner": "【待补：一句话结论，≤80 字，说清结论而非复述问题】",
        "body": body,
        "anchors": anchors,
        "module": module or "待定",
        "source_ref": [f"{filename}#{path}"],
        "owner": owner or "【待补：负责人】",
        "verified_at": datetime.now().strftime("%Y-%m-%d"),
        # expires_at 是可选字段。不写占位符：占位符一旦随表单原样提交，
        # 会落成一张「有效期无法解析」的卡（validate_cards 的过期检查会报错）。
        # 留空由审核人按需填写。
    }
    if detail:
        card["detail"] = detail
    if related:
        card["related"] = [r for r in dict.fromkeys(related) if r and r != card["card_id"]]
    return card


