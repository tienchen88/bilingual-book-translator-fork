"""雙語 Markdown 輸出。

輸出格式：
  # {Book Title}
  > 來源：{path}
  > 翻譯工具：bilingual-book-translator

  ## Page 1

  原文段落...

  > 中譯段落...

  原文段落...

  > 中譯段落...

  ## Page 2
  ...

  ---
  ## 參考文獻 (References)
  原文照搬，不翻譯。

特性：
- 原文 / 中譯交替，中譯用 blockquote 標示，方便視覺區分
- 標題 block 用 ### 顯示
- caption 用 *italic* 標示
- partial 模式下，未翻段落只顯示原文
- 參考文獻區段（reference_marker 之後）原樣保留
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass
class MarkdownWriter:
    book_path: Path
    blocks: list           # list[PdfBlock]
    translations: dict[int, str]
    partial: bool = False

    def write(self, out_path: Path) -> None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        lines: list[str] = []
        lines.append(f"# {self.book_path.stem}")
        lines.append("")
        lines.append(f"> 原始來源：`{self.book_path.name}`  ")
        lines.append("> 翻譯工具：[bilingual-book-translator](https://github.com/bockybocky/boy/bilingual-book-translator)  ")
        lines.append("> 目標語言：繁體中文（en → zh-TW 雙語）")
        if self.partial:
            lines.append(">")
            lines.append("> ⚠️ **此檔為中途快照**，部分段落尚未翻譯。")
        lines.append("")
        lines.append("---")
        lines.append("")

        current_page = -1
        in_references = False
        ref_buffer: list[str] = []

        for b in self.blocks:
            # 切到參考文獻區段
            if b.block_type == "reference_marker":
                in_references = True
                ref_buffer.append(f"## 📚 {b.text} (原文照搬，不翻譯)")
                ref_buffer.append("")
                continue

            if in_references:
                # 參考文獻原樣保留
                ref_buffer.append(b.text)
                ref_buffer.append("")
                continue

            # 跳過非可譯區塊（is_skippable 過濾掉的：metadata / URL / 純符號）
            # 純粹為了輸出乾淨，使用者要看原文請看 PDF
            if b.para_idx < 0:
                continue

            # 換頁 → 寫新 section
            if b.page_idx != current_page:
                current_page = b.page_idx
                lines.append("")
                lines.append(f"## Page {current_page + 1}")
                lines.append("")

            # 依 block_type 渲染原文
            lines.append(self._render_original(b))
            lines.append("")

            # 渲染中譯（若有）
            if b.para_idx in self.translations:
                zh = self.translations[b.para_idx].strip()
                if zh:
                    lines.append(self._render_translation(zh))
                    lines.append("")
            elif self.partial:
                lines.append("> *（尚未翻譯）*")
                lines.append("")

        # 參考文獻區段附在最後
        if ref_buffer:
            lines.append("")
            lines.append("---")
            lines.append("")
            lines.extend(ref_buffer)

        out_path.write_text("\n".join(lines), encoding="utf-8")

    @staticmethod
    def _render_original(b) -> str:
        """依 block_type 渲染原文。"""
        text = b.text
        if b.block_type == "heading":
            return f"### {text}"
        if b.block_type == "caption":
            return f"*{text}*"
        return text

    @staticmethod
    def _render_translation(zh: str) -> str:
        """中譯：用 blockquote 標示，多行也都加 > 前綴。"""
        zh_lines = zh.split("\n")
        return "\n".join(f"> {ln}" if ln.strip() else ">" for ln in zh_lines)
