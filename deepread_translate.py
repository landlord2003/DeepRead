"""DeepRead 整书翻译模块 — 本地 Ollama 驱动，输出中文 EPUB + 双语对照 MD + 左右对照 HTML。

设计要点：
- 复用 deepread.chat()（自带 ctx 防截断、think 控制、超时重试、代理绕开）
- 复用 deepread.read_epub() / read_any() 读取源书
- 按 EPUB spine 逐章翻译，保留章节骨架；按段落边界切块，绝不在单词中间断
- 拆字脏数据清洗（z-library EPUB 常见 "Do y o u" → "Do you"）
- 术语表强约束，全书统一译法
- 逐块落盘缓存，中断可续跑（data/translate_cache/）
- 输出标准库手写的合规 EPUB（不依赖 ebooklib）+ 双语 MD
"""
from __future__ import annotations

import os
import re
import json
import time
import html
import hashlib
import zipfile
import argparse
import posixpath
from pathlib import Path

import deepread

ROOT = Path(__file__).resolve().parent
CACHE = ROOT / "data" / "translate_cache"
OUT_ROOT = ROOT / "reports"

TRANSLATE_MODEL = os.environ.get("DEEPREAD_TRANSLATE_MODEL", "qwen3.5-heretic:9b")
CHUNK_CHARS = int(os.environ.get("DEEPREAD_TRANS_CHUNK", "900"))
CACHE.mkdir(parents=True, exist_ok=True)

# 术语表：精简版，避免嵌套命中（如 felony + grand theft → "重罪重大盗窃"）
DEFAULT_GLOSSARY = {
    "Personal Development for Smart People": "个人成长：聪明人的自我提升",
    "personal development": "个人成长",
    "grand theft": "重大盗窃罪",
    "petty theft": "轻盗窃罪",
    "no contest": "不予抗辩",
    "district attorney": "地方检察官",
    "backfire": "事与愿违",
    "frontfire": "反向奏效",
}

SYSTEM_TMPL = """You are a professional English-to-Chinese translator.
Translate the user's text into natural, fluent Simplified Chinese.
Be faithful to the original meaning and tone. Keep proper nouns consistent.
The source text may contain OCR artifacts with letters split by spaces (e.g. "Do y o u" = "Do you"); infer the correct word.
Output ONLY the translation, no explanation, no notes, no reasoning.
{glossary}"""


# ---------------------------------------------------------------- 清洗

def clean_broken_words(s: str) -> str:
    """修复 z-library EPUB 把单词拆成单字母+空格的脏数据。

    连续单字母 token 序列（>=2）合并为一个词；孤立单字母（I/a）保留。
    """
    toks = s.split()
    out, i = [], 0
    while i < len(toks):
        t = toks[i]
        if re.fullmatch(r"[A-Za-z]", t):
            j = i
            while j < len(toks) and re.fullmatch(r"[A-Za-z]", toks[j]):
                j += 1
            run = toks[i:j]
            out.append("".join(run) if len(run) >= 2 else run[0])
            i = j
        else:
            out.append(t)
            i += 1
    return " ".join(out)


def tidy(text: str) -> str:
    """通用排版清理 + 拆字修复。"""
    text = html.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = clean_broken_words(text)
    # 标点前的多余空格
    text = re.sub(r"\s+([,.;:!?])", r"\1", text)
    text = re.sub(r"\s+([\"'])", r"\1", text)
    return text.strip()


# ---------------------------------------------------------------- 读章

def read_chapters(path: str) -> list[dict]:
    """按 EPUB spine 逐章读取，返回 [{"title", "paragraphs"}].
    非 EPUB 文件按空行分段包成单章。"""
    if path.lower().endswith(".epub"):
        return _read_epub_chapters(path)
    text = deepread.read_any(path, ocr=False)
    paras = [tidy(p) for p in re.split(r"\n\s*\n", text) if len(tidy(p)) > 1]
    return [{"title": Path(path).stem, "paragraphs": paras}]

