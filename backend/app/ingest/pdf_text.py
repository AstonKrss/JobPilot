"""PDF 文本层提取。

职责边界：只负责「从文件里取出带坐标的文本块」，并判断这份文件能不能读到字。
阅读顺序还原在 layout.py，字段抽取在 extract.py，本模块不掺和这两件事。

为什么先判文本层再决定后续分支：扫描件读出来是空的，若直接把空文本送进 LLM，
模型会基于文件名和上下文"合理编造"出一份简历 —— 这类幻觉比报错危险得多。
"""

from __future__ import annotations

import logging
import unicodedata
from pathlib import Path

try:  # PyMuPDF 1.24+ 暴露 pymupdf 顶层模块；旧版只有 fitz
    import pymupdf
except ImportError:  # pragma: no cover - 兼容旧版本
    import fitz as pymupdf  # type: ignore[no-redef]

from ..llm.errors import PermanentError
from .layout import Block

logger = logging.getLogger(__name__)

# 少于这么多字符就当作没有文本层。取 20 是给"只写了姓名"的极端封面页留余地，
# 同时能挡住纯图片 PDF（通常只有页码或 0 字符）
MIN_TEXT_CHARS = 20


def normalize_text(text: str) -> str:
    """把 PDF 文本层里常见的"看起来一样但码位不同"的字符拉回正常。

    为什么必须做（2026-12-14 抓到的真实 bug）
        WPS / 部分 Word 导出的 PDF，中文会被写成 **CJK 部首兼容字符**：
            个⼈博客项⽬   ← 这里的「⼈」是 U+2F08（康熙部首 人）
            个人博客项目   ← 正常汉字「人」U+4EBA
        两者肉眼完全一样，但字符串比较（`"项目经历" in text`）永远不相等。
        后果是**静默的**，不报错、不缺字，只是：
          · 章节标题认不出来 → 分段切错位置 → 整条项目描述被劈成两半
          · 技能名跟岗位要求对不上 → 匹配分虚低
          · 关键词检索搜不到含这些字符的简历
        实测这份简历里「项目经历」写成了「项⽬经历」，导致项目章节没有被
        当成章节边界，博客项目的 4 条职责只抽到 1 条半句。

    为什么用 NFKC 而不是手写映射表
        NFKC 是一次标准化的兼容分解 + 组合，把这些"兼容变体"统一折回基本形式，
        顺带还处理全角字母、连字、上标等一整个字符家族。手写映射一定漏。
        代价：NFKC 也会把某些符号（如 ① → 1）改掉。对简历抽取这是好事 ——
        编号统一后，条目识别更稳。

    在哪调用
        只在**入口**调用（PDF / DOCX / OCR 各自提取完立即规范化），
        下游（分段、抽取、检索、匹配）一律假设文本已规范。
        在多个环节重复 normalize 不会更正确，只会掩盖"有人在入口漏了"。
    """
    if not text:
        return text
    return unicodedata.normalize("NFKC", text)


def extract_blocks(path: Path) -> tuple[list[Block], str]:
    """提取文本块。

    返回 (blocks, source_kind)：
        source_kind = "text_layer" → 正常文本层，blocks 可用
        source_kind = "scanned"    → 无文本层，blocks 为空，调用方应转 OCR
    永久性错误（加密、非 PDF、文件损坏）直接抛 PermanentError，不做重试。
    """
    try:
        doc = pymupdf.open(path)
    except Exception as exc:
        # 文件层面读不了：损坏、不是 PDF、被占用。重试不会让文件变好
        raise PermanentError(
            f"无法打开文件「{path.name}」，请确认是未损坏的 PDF",
            detail=f"{type(exc).__name__}: {exc}",
        ) from exc

    try:
        if doc.needs_pass:
            raise PermanentError(
                f"「{path.name}」有密码保护，无法读取内容。请导出无密码版本后重试",
                detail=f"encrypted pdf, page_count={doc.page_count}",
            )

        blocks: list[Block] = []
        total_chars = 0
        for page_no, page in enumerate(doc):
            page_dict = page.get_text("dict")
            for index, raw in enumerate(page_dict.get("blocks", [])):
                if raw.get("type") != 0:  # 1 为图片块，OCR 分支另行处理
                    continue
                # 保留块内换行：同一块里的多行往往是一条完整描述，
                # 压成一行会让后续分段失去语义边界
                parts = [
                    "".join(span.get("text", "") for span in line.get("spans", []))
                    for line in raw.get("lines", [])
                ]
                text = "\n".join(p for p in parts if p.strip()).strip()
                if not text:
                    continue
                # 入口处规范化：PDF 文本层常带 CJK 部首兼容字符（见 normalize_text）
                text = normalize_text(text)
                # 取第一个有方向的 line 作为整个块的方向（同一块内各行方向一致）。
                # 不读这个字段就无法区分横排文字与旋转 90° 的侧标
                direction: tuple[float, float] = (1.0, 0.0)
                for line in raw.get("lines", []):
                    raw_dir = line.get("dir")
                    if raw_dir:
                        direction = (float(raw_dir[0]), float(raw_dir[1]))
                        break
                x0, y0, x1, y1 = raw.get("bbox", (0.0, 0.0, 0.0, 0.0))
                blocks.append(
                    Block(
                        page_no=page_no,
                        block_index=index,
                        x0=float(x0),
                        y0=float(y0),
                        x1=float(x1),
                        y1=float(y1),
                        text=text,
                        direction=direction,
                    )
                )
                total_chars += len(text)
    finally:
        doc.close()

    if total_chars < MIN_TEXT_CHARS:
        logger.info("「%s」无有效文本层（%d 字符），转 OCR 分支", path.name, total_chars)
        return [], "scanned"

    logger.info("「%s」提取 %d 个文本块，共 %d 字符", path.name, len(blocks), total_chars)
    return blocks, "text_layer"
