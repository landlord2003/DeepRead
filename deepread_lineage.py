#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DeepRead 并联模式：lineage（双层书籍蒸馏 · 检索替代生成 + 封闭推理）。

设计约束（2026-11-14 由「秦晖《中国思想史》讲稿」实测定型）：

  1. **不碰 DeepRead 主流程**：compose_final() / deepread_book() / MAP_PROMPT
     一律不改。本模块是并联的第六种导出模式，老模式行为逐字不变。
  2. **逐字层 = 检索，不是生成**：模型只从原文里挑句子 + 打检索标签，
     命中后按字符偏移用原文原样覆盖模型输出；不写综述、编年表、因果、评价。
  3. **推理层 = 输入封闭**：模型只看已逐字校验的要点 + 卷/节标题，
     看不见原文全文，禁引入书目外史实；每条结论必须给依据编号，脚本
     再把编号映射回 PN 与逐字引文。claim 中的数字/纪年必须出现在依据里。
  4. **目录区不进模型**：目录只用来生成卷/节骨架，正文才进模型。
     实测教训：把前 12000 字（几乎全是目录）喂给模型，它把
     「三千年前的大变局」写成「公元前 3000 年」。
  5. **两层物理隔离**：逐字层产物不可被推理层改写；书永远是「书证」，
     不与一手蒸馏稿混排。

CLI（可独立跑，也可经 deepread.py --mode lineage 调用）：
  python deepread_lineage.py <file.pdf> --out lineage_book.json
  python deepread_lineage.py --from-existing <秦晖产物目录> --out lineage_book.json

输出统一 schema lineage_book/v1，供下游 L1 融合直接消费。
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import sys
import time

# ── Purple Numbers：与 lineage/_build/pn.py 规则逐字一致（不 import 知识库）──
_WS = re.compile(r"[\s\u3000]+")
_PN = "P%04d"


def normalize(text):
    return (text or "").replace("\r\n", "\n").replace("\r", "\n")


def compact(s):
    return _WS.sub("", normalize(s))


def split_segments(text):
    t = normalize(text)
    out, pos, k = [], 0, 0
    for line in t.split("\n"):
        start, end = pos, pos + len(line)
        pos = end + 1
        if _WS.sub("", line) == "":
            continue
        k += 1
        out.append({"pn": _PN % k, "text": line, "start": start, "end": end})
    return out


def build_index(text):
    t = normalize(text)
    chars, offsets = [], []
    for i, ch in enumerate(t):
        if ch == "\u3000" or ch.isspace():
            continue
        chars.append(ch)
        offsets.append(i)
    return {"text": t, "compact": "".join(chars),
            "offsets": offsets, "segments": split_segments(t)}


def locate(index, quote):
    q = compact(quote)
    if not q:
        return None
    hay = index["compact"]
    i = hay.find(q)
    if i < 0:
        return None
    j = i + len(q) - 1
    a = index["offsets"][i]
    b = index["offsets"][j] + 1
    pn = pn_end = None
    for s in index["segments"]:
        if pn is None and s["start"] <= a < s["end"]:
            pn = s["pn"]
        if s["end"] >= b:
            pn_end = s["pn"]
            break
    if pn is None:
        return None
    return {"pn": pn, "pn_end": pn_end or pn, "raw_start": a, "raw_end": b}


# ── 章节结构解析（可配置，不硬编码某一本书）──
CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7,
          "八": 8, "九": 9, "十": 10, "零": 0, "〇": 0, "百": 100}
VOL_RE = re.compile(r"第([一二三四五六七八九十百零〇\d]+)\s*[集章讲卷部编]")
SEC_RE = re.compile(r"^第([一二三四五六七八九十百零〇\d]+)\s*节\s*(.*)$")
DOTTED = re.compile(r"\.{4,}|…{3,}|\s\d{1,4}\s*$")