def _read_epub_chapters(path: str) -> list[dict]:
    import xml.etree.ElementTree as ET
    from urllib.parse import unquote
    chapters = []
    with zipfile.ZipFile(path) as z:
        container = z.read("META-INF/container.xml").decode("utf-8", "ignore")
        m = re.search(r'full-path="([^"]+)"', container)
        if not m:
            raise ValueError("epub 结构异常：container.xml 未指向 OPF")
        opf_path = posixpath.normpath(m.group(1))
        root = ET.fromstring(z.read(opf_path))
        base = posixpath.dirname(opf_path)
        manifest, spine = {}, []
        for el in root.iter():
            tag = el.tag.rsplit("}", 1)[-1]
            if tag == "item" and el.get("id"):
                manifest[el.get("id")] = el.get("href") or ""
            elif tag == "itemref" and el.get("idref"):
                spine.append(el.get("idref"))
        # 从 toc.ncx 抓章节标题（有则用于章节名）
        titles = {}
        for name in z.namelist():
            if name.endswith(".ncx"):
                try:
                    nroot = ET.fromstring(z.read(name))
                    for el in nroot.iter():
                        if el.tag.rsplit("}", 1)[-1] == "text" and el.text:
                            pass
                    for i, el in enumerate(
                        [e for e in nroot.iter()
                         if e.tag.rsplit("}", 1)[-1] == "navLabel"]):
                        tx = next((x.text for x in el.iter()
                                   if x.tag.rsplit("}", 1)[-1] == "text"), "")
                        if tx:
                            titles[i] = tx.strip()
                except Exception:
                    pass
                break
        idx = 0
        for idref in spine:
            href = manifest.get(idref, "")
            if not href.lower().endswith((".xhtml", ".html", ".htm")):
                continue
            name = posixpath.normpath(posixpath.join(base, unquote(href)))
            try:
                raw = z.read(name).decode("utf-8", "ignore")
            except KeyError:
                continue
            raw = re.sub(r"(?is)<(style|script)[^>]*>.*?</\1>", "", raw)
            raw = re.sub(r"(?i)<br\s*/?>", "\n", raw)
            raw = re.sub(r"(?i)</(p|div|h[1-6]|li|tr|blockquote)>", "\n", raw)
            body = html.unescape(re.sub(r"<[^>]+>", "", raw))
            paras = []
            for ln in body.splitlines():
                t = tidy(ln)
                if len(t) < 2:
                    continue
                # 目录页/纯标题页跳过
                if t.lower() in ("cover", "contents", "table of contents"):
                    continue
                # 源 EPUB 的页码/章节序号残留：纯数字或罗马数字短行
                if len(t) <= 12 and re.fullmatch(r"[\d\sIVXLCDMivxlcdm]+", t):
                    continue
                paras.append(t)
            if sum(len(p) for p in paras) < 60:
                continue
            chapters.append({
                "title": titles.get(idx) or _guess_title(paras, name),
                "paragraphs": paras,
            })
            idx += 1
    if not chapters:
        raise ValueError("EPUB 未读到正文（可能 DRM 加密或纯图片书）")
    return chapters

def _guess_title(paras: list[str], name: str) -> str:
    for p in paras[:3]:
        if 2 < len(p) < 60 and not p.endswith("."):
            return p
    return Path(name).stem


# ---------------------------------------------------------------- 分块

def chunk_paragraphs(paras: list[str], limit: int = CHUNK_CHARS) -> list[list[str]]:
    """按段落边界累积成块：块边界永远在段落之间，不在单词中间。"""
    blocks, cur, cur_len = [], [], 0
    for p in paras:
        if cur and cur_len + len(p) > limit:
            blocks.append(cur)
            cur, cur_len = [], 0
        # 单段超长：按句号切，仍不切单词
        if len(p) > limit * 2:
            sents = re.split(r"(?<=[.!?])\s+", p)
            for s in sents:
                if cur and cur_len + len(s) > limit:
                    blocks.append(cur)
                    cur, cur_len = [], 0
                cur.append(s)
                cur_len += len(s)
        else:
            cur.append(p)
            cur_len += len(p)
    if cur:
        blocks.append(cur)
    return blocks


# ---------------------------------------------------------------- 翻译

