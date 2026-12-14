"""PDF → DOCX 保版式转换。

为什么需要这一层
    用户上传的简历是他自己排的版（很多人觉得自己的模板比任何生成器都好），
    他要的只是「把技能、项目描述改一下」，不是换一套模板重排。
    原来的做法是 PDF 直接按画像重建：内容对了，但版式全变，用户不接受。

    pdf2docx 按 PDF 的实际坐标还原段落、表格、字体、字号、图片，
    转出来的 Word 和原 PDF 基本一致；之后再用 DocxEditor 只改 run 里的文字，
    版式就保住了。

    转换失败或结果明显不可用时返回 False，由调用方回退到重建路径 ——
    宁可给一个版式不同的文件，也不要抛错让用户拿不到东西。
"""

from __future__ import annotations

import logging
from pathlib import Path

logger = logging.getLogger(__name__)

# 转换结果至少要这么多非空段落才算可用。
# 纯图片型 PDF 转出来接近空文档，那种情况重试或回退更有意义
MIN_PARAGRAPHS = 8

# 表格右端留白。实测原简历内容右边距约 24pt（0.85cm），
# 不留出来的话表格会一直顶到裁切线，时间列被切掉半个字
RIGHT_PADDING = int(0.8 * 360000)


def _display_width(text: str) -> int:
    """近似显示宽度：中文按 2，其余按 1。用来按内容分配列宽。"""
    return sum(2 if ord(ch) > 127 else 1 for ch in text)


def _rebalance_single_row(table, usable: int) -> bool:
    """单行表格按内容重分列宽。

    这类表格是从「项目名 + 岗位 + 时间」这种一行三段的排版转来的：
    等比缩放会让长标题列不够宽，标题被折成三行、时间列反而空着。
    按文字宽度分配后，长的那列自然拿到更多位置。
    """
    if len(table.rows) != 1 or len(table.columns) < 2:
        return False
    cells = table.rows[0].cells
    weights = []
    for idx in range(len(table.columns)):
        text = (cells[idx].text or "").strip() if idx < len(cells) else ""
        weights.append(max(_display_width(text), 6))
    total = sum(weights)
    if not total:
        return False
    # 每列至少占 10%，避免时间列被压到换行
    floor = usable * 0.10
    widths = [max(usable * w / total, floor) for w in weights]
    scale = usable / sum(widths)
    for col, width in zip(table.columns, widths):
        col.width = int(width * scale)
    return True


def _align_label_left(table) -> int:
    """把单行表格第一列的长文本改成左对齐。

    pdf2docx 会把「项目名 + 岗位 + 时间」这类行还原成表格后，
    给项目名那一格设成居中 —— 实测原 PDF 里这些项目名的 x 坐标全是 24pt
    （左边距），明明是左对齐。列窄的时候看不出来，列一拉宽就露馅了。
    """
    from docx.enum.text import WD_ALIGN_PARAGRAPH

    if len(table.rows) != 1:
        return 0
    cells = table.rows[0].cells
    if not cells:
        return 0
    first = cells[0]
    if _display_width((first.text or "").strip()) < 10:
        return 0
    changed = 0
    for para in first.paragraphs:
        if para.alignment != WD_ALIGN_PARAGRAPH.LEFT:
            para.alignment = WD_ALIGN_PARAGRAPH.LEFT
            changed += 1
    return changed