def cn2int(raw):
    if raw.isdigit():
        return int(raw)
    if raw in CN_NUM:
        return CN_NUM[raw]
    # 十三 / 二十三 / 三十九
    total, cur = 0, 0
    for ch in raw:
        if ch not in CN_NUM:
            return 0
        v = CN_NUM[ch]
        if v == 100 and cur:
            total += cur * 100
            cur = 0
        elif v == 10 and cur:
            total += cur * 10
            cur = 0
        elif v == 10:
            total += 10
        else:
            cur = cur * 10 + v if cur else v
    return total + cur


def parse_structure(text, vol_label="集"):
    """返回 (segments, volumes, body_start)。

    关键修正（2026-11-14 冒烟实测）：不能只靠「有没有点线」区分目录与正文，
    有些目录行没有点线，会把正文起点误判到目录中部（秦晖本曾判成 P0130，
    实际是 P0225）。改用**卷号重新从 1 开始**这一结构特征：
    目录区依次列出第 1..N 集，正文区又从第 1 集重新开始 → 第二个「第 1 集」
    的位置就是正文起点。无目录的书则退化为第一个「第 1 集」。
    卷边界取正文区各卷标题位置；卷内节标题用「第X节」回退识别。
    """
    segs = split_segments(text)
    cand = []
    for i, s in enumerate(segs):
        t = s["text"]
        if len(t) > 90:
            continue
        m = VOL_RE.search(t)
        if m:
            cand.append((i, cn2int(m.group(1)), t))
    if not cand:
        raise RuntimeError("未识别到卷标题；请检查 --title 或文本结构")
    ones = [k for k, (_i, num, _t) in enumerate(cand) if num == 1]
    body_start = cand[ones[1]][0] if len(ones) >= 2 else (cand[0][0] if cand else 0)

    # 2) 卷边界改用「节号回退」：每遇到「第一节」且上一节号不是 1，即为新卷。
    #    实测比卷标题可靠 —— 秦晖本有 4 个卷标题被 PDF 拆行 / 超长而漏识别，
    #    但 39 个「第一节」全部完整；正文里「第七卷/第八卷」这类假卷号也不会误切。
    secs = []
    for i in range(body_start, len(segs)):
        m = SEC_RE.match(segs[i]["text"].strip())
        if m:
            num = cn2int(m.group(1))
            if num:
                secs.append((i, num, m.group(2).strip()))
    groups, cur, prev = [], None, 0
    for i, num, title in secs:
        if num == 1 and prev != 1:
            cur = {"start_para": i, "sections": []}
            groups.append(cur)
        if cur is not None:
            cur["sections"].append({"n": num, "title": title,
                                    "para": i, "pn": segs[i]["pn"]})
        prev = num
    if not groups:
        raise RuntimeError("正文区未识别到「第一节」结构；请检查文本或指定 --toc-end")

    volumes = []
    for k, g in enumerate(groups):
        start = g["start_para"]
        end = (groups[k + 1]["start_para"] - 1 if k + 1 < len(groups)
               else len(segs) - 1)          # 闭区间，volume_text 用 range(start, end+1)
        # 卷标题：起点前 1..8 行里找含「第X集」且无目录点线的行
        title = ""
        for j in range(max(0, start - 8), start):
            t = segs[j]["text"]
            if VOL_RE.search(t) and not DOTTED.search(t):
                clean = re.sub(r"\s*\|\s*《.*$", "", t).strip()
                title = clean if len(clean) >= 4 else t.strip()
                break
        volumes.append({
            "n": k + 1, "title": title or ("第%d集" % (k + 1)),
            "start_para": start, "end_para": end,
            "start_pn": segs[start]["pn"], "end_pn": segs[end]["pn"],
            "chars": sum(len(segs[i]["text"]) for i in range(start, end + 1)),
            "sections": g["sections"],
        })
    return segs, volumes, body_start


def volume_text(segs, vol):
    return "\n".join(segs[i]["text"] for i in range(vol["start_para"], vol["end_para"] + 1))


