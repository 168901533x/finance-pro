"""差异化切分器（PRD 6.2）：FAQ 按问答对、政策按条款、风险揭示按段落、其他按 Markdown 标题。

参数全部在调用时从 config.base_config 读取（MAX_CHUNK_LEN / MIN_CHUNK_LEN / CHUNK_OVERLAP），
评测脚本动态覆盖 base_config 后无需改动本文件。
"""
from __future__ import annotations

import re
from typing import Optional

from langchain_text_splitters import RecursiveCharacterTextSplitter

from config import base_config
from tool.constants import DOC_TYPES
from tool.logger import get_logger

logger = get_logger(__name__)

# 分隔符优先级（PRD 6.2）：\n\n → \n → 。!?; → , → 空格
SEPARATORS = ["\n\n", "\n", "。", "！", "？", "；", ";", "!", "?", "，", ",", " "]

_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_CN_HEADING_RE = re.compile(r"^[一二三四五六七八九十]+、\s*\S")
_FAQ_Q_RE = re.compile(r"^(?:问|Q|提问)\s*[:：]\s*(.*)$", re.IGNORECASE)
_FAQ_A_RE = re.compile(r"^(?:答|A|回答)\s*[:：]\s*(.*)$", re.IGNORECASE)
_CN_NUM = "一二三四五六七八九十百零〇"
_CHAPTER_RE = re.compile(rf"^#{{0,6}}\s*(第[{_CN_NUM}\d]+章)(?:\s|$)")
_ARTICLE_RE = re.compile(rf"^#{{0,6}}\s*(第[{_CN_NUM}\d]+条)(?:\s|$)")
# 款/项起点：（一） / (1) / 1. / 1、 / ①
_CLAUSE_RE = re.compile(r"^(?:[（(][一二三四五六七八九十\d]+[)）]|\d+\s*[.、]|[①②③④⑤⑥⑦⑧⑨⑩])")
_TABLE_SEP_RE = re.compile(r"^\|\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|$")


def _chunk(content: str, section_path: str) -> dict:
    """构造单条切片的基础字典结构（正文、章节路径、分段序号）。"""
    return {"content": content, "section_path": section_path, "part": 1}


def _hard_split(text: str, max_len: int, overlap: int) -> list[str]:
    """没有任何分隔符可切时的兜底：按固定窗口硬切，保留重叠。"""
    step = max(1, max_len - overlap)
    return [text[i:i + max_len] for i in range(0, len(text), step) if text[i:i + max_len].strip()]


def _recursive_split(text: str, max_len: int, overlap: int) -> list[str]:
    """超长文本按分隔符优先级递归切分，每块不超过 max_len，块间保留 overlap 重叠。"""
    text = text.strip()
    if not text:
        return []
    if len(text) <= max_len:
        return [text]
    splitter = RecursiveCharacterTextSplitter(
        separators=SEPARATORS,
        chunk_size=max_len,
        chunk_overlap=overlap,
        keep_separator="end",
        length_function=len,
        strip_whitespace=True,
    )
    pieces: list[str] = []
    for piece in splitter.split_text(text):
        piece = piece.strip()
        if not piece:
            continue
        if len(piece) > max_len:  # 无分隔符可切的极端情况
            pieces.extend(_hard_split(piece, max_len, overlap))
        else:
            pieces.append(piece)
    return pieces


# ---------------- FAQ：一问一答为一块 ----------------


