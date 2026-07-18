"""PDF 解析 + 雙語 Markdown 寫回。

設計思路：
- PyMuPDF (fitz) 抽段落 blocks，含座標
- 自動偵測雙欄版面（學術期刊常見）
- 自動跳過參考文獻（References / Bibliography 之後）
- 自動過濾頁首頁尾（出現在 ≥ 50% 頁面的重複短文字）
- 段落結構保留 page → paragraph 兩層
- 輸出雙語 Markdown 委派給 markdown_writer.py

提供與 EpubLoader 相同的介面：
    extract_paragraphs() -> list[Paragraph]
    write_temp_bilingual(translations, out_path)
    write_final_bilingual(translations, out_path)
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import fitz  # PyMuPDF

from markdown_writer import MarkdownWriter


REFERENCE_HEADINGS = re.compile(
    r"^\s*(references?|bibliography|參考文獻|參考書目|reference list)\s*$",
    re.IGNORECASE,
)
SKIP_RE = re.compile(r"^[\s\d\W_]+$")
URL_RE = re.compile(r"^https?://\S+$")
PAGE_NUM_RE = re.compile(r"^\s*(page\s+)?\d{1,4}\s*(of\s+\d+)?\s*$", re.IGNORECASE)

# 期刊首頁 / 頁緣常見「不值得翻譯」的 metadata（MDPI、Elsevier、Springer 等通用）
JOURNAL_METADATA_RE = re.compile(
    r"^("
    r"received\s*:?\s*\d|revised\s*:?\s*\d|accepted\s*:?\s*\d|published\s*:?\s*\d|"
    r"citation\s*:|copyright\s*:|licensee\s+|academic\s+editor|"
    r"this\s+article\s+is\s+an?\s+open\s+access|"
    r"distributed\s+under\s+the\s+terms|conditions\s+of\s+the\s+creative\s+commons|"
    r"attribution\s+\(?cc\s+by|doi\.org/|https?://doi|"
    r"corresponding\s+author|e-mail\s*:|email\s*:|orcid|"
    r"©\s*\d{4}|all\s+rights\s+reserved"
    r")",
    re.IGNORECASE,
)

# 每頁重複的 running header / footer（期刊名 + 卷期 + DOI + 出版社網址）
# 這類行通常含 URL 或「期刊名 年份, 卷, 頁碼」格式，且每頁重複，不值得翻譯。
# 例：MDPI「Materials 2023, 16, 2047. https://doi.org/10.3390/ma16052047 https://www.mdpi.com/journal/materials」
RUNNING_HEADER_RE = re.compile(
    r"("
    r"mdpi\.com|sciencedirect\.com|springer\.com|onlinelibrary\.wiley|link\.springer|"  # 出版社網址
    r"www\.nature\.com|elsevier\.com/locate|tandfonline\.com|"
    r"journal\s+homepage|available\s+online\s+at|"                                       # 期刊首頁/線上連結
    r"^\s*[A-Z][A-Za-z.&\s\-]{1,40}\s+\d{4},?\s*\d+,?\s*\d*\.?\s*(https?://|doi)|"        # 「期刊名 年, 卷, 頁. doi/url」
    r"^\s*\d+\s+of\s+\d+\s*$"                                                              # 「5 of 26」純頁碼
    r")",
    re.IGNORECASE,
)


@dataclass
class Paragraph:
    """一個可譯段落的指標。與 EpubLoader.Paragraph 同 shape。"""
    idx: int
    chapter_id: str  # e.g. "page_003"
    tag_id: int      # paragraph idx on that page
    text: str
    block_type: str = "text"  # text | heading | caption

    def is_skippable(self) -> bool:
        t = self.text.strip()
        if not t or len(t) < 2:
            return True
        if SKIP_RE.match(t):
            return True
        if URL_RE.match(t):
            return True
        if JOURNAL_METADATA_RE.match(t):
            return True
        # running header / footer：短行（< 160 字元）且含出版社網址 / 期刊卷期格式 → 跳過
        if len(t) < 160 and RUNNING_HEADER_RE.search(t):
            return True
        return False


@dataclass
class PdfBlock:
    """頁面 block 中間表示（解析時用，不對外）。"""
    page_idx: int       # 0-based page number
    x0: float
    y0: float
    x1: float
    y1: float
    text: str
    column: int = 0     # 0=left/single, 1=right
    block_type: str = "text"  # text | heading | caption | table | reference_marker
    para_idx: int = -1  # 對應 Paragraph.idx，若被翻譯
    table_rows: list = None  # block_type == "table" 時的 list[list[str]]（含 None cell）


@dataclass
class PdfLoader:
    book_path: Path
    skip_references: bool = True
    filter_headers: bool = True
    output_format: str = "docx"  # "docx"（預設，雙語 Word）| "md"（雙語 Markdown）

    _doc: fitz.Document = field(init=False, default=None)
    _paragraphs: list[Paragraph] = field(init=False, default_factory=list)
    _blocks: list[PdfBlock] = field(init=False, default_factory=list)
    n_chapters: int = 0  # = number of pages

    def __post_init__(self) -> None:
        self._doc = fitz.open(str(self.book_path))
        self.n_chapters = self._doc.page_count

    # ─────────────────────────────────────────────────────────────
    # public API (同 EpubLoader)
    # ─────────────────────────────────────────────────────────────
    def extract_paragraphs(self) -> list[Paragraph]:
        if self._paragraphs:
            return self._paragraphs

        all_blocks: list[PdfBlock] = []
        for page_idx in range(self._doc.page_count):
            page = self._doc[page_idx]
            page_blocks = self._extract_page_blocks(page, page_idx)
            all_blocks.extend(page_blocks)

        if self.filter_headers:
            all_blocks = self._filter_repeating_headers_footers(all_blocks)

        if self.skip_references:
            all_blocks = self._cut_at_references(all_blocks)

        # 轉成 Paragraph，per-page tag_id
        # reference_marker block 不入 paragraphs（不翻），但保留在 _blocks 給 writer 標示位置
        idx = 0
        per_page_counter: dict[int, int] = {}
        for blk in all_blocks:
            if blk.block_type == "reference_marker":
                continue
            if blk.block_type == "table":
                continue  # 表格不進入翻譯流程，但保留在 _blocks 給 writer 畫
            tag_id = per_page_counter.get(blk.page_idx, 0)
            chap_id = f"page_{blk.page_idx + 1:03d}"
            p = Paragraph(
                idx=idx,
                chapter_id=chap_id,
                tag_id=tag_id,
                text=blk.text,
                block_type=blk.block_type,
            )
            if not p.is_skippable():
                blk.para_idx = idx
                self._paragraphs.append(p)
                per_page_counter[blk.page_idx] = tag_id + 1
                idx += 1

        self._blocks = all_blocks
        return self._paragraphs

    def write_temp_bilingual(self, translations: dict[int, str], out_path: Path) -> None:
        self._write(translations, out_path, partial=True)

    def write_final_bilingual(self, translations: dict[int, str], out_path: Path) -> None:
        self._write(translations, out_path, partial=False)

    def _write(self, translations: dict[int, str], out_path: Path, partial: bool) -> None:
        if self.output_format == "md":
            writer = MarkdownWriter(
                book_path=self.book_path,
                blocks=self._blocks,
                translations=translations,
                partial=partial,
            )
        else:
            from docx_writer import DocxWriter
            writer = DocxWriter(
                book_path=self.book_path,
                blocks=self._blocks,
                translations=translations,
                partial=partial,
            )
        writer.write(out_path)

    # ─────────────────────────────────────────────────────────────
    # 內部：頁面 block 解析
    # ─────────────────────────────────────────────────────────────
    def _extract_page_blocks(self, page: fitz.Page, page_idx: int) -> list[PdfBlock]:
        """抽單頁的 text blocks。處理雙欄版面 + 段落清理 + 表格偵測。"""
        # 1. 先偵測表格（PyMuPDF find_tables），取得 bbox 與表格 block
        table_bboxes, table_blocks = self._extract_tables(page, page_idx)

        # blocks: (x0, y0, x1, y1, text, block_no, block_type)
        # block_type=0 是文字，1 是圖片；舊版可能只有 5 個欄位
        raw_blocks = page.get_text("blocks")
        text_blocks = []
        for b in raw_blocks:
            if not isinstance(b, tuple) or len(b) < 5:
                continue
            # 若有 block_type 欄位（index 6），只取文字（type=0）
            if len(b) >= 7 and b[6] != 0:
                continue
            text_blocks.append(b)

        page_width = page.rect.width

        # 判斷是否雙欄：看 x_center 分布
        is_dual_col = self._detect_dual_column(text_blocks, page_width)

        result: list[PdfBlock] = []
        for b in text_blocks:
            x0, y0, x1, y1, text = b[0], b[1], b[2], b[3], b[4]
            # 落在表格範圍內的 text block 跳過（避免與表格重複），但保留 caption
            if self._inside_any_table((x0, y0, x1, y1), table_bboxes):
                continue
            text = self._clean_block_text(text)
            if not text:
                continue
            if PAGE_NUM_RE.match(text):
                continue

            column = 0
            if is_dual_col:
                x_center = (x0 + x1) / 2
                column = 0 if x_center < page_width / 2 else 1

            block_type = self._classify_block(text, x1 - x0, page_width)

            result.append(PdfBlock(
                page_idx=page_idx,
                x0=x0, y0=y0, x1=x1, y1=y1,
                text=text,
                column=column,
                block_type=block_type,
            ))

        # 加入表格 block，一起排序
        result.extend(table_blocks)

        # 雙欄排序：左欄全部 → 右欄全部
        # 單欄排序：純 y0
        if is_dual_col:
            result.sort(key=lambda b: (b.column, b.y0))
        else:
            result.sort(key=lambda b: b.y0)

        return result

    @staticmethod
    def _extract_tables(page: fitz.Page, page_idx: int):
        """用 PyMuPDF find_tables 偵測表格。回傳 (bbox 列表, table PdfBlock 列表)。

        兩段式 smart 策略：
        1. 先用 'lines'（靠框線）→ 零誤判，但無框線表格抓不到
        2. 'lines' 抓到 0 個時，fall back 'text'（靠文字對齊）+ 嚴格啟發式過濾，
           排除「整頁正文被誤判成表格」的假表格
        """
        page_height = page.rect.height

        def collect(strategy: str, strict: bool):
            bboxes, blocks = [], []
            try:
                tabs = page.find_tables(strategy=strategy)
            except Exception:
                return bboxes, blocks
            for t in getattr(tabs, "tables", []):
                try:
                    rows = t.extract()
                except Exception:
                    continue
                if not rows:
                    continue
                rc, cc = len(rows), max((len(r) for r in rows), default=0)
                if rc < 2 or cc < 2:
                    continue
                non_empty = sum(1 for r in rows for c in r if c and str(c).strip())
                if non_empty < 2:
                    continue
                bbox = tuple(t.bbox)
                if strict:
                    # 嚴格啟發式：排除把正文誤判成表格的情況
                    if rc > 40 or cc > 12:
                        continue  # 列/欄過多 → 多半是正文
                    if (bbox[3] - bbox[1]) > page_height * 0.7:
                        continue  # 高度超過頁面 70% → 多半是整頁正文
                    cells = [str(c) for r in rows for c in r if c and str(c).strip()]
                    avg_len = sum(len(c) for c in cells) / max(len(cells), 1)
                    if avg_len > 40:
                        continue  # cell 平均過長 → 多半是長句正文非表格
                    fill = non_empty / max(rc * cc, 1)
                    if fill < 0.35:
                        continue  # 填充率過低 → 多半是稀疏文字被誤判
                clean_rows = [
                    [PdfLoader._clean_block_text(str(c)) if c is not None else "" for c in r]
                    for r in rows
                ]
                bboxes.append(bbox)
                blocks.append(PdfBlock(
                    page_idx=page_idx,
                    x0=bbox[0], y0=bbox[1], x1=bbox[2], y1=bbox[3],
                    text="[TABLE]", block_type="table", table_rows=clean_rows,
                ))
            return bboxes, blocks

        # 只用 'lines'（靠框線，零誤判）+ strict 過濾擋頁碼/正文假表格。
        # 不用 'text' 策略：對無框線學術論文誤判率過高（會把正文或頁碼當表格）。
        # 代價：無框線表格抓不到 → fall back 純文字翻譯（PyMuPDF 原生限制）。
        bboxes, blocks = collect("lines", strict=True)
        return bboxes, blocks

    @staticmethod
    def _inside_any_table(rect, table_bboxes) -> bool:
        """text block 的中心點是否落在任一表格 bbox 內。"""
        x0, y0, x1, y1 = rect
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        for tx0, ty0, tx1, ty1 in table_bboxes:
            if tx0 <= cx <= tx1 and ty0 <= cy <= ty1:
                return True
        return False

    @staticmethod
    def _detect_dual_column(blocks: list, page_width: float) -> bool:
        """偵測雙欄：若 ≥ 60% blocks 寬度 < 頁面 55%，且 x_center 分布兩團 → 雙欄"""
        if len(blocks) < 6:
            return False
        narrow_count = 0
        left_count = 0
        right_count = 0
        for b in blocks:
            if not (isinstance(b, tuple) and len(b) >= 5):
                continue
            x0, y0, x1, y1 = b[0], b[1], b[2], b[3]
            width = x1 - x0
            if width < page_width * 0.55:
                narrow_count += 1
            x_center = (x0 + x1) / 2
            if x_center < page_width * 0.45:
                left_count += 1
            elif x_center > page_width * 0.55:
                right_count += 1

        if narrow_count < len(blocks) * 0.6:
            return False
        # 兩欄都要有東西
        return left_count >= 2 and right_count >= 2

    @staticmethod
    def _clean_block_text(raw: str) -> str:
        """清理 block 文字：軟換行併行、刪多餘空白、去 ligature。"""
        if not raw:
            return ""
        text = raw.replace("­", "")        # soft hyphen
        text = text.replace("ﬀ", "ff").replace("ﬁ", "fi") \
                   .replace("ﬂ", "fl").replace("ﬃ", "ffi").replace("ﬄ", "ffl")
        # 處理斷行：行末是字母且下行起首是小寫 → 視為同句軟換行
        lines = [ln.strip() for ln in text.split("\n")]
        merged_lines: list[str] = []
        for ln in lines:
            if not ln:
                continue
            if merged_lines and merged_lines[-1] and merged_lines[-1][-1].isalpha() \
                    and ln and ln[0].islower():
                # 軟換行 → 接續
                if merged_lines[-1].endswith("-"):
                    merged_lines[-1] = merged_lines[-1][:-1] + ln
                else:
                    merged_lines[-1] = merged_lines[-1] + " " + ln
            else:
                merged_lines.append(ln)
        text = " ".join(merged_lines)
        text = re.sub(r"\s+", " ", text).strip()
        return text

    # 常見學術論文 section 標題（不分大小寫）
    _COMMON_SECTION_HEADINGS = {
        "abstract", "introduction", "background", "related work", "methods",
        "methodology", "materials and methods", "experimental setup",
        "results", "results and discussion", "discussion", "conclusion",
        "conclusions", "summary", "acknowledgments", "acknowledgements",
        "references", "bibliography", "appendix", "supplementary material",
        "data availability statement", "conflicts of interest", "funding",
        "author contributions", "keywords",
    }

    @staticmethod
    def _classify_block(text: str, width: float, page_width: float) -> str:
        """簡單分類：heading / caption / text"""
        t = text.strip()
        # caption: 以 "Figure"/"Fig."/"Table" 開頭
        if re.match(r"^(figure|fig\.?|table|圖|表)\s*\d+", t, re.IGNORECASE):
            return "caption"
        # heading: 短（< 80 chars）+ 無句號結尾
        if len(t) < 80 and not t.endswith((".", "。", "?", "!", "？", "！")):
            t_low = t.lower().rstrip(":：")
            # (a) 常見 section 標題
            if t_low in PdfLoader._COMMON_SECTION_HEADINGS:
                return "heading"
            # (b) 全大寫
            if t.isupper() and any(c.isalpha() for c in t):
                return "heading"
            # (c) 數字標號開頭 (1. / 1.1 / 2.3.1)
            if re.match(r"^\d+(\.\d+)*\s+\S", t):
                return "heading"
        return "text"

    # ─────────────────────────────────────────────────────────────
    # 內部：頁首頁尾過濾 + 參考文獻切斷
    # ─────────────────────────────────────────────────────────────
    @staticmethod
    def _normalize_for_header_compare(text: str) -> str:
        """數字 → #，方便比對 running header 如 'X 2 of 12' / 'X 3 of 12'。"""
        return re.sub(r"\d+", "#", text[:120])

    @staticmethod
    def _filter_repeating_headers_footers(blocks: list[PdfBlock]) -> list[PdfBlock]:
        """文字內容相同（數字 normalize 後）且出現在 ≥ 50% 頁面 → 視為頁首頁尾，移除。"""
        from collections import defaultdict
        per_page_first: dict[int, str] = {}
        per_page_last: dict[int, str] = {}
        page_blocks_map: dict[int, list[PdfBlock]] = defaultdict(list)
        for b in blocks:
            page_blocks_map[b.page_idx].append(b)
        for pg, lst in page_blocks_map.items():
            lst.sort(key=lambda x: x.y0)
            if lst:
                per_page_first[pg] = PdfLoader._normalize_for_header_compare(lst[0].text)
                per_page_last[pg] = PdfLoader._normalize_for_header_compare(lst[-1].text)

        total_pages = len(page_blocks_map)
        if total_pages < 3:
            return blocks  # 頁數太少，無法可靠統計

        first_counter = Counter(per_page_first.values())
        last_counter = Counter(per_page_last.values())
        # 門檻放寬到 40% 頁面（running header 偶有頁面被圖表佔據而缺漏）
        threshold = max(2, int(total_pages * 0.4))
        repeating_first = {t for t, c in first_counter.items() if c >= threshold and len(t) < 150}
        repeating_last = {t for t, c in last_counter.items() if c >= threshold and len(t) < 150}

        if not repeating_first and not repeating_last:
            return blocks

        result = []
        for pg, lst in page_blocks_map.items():
            for i, b in enumerate(lst):
                snippet = PdfLoader._normalize_for_header_compare(b.text)
                if i == 0 and snippet in repeating_first:
                    continue
                if i == len(lst) - 1 and snippet in repeating_last:
                    continue
                result.append(b)
        result.sort(key=lambda b: (b.page_idx, b.column, b.y0))
        return result

    @staticmethod
    def _cut_at_references(blocks: list[PdfBlock]) -> list[PdfBlock]:
        """偵測 References / Bibliography 標題後切斷，後面 blocks 全部丟掉。"""
        cut_at = None
        for i, b in enumerate(blocks):
            if REFERENCE_HEADINGS.match(b.text.strip()):
                cut_at = i
                break
        if cut_at is None:
            return blocks
        # 標記被切掉的 blocks 為 reference，但回傳時排除（保留 metadata 在 writer 用）
        kept = blocks[:cut_at]
        # 把 cut_at 那個 heading block 自己標 reference type 留作標示
        ref_marker = blocks[cut_at]
        ref_marker.block_type = "reference_marker"
        kept.append(ref_marker)
        return kept
