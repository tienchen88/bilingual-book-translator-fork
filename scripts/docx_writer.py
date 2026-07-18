"""雙語 Word (.docx) 輸出。用 python-docx。

輸出格式：
  標題（書名）
  來源 / 翻譯工具 註記
  ── 內文 ──
  原文段落（黑字）
  中譯段落（藍字，左縮排）
  ...
  表格 → Word 原生表格（保留欄列，方便對照）
  參考文獻 → 原文照搬不翻

特性：
- 原文 / 中譯交替，中譯用藍字 + 縮排視覺區分
- heading block → Word 標題樣式
- caption block → 斜體
- table block → Word 原生表格（Table Grid 樣式）
- 中文字型：微軟正黑體；英文字型：Times New Roman
- partial 模式：未譯段落只顯示原文
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from docx import Document
from docx.shared import Pt, RGBColor, Inches
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn

FONT_EN = "Times New Roman"
FONT_CJK = "微軟正黑體"
ZH_COLOR = RGBColor(0x1E, 0x6C, 0xB6)  # 藍色中譯
GREY = RGBColor(0x80, 0x80, 0x80)

# XML 不接受的控制字元（PDF 抽取偶有殘留）→ 寫入 docx 前須移除
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _xml_safe(s: str) -> str:
    return _CTRL_RE.sub("", s or "")


@dataclass
class DocxWriter:
    book_path: Path
    blocks: list           # list[PdfBlock]
    translations: dict[int, str]
    partial: bool = False

    def write(self, out_path: Path) -> None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        doc = Document()
        self._setup_styles(doc)

        # ── 標題頁 ──
        title = doc.add_heading(self.book_path.stem, level=0)
        self._set_runs_font(title)
        meta = doc.add_paragraph()
        r = meta.add_run(f"原始來源：{self.book_path.name}")
        r.font.size = Pt(9); r.font.color.rgb = GREY
        meta2 = doc.add_paragraph()
        r2 = meta2.add_run("翻譯：bilingual-book-translator（en → 繁體中文雙語）")
        r2.font.size = Pt(9); r2.font.color.rgb = GREY
        if self.partial:
            w = doc.add_paragraph()
            rw = w.add_run("⚠️ 此檔為中途快照，部分段落尚未翻譯。")
            rw.font.size = Pt(9); rw.font.color.rgb = RGBColor(0xC0, 0x39, 0x2B)

        # ── 內文 ──
        in_references = False
        ref_started = False
        for b in self.blocks:
            if b.block_type == "reference_marker":
                in_references = True
                h = doc.add_heading(f"📚 {_xml_safe(b.text)}（原文照搬，不翻譯）", level=1)
                self._set_runs_font(h)
                continue
            if in_references:
                if b.block_type == "table":
                    continue
                self._add_plain(doc, b.text)
                continue

            if b.block_type == "table":
                self._add_table(doc, b)
                continue

            # 非可譯區塊（metadata / 頁首頁尾被過濾）→ 跳過
            if b.para_idx < 0:
                continue

            # 原文段落
            self._add_original(doc, b)

            # 中譯段落
            zh = self.translations.get(b.para_idx, "").strip()
            if zh:
                self._add_translation(doc, zh)
            elif self.partial:
                p = doc.add_paragraph()
                rp = p.add_run("（尚未翻譯）")
                rp.italic = True; rp.font.color.rgb = GREY
                self._set_para_font(p)

        doc.save(str(out_path))

    # ─────────────────────────────────────────────────────────
    def _setup_styles(self, doc: Document) -> None:
        style = doc.styles["Normal"]
        style.font.name = FONT_EN
        style.font.size = Pt(11)
        rpr = style.element.get_or_add_rPr()
        rfonts = rpr.get_or_add_rFonts()
        rfonts.set(qn("w:eastAsia"), FONT_CJK)

    def _set_para_font(self, p) -> None:
        """確保段落的 CJK 字型正確。"""
        for run in p.runs:
            run.font.name = FONT_EN
            rpr = run._element.get_or_add_rPr()
            rfonts = rpr.get_or_add_rFonts()
            rfonts.set(qn("w:eastAsia"), FONT_CJK)

    def _set_runs_font(self, p) -> None:
        self._set_para_font(p)

    def _add_original(self, doc: Document, b) -> None:
        if b.block_type == "heading":
            h = doc.add_heading(_xml_safe(b.text), level=2)
            self._set_runs_font(h)
            return
        p = doc.add_paragraph()
        run = p.add_run(_xml_safe(b.text))
        if b.block_type == "caption":
            run.italic = True
            run.font.size = Pt(10)
        p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
        self._set_para_font(p)

    def _add_translation(self, doc: Document, zh: str) -> None:
        p = doc.add_paragraph()
        p.paragraph_format.left_indent = Inches(0.25)
        run = p.add_run(_xml_safe(zh))
        run.font.color.rgb = ZH_COLOR
        run.font.size = Pt(11)
        p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
        self._set_para_font(p)

    def _add_plain(self, doc: Document, text: str) -> None:
        p = doc.add_paragraph()
        run = p.add_run(_xml_safe(text))
        run.font.size = Pt(9)
        self._set_para_font(p)

    def _add_table(self, doc: Document, b) -> None:
        rows = b.table_rows or []
        if not rows:
            return
        ncols = max((len(r) for r in rows), default=0)
        if ncols == 0:
            return
        # 標示這是原文表格
        cap = doc.add_paragraph()
        rc = cap.add_run("【原文表格】")
        rc.font.size = Pt(9); rc.font.color.rgb = GREY
        self._set_para_font(cap)

        table = doc.add_table(rows=len(rows), cols=ncols)
        try:
            table.style = "Table Grid"
        except Exception:
            pass
        for ri, row in enumerate(rows):
            for ci in range(ncols):
                cell_text = row[ci] if ci < len(row) else ""
                cell = table.cell(ri, ci)
                cell.text = _xml_safe(cell_text or "")
                for p in cell.paragraphs:
                    for run in p.runs:
                        run.font.size = Pt(9)
                        rpr = run._element.get_or_add_rPr()
                        rfonts = rpr.get_or_add_rFonts()
                        rfonts.set(qn("w:eastAsia"), FONT_CJK)
        doc.add_paragraph()  # 表格後空一行