def split_faq(text: str, file_title: str) -> list[dict]:
    """按 `问：/答：` 或 `Q:/A:` 一问一答切块；答案超长时按句切，每块都带上原问题。"""
    max_len, overlap = base_config.MAX_CHUNK_LEN, base_config.CHUNK_OVERLAP
    preamble: list[str] = []
    pairs: list[dict[str, str]] = []
    cur: Optional[dict[str, str]] = None
    in_answer = False

    for line in text.split("\n"):
        s = line.strip()
        mq, ma = _FAQ_Q_RE.match(s), _FAQ_A_RE.match(s)
        if mq:
            if cur:
                pairs.append(cur)
            cur = {"q": mq.group(1).strip(), "a": ""}
            in_answer = False
        elif ma and cur is not None:
            cur["a"] = ma.group(1).strip()
            in_answer = True
        elif not s:
            continue
        elif cur is None:
            if not _MD_HEADING_RE.match(s):
                preamble.append(s)
        elif in_answer:
            cur["a"] = f"{cur['a']}\n{s}" if cur["a"] else s
        else:
            cur["q"] += s  # 问题跨行
    if cur:
        pairs.append(cur)

    if not pairs:  # 没有问答结构时退回默认切分
        logger.warning("FAQ 切分未识别到问答对，退回默认切分: %s", file_title)
        return split_default(text, file_title)

    chunks: list[dict] = []
    for i, pair in enumerate(pairs, 1):
        q, a = pair["q"], pair["a"]
        answer_budget = max(max_len - len(q) - 4, max_len // 2)  # 给问题前缀留出空间
        pieces = _recursive_split(a, answer_budget, overlap) if a else [""]
        for j, piece in enumerate(pieces):
            content = f"问：{q}\n答：{piece}" if piece else f"问：{q}"
            if i == 1 and j == 0 and preamble:
                content = "\n".join(preamble) + "\n\n" + content
            chunks.append(_chunk(content, f"第{i}问"))
    return chunks


# ---------------- 政策：一条为一块，章作为父标题 ----------------


def _split_clauses(content: str) -> list[str]:
    """把一条长文本按款（换行）和项（（一）/1./① 等）切成单元。"""
    units: list[str] = []
    for line in content.split("\n"):
        s = line.strip()
        if not s:
            continue
        if units and not _CLAUSE_RE.match(s):
            units[-1] += "\n" + s
        else:
            units.append(s)
    return units


def _policy_chunks(content: str, section_path: str) -> list[dict]:
    """单条不超过上限时整条成块；超长时按款/项切分，仍超长的单元递归切分。"""
    max_len, overlap = base_config.MAX_CHUNK_LEN, base_config.CHUNK_OVERLAP
    if len(content) <= max_len:
        return [_chunk(content, section_path)]

    pieces: list[str] = []
    acc = ""
    for unit in _split_clauses(content):
        if len(unit) > max_len:
            if acc:
                pieces.append(acc)
                acc = ""
            pieces.extend(_recursive_split(unit, max_len, overlap))
        elif len(acc) + len(unit) + 1 <= max_len:
            acc = f"{acc}\n{unit}" if acc else unit
        else:
            pieces.append(acc)
            acc = unit
    if acc:
        pieces.append(acc)
    # 末尾过短的碎片并回上一块（同一法条内）
    if len(pieces) >= 2 and len(pieces[-1]) < base_config.MIN_CHUNK_LEN and len(pieces[-2]) + 1 + len(pieces[-1]) <= max_len:
        pieces[-2] += "\n" + pieces[-1]
        pieces.pop()
    return [_chunk(p, section_path) for p in pieces]


def split_policy(text: str, file_title: str) -> list[dict]:
    """识别“第X章”为父标题、“第X条”一条一块，section_path 形如 "第一章 > 第一条"。"""
    chunks: list[dict] = []
    preamble: list[str] = []  # 第一个章/条之前的正文
    chapter_intro: list[str] = []  # 章标题之后、第一条之前的正文
    chapter, article = "", ""
    article_lines: list[str] = []

    def flush_article() -> None:
        nonlocal article_lines
        if article_lines:
            content = "\n".join(article_lines).strip()
            if content:
                path = f"{chapter} > {article}" if chapter and article else (article or chapter)
                chunks.extend(_policy_chunks(content, path))
        article_lines = []

    def flush_intro() -> None:
        nonlocal chapter_intro
        if chapter_intro:
            chunks.extend(_policy_chunks("\n".join(chapter_intro).strip(), chapter))
        chapter_intro = []

    for line in text.split("\n"):
        s = line.strip()
        if not s:
            continue
        mc, ma = _CHAPTER_RE.match(s), _ARTICLE_RE.match(s)
        if mc:
            flush_article()
            flush_intro()
            chapter, article = mc.group(1), ""
        elif ma:
            flush_article()
            flush_intro()
            article = ma.group(1)
            article_lines = [s]
        elif article_lines:
            article_lines.append(s)
        elif chapter:
            if not _MD_HEADING_RE.match(s):
                chapter_intro.append(s)
        elif not _MD_HEADING_RE.match(s):
            preamble.append(s)
    flush_article()
    flush_intro()
    if preamble:
        chunks.insert(0, _chunk("\n".join(preamble), ""))
    if not chunks:
        logger.warning("政策切分未识别到章/条结构，退回默认切分: %s", file_title)
        return split_default(text, file_title)
    return chunks


# ---------------- 风险揭示 / 其他：按标题与段落 ----------------


def _parse_sections(text: str, cn_headings: bool) -> list[tuple[str, list[list[str]]]]:
    """按标题切成小节，返回 [(section_path, [段落行列表, ...])]；段落由空行分隔。"""
    sections: list[tuple[str, list[list[str]]]] = []
    stack: dict[int, str] = {}
    path, paras, buf = "", [], []

    def flush_para() -> None:
        if buf:
            paras.append(list(buf))
            buf.clear()

    def flush_section() -> None:
        flush_para()
        if paras:
            sections.append((path, list(paras)))
            paras.clear()

    for line in text.split("\n"):
        s = line.strip()
        mh = _MD_HEADING_RE.match(s)
        cn = cn_headings and _CN_HEADING_RE.match(s)
        if mh or cn:
            flush_section()
            if mh:
                level, title = len(mh.group(1)), mh.group(2).strip()
            else:
                level, title = 2, s  # “一、二、三、”视为二级小标题
            stack = {k: v for k, v in stack.items() if k < level}
            stack[level] = title
            path = " > ".join(stack[k] for k in sorted(stack) if k >= 2)  # 一级标题是文档名，已在 file_title 中
        elif s:
            buf.append(line.rstrip())
        else:
            flush_para()
    flush_section()
    return sections


def _paragraph_blocks(lines: list[str]) -> list[tuple[str, str]]:
    """把段落行拆成 (kind, text) 块；连续的 | 开头行合并为一张表格块，避免被腰斩。"""
    blocks: list[tuple[str, str]] = []
    buf: list[str] = []
    kind = "text"

    def flush() -> None:
        if buf:
            blocks.append((kind, "\n".join(buf)))
            buf.clear()

    for line in lines:
        k = "table" if line.lstrip().startswith("|") else "text"
        if k != kind:
            flush()
            kind = k
        buf.append(line)
    flush()
    return blocks


def _split_table(text: str, max_len: int) -> list[str]:
    """超长表格按行切分，每块重复表头行和分隔行。"""
    lines = [l for l in text.split("\n") if l.strip()]
    if len(lines) >= 2 and _TABLE_SEP_RE.match(lines[1].strip()):
        header, sep, rows = lines[0], lines[1], lines[2:]
    else:
        header, sep, rows = lines[0], "", lines[1:]
    head_len = len(header) + len(sep) + 2
    if head_len >= max_len or not rows:
        return _recursive_split(text, max_len, base_config.CHUNK_OVERLAP)

    pieces, acc = [], []
    for row in rows:
        if acc and head_len + sum(len(r) + 1 for r in acc) + len(row) > max_len:
            pieces.append("\n".join([header, sep, *acc]))
            acc = []
        acc.append(row)
    if acc:
        pieces.append("\n".join([header, sep, *acc]))
    return pieces


def _parent_path(section_path: str) -> str:
    """提取章节路径的上一级父标题（用于同父级短块合并）。"""
    return section_path.rsplit(" > ", 1)[0] if " > " in section_path else ""


def _split_by_sections(text: str, cn_headings: bool, scope: str) -> list[dict]:
    """按小节切块：超长块递归切分，短块按 scope（"section" 同小节 / "parent" 同父标题）向后合并。"""
    max_len, min_len, overlap = base_config.MAX_CHUNK_LEN, base_config.MIN_CHUNK_LEN, base_config.CHUNK_OVERLAP
    units: list[tuple[str, str, str]] = []  # 元素为 (章节路径, 块类型text/table, 文本内容)
    for path, paras in _parse_sections(text, cn_headings):
        for lines in paras:
            for kind, block in _paragraph_blocks(lines):
                if len(block) <= max_len:
                    units.append((path, kind, block))
                elif kind == "table":
                    units.extend((path, kind, p) for p in _split_table(block, max_len))
                else:
                    units.extend((path, kind, p) for p in _recursive_split(block, max_len, overlap))

    def same_scope(a: str, b: str) -> bool:
        return a == b if scope == "section" else _parent_path(a) == _parent_path(b)

    merged: list[list[str]] = []  # 元素为 [章节路径, 块类型, 合并后文本]
    acc_path, acc_text = "", ""

    def flush() -> None:
        nonlocal acc_text
        if acc_text:
            merged.append([acc_path, "text", acc_text])
            acc_text = ""

    # 向前合并：短块与同范围的下一块合并
    for path, kind, unit in units:
        if kind != "text":  # 表格块独立成块，不参与合并
            flush()
            merged.append([path, kind, unit])
            continue
        if acc_text and len(acc_text) < min_len and same_scope(acc_path, path) and len(acc_text) + 2 + len(unit) <= max_len:
            acc_text += "\n\n" + unit
            if scope == "parent":
                acc_path = _parent_path(path)
        else:
            flush()
            acc_path, acc_text = path, unit
    flush()

    # 向后合并：仍然过短的块并回上一块文本（表格块不参与）
    chunks: list[dict] = []
    for path, kind, text in merged:
        if (
            chunks
            and kind == "text"
            and chunks[-1]["_kind"] == "text"
            and len(text) < min_len
            and same_scope(chunks[-1]["section_path"], path)
            and len(chunks[-1]["content"]) + 2 + len(text) <= max_len
        ):
            chunks[-1]["content"] += "\n\n" + text
            if scope == "parent":
                chunks[-1]["section_path"] = _parent_path(path)
            continue
        chunk = _chunk(text, path)
        chunk["_kind"] = kind
        chunks.append(chunk)
    for chunk in chunks:
        chunk.pop("_kind", None)
    return chunks


def split_risk(text: str, file_title: str) -> list[dict]:
    """按小标题（## / 一、二、三、）与空行分段，同一小标题下短段合并至 >= MIN_CHUNK_LEN。"""
    return _split_by_sections(text, cn_headings=True, scope="section")


def split_default(text: str, file_title: str) -> list[dict]:
    """供 fund / other 使用：按 Markdown 标题初切，保护表格块，超长递归切分，短段与同父标题合并。"""
    return _split_by_sections(text, cn_headings=False, scope="parent")


# ---------------- 统一入口 ----------------

_SPLITTERS = {
    DOC_TYPES.FAQ.value: split_faq,
    DOC_TYPES.POLICY.value: split_policy,
    DOC_TYPES.RISK.value: split_risk,
    DOC_TYPES.FUND.value: split_default,
    DOC_TYPES.OTHER.value: split_default,
}


def split_document(clean_md: str, doc_type: str, file_title: str) -> list[dict]:
    """按 doc_type 路由差异化切分器，过滤空切片，生成 content / section_path / part / embed_text。

    part 为同一 section_path 内的序号（从 1 递增），即长切时的第几部分。
    embed_text 格式：`【文件名】【章节路径】\\n原文`；章节路径为空时省略该段。
    """
    if not clean_md or not clean_md.strip():
        return []
    splitter = _SPLITTERS.get(doc_type, split_default)
    if doc_type not in _SPLITTERS:
        logger.warning("未知 doc_type=%s，使用默认切分器", doc_type)

    counters: dict[str, int] = {}
    result: list[dict] = []
    for item in splitter(clean_md, file_title):
        content = (item.get("content") or "").strip()
        if not content:
            continue
        path = (item.get("section_path") or "").strip()
        counters[path] = counters.get(path, 0) + 1
        prefix = f"【{file_title}】【{path}】" if path else f"【{file_title}】"
        result.append(
            {
                "content": content,
                "section_path": path,
                "part": counters[path],
                "embed_text": f"{prefix}\n{content}",
            }
        )
    logger.info("切分完成: %s (doc_type=%s) -> %s 块", file_title, doc_type, len(result))
    return result