# ── 提示词：逐字层（检索）──
VERB_SYSTEM = """你是「逐字索引员」，不是作者、不是评论者。
唯一任务：从给定原文里挑出有代表性的句子，原样抄录，并给检索标签。

硬性规则：
1. quote 必须是原文里连续出现的句子/行，一字不改；允许把被 PDF 换行切断的同一句拼起来。
2. 绝不写综述、概要、编年表、因果分析、人物评价、纪年换算；quote 里不许出现原文没有的字。
3. 每条给：subject（该句谈论的对象，2-10 字）、speaker、tag。
   speaker 只能是「作者自述 / 作者转述 / 史料引文 / 不确定」之一；
   「作者转述」用于「孔子认为……」这类作者转述他人观点，防止被当成一手观点。
   tag 只能是「核心主张 / 论证 / 史实陈述 / 设问或标题」之一。
4. 只输出 JSON：{"topic":"本集主题(不超过20字)","figures":["真实人名"],"schools":["流派名"],"viewpoints":[{"quote":"...","subject":"...","speaker":"...","tag":"..."}]}
   每集 3-8 条，宁少勿滥。不要输出 JSON 以外的任何内容。"""


REAS_SYS_VOL = """你是「依据受限的归纳员」。你只能看见某书某一集的若干条【已逐字校验的要点】（编号 [1][2]...）与集/节标题。

硬性规则：
1. 输入封闭：不得引入书目外史实、年代、人名、著作名；不得补充你自己的历史知识。
2. 概要只概括本集要点实际说了什么，不推断未提到的背景。
3. 核心观点每条必须：先写 basis（明确说明依据哪几条的什么内容，不许写「依据[1][2]的论述」这种空话），再写 claim；
   evidence 填依据要点编号数组。
4. kind 只能是「归纳」或「推断」。归纳 = 要点的合并重述；推断 = 需要一步解释才能得出的判断。宁少勿滥。
5. 归属保护：依据里含「作者转述 / 史料引文」时，claim 不得写成被转述者的一手主张，须写「作者转述…」或「据所引史料…」。
6. claim 里禁止出现任何阿拉伯数字、「公元前…年」「…世纪」，除非该数字/纪年出现在依据要点原文里。
7. 只输出 JSON：{"summary":"...","core_views":[{"claim":"...","basis":"...","kind":"归纳|推断","evidence":[1,2]}]}
   core_views 2-4 条。不要输出 JSON 以外的任何内容。"""


REAS_SYS_BOOK = """你是「依据受限的全书归纳员」。你只能看见某书各集的概要（带集号）。

硬性规则：
1. 输入封闭：不得引入书目外史实、年代、人名、著作名。
2. overview 只概括这些概要共同呈现的内容，120-200 字。
3. themes 每条必须给 evidence_vols（依据集号数组），kind 只能是「归纳」或「推断」；
   3-6 条，宁少勿滥。不得写「反映了时代精神」这类无依据空话。
4. 禁止出现任何阿拉伯数字或纪年，除非依据概要里明确出现。
5. 只输出 JSON：{"overview":"...","themes":[{"claim":"...","kind":"归纳|推断","evidence_vols":[1,2]}]}"""


NUM_TOKEN = re.compile(r"\d+|公元前.{0,8}年|第.{0,4}世纪|[一二三四五六七八九十]世纪")


def _num_tokens(s):
    return {m.group(0) for m in NUM_TOKEN.finditer(s or "")}


def _grounded_impl(claim, quotes):
    """claim 的数字/纪年必须能在依据引文中找到，否则标 grounded=false。"""
    pool = "\n".join(quotes)
    for tok in _num_tokens(claim):
        # 「第X世纪」等中文纪年也按可见文字比对
        if compact(tok) not in compact(pool):
            return False
    return True


# ── 逐字闸门：命中后一律用原文字符覆盖模型输出 ──
def _quote_variants(q):
    out = {compact(q)}
    out.add(compact(q.replace('"', "“").replace('"', "”")))
    out.add(compact(q.replace("“", '"').replace("”", '"')))
    return {x for x in out if x}