def _glossary_block(g: dict) -> str:
    if not g:
        return ""
    return "\nMANDATORY TERMINOLOGY (use exactly):\n" + "\n".join(
        f"- {k.strip()} → {v}" for k, v in g.items())


def translate_block(paras: list[str], model: str, glossary: dict,
                    progress=None) -> list[str]:
    """翻译一个段落块，返回与输入等长的译文列表（1:1 对齐）。"""
    src = "\n".join(f"[{i+1}] {p}" for i, p in enumerate(paras))
    system = SYSTEM_TMPL.format(glossary=_glossary_block(glossary))
    prompt = ("Translate each numbered paragraph below into Simplified Chinese.\n"
              "Keep the [1] [2] [3] numeric markers exactly as shown — replace "
              "n with the actual number. One translated paragraph per marker.\n\n" + src)
    out = deepread.chat(prompt, system=system, model=model,
                        think=False, temperature=0.2)
    return _split_numbered(out, len(paras), paras)


def _split_numbered(out: str, n: int, fallback: list[str]) -> list[str]:
    """解析 [1] [2] 编号输出；兼容模型把编号写成字面量 [n] 的情况。"""
    parts = []
    # 数字编号 [1][2]，或字面量 [n]（模型照抄 prompt 的占位符）
    hit_re = r"(?m)^\s*\[(?:\d+|n)\]\s*"
    hits = list(re.finditer(hit_re, out))
    if len(hits) >= max(1, n // 2):
        for i, h in enumerate(hits):
            end = hits[i + 1].start() if i + 1 < len(hits) else len(out)
            parts.append(out[h.end():end].strip())
    else:
        parts = [x.strip() for x in out.split("\n") if x.strip()]
        # 兜底：每行开头若残留 [n]/[数字]，去掉
        parts = [re.sub(r"^\s*\[(?:\d+|n)\]\s*", "", p) for p in parts]
    if len(parts) != n:
        # 对齐失败：按段数合并/切分，保证 1:1（宁可少译不可错位）
        if len(parts) > n:
            parts = parts[:n]
        while len(parts) < n:
            parts.append("")
    return parts


def _cache_key(chapter_idx: int, block_idx: int, paras: list[str],
               model: str, glossary: dict) -> str:
    raw = json.dumps([model, glossary, chapter_idx, block_idx, paras],
                     ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


# ---------------------------------------------------------------- 左右对照排版

def parse_bilingual_md(md_path: Path) -> dict:
    """把双语 MD 解析回结构化数据：章节 → 原文/译文段落对。"""
    text = md_path.read_text(encoding="utf-8")
    head = text.split("\n## ", 1)[0]
    meta = {}
    m = re.search(r"(?m)^模型：(.+?)｜术语表：(\d+)\s*条｜章节：(\d+)｜字符：(\d+)",
                  head)
    if m:
        meta = {"model": m.group(1).strip(), "glossary": int(m.group(2)),
                "chapters": int(m.group(3)), "chars": int(m.group(4))}
    title = (re.search(r"(?m)^#\s+(.+?)\s*$", head) or [None, md_path.stem])[1]
    title = re.sub(r"\s*·\s*双语对照\s*$", "", title).strip()

    chapters = []
    for cm in re.finditer(r"(?ms)^##[ \t]+(.+?)[ \t]*\n(.*?)(?=^##[ \t]|\Z)", text):
        ctitle, body = cm.group(1).strip(), cm.group(2)
        # 按标记行切分，不用跨行正则：译文为空时 DOTALL 回溯会把下一个
        # **原文** 吞进译文，造成 82 处段落对丢失与内容错位。
        lines = body.split("\n")
        src, dst = [], []
        i = 0
        while i < len(lines):
            if lines[i].strip() != "**原文**":
                i += 1
                continue
            i += 1
            a = []
            while i < len(lines) and lines[i].strip() != "**译文**":
                a.append(lines[i].strip())
                i += 1
            if i >= len(lines):
                break
            i += 1
            b = []
            while i < len(lines) and lines[i].strip() != "**原文**":
                b.append(lines[i].strip())
                i += 1
            src.append(" ".join(x for x in a if x))
            dst.append(" ".join(x for x in b if x))
        if src:
            chapters.append({"title": ctitle, "src": src, "dst": dst})
    return {"title": title, "meta": meta, "chapters": chapters}


def _chunk_spans(paras: list[str], limit: int = CHUNK_CHARS) -> list[tuple[int, int]]:
    """复现 chunk_paragraphs 的块边界，返回每块的 [start, end) 段落索引。"""
    spans, cur, cur_len, start = [], [], 0, 0
    for i, p in enumerate(paras):
        if cur and cur_len + len(p) > limit:
            spans.append((start, i))
            cur, cur_len, start = [], 0, i
        if len(p) > limit * 2:
            for s in re.split(r"(?<=[.!?])\s+", p):
                if cur and cur_len + len(s) > limit:
                    spans.append((start, i))
                    cur, cur_len, start = [], 0, i
                cur.append(s)
                cur_len += len(s)
        else:
            cur.append(p)
            cur_len += len(p)
    if cur:
        spans.append((start, len(paras)))
    return spans


def build_side_by_side_html(md_path: Path, html_path: Path,
                            book_title: str = "") -> dict:
    """生成左右分栏对照 HTML：左原文 / 右译文，按翻译块对齐。

    源 EPUB 断行严重，模型按块翻译后强行 1:1 拆分，块内逐段可能错位；
    因此默认按「翻译块」左右对照（块边界可靠），并提供逐段配对切换供校对。
    """
    data = parse_bilingual_md(md_path)
    title = book_title or data["title"]
    meta = data["meta"]
    esc = html.escape
    total_pairs = sum(len(c["src"]) for c in data["chapters"])
    total_blocks = sum(len(_chunk_spans(c["src"])) for c in data["chapters"])

    toc = "".join(
        f'<a href="#ch{i}">{esc(c["title"])}</a>'
        for i, c in enumerate(data["chapters"], 1))
    parts = []
    for i, c in enumerate(data["chapters"], 1):
        spans = _chunk_spans(c["src"])
        blocks = []
        for bi, (a, b) in enumerate(spans, 1):
            left = "".join(f'<p>{esc(x) or "&nbsp;"}</p>' for x in c["src"][a:b])
            right = "".join(f'<p>{esc(x) or "&nbsp;"}</p>' for x in c["dst"][a:b])
            seg = "".join(
                f'<div class="segrow"><div class="s">{esc(s) or "&nbsp;"}</div>'
                f'<div class="d">{esc(t) or "&nbsp;"}</div></div>'
                for s, t in zip(c["src"][a:b], c["dst"][a:b]))
            blocks.append(
                f'<section class="block" id="b{i}_{bi}">'
                f'<div class="bhead"><span>块 {bi}</span>'
                f'<span class="hint">{b-a} 段</span></div>'
                f'<div class="view block-view"><div class="grid">'
                f'<div class="col src">{left}</div>'
                f'<div class="col dst">{right}</div></div></div>'
                f'<div class="view seg-view">{seg}</div></section>')
        parts.append(
            f'<h2 id="ch{i}"><span class="chno">{i:02d}</span> {esc(c["title"])}</h2>'
            + "".join(blocks))

    doc = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(title)} · 左右对照</title>
<style>
:root{{--bg:#f7f7f5;--panel:#fff;--ink:#22201d;--muted:#77736c;
--line:#ddd9d1;--src:#fbfaf7;--dst:#f4f8f7;--accent:#2f6b60}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--ink);
font:15px/1.75 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}}
header{{position:sticky;top:0;z-index:5;background:var(--panel);
border-bottom:1px solid var(--line);padding:14px 24px 10px}}
h1{{font-size:20px;margin:0 0 6px}}
.meta{{color:var(--muted);font-size:13px}}
.bar{{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:10px}}
button{{border:1px solid var(--line);background:#fff;color:var(--ink);
border-radius:6px;padding:5px 12px;cursor:pointer;font-size:13px}}
button.on{{background:var(--accent);color:#fff;border-color:var(--accent)}}
details{{margin-top:8px;font-size:13px;color:var(--muted)}}
details summary{{cursor:pointer}}
nav{{display:flex;flex-wrap:wrap;gap:8px;padding:6px 0}}
nav a{{color:var(--accent);text-decoration:none;font-size:12px;
border:1px solid var(--line);border-radius:20px;padding:2px 9px}}
main{{max-width:1500px;margin:0 auto;padding:20px 24px 80px}}
h2{{font-size:19px;margin:34px 0 14px;padding-bottom:8px;
border-bottom:2px solid var(--accent)}}
.chno{{color:var(--muted);font-size:13px;margin-right:6px}}
.block{{background:var(--panel);border:1px solid var(--line);
border-radius:8px;margin:0 0 12px;overflow:hidden}}
.bhead{{display:flex;justify-content:space-between;padding:5px 12px;
background:#efede8;color:var(--muted);font-size:12px;border-bottom:1px solid var(--line)}}
.grid{{display:grid;grid-template-columns:1fr 1fr}}
.col{{padding:12px 16px;min-width:0}}
.src{{background:var(--src);border-right:1px solid var(--line)}}
.dst{{background:var(--dst)}}
.col p{{margin:0 0 10px;overflow-wrap:anywhere}}
.src p{{color:#3a3833}}.dst p{{color:#183b36}}
/* 逐段配对模式：左右按段号逐行对齐 */
.seg-view{{display:none}}
.segrow{{display:grid;grid-template-columns:1fr 1fr;
border-bottom:1px dashed var(--line)}}
.segrow>div{{padding:9px 16px;overflow-wrap:anywhere;min-width:0}}
.segrow .s{{background:var(--src);border-right:1px solid var(--line);color:#3a3833}}
.segrow .d{{background:var(--dst);color:#183b36}}
body.segmode .block-view{{display:none}}
body.segmode .seg-view{{display:block}}
@media(max-width:800px){{.grid{{grid-template-columns:1fr}}
.src{{border-right:0;border-bottom:1px solid var(--line)}}
.segrow{{grid-template-columns:1fr}}
.segrow .s{{border-right:0;border-bottom:1px solid var(--line)}}}}
@media print{{header{{position:static}}button,nav,details{{display:none}}
body{{background:#fff}}.block{{break-inside:avoid;box-shadow:none}}
.src,.dst,.segrow .s,.segrow .d{{background:#fff}}}}
</style></head><body>
<header>
<h1>{esc(title)} · 左右对照</h1>
<div class="meta">原文 {meta.get('chars','—')} 字 · {len(data['chapters'])} 章 ·
{total_pairs} 段对 · {total_blocks} 块 · 模型 {esc(meta.get('model','—'))}</div>
<div class="bar">
<button id="seg" onclick="toggleSeg()">逐段配对</button>
<button id="print" onclick="window.print()">打印 / 存 PDF</button>
<span class="meta">默认按翻译块对照（块边界可靠）；源书断行严重，块内逐段可能错位——「逐段配对」用于定位错位，不代表语义对应</span>
</div>
<details><summary>目录（{len(data['chapters'])} 章）</summary><nav>{toc}</nav></details>
</header>
<main>{''.join(parts)}</main>
<script>
function toggleSeg(){{
  const b=document.body, btn=document.getElementById('seg');
  b.classList.toggle('segmode');
  const on=b.classList.contains('segmode');
  btn.classList.toggle('on',on);
  btn.textContent=on?'块级对照':'逐段配对';
}}
</script></body></html>"""
    html_path.write_text(doc, encoding="utf-8")
    return {"html": str(html_path), "chapters": len(data["chapters"]),
            "pairs": total_pairs, "blocks": total_blocks}


def build_epub(md_path: Path, epub_path: Path, book_title: str,
               lang: str = "zh") -> None:
    """用标准库 zipfile 写合规 EPUB 3（章节来自双语 MD 的 ## 标题）。"""
    text = md_path.read_text(encoding="utf-8")
    chapters = []
    for m in re.finditer(r"(?m)^##\s+(.+?)\s*$", text):
        title = m.group(1).strip()
        start = m.end()
        nxt = re.search(r"(?m)^##\s+", text[start:])
        end = start + nxt.start() if nxt else len(text)
        body = text[start:end].strip()
        # 每个 **译文** 标记后跟一段译文，直到下一个 **原文** 标记为止
        paras = [p.strip() for p in re.findall(
            r"(?ms)\*\*译文\*\*\s*\n+(.*?)(?=\n+\*\*原文\*\*|\Z)", body)
                 if p.strip()]
        paras = [re.sub(r"^\s*\[n?\d*\]\s*", "", p) for p in paras]
        chapters.append((title, paras))

    def esc(s: str) -> str:
        return html.escape(s, quote=False)

    uid = hashlib.md5((book_title + str(time.time())).encode()).hexdigest()
    files = {}
    files["mimetype"] = "application/epub+zip"
    files["META-INF/container.xml"] = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        '<rootfiles><rootfile full-path="OEBPS/content.opf" '
        'media-type="application/oebps-package+xml"/></rootfiles></container>')

    manifest_items = []
    spine_items = []
    for i, (title, paras) in enumerate(chapters, 1):
        name = f"chap{i:03d}.xhtml"
        xhtml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="zh">'
            '<head><meta charset="utf-8"/><title>' + esc(title) + '</title></head>'
            '<body><h2>' + esc(title) + '</h2>'
            + "".join(f"<p>{esc(p)}</p>" for p in paras)
            + "</body></html>")
        files["OEBPS/" + name] = xhtml
        manifest_items.append(
            f'<item id="c{i}" href="{name}" media-type="application/xhtml+xml"/>')
        spine_items.append(f'<itemref idref="c{i}"/>')

    files["OEBPS/content.opf"] = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" '
        'unique-identifier="uid">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f'<dc:identifier id="uid">urn:uuid:{uid}</dc:identifier>'
        f'<dc:title>{esc(book_title)}</dc:title>'
        f'<dc:language>{lang}</dc:language>'
        '<meta property="dcterms:modified">'
        + time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) + '</meta>'
        '</metadata>'
        '<manifest>' + "".join(manifest_items)
        + '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" '
        'properties="nav"/></manifest>'
        '<spine>' + '<itemref idref="nav"/>' + "".join(spine_items)
        + '</spine></package>')

    nav_items = "".join(
        f'<li><a href="chap{i:03d}.xhtml">{esc(t)}</a></li>'
        for i, (t, _) in enumerate(chapters, 1))
    files["OEBPS/nav.xhtml"] = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="zh">'
        '<head><meta charset="utf-8"/><title>目录</title></head><body>'
        '<nav epub:type="toc" xmlns:epub="http://www.idpf.org/2007/ops">'
        f'<h1>{esc(book_title)}</h1><ol>{nav_items}</ol></nav></body></html>')

    with zipfile.ZipFile(epub_path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("mimetype", files.pop("mimetype"), compress_type=zipfile.ZIP_STORED)
        for name, content in files.items():
            z.writestr(name, content)


# ---------------------------------------------------------------- 主流程

def translate_book(path: str, title: str = "", model: str = TRANSLATE_MODEL,
                   glossary: dict | None = None, progress=None,
                   out_dir: str | None = None,
                   rebuild_only: bool = False) -> dict:
    """整书翻译主入口。返回产物路径 dict。
    rebuild_only=True：只用缓存重建产物（清洗历史 [n] 前缀），不调用模型。"""
    progress = progress or (lambda *a: None)
    glossary = DEFAULT_GLOSSARY if glossary is None else glossary
    title = title or Path(path).stem
    chapters = read_chapters(path)
    total_chars = sum(len(p) for c in chapters for p in c["paragraphs"])
    total_blocks = sum(len(chunk_paragraphs(c["paragraphs"])) for c in chapters)
    print(f"[translate] {title} | {len(chapters)} 章 / {total_chars} 字符 / "
          f"{total_blocks} 块 | 模型 {model}", flush=True)

    stamp = time.strftime("%Y%m%d_%H%M%S")
    out = Path(out_dir) if out_dir else OUT_ROOT / f"translate_{stamp}_{_safe(title)}"
    out.mkdir(parents=True, exist_ok=True)
    md_path = out / "双语对照.md"
    epub_path = out / f"{_safe(title)}_中文.epub"
    html_path = out / "对照排版.html"

    lines = [f"# {title} · 双语对照", "",
             "> 左右对照排版：[对照排版.html](./对照排版.html)", "",
             f"模型：{model}｜术语表：{len(glossary)} 条｜"
             f"章节：{len(chapters)}｜字符：{total_chars}", ""]
    if glossary:
        lines += ["术语表：" + "；".join(f"{k.strip()}→{v}" for k, v in glossary.items()), ""]

    done_blocks = 0
    t0 = time.time()
    for ci, ch in enumerate(chapters):
        lines += [f"## {ch['title']}", ""]
        blocks = chunk_paragraphs(ch["paragraphs"])
        for bi, paras in enumerate(blocks):
            key = _cache_key(ci, bi, paras, model, glossary)
            cf = CACHE / f"{key}.json"
            if cf.exists():
                translated = json.loads(cf.read_text(encoding="utf-8"))
                # 清洗历史缓存里模型照抄 prompt 占位符留下的 [n]/[数字] 前缀
                cleaned = [re.sub(r"^\s*(?:译文\s*[:：]\s*)?\[n?\d*\]\s*", "", x)
                           for x in translated]
                if cleaned != translated:
                    translated = cleaned
                    cf.write_text(json.dumps(translated, ensure_ascii=False),
                                  encoding="utf-8")
            elif rebuild_only:
                raise RuntimeError(f"rebuild 模式缺缓存：第 {ci} 章第 {bi} 块")
            else:
                translated = translate_block(paras, model, glossary, progress)
                cf.write_text(json.dumps(translated, ensure_ascii=False),
                              encoding="utf-8")
            for src, dst in zip(paras, translated):
                lines += [f"**原文**\n", src, "", f"**译文**\n", dst, ""]
            done_blocks += 1
            progress("translate", done_blocks, total_blocks)
            if done_blocks % 5 == 0 or done_blocks == total_blocks:
                el = time.time() - t0
                print(f"[translate] {done_blocks}/{total_blocks} 块 · {el:.0f}s "
                      f"· 已缓存 {len(list(CACHE.glob('*.json')))}", flush=True)

    md_path.write_text("\n".join(lines), encoding="utf-8")
    build_epub(md_path, epub_path, title)
    build_side_by_side_html(md_path, html_path, title)
    print(f"[translate] DONE -> {md_path} / {epub_path} / {html_path} "
          f"({time.time()-t0:.0f}s)", flush=True)
    return {"md": str(md_path), "epub": str(epub_path),
            "html": str(html_path),
            "chapters": len(chapters), "blocks": total_blocks,
            "chars": total_chars, "seconds": round(time.time() - t0)}


def rebuild_from_cache(path: str, title: str = "", model: str = TRANSLATE_MODEL,
                       glossary: dict | None = None,
                       out_dir: str | None = None) -> dict:
    """从缓存重建产物（清洗 [n] 前缀），不调用模型。"""
    return translate_book(path, title, model, glossary,
                          out_dir=out_dir, rebuild_only=True)


def _safe(s: str) -> str:
    return re.sub(r'[\\/:*?"<>|]', "_", s)[:40]


def main():
    ap = argparse.ArgumentParser(description="DeepRead 整书翻译")
    ap.add_argument("input", help="EPUB / TXT / MD 文件路径")
    ap.add_argument("--title", default="")
    ap.add_argument("--model", default=TRANSLATE_MODEL)
    ap.add_argument("--out", default=None, help="输出目录")
    ap.add_argument("--glossary", default=None,
                    help="术语表 JSON 文件（{英文: 中文}）")
    ap.add_argument("--rebuild", default=None,
                    help="从缓存重建产物到指定目录（不重新翻译）")
    a = ap.parse_args()
    glossary = None
    if a.glossary:
        glossary = json.loads(Path(a.glossary).read_text(encoding="utf-8"))
    if a.rebuild:
        r = rebuild_from_cache(a.input, a.title, a.model, glossary,
                               out_dir=a.rebuild)
        print(json.dumps(r, ensure_ascii=False, indent=1))
        return
    r = translate_book(a.input, a.title, a.model, glossary,
                       out_dir=a.out,
                       progress=lambda s, d, t: print(f"[{s}] {d}/{t}", flush=True))
    print(json.dumps(r, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