def _widen_email_column(table, table_usable: int) -> int:
    """保证邮箱那一列够宽，别让 @qq.com 断成两行。

    表头区被转成 6 列等宽表格时，邮箱列和其他空列一样宽（约 2.6cm），
    someone@example.com 这类长邮箱放不下就折行，看起来和原版差很多。
    这里把邮箱列拉到够用，其余列按比例让位。
    """
    from docx.shared import Emu

    cols = list(table.columns)
    if len(cols) < 2:
        return 0

    email_idx = None
    for idx in range(len(cols)):
        for row in table.rows:
            cells = row.cells
            if idx < len(cells) and "@" in (cells[idx].text or ""):
                email_idx = idx
                break
        if email_idx is not None:
            break
    if email_idx is None:
        return 0

    widths = [c.width for c in cols]
    if any(w is None for w in widths):
        return 0
    total = sum(widths)
    need = int(3.4 * 360000)  # 17 个英文字符 + 单元格内边距
    if widths[email_idx] >= need or total <= need:
        return 0

    others_total = total - widths[email_idx]
    if others_total <= 0:
        return 0
    remain = table_usable - need
    if remain <= 0:
        return 0
    ratio = remain / others_total
    for idx, col in enumerate(cols):
        col.width = need if idx == email_idx else int(widths[idx] * ratio)
    return 1 if need != widths[email_idx] else 0


def _normalize_layout(path: Path) -> None:
    """修 pdf2docx 的三个通病。

    实测（2026-10-22，两份 2 页中文简历）：
    1. 它把「项目名 + 岗位 + 时间」这一行还原成 1 行 3 列表格，
       列宽总和超过页面可用宽度，项目名被挤成两行；
    2. 行高写的是 exact（固定值），文字一旦换行第二行就直接压在下一行上，
       渲染出来是重叠的黑块；
    3. 表格还带 tblInd 左缩进（实测 480 twips = 0.85cm），
       列宽已经占满可用宽度时，这 0.85cm 会把右端（时间）顶出页面被裁掉。
    这三个都是纯排版参数问题，改完版式就和原 PDF 基本一致了。
    """
    from docx import Document
    from docx.enum.table import WD_ROW_HEIGHT_RULE
    from docx.oxml.ns import qn

    doc = Document(str(path))
    if not doc.sections:
        return
    section = doc.sections[0]
    usable = section.page_width - section.left_margin - section.right_margin
    if not usable:
        return

    changed = 0
    for table in doc.tables:
        # pdf2docx 把页边距设成 0，靠 tblInd 还原原文件的左缩进，
        # 所以不能把 tblInd 归零 —— 那会让表格顶到纸张边缘。
        # 正确做法是：表格可用宽度 = 页面宽 - 左缩进 - 右侧留白
        ind = table._tbl.tblPr.find(qn("w:tblInd"))
        ind_twips = float(ind.get(qn("w:w")) or 0) if ind is not None else 0.0
        ind_emu = int(ind_twips * 635)
        table_usable = usable - ind_emu - RIGHT_PADDING
        if table_usable <= usable * 0.5:
            table_usable = usable - RIGHT_PADDING

        for row in table.rows:
            if row.height_rule == WD_ROW_HEIGHT_RULE.EXACTLY:
                row.height_rule = WD_ROW_HEIGHT_RULE.AT_LEAST
                changed += 1

        if _rebalance_single_row(table, table_usable):
            changed += 1
            changed += _align_label_left(table)
            continue

        # 多行表格（表头区）合并单元格多，按内容分配会算错，等比缩到可用宽度即可
        widths = [col.width for col in table.columns]
        total = sum(w for w in widths if w)
        if total and total > table_usable:
            ratio = table_usable / total
            for col in table.columns:
                if col.width:
                    col.width = int(col.width * ratio)
            changed += 1

        # 等比缩完之后再单独把邮箱列拉够，否则 @qq.com 必然折行
        changed += _widen_email_column(table, table_usable)

    # 第四类通病：把一行拆成两三个段落。
    # 实测（2026-12-14）：原件「系统工程师实习」是一行，转换后变成
    # 「系统工程师」+「实习」两段；项目名「JobPilot | 智能求职决策 Agent」
    # 被断成三行。这类断行肉眼一看就知道是错的，但会污染句子的可读性，
    # 也让下游按段落改写时把半句话当成完整句子。
    merged = _merge_split_lines(doc)
    if merged:
        changed += merged

    # 第五类通病：幽灵右缩进 + 段落被改成居中（2026-12-15 排版审查实测）
    #   实测 A 的产物：实习段 right=187pt、项目段 right=230pt，
    #   而版心只有 ~482pt —— 正文实际只用 44% 宽度，导致「2025-07 - 2025-」
    #   在连字符处被折断、末句「68%。」单独占一行。
    #   这是 pdf2docx 把单行标题当成"表格行"留下的残留缩进。
    #   另外个人简介段被设成居中（jc=center），原文是左对齐。
    fixed_ind = _clear_ghost_indent(doc)
    changed += fixed_ind
    changed += _restore_bullets(doc)

    if changed:
        doc.save(str(path))
        logger.info("已修正转换后排版 %d 处（表格 %d + 段落合并 %d）", changed, changed - merged, merged)