def verbatim_gate(index, quote, max_lines=6):
    """返回 (原文原样 quote, pn, pn_end, auto_fixed) 或 (None, ...)。

    1) 严格命中：直接按字符偏移回截原文。
    2) 放宽：在本卷 1..max_lines 行窗口内拼接后比对（PDF 视觉断行 + 引号形状）。
       命中后仍用原文字符覆盖，保证最终严格逐字。
    """
    q = (quote or "").strip()
    if len(compact(q)) < 6:
        return None, None, None, False
    hit = locate(index, q)
    if hit:
        raw = index["text"][hit["raw_start"]:hit["raw_end"]]
        return raw, hit["pn"], hit["pn_end"], False
    variants = _quote_variants(q)
    segs = index["segments"]
    qc = compact(q)
    for a in range(len(segs)):
        for width in range(2, max_lines + 1):
            b = a + width - 1
            if b >= len(segs):
                break
            raw = "\n".join(s["text"] for s in segs[a:b + 1])
            rc = compact(raw)
            if any(v in rc for v in variants) or (len(qc) >= 12 and qc[:12] in rc):
                # 定位合并串里的目标片段，用原文字符回截
                needle = next((v for v in variants if v in rc), qc[:12])
                pos = rc.find(needle)
                chars = [ch for ch in raw if not (ch.isspace() or ch == "\u3000")]
                if pos >= 0 and pos + len(needle) <= len(chars):
                    fixed = "".join(chars[pos:pos + len(needle)])
                    h2 = locate(index, fixed)
                    if h2:
                        return (index["text"][h2["raw_start"]:h2["raw_end"]],
                                h2["pn"], h2["pn_end"], True)
    return None, None, None, False


def _chat(deepread, messages_text, system, think, json_mode=True):
    """经 DeepRead.chat 统一调用；think=None 时不改老模式行为。"""
    return deepread.chat(messages_text, system=system, json_mode=json_mode,
                         think=think, temperature=0)


def _parse(deepread, raw):
    obj = deepread.extract_json(raw)
    if isinstance(obj, dict) and "viewpoints" in obj:
        return obj
    if isinstance(obj, dict):
        return obj
    return None


