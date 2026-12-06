"""DeepRead PDF 难档翻译：保留图片与版式，图内文字 OCR 后按坐标重绘。

与 deepread_translate.py（EPUB 纯文本重排）不同，本模块面向 PDF 排版保真：
1. 用 pdfium 文本层逐行取 bbox，按段落聚块；
2. 用 tesseract OCR 整页，剔除与文本层重叠的词，剩下的就是「图内文字」；
3. 块级批量翻译（复用 deepread.chat + 术语表 + 断点缓存）；
4. 在原页渲染图上擦掉英文、按相同 bbox 写中文，图片/徽标/照片原样保留；
5. 输出中文 PDF（逐页图像）+ 双语对照 MD。

CLI:
    venv/Scripts/python.exe deepread_translate_pdf.py 书.pdf --title 书名
    venv/Scripts/python.exe deepread_translate_pdf.py 书.pdf --pages 1-5   # 先试几页
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path

import deepread
import pypdfium2 as pdfium
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent
CACHE = ROOT / "data" / "translate_pdf_cache"
OUT_ROOT = ROOT / "reports"
CACHE.mkdir(parents=True, exist_ok=True)

MODEL = os.environ.get("DEEPREAD_TRANSLATE_MODEL", "qwen2.5:7b")
TESSERACT = os.environ.get("DEEPREAD_TESSERACT",
                           r"C:\Users\Lenovo\bin\tesseract\tesseract.EXE")
FONT_PATH = os.environ.get("DEEPREAD_CN_FONT", r"C:\Windows\Fonts\msyh.ttc")
CHUNK_CHARS = int(os.environ.get("DEEPREAD_PDF_TRANS_CHUNK", "1400"))
SCALE = float(os.environ.get("DEEPREAD_PDF_SCALE", "2.0"))
MIN_OCR_CONF = 55

GLOSSARY = {
    "Advanced Air Mobility": "先进空中交通",
    "AAM": "AAM（先进空中交通）",
    "eVTOL": "电动垂直起降飞行器（eVTOL）",
    "Powered-Lift": "动力升力",
    "vertiport": "垂直起降场",
    "airspace": "空域",
    "FAA": "美国联邦航空管理局（FAA）",
    "DOT": "美国交通部（DOT）",
    "NASA": "美国国家航空航天局（NASA）",
    "UAS": "无人机系统（UAS）",
    "SLTT": "州、地方、部落及属地政府（SLTT）",
    "National Strategy": "国家战略",
}

SYSTEM = """You are a professional English-to-Chinese translator.
Translate into natural, fluent Simplified Chinese. Keep technical terms consistent.
Output ONLY the translations, no explanation.
MANDATORY TERMINOLOGY (use exactly):
""" + "\n".join(f"- {k} → {v}" for k, v in GLOSSARY.items())


# ---------------------------------------------------------------- 抽取

def _mobile_lines(page, page_h: float):
    """返回按阅读顺序排列的行块：{text, x0,x1,y0,y1,size}，坐标为左上角原点。"""
    tp = page.get_textpage()
    tp.count_rects()
    rects = []
    for i in range(tp.count_rects()):
        l, b, r, t = tp.get_rect(i)
        txt = tp.get_text_bounded(l, b, r, t).strip().replace("\r", " ").replace("\n", " ")
        txt = re.sub(r"\s+", " ", txt)
        if len(txt) < 1:
            continue
        rects.append({"x0": l, "x1": r, "y0": page_h - t, "y1": page_h - b,
                      "size": max(4.0, t - b), "text": txt})
    if not rects:
        return []
    # 按 y 中心聚类成行
    rects.sort(key=lambda r: (r["y0"] + r["y1"]) / 2)
    lines = []
    for r in rects:
        cy = (r["y0"] + r["y1"]) / 2
        if lines and abs((lines[-1]["_cy"] - cy)) < max(4.0, r["size"] * 0.5):
            ln = lines[-1]
            ln["parts"].append(r)
            ln["x0"] = min(ln["x0"], r["x0"])
            ln["x1"] = max(ln["x1"], r["x1"])
            ln["y0"] = min(ln["y0"], r["y0"])
            ln["y1"] = max(ln["y1"], r["y1"])
            ln["size"] = max(ln["size"], r["size"])
            ln["_cy"] = (ln["y0"] + ln["y1"]) / 2
        else:
            lines.append({"x0": r["x0"], "x1": r["x1"], "y0": r["y0"],
                          "y1": r["y1"], "size": r["size"], "_cy": cy,
                          "parts": [r]})
    # 多栏检测：用页面像素投影找贯穿上下的空白竖带（栏间 gutter），比 x0 聚类稳
    xs = sorted(r["x0"] for r in rects)
    probe = page.render(scale=1.0).to_pil().convert("L")
    pw, ph = probe.size
    ppx = probe.load()
    y0p, y1p = int(60), min(ph - 1, int(720))
    dark = [sum(1 for y in range(y0p, y1p, 3) if ppx[x, y] < 170)
            for x in range(pw)]
    gutters, start = [], None
    for x, v in enumerate(dark):
        if v <= 12 and start is None:
            start = x
        if v > 12 and start is not None:
            if x - start >= 5 and start > 40 and x < pw - 40:
                gutters.append((start, x))
            start = None
    bounds = [(0, pw)] + [(0, 0)] * 0
    cuts = [g for g in gutters]
    ranges = []
    left = 40
    for a, b in cuts:
        ranges.append((left, a))
        left = b
    ranges.append((left, pw - 40))
    ranges = [r for r in ranges if r[1] - r[0] > 60 and
              len({round(x["y0"] / 10) for x in rects
                   if r[0] - 1 <= x["x0"] <= r[1] + 1}) >= 5]
    multi = len(ranges) >= 2
    if not multi:
        ranges = [(min(xs), max(xs))]

    out = []
    for ln in lines:
        groups = []
        if multi:
            for a, b in ranges:
                sub = [p for p in ln["parts"] if a - 1 <= p["x0"] <= b + 1]
                if sub:
                    groups.append(sub)
            # 页眉/页脚等不属于任何栏的碎片单列处理，防止丢失
            extra = [p for p in ln["parts"]
                     if not any(a - 1 <= p["x0"] <= b + 1 for a, b in ranges)]
            if extra:
                groups.append(extra)
        else:
            groups = [ln["parts"]]
        for gi, parts in enumerate(groups):
            x0 = min(p["x0"] for p in parts); x1 = max(p["x1"] for p in parts)
            y0 = min(p["y0"] for p in parts); y1 = max(p["y1"] for p in parts)
            # 用 pdfium 按 bbox 重取，避免碎片拼接把 U.S. / By 拆成 "U .S." / "B y"
            text = tp.get_text_bounded(x0, page_h - y1, x1, page_h - y0)
            text = re.sub(r"\s+", " ",
                          text.replace("\r", " ").replace("\n", " ")).strip()
            if len(text) < 2:
                continue
            out.append({"text": text, "x0": x0, "x1": x1,
                        "y0": y0, "y1": y1, "size": ln["size"], "col": gi})
    # 多栏时按栏优先排序，段落聚块不会把相邻栏的行错连成一段
    out.sort(key=lambda r: (r.get("col", 0), r["y0"], r["x0"]))
    return out


def _group_blocks(lines: list[dict]) -> list[dict]:
    """把连续行合成段落块：行距接近且左边距相近视为同一段。"""
    if not lines:
        return []
    blocks = []
    cur = [lines[0]]
    for ln in lines[1:]:
        prev = cur[-1]
        h = max(6.0, min(prev["size"], ln["size"]))
        gap = ln["y0"] - prev["y1"]
        same_col = abs(ln["x0"] - prev["x0"]) < 32
        both_large = prev["size"] > 18 and ln["size"] > 18
        same_font = abs(prev["size"] - ln["size"]) < 3.0 or both_large
        new_bullet = ln["text"].startswith("○")
        if gap <= h * 1.7 and same_col and same_font and not new_bullet:
            cur.append(ln)
        else:
            blocks.append(cur)
            cur = [ln]
    blocks.append(cur)

    out = []
    for grp in blocks:
        text = " ".join(l["text"] for l in grp)
        text = re.sub(r"\s+", " ", text).strip()
        if len(text) < 3:
            continue
        out.append({
            "text": text,
            "x0": min(l["x0"] for l in grp),
            "x1": max(l["x1"] for l in grp),
            "y0": min(l["y0"] for l in grp),
            "y1": max(l["y1"] for l in grp),
            "size": sum(l["size"] for l in grp) / len(grp),
            "lines": [{"x0": l["x0"], "x1": l["x1"], "y0": l["y0"],
                       "y1": l["y1"]} for l in grp],
            "kind": "layer",
        })
    return out


def _ocr_image_blocks(img: Image.Image, layer_lines: list[dict], scale: float):
    """整页 OCR，只保留不与 PDF 文本层重叠的文字（即图内文字）。"""
    if not os.path.isfile(TESSERACT):
        return []
    tmp = CACHE / "_ocr_page.png"
    img.save(tmp)
    try:
        r = subprocess.run([TESSERACT, str(tmp), "stdout", "-l", "eng",
                            "--psm", "11", "tsv"], capture_output=True,
                           text=True, timeout=120)
    except Exception:
        return []
    rows = [l.split("\t") for l in r.stdout.splitlines()]
    if len(rows) < 2:
        return []
    words = []
    for c in rows[1:]:
        if len(c) < 12:
            continue
        try:
            conf = float(c[10]); left, top, w, h = map(float, c[6:10])
        except ValueError:
            continue
        txt = c[11].strip()
        if conf < MIN_OCR_CONF or len(txt) < 2 or not re.search(r"[A-Za-z]", txt):
            continue
        words.append({"x0": left / scale, "x1": (left + w) / scale,
                      "y0": top / scale, "y1": (top + h) / scale,
                      "key": (c[2], c[3], c[4]), "text": txt})

    def overlap(a, b):
        iw = max(0, min(a["x1"], b["x1"]) - max(a["x0"], b["x0"]))
        ih = max(0, min(a["y1"], b["y1"]) - max(a["y0"], b["y0"]))
        if iw * ih <= 0:
            return 0.0
        area = (a["x1"] - a["x0"]) * (a["y1"] - a["y0"])
        return iw * ih / max(1.0, area)

    image_words = [w for w in words
                   if not any(overlap(w, ln) > 0.4 for ln in layer_lines)]
    if not image_words:
        return []
    groups = {}
    for w in image_words:
        groups.setdefault(w["key"], []).append(w)
    out = []
    for grp in groups.values():
        grp.sort(key=lambda w: w["x0"])
        text = " ".join(w["text"] for w in grp)
        # 孤立短词（C / and / AAM,）多为徽标装饰或文本层漏字，重绘会造出乱码
        if len(text) < 5:
            continue
        out.append({"text": text,
                    "x0": min(w["x0"] for w in grp), "x1": max(w["x1"] for w in grp),
                    "y0": min(w["y0"] for w in grp), "y1": max(w["y1"] for w in grp),
                    "size": max(6.0, max(w["y1"] - w["y0"] for w in grp)),
                    "lines": [{"x0": w["x0"], "x1": w["x1"],
                               "y0": w["y0"], "y1": w["y1"]} for w in grp],
                    "kind": "image"})
    return out


# ---------------------------------------------------------------- 翻译

def _split_numbered(out: str, n: int, fallback: list[str]) -> list[str]:
    hits = list(re.finditer(r"(?m)^\s*\[(?:\d+|n)\]\s*", out))
    if len(hits) >= max(1, n // 2):
        parts = [out[h.end(): (hits[i + 1].start() if i + 1 < len(hits) else len(out))].strip()
                 for i, h in enumerate(hits)]
    else:
        parts = [re.sub(r"^\s*\[(?:\d+|n)\]\s*", "", x.strip())
                 for x in out.split("\n") if x.strip()]
    if len(parts) > n:
        parts = parts[:n]
    while len(parts) < n:
        parts.append("")
    return parts


def translate_all(blocks: list[dict], model: str, progress=None) -> list[str]:
    """跨页统一翻译，段落级编号，键含模型与术语表，断点可续。"""
    result = [None] * len(blocks)
    todo = []
    for i, b in enumerate(blocks):
        key = hashlib.sha256(json.dumps(
            [model, GLOSSARY, b["text"]], ensure_ascii=False,
            sort_keys=True).encode()).hexdigest()[:20]
        cf = CACHE / (key + ".json")
        if cf.is_file():
            try:
                result[i] = json.loads(cf.read_text(encoding="utf-8"))["zh"]
                continue
            except Exception:
                pass
        todo.append(i)

    # 按 ~1400 字符组批（Ollama 串行，绝不多路并发）
    batches, cur, cur_len = [], [], 0
    for i in todo:
        n = len(blocks[i]["text"])
        if cur and cur_len + n > CHUNK_CHARS:
            batches.append(cur); cur, cur_len = [], 0
        cur.append(i); cur_len += n
    if cur:
        batches.append(cur)

    for bi, idxs in enumerate(batches, 1):
        if progress:
            progress(f"翻译 {bi}/{len(batches)} 批（{len(idxs)} 段）")
        src = "\n".join(f"[{j+1}] {blocks[i]['text']}" for j, i in enumerate(idxs))
        prompt = ("Translate each numbered paragraph into Simplified Chinese.\n"
                  "Keep the [1] [2] [3] numeric markers exactly as shown.\n"
                  "One translated paragraph per marker. No explanation.\n\n" + src)
        out = deepread.chat(prompt, system=SYSTEM, model=model,
                            think=False, temperature=0.2)
        parts = _split_numbered(out, len(idxs), [blocks[i]["text"] for i in idxs])
        for j, i in enumerate(idxs):
            zh = parts[j].strip() or blocks[i]["text"]
            result[i] = zh
            key = hashlib.sha256(json.dumps(
                [model, GLOSSARY, blocks[i]["text"]], ensure_ascii=False,
                sort_keys=True).encode()).hexdigest()[:20]
            (CACHE / (key + ".json")).write_text(
                json.dumps({"en": blocks[i]["text"], "zh": zh},
                           ensure_ascii=False, indent=1), encoding="utf-8")
    return [x or "" for x in result]


# ---------------------------------------------------------------- 重绘

_FONT_CACHE = {}


def _font(size: int):
    size = max(7, size)
    if size not in _FONT_CACHE:
        _FONT_CACHE[size] = ImageFont.truetype(FONT_PATH, size)
    return _FONT_CACHE[size]


def _sample_bg(img: Image.Image, x: int, y: int) -> tuple[int, int, int]:
    pts = [(x, y - 4), (x, y + 4), (x + 3, y), (x - 3, y)]
    cols = []
    for px, py in pts:
        if 0 <= px < img.width and 0 <= py < img.height:
            cols.append(img.getpixel((px, py))[:3])
    if not cols:
        return (255, 255, 255)
    return tuple(sorted(c[i] for c in cols)[len(cols) // 2] for i in range(3))


def _erase_line(img: Image.Image, x0: int, y0: int, x1: int, y1: int):
    """按左右外侧背景色水平插值擦字；不采样上下（相邻行会污染出竖纹）。"""
    px = img.load()
    mid = (y0 + y1) // 2
    lx = max(0, x0 - 6); rx = min(img.width - 1, x1 + 6)
    a = px[lx, mid][:3]; b = px[rx, mid][:3]
    span = max(1, x1 - x0)
    for x in range(x0, x1):
        t = (x - x0) / span
        c = tuple(int(a[i] * (1 - t) + b[i] * t) for i in range(3))
        for y in range(y0, y1):
            px[x, y] = c


def _wrap(text: str, font, max_w: int, draw) -> list[str]:
    text = re.sub(r"\s+", " ", text.replace("\r", " ").replace("\n", " ")).strip()
    lines, cur = [], ""
    for ch in text:
        trial = cur + ch
        if cur and draw.textlength(trial, font=font) > max_w:
            lines.append(cur)
            cur = ch
        else:
            cur = trial
    if cur:
        lines.append(cur)
    return lines


def redraw_page(img: Image.Image, blocks: list[dict], zh: list[str], scale: float):
    draw = ImageDraw.Draw(img)
    for b, text in zip(blocks, zh):
        if not text:
            continue
        # 擦原字：逐行按取样背景色覆盖，避免破坏照片/色块
        for ln in b["lines"]:
            x0 = max(0, int(ln["x0"] * scale) - 6)
            y0 = max(0, int(ln["y0"] * scale) - 5)
            x1 = min(img.width, int(ln["x1"] * scale) + 7)
            y1 = min(img.height, int(ln["y1"] * scale) + 6)
            if x1 <= x0 or y1 <= y0:
                continue
            _erase_line(img, x0, y0, x1, y1)

        x0 = max(2, int(b["x0"] * scale))
        y0 = max(2, int(b["y0"] * scale))
        x1 = min(img.width - 2, int(b["x1"] * scale) + 4)
        y1 = min(img.height - 2, int(b["y1"] * scale) + 4)
        width = max(24, x1 - x0)
        height = max(14, y1 - y0)
        bg = _sample_bg(img, x0, y0)
        fg = (20, 20, 20) if sum(bg) / 3 > 110 else (250, 250, 250)
        base = max(8, min(26, int(b["size"] * scale * 0.92)))
        chosen = None
        for size in range(base, 7, -1):
            f = _font(size)
            lines = _wrap(text, f, width, draw)
            if len(lines) * int(size * 1.25) <= height + size:
                chosen = (f, size, lines)
                break
        if chosen is None:
            f, size = _font(8), 8
            lines = _wrap(text, f, width, draw)[:max(1, height // 10)]
        else:
            f, size, lines = chosen
        y = y0
        for line in lines:
            if y + size > img.height:
                break
            draw.text((x0, y), line, font=f, fill=fg)
            y += int(size * 1.25)
    return img


# ---------------------------------------------------------------- 主流程

def translate_pdf(path: str, title: str = "", model: str = MODEL,
                  pages: str = "", progress=None) -> dict:
    doc = pdfium.PdfDocument(path)
    n = len(doc)
    sel = list(range(n))
    if pages:
        a, _, b = pages.partition("-")
        lo = int(a) - 1
        hi = int(b) - 1 if b else lo
        sel = [i for i in range(max(0, lo), min(n, hi + 1))]
    title = title or Path(path).stem
    out = OUT_ROOT / f"translate_pdf_{time.strftime('%Y%m%d_%H%M%S')}_{re.sub(r'[^\w\u4e00-\u9fff]+','_',title)[:30]}"
    (out / "pages").mkdir(parents=True, exist_ok=True)

    page_data, all_blocks = [], []
    for pi in sel:
        page = doc[pi]
        w, h = page.get_size()
        img = page.render(scale=SCALE).to_pil().convert("RGB")
        layer = _mobile_lines(page, h)
        blocks = _group_blocks(layer)
        ocr = _ocr_image_blocks(img, layer, SCALE)
        blocks += ocr
        blocks.sort(key=lambda b: (b["y0"], b["x0"]))
        if progress:
            progress(f"页 {pi+1}/{n}: 文字层 {len(layer)} 行 / 图内文字 {len(ocr)} 块")
        off = len(all_blocks)
        all_blocks.extend(blocks)
        page_data.append({"idx": pi, "img": img, "blocks": blocks, "off": off,
                          "w": w, "h": h})

    zh_all = translate_all(all_blocks, model, progress=progress)

    md = [f"# {title} · PDF 难档翻译（保图 + 图内文字重绘）", "",
          f"模型：{model}｜页数：{len(sel)}｜图像保留：是｜图内文字：OCR 后重绘", ""]
    saved = []
    for p in page_data:
        idx = p["idx"]
        zh = zh_all[p["off"]: p["off"] + len(p["blocks"])]
        img = redraw_page(p["img"], p["blocks"], zh, SCALE)
        png = out / "pages" / f"p{idx+1:03d}.png"
        img.save(png, optimize=True)
        saved.append(img)
        md += [f"## 第 {idx+1} 页", ""]
        for b, t in zip(p["blocks"], zh):
            tag = "图内文字" if b["kind"] == "image" else "正文"
            md += [f"**[{tag}] {b['text']}**", "", t, ""]
    (out / "双语对照.md").write_text("\n".join(md), encoding="utf-8")

    pdf_out = out / f"{title}_中文难档.pdf"
    saved[0].save(pdf_out, "PDF", resolution=96 * SCALE,
                  save_all=True, append_images=saved[1:])
    return {"dir": str(out), "pdf": str(pdf_out),
            "md": str(out / "双语对照.md"),
            "pages": len(saved), "blocks": len(all_blocks),
            "image_text": sum(1 for b in all_blocks if b["kind"] == "image")}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pdf")
    ap.add_argument("--title", default="")
    ap.add_argument("--model", default=MODEL)
    ap.add_argument("--pages", default="", help="如 1-5，只测前几页")
    args = ap.parse_args()
    r = translate_pdf(args.pdf, args.title, args.model, args.pages,
                      progress=lambda s: print("[pdf-trans]", s, flush=True))
    print(json.dumps(r, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