# 行首不能是这些字符：出现说明是折行，不是新段落
_CONTINUATION_HEADS = tuple("，。；：、）)】」』,.;:!?！？%")


def _restore_bullets(doc) -> int:
    """把被 pdf2docx 吃掉的项目符号补回来（2026-12-15 实测）。

    原件的条目是「· 内容」（U+00B7 + 空格）。转换后这个字符消失了，
    只剩一个前导半角空格，全文「·」出现 0 次。后果：
      · 条目和正文在视觉上分不开（都成了普通段落）
      · 结构完全靠人眼从内容推断
    做法：段落以「 」（半角空格）开头、且长度像一条要点（>8 字）时，
    把前导空格换成「· 」。不动以空格缩进但不含内容的短行。
    """
    fixed = 0
    for para in doc.paragraphs:
        text = para.text
        if not text or not text.startswith(" "):
            continue
        stripped = text.lstrip(" ")
        if len(stripped) < 8:
            continue
        # 只处理"纯空格缩进"的情况；已经有 ·/-/• 的不动
        if stripped[:1] in "·-•*":
            continue
        runs = para.runs
        if not runs:
            continue
        # 前导空格可能在某个 run 的文本里（实测整行就是一个 run），
        # 所以直接改第一个非空 run：把它自己的前导空格换成「· 」。
        for r in runs:
            if r.text.strip():
                r.text = "· " + r.text.lstrip(" ")
                fixed += 1
                break
        else:
            continue
        for r in runs[1:]:
            r.text = r.text.lstrip(" ")
    return fixed


def _clear_ghost_indent(doc) -> int:
    """清掉 pdf2docx 残留的右缩进，以及被误设的居中（2026-12-15 实测）。

    为什么这是"幽灵"：正文段落本来占满版心，但 pdf2docx 把某些行原样
    当成"表格行"处理，把表格的右边界写成了 w:ind right=4680 之类。
    产物在 Word 里看是"每段只写到页面一半就折行"，
    最明显的症状是日期在连字符处被切成两行。

    做法保守：只在右缩进 > 版心宽度 15% 时清掉（说明是残留，不是有意的
    缩进），且左侧不动。居中的段落只在它是"正文长度"（>30 字）时才改成
    左对齐 —— 短标题居中可能是原设计。
    """
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml.ns import qn

    fixed = 0
    try:
        usable = doc.sections[0].page_width - doc.sections[0].left_margin - doc.sections[0].right_margin
        limit_twips = int(usable * 0.15) // 635
    except Exception:  # noqa: BLE001
        limit_twips = 600

    for para in doc.paragraphs:
        pPr = para._p.pPr
        if pPr is None:
            continue
        ind = pPr.find(qn("w:ind"))
        if ind is not None:
            right = ind.get(qn("w:right"))
            if right and right.isdigit() and int(right) > limit_twips:
                ind.set(qn("w:right"), "0")
                fixed += 1
        # 居中修正：长正文被居中几乎一定是转换错误
        if para.alignment == WD_ALIGN_PARAGRAPH.CENTER and len(para.text.strip()) > 30:
            para.alignment = WD_ALIGN_PARAGRAPH.LEFT
            fixed += 1
    return fixed


def _looks_like_headline(text: str) -> bool:
    """短、无句号、不像正文的行 —— 大概是小标题/姓名/职位名。"""
    t = text.strip()
    if not t or len(t) > 24:
        return False
    return not t.endswith(("。", ".", "；", "；", "!", "！"))