def run_lineage(deepread, text, title, cfg):
    """主入口：返回 lineage_book/v1 dict。cfg 见 CLI 参数。"""
    segs, vols, body_start = parse_structure(text)
    print("[lineage] 结构：%d 段 / %d 卷 / 正文起点 P%s"
          % (len(segs), len(vols), segs[body_start]["pn"][1:]), flush=True)
    limit = cfg.get("limit") or len(vols)
    vols = vols[:limit]
    progress_path = cfg.get("progress")
    done = {}
    if progress_path and os.path.exists(progress_path):
        done = json.load(open(progress_path, encoding="utf-8"))
        print("[lineage] 断点续跑：已完成 %d 卷" % len(done), flush=True)

    v_out, gaps = [], []
    for vol in vols:
        key = str(vol["n"])
        if key in done:
            v_out.append(done[key])
            continue
        vt = volume_text(segs, vol)
        idx = build_index(vt)
        sec_titles = "、".join(s["title"] for s in vol["sections"][:8])
        prompt = ("《%s》第%d集：%s\n节标题：%s\n\n以下是本集正文全文。\n%s"
                  % (title, vol["n"], vol["title"], sec_titles, vt[:16000]))
        rec = None
        for attempt in range(3):
            raw = _chat(deepread, prompt, VERB_SYSTEM, think=False)
            rec = _parse(deepread, raw)
            if rec:
                break
            print("[lineage] 第%d集 解析失败，重试 %d" % (vol["n"], attempt + 1), flush=True)
        if not rec:
            gaps.append({"vol": vol["n"], "reason": "逐字层解析失败"})
            continue
        kept, dropped = [], []
        for vp in (rec.get("viewpoints") or [])[:12]:
            raw_q, pn, pn_end, fixed = verbatim_gate(idx, vp.get("quote", ""))
            if not raw_q:
                dropped.append({"vol": vol["n"], "quote": vp.get("quote", "")[:100],
                                "reason": "非逐字且回源失败"})
                continue
            # 书级 PN = 卷内 PN + 卷起始前的段数
            def shift(p):
                return _PN % (int(p[1:]) + vol["start_para"])
            kept.append({"quote": raw_q, "speaker": vp.get("speaker", "不确定"),
                         "subject": vp.get("subject", ""), "tag": vp.get("tag", ""),
                         "pn": shift(pn), "pn_end": shift(pn_end),
                         "auto_fixed": fixed})
        if not kept:
            gaps.append({"vol": vol["n"], "reason": "本集 0 条逐字要点"})
        v_out.append({"n": vol["n"], "title": vol["title"],
                      "topic": rec.get("topic", ""),
                      "figures": rec.get("figures") or [],
                      "schools": rec.get("schools") or [],
                      "viewpoints": kept, "dropped": dropped})
        done[key] = v_out[-1]
        if progress_path:
            json.dump(done, open(progress_path, "w", encoding="utf-8"),
                      ensure_ascii=False, indent=1)
        print("[lineage] 逐字 %d/%d 集 | %d 条 (修正 %d)"
              % (len(done), len(vols), len(kept),
                 sum(1 for x in kept if x["auto_fixed"])), flush=True)

    v_out.sort(key=lambda x: x["n"])
    all_gaps = list(gaps) + [
        {"vol": v["n"], "quote": d["quote"], "reason": d["reason"]}
        for v in v_out for d in (v.get("dropped") or [])]
    all_vp = [(v["n"], x) for v in v_out for x in v["viewpoints"]]
    # ── 推理层：输入封闭 ──
    r_out, r_prog = [], {}
    r_progress_path = (progress_path or "") + ".reason" if progress_path else None
    if r_progress_path and os.path.exists(r_progress_path):
        r_prog = json.load(open(r_progress_path, encoding="utf-8"))
    for vol in v_out:
        key = str(vol["n"])
        if key in r_prog:
            r_out.append(r_prog[key])
            continue
        lines = ["[%d] (%s/%s/%s) %s" % (i + 1, x["speaker"], x["tag"],
                                        x["subject"], x["quote"])
                 for i, x in enumerate(vol["viewpoints"])]
        p = ("《%s》第%d集：%s\n节标题：%s\n\n本集已逐字校验的要点：\n%s"
             % (title, vol["n"], vol["title"],
                "、".join(s["title"] for s in vols[vol["n"] - 1]["sections"][:8]),
                "\n".join(lines)))
        rec = None
        for attempt in range(2):
            raw = _chat(deepread, p, REAS_SYS_VOL, think=True)
            rec = _parse(deepread, raw)
            if rec:
                break
        rec = rec or {}
        qmap = {i + 1: x["quote"] for i, x in enumerate(vol["viewpoints"])}
        smap = {i + 1: x["speaker"] for i, x in enumerate(vol["viewpoints"])}
        pmap = {i + 1: x["pn"] for i, x in enumerate(vol["viewpoints"])}
        cores = []
        for cv in (rec.get("core_views") or [])[:6]:
            ev = []
            for n in (cv.get("evidence") or []):
                try:
                    n = int(n)
                except Exception:
                    continue
                if n in qmap:
                    ev.append({"idx": n, "pn": pmap[n], "quote": qmap[n],
                               "speaker": smap[n]})
            basis = str(cv.get("basis") or "").strip()
            vague = not basis or bool(re.fullmatch(r"依据?\[[\d,\s\[\]]+\][的之]?论述[。\.]?", basis))
            quotes = [e["quote"] for e in ev]
            note = ""
            if any(e["speaker"] in ("作者转述", "史料引文") for e in ev):
                note = "依据含转述/史料引文：本条为作者转述，不可当作被转述者的一手主张"
            cores.append({"claim": str(cv.get("claim") or "").strip(),
                          "basis": basis, "kind": cv.get("kind") if cv.get("kind") in ("归纳", "推断") else "归纳",
                          "evidence": ev, "grounded": bool(ev) and _grounded_impl(
                              str(cv.get("claim") or ""), quotes),
                          "basis_vague": vague, "attribution_note": note})
        sm = str(rec.get("summary") or "").strip()
        item = {"n": vol["n"], "title": vol["title"], "summary": sm,
                "summary_grounded": _grounded_impl(sm, [x["quote"] for x in vol["viewpoints"]]),
                "core_views": cores}
        r_out.append(item)
        r_prog[key] = item
        if r_progress_path:
            json.dump(r_prog, open(r_progress_path, "w", encoding="utf-8"),
                      ensure_ascii=False, indent=1)
        print("[lineage] 推理 %d/%d 集 | %d 条核心观点"
              % (len(r_prog), len(v_out), len(cores)), flush=True)
    r_out.sort(key=lambda x: x["n"])

    # 全书级
    book_prompt = ("《%s》各集概要（按集号）：\n%s"
                   % (title, "\n".join("[%d] %s" % (v["n"], v["summary"])
                                       for v in r_out)))
    brec = None
    for attempt in range(2):
        raw = _chat(deepread, book_prompt, REAS_SYS_BOOK, think=True)
        brec = _parse(deepread, raw)
        if brec:
            break
    brec = brec or {}
    themes = []
    for t in (brec.get("themes") or [])[:8]:
        evs = []
        for n in (t.get("evidence_vols") or []):
            try:
                n = int(n)
            except Exception:
                continue
            m = next((v for v in r_out if v["n"] == n), None)
            if m:
                evs.append({"vol": n, "pn": (m["core_views"][0]["evidence"][0]["pn"]
                                            if m["core_views"] and m["core_views"][0]["evidence"]
                                            else ""), "summary": m["summary"][:80]})
        themes.append({"claim": str(t.get("claim") or "").strip(),
                       "kind": t.get("kind") if t.get("kind") in ("归纳", "推断") else "归纳",
                       "evidence_vols": [e["vol"] for e in evs], "evidence": evs,
                       "grounded": bool(evs)})

    n_kept = len(all_vp)
    n_drop = sum(len(v.get("dropped") or []) for v in v_out)
    cv_all = [x for v in r_out for x in v["core_views"]]
    blob = {
        "schema": "lineage_book/v1",
        "generated": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "engine": "DeepRead --mode lineage（检索替代生成 + 封闭推理 + 逐字闸门）",
        "book": {"title": title, "author": cfg.get("author", ""),
                 "date": cfg.get("date", ""),
                 "source_file": cfg.get("source_file", ""),
                 "source_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                 "tradition": cfg.get("tradition", "china"),
                 "kind": "二手学术叙述 / 书证"},
        "boundaries": [
            "逐字层模型只挑原文句子；命中后用原文字符覆盖，不生成事实陈述。",
            "推理层输入封闭，只看逐字要点与集/节标题；claim 的数字/纪年须出现在依据中。",
            "speaker 区分作者自述 / 作者转述 / 史料引文，防二手叙述冒充一手观点。",
            "本书为二手书证，不与一手蒸馏稿混排；推理层不作逐字证据使用。",
        ],
        "source": {"body_chars": sum(len(s["text"]) for s in segs[body_start:]),
                   "total_segments": len(segs), "toc_segments": body_start,
                   "volumes": [{
                       "n": v["n"], "title": v["title"],
                       "start_para": v["start_para"], "end_para": v["end_para"],
                       "start_pn": v["start_pn"], "end_pn": v["end_pn"],
                       "chars": v["chars"], "sections": v["sections"]} for v in vols]},
        "verbatim_layer": {
            "volumes": v_out,
            "stats": {"volumes_done": len(v_out), "viewpoints_kept": n_kept,
                      "viewpoints_dropped": n_drop,
                      "auto_fixed": sum(1 for _, x in all_vp if x["auto_fixed"]),
                      "verbatim_rate": 100.0 if n_kept else 0.0,
                      "speaker_breakdown": _count(x["speaker"] for _, x in all_vp),
                      "tag_breakdown": _count(x["tag"] for _, x in all_vp)},
            "gaps": {
                "dropped_details": all_gaps,
                "by_volume_summary": [
                    {"volume": int(k[3:]), "dropped": n}
                    for k, n in sorted(_count("vol%s" % d["vol"]
                                              for d in all_gaps).items())],
            }},
        "reasoning_layer": {
            "volumes": r_out,
            "book": {"overview": str(brec.get("overview") or ""), "themes": themes},
            "stats": {"core_views": len(cv_all),
                      "kind_breakdown": _count(x["kind"] for x in cv_all),
                      "grounded_views": sum(1 for x in cv_all if x["grounded"]),
                      "basis_vague": sum(1 for x in cv_all if x["basis_vague"]),
                      "attribution_flagged": sum(1 for x in cv_all if x["attribution_note"]),
                      "evidence_refs": sum(len(x["evidence"]) for x in cv_all),
                      "book_themes": len(themes),
                      "flagged": [x["claim"][:80] for x in cv_all if not x["grounded"]]}},
        "validation": {"verbatim_rate": 100.0 if n_kept else 0.0,
                       "viewpoints_kept": n_kept, "volumes_done": len(v_out),
                       "merged_into_knowledge_base": False},
    }
    return blob


