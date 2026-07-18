"""bilingual-book-translator 主入口

CLI 範例：
    python translate.py --book ~/Documents/books/foo.epub --model sonnet --glossary glossary/finance.yaml
    python translate.py --book foo.epub --dry-run
    python translate.py --book paper.pdf            # PDF → 雙語 Markdown (.md)
    python translate.py --book paper.pdf --mode journal  # 明確指定 journal mode
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

# Windows PowerShell 預設 cp950 印不出 ✓ / 中文 → 強制 UTF-8
if sys.stdout.encoding and sys.stdout.encoding.lower() not in ("utf-8", "utf8"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

SKILL_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SKILL_DIR / "scripts"))

from loader import EpubLoader
from pdf_loader import PdfLoader
from chunker import Chunker
from translator import ClaudeTranslator, MODEL_MAP, AUPRefuseError
from glossary import Glossary
from state import State


SUPPORTED_EXTS = {".epub", ".pdf"}
# 副檔名 → (loader class, 預設輸出副檔名, 預設 translator mode)
# PDF 預設輸出 .docx（雙語 Word，表格可畫、好閱讀）；可用 --output-format md 改回 Markdown
FORMAT_MAP = {
    ".epub": (EpubLoader, ".epub", "book"),
    ".pdf":  (PdfLoader,  ".docx", "journal"),
}


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="EPUB/PDF 英→雙語翻譯（走 claude -p 訂閱額度）")
    p.add_argument("--book", required=True, help="epub 或 pdf 路徑")
    p.add_argument("--lang", default="Traditional Chinese")
    p.add_argument("--model", default="opus", choices=list(MODEL_MAP.keys()))
    p.add_argument("--out", default=None,
                   help="輸出路徑。預設 epub→{book}_bilingual.epub / pdf→{book}_bilingual.md")
    p.add_argument("--mode", default=None, choices=["book", "journal"],
                   help="翻譯風格。預設 epub=book（敘事流暢）/ pdf=journal（學術精確 + 公式保留）")
    p.add_argument("--output-format", default=None, choices=["docx", "md"],
                   help="PDF 輸出格式。預設 docx（雙語 Word，表格可畫、好閱讀）；可選 md（雙語 Markdown）")
    p.add_argument("--glossary", default=None, help="yaml glossary 路徑")
    p.add_argument("--chunk-tokens", type=int, default=1500)
    p.add_argument("--context-paragraphs", type=int, default=5)
    p.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--max-chunks", type=int, default=0, help="只跑前 N chunks（smoke test 用，0=全跑）")
    p.add_argument("--force", action="store_true",
                   help="忽略已翻檢測，強制重跑（預設遇到已存在 _bilingual.* 直接 skip 省 token）")
    return p.parse_args()


def find_existing_translations(book_path: Path, out_path: Path, out_ext: str) -> list[Path]:
    """掃常見位置看 {stem}_bilingual{out_ext} 是否已存在（省 token 已翻檢測）。

    out_ext 例如 ".epub" 或 ".md"。

    搜尋順序：
    1. out_path 本身（同源資料夾）
    2. book_path 同目錄
    3. env var `BILINGUAL_BOOKS_DIR` 指定的目錄（多個用 os.pathsep 分隔）
    4. SKILL/runs/{stem}/temp_bilingual{out_ext}（半翻過的）
    """
    import os
    stem = book_path.stem
    target_name = f"{stem}_bilingual{out_ext}"
    candidates = []

    if out_path.exists():
        candidates.append(out_path)

    same_dir = book_path.parent / target_name
    if same_dir.exists() and same_dir != out_path:
        candidates.append(same_dir)

    home = Path.home()
    env_dirs = os.environ.get("BILINGUAL_BOOKS_DIR", "")
    search_roots = [Path(p).expanduser() for p in env_dirs.split(os.pathsep) if p.strip()]
    if not search_roots:
        search_roots = [home / "Downloads/books"]

    for root in search_roots:
        if not root.exists():
            continue
        for level1 in root.iterdir():
            if not level1.is_dir():
                continue
            for level2 in [level1] + [d for d in level1.iterdir() if d.is_dir()]:
                cand = level2 / target_name
                if cand.exists() and cand not in candidates:
                    candidates.append(cand)

    temp = SKILL_DIR / "runs" / stem / f"temp_bilingual{out_ext}"
    if temp.exists():
        candidates.append(temp)

    return candidates


def estimate_messages(n_chunks: int) -> tuple[int, int]:
    """估算 claude -p message 數 (low, high) — 不含 retry。"""
    return n_chunks, int(n_chunks * 1.1)


def warn_opus_quota(n_chunks: int) -> str | None:
    if n_chunks > 80:
        return (
            f"⚠️ Opus 模式 + {n_chunks} chunks，可能撞 5h 額度上限。\n"
            "   建議：(a) 分 session 跑（resume 會接）/ (b) 改 --model sonnet"
        )
    return None


def main() -> int:
    args = parse_args()
    book_path = Path(args.book).expanduser().resolve()
    if not book_path.exists():
        print(f"ERROR: book not found: {book_path}", file=sys.stderr)
        return 2
    ext = book_path.suffix.lower()
    if ext not in SUPPORTED_EXTS:
        print(f"ERROR: 不支援 {ext}，目前支援 {sorted(SUPPORTED_EXTS)}", file=sys.stderr)
        return 2

    LoaderClass, out_ext, default_mode = FORMAT_MAP[ext]
    mode = args.mode or default_mode

    # PDF 輸出格式（docx 預設 / md 可選）→ 決定 out_ext
    output_format = None
    if ext == ".pdf":
        output_format = args.output_format or "docx"
        out_ext = ".docx" if output_format == "docx" else ".md"

    out_path = Path(args.out) if args.out else book_path.with_name(f"{book_path.stem}_bilingual{out_ext}")
    run_dir = SKILL_DIR / "runs" / book_path.stem
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "log").mkdir(exist_ok=True)
    temp_name = f"temp_bilingual{out_ext}"

    # 已翻檢測 — 省 token 鐵律：除非 --force，遇到已存在 _bilingual.* 直接 skip
    if not args.force:
        from datetime import datetime
        existing = find_existing_translations(book_path, out_path, out_ext)
        final = [p for p in existing if p.name != temp_name]
        if final:
            print(f"\n[已翻過] {book_path.name} 之前已翻譯，發現 {len(final)} 個 _bilingual{out_ext}：")
            for p in final:
                sz_mb = p.stat().st_size / 1024 / 1024
                mt = datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
                print(f"    {p}  ({sz_mb:.1f} MB, {mt})")
            print(f"[skip] 不重跑省 token。如要強制重翻：加 --force")
            return 0
        temp_only = [p for p in existing if p.name == temp_name]
        if temp_only:
            print(f"[half-translated] 偵測到 {temp_only[0]} — resume 會接續未完成的 chunks")

    fmt_note = f", output={output_format}" if output_format else ""
    print(f"[load] {book_path.name}  (format={ext}, mode={mode}{fmt_note})")
    loader = LoaderClass(book_path, output_format=output_format) if ext == ".pdf" else LoaderClass(book_path)
    paragraphs = loader.extract_paragraphs()
    unit_label = "pages" if ext == ".pdf" else "chapters"
    print(f"[load] {len(paragraphs)} translatable paragraphs across {loader.n_chapters} {unit_label}")

    chunker = Chunker(max_tokens=args.chunk_tokens)
    chunks = chunker.build(paragraphs)
    n_chunks = len(chunks)
    n_tokens = sum(c.token_count for c in chunks)
    print(f"[chunk] {n_chunks} chunks / {n_tokens} tokens (avg {n_tokens // max(n_chunks,1)})")

    msg_low, msg_high = estimate_messages(n_chunks)
    eta_low = n_chunks * 6
    eta_high = n_chunks * 18
    print(f"[estimate] model={args.model} | messages: {msg_low}-{msg_high} | ETA: {eta_low//60}-{eta_high//60} min")

    if args.model == "opus":
        warning = warn_opus_quota(n_chunks)
        if warning:
            print(warning)

    if args.dry_run:
        print("[dry-run] done. 不打 claude。")
        return 0

    glossary = Glossary(Path(args.glossary)) if args.glossary else Glossary(None)
    state = State(run_dir, resume=args.resume)
    translator = ClaudeTranslator(
        model_alias=args.model,
        target_lang=args.lang,
        context_paragraphs=args.context_paragraphs,
        log_dir=run_dir / "log",
        mode=mode,
    )

    completed = state.completed_indices()
    if completed:
        print(f"[resume] 跳過已完成 {len(completed)} chunks，從 chunk {max(completed)+1} 起")

    t_start = time.time()
    for i, chunk in enumerate(chunks):
        if args.max_chunks and i >= args.max_chunks:
            print(f"[smoke] 已跑滿 --max-chunks {args.max_chunks}，提早停。")
            break
        if i in completed:
            translator.push_context(chunk.text, state.get_translation(i))
            continue

        elapsed = time.time() - t_start
        done = i - len(completed)
        rate = done / max(elapsed, 1e-6)
        eta_s = (n_chunks - i) / max(rate, 1e-6) if rate > 0 else 0
        print(f"[{i+1}/{n_chunks}] {chunk.token_count}t...", end="", flush=True)

        glossary_subset = glossary.lookup_in_text(chunk.text)
        try:
            zh = translator.translate(chunk, glossary_subset, idx=i)
        except AUPRefuseError as e:
            # AUP refuse — 該 chunk 跳過，epub 內保留原文 + 中文標註
            zh = f"[未翻譯-Claude 政策拒答，保留原文 / Section not translated due to AUP refuse]\n\n{chunk.text}"
            state.save_chunk(chunk, zh)
            print(f" ⚠️ AUP refuse, skipped (原文保留)")
            import json
            skip_log = run_dir / "AUP_SKIPPED.json"
            existing = json.loads(skip_log.read_text(encoding='utf-8')) if skip_log.exists() else []
            existing.append({"idx": i, "error": str(e)[:300]})
            skip_log.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding='utf-8')
            continue
        state.save_chunk(chunk, zh)
        print(f" ✓ ({translator.last_elapsed_s:.1f}s) ETA: {int(eta_s//60)}m")

        if (i + 1) % 20 == 0:
            loader.write_temp_bilingual(state.all_translations(), run_dir / temp_name)
            print(f"[checkpoint] {temp_name} 寫出")

    loader.write_final_bilingual(state.all_translations(), out_path)
    elapsed = int(time.time() - t_start)
    print(f"\n[done] {out_path}  ({elapsed//60}m{elapsed%60}s, {translator.n_retries} retries)")
    print(f"[log]  {run_dir / 'log'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