def _merge_split_lines(doc) -> int:
    """把被 pdf2docx 误拆的段落合回去。

    只做两种最保守的合并，宁可不合也不乱合：

      1. 上一段很短（≤12 字，像人名/职位名）、下一段也很短且
         以汉字或字母开头 —— 典型的「系统工程师」/「实习」拆开。
      2. 下一段以标点开头（逗号/句号/右括号）或上一段以逗号结尾 ——
         任何情况下新段落都不会这么开头。

    跳过表格内的段落：表格的每个单元格本来就该是独立段落。
    """
    from docx import Document  # noqa: F401 - 仅为类型提示

    paras = doc.paragraphs
    if len(paras) < 2:
        return 0

    merged = 0
    i = 1
    while i < len(paras):
        prev, cur = paras[i - 1], paras[i]
        a, b = prev.text.strip(), cur.text.strip()
        if not a or not b:
            i += 1
            continue

        should_merge = False
        if _looks_like_headline(a) and len(a) <= 12 and not a.endswith(_CONTINUATION_HEADS):
            # 上一行短且不是完整句，下一行开头不是大写标题词
            if b[0] in _CONTINUATION_HEADS:
                should_merge = True
            elif len(b) <= 8 and _looks_like_headline(b):
                should_merge = True
        if b[0] in _CONTINUATION_HEADS:
            should_merge = True

        if should_merge:
            # 保留 prev 的第一个 run 的样式，把文字拼成一段。
            # 被合并的 b 如果是条目（原件以「· 」开头），补回中点符 ——
            # pdf2docx 常把「· 」「- 」「• 」替换成半角空格，
            # 实测产物里「·」出现 0 次，条目结构和正文分不开（2026-12-15）。
            sep = "" if b[0] in _CONTINUATION_HEADS else " "
            joined = a + sep + b
            runs = prev.runs
            if runs:
                runs[0].text = joined
                for r in runs[1:]:
                    r.text = ""
            else:
                prev.add_run(joined)
            # 删掉 cur 这个段落元素
            cur._element.getparent().remove(cur._element)
            merged += 1
            continue
        i += 1

    return merged


def convert_pdf_to_docx(src: Path, dst: Path) -> bool:
    """把 PDF 转成 DOCX。成功且结构可用返回 True。"""
    src, dst = Path(src), Path(dst)
    try:
        from pdf2docx import Converter
    except ImportError:
        logger.warning("未安装 pdf2docx，PDF 无法保版式转换")
        return False

    try:
        converter = Converter(str(src))
        try:
            converter.convert(str(dst))
        finally:
            converter.close()
    except Exception as exc:  # noqa: BLE001 - 转换失败要能回退，不能中断整个定制流程
        logger.warning("PDF 转 DOCX 失败：%s", exc)
        return False

    if not dst.exists() or dst.stat().st_size < 1024:
        logger.warning("PDF 转 DOCX 产物异常：%s", dst)
        return False

    # 结构检查：段落太少说明只转出了图片或空壳
    try:
        from docx import Document

        doc = Document(str(dst))
        texts = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
        table_texts = [
            p.text.strip()
            for t in doc.tables
            for row in t.rows
            for cell in row.cells
            for p in cell.paragraphs
            if p.text.strip()
        ]
        total = len(texts) + len(table_texts)
        if total < MIN_PARAGRAPHS:
            logger.warning("PDF 转 DOCX 后只有 %d 段文字，判定为不可用", total)
            return False
        logger.info("PDF 转 DOCX 完成：%d 段（正文 %d / 表格 %d）", total, len(texts), len(table_texts))
    except Exception as exc:  # noqa: BLE001
        logger.warning("检查转换结果失败：%s", exc)
        return False

    # 文本没问题了，再修排版参数。失败不影响主流程（顶多版式差一点）
    try:
        _normalize_layout(dst)
    except Exception as exc:  # noqa: BLE001
        logger.warning("修正转换版式失败：%s", exc)

    return True