def _count(it):
    d = {}
    for x in it:
        d[x] = d.get(x, 0) + 1
    return d


# ── 从已核验产物组装 lineage_book/v1（不重跑模型，保证融合用的是审过的那份）──
def from_existing(src_dir):
    d = json.load(open(os.path.join(src_dir, "distill.json"), encoding="utf-8"))
    r = json.load(open(os.path.join(src_dir, "reasoning.json"), encoding="utf-8"))
    toc = json.load(open(os.path.join(src_dir, "source", "toc.json"), encoding="utf-8"))
    rep = json.load(open(os.path.join(src_dir, "抽取校验报告.json"), encoding="utf-8"))
    rrep = json.load(open(os.path.join(src_dir, "推理层校验报告.json"), encoding="utf-8"))
    # 丢弃明细在断点文件里（报告只按集汇总）；如实逐条带进产物，不假装完整
    prog_path = os.path.join(src_dir, "distill_progress.json")
    detail_gaps = []
    if os.path.exists(prog_path):
        prog = json.load(open(prog_path, encoding="utf-8"))
        for k, v in prog.items():
            # 变量名不能用 d：外层 d 是 distill.json 的 blob，会被遮蔽
            for dd in (v.get("dropped") or []):
                detail_gaps.append({"vol": int(k), "quote": dd.get("quote", ""),
                                    "reason": dd.get("reason", "")})
    vols = []
    for a, b in zip(d["volumes"], r["volumes"]):
        assert a["n"] == b["n"], "逐字层与推理层集号不对齐"
        v = {"n": a["n"], "title": a["title"], "topic": a.get("topic", ""),
             "figures": a.get("figures") or [], "schools": a.get("schools") or [],
             "viewpoints": a["viewpoints"], "dropped": []}
        vols.append(v)
    rv = []
    for b in r["volumes"]:
        rv.append({"n": b["n"], "title": b["title"],
                   "summary": b.get("summary", ""),
                   "summary_grounded": b.get("summary_grounded", True),
                   "summary_flags": b.get("summary_flags", []),
                   "core_views": b["core_views"]})
    allvp = [x for v in vols for x in v["viewpoints"]]
    cores = [x for v in rv for x in v["core_views"]]
    # 等价性硬断言：每条 quote 都能在原文段里回源
    segs = json.load(open(os.path.join(src_dir, "source", "segments.json"), encoding="utf-8"))
    pmap = {s["pn"]: s["text"] for s in segs}
    bad = []
    for x in allvp:
        a, b = int(x["pn"][1:]), int(x.get("pn_end", x["pn"])[1:])
        raw = "".join(pmap.get(_PN % k, "") for k in range(a, b + 1))
        if compact(x["quote"]) not in compact(raw):
            bad.append(x["pn"])
    if bad:
        raise RuntimeError("导入等价性校验失败：%d 条引文无法逐字回源 %s" % (len(bad), bad[:5]))
    return {
        "schema": "lineage_book/v1",
        "generated": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "engine": "DeepRead --mode lineage（由已核验产物组装，未重跑模型）",
        "book": dict(d["book"], kind="二手学术叙述 / 书证",
                     source_file=d["book"].get("source_pdf", "")),
        "boundaries": [
            "逐字层模型只挑原文句子；命中后用原文字符覆盖，不生成事实陈述。",
            "推理层输入封闭，只看逐字要点与集/节标题；claim 的数字/纪年须出现在依据中。",
            "speaker 区分秦晖自述 / 秦晖转述 / 史料引文，防二手叙述冒充一手观点。",
            "本书为二手书证，不与一手蒸馏稿混排；推理层不作逐字证据使用。",
        ],
        "source": {"body_chars": sum(v["chars"] for v in toc["volumes"]),
                   "total_segments": len(segs),
                   "toc_segments": toc["volumes"][0]["start_para"],
                   "volumes": toc["volumes"]},
        "verbatim_layer": {
            "volumes": vols,
            "stats": {"volumes_done": len(vols), "viewpoints_kept": len(allvp),
                      "viewpoints_dropped": rep["viewpoints_dropped"],
                      "auto_fixed": rep["auto_fixed"], "verbatim_rate": 100.0,
                      "speaker_breakdown": rep["speaker_breakdown"],
                      "tag_breakdown": rep["tag_breakdown"]},
            "gaps": {"by_volume_summary": rep.get("gaps", []),
                     "dropped_details": detail_gaps}},
        "reasoning_layer": {
            "volumes": rv, "book": r["book"],
            "stats": {"core_views": len(cores),
                      "kind_breakdown": rrep["kind_breakdown"],
                      "grounded_views": rrep["grounded_views"],
                      "basis_vague": rrep["basis_vague"],
                      "attribution_flagged": rrep["attribution_flagged"],
                      "evidence_refs": rrep["evidence_refs"],
                      "book_themes": rrep["book_themes"],
                      "flagged": rrep.get("flagged", [])}},
        "validation": {"verbatim_rate": 100.0, "viewpoints_kept": len(allvp),
                       "volumes_done": len(vols),
                       "source_distill_sha256": rep.get("source_sha256", ""),
                       "imported_verbatim_rechecked": len(allvp),
                       "merged_into_knowledge_base": False},
    }


def main():
    ap = argparse.ArgumentParser(description="DeepRead lineage 双层书籍蒸馏")
    ap.add_argument("input", nargs="?", help="PDF/EPUB/DOCX/TXT 路径")
    ap.add_argument("--out", default=None, help="输出 lineage_book.json 路径")
    ap.add_argument("--from-existing", default=None, help="从已核验产物目录组装（不重跑模型）")
    ap.add_argument("--title", default="")
    ap.add_argument("--author", default="")
    ap.add_argument("--date", default="")
    ap.add_argument("--tradition", default="china", choices=["china", "west"])
    ap.add_argument("--limit", type=int, default=0, help="只跑前 N 卷（冒烟用）")
    ap.add_argument("--no-ocr", action="store_true")
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")

    if a.from_existing:
        blob = from_existing(a.from_existing)
        out = a.out or os.path.join(a.from_existing, "lineage_book.json")
        json.dump(blob, open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        print("OK 已核验产物 -> %s" % out)
        print("   逐字 %d 条 / 推理 %d 条 / %d 卷 / 逐字回源复核 %d 条"
              % (blob["verbatim_layer"]["stats"]["viewpoints_kept"],
                 blob["reasoning_layer"]["stats"]["core_views"],
                 len(blob["source"]["volumes"]),
                 blob["validation"]["imported_verbatim_rechecked"]))
        return

    if not a.input:
        ap.error("需要 input 或 --from-existing")
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import deepread
    text = deepread.read_any(a.input, ocr=not a.no_ocr)
    title = a.title or os.path.splitext(os.path.basename(a.input))[0]
    out = a.out or os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "reports", "lineage_book.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    prog = out + ".progress.json"
    cfg = {"author": a.author, "date": a.date, "source_file": os.path.basename(a.input),
           "tradition": a.tradition, "limit": a.limit, "progress": prog}
    t0 = time.time()
    blob = run_lineage(deepread, text, title, cfg)
    json.dump(blob, open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("OK %s (%.0fs)" % (out, time.time() - t0))
    print("   逐字 %d 条 / 推理 %d 条 / %d 卷"
          % (blob["verbatim_layer"]["stats"]["viewpoints_kept"],
             blob["reasoning_layer"]["stats"]["core_views"],
             len(blob["source"]["volumes"])))


if __name__ == "__main__":
    main()
