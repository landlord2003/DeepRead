# -*- coding: utf-8 -*-
"""真实文档 deep 实测：量子威胁（短文直蒸）/ SOP（method 结构验证）/ 哈耶克（3.5万学长文）"""
import io, os, re, sys, time

os.chdir(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

DOCS = {
    "quantum": r"E:\Workbuddy\Claw\08-文章笔记\量子威胁真相：比特币的真实风险与防御路线.md",
    "sop": r"E:\Workbuddy\Claw\08-文章笔记\一周啃完一本书： 7 天深度阅读 SOP（附全套 Prompt ）.md",
    "hayek": r"E:\Workbuddy\Claw\08-文章笔记\从哈耶克到阿西莫格鲁.md",
}
STRIP_HEADS = ("## 📌 要点解析", "## 摘要", "## 要点", "## 章节", "## 标签")


def strip_note(md):
    md = re.sub(r"\A---\n.*?\n---\n", "", md or "", flags=re.S)   # frontmatter
    out, skip = [], False
    for ln in md.splitlines():
        if any(ln.startswith(h) for h in STRIP_HEADS):
            skip = True
            continue
        if skip and (ln.strip() == "---" or (ln.startswith("#") and not any(
                ln.startswith(h) for h in STRIP_HEADS))):
            skip = False
        if not skip:
            out.append(ln)
    s = "\n".join(out)
    s = re.sub(r"^!\[.*$", "", s, flags=re.M)
    s = re.sub(r"\[([^\]]{1,60}?)\]\(https?://[^)]+\)", r"\1", s)
    s = re.sub(r"^> ?(原文|原文链接|来源链接)[:：].*$", "", s, flags=re.M)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def prog(stage, done, total):
    print(f"  [p] {stage} {done}/{total}", flush=True)


def run(key, no_cache=False):
    import deepread
    if no_cache:
        assert os.environ.get("DEEPREAD_NO_CACHE") == "1", \
            "no_cache=True 须在启动进程前设 DEEPREAD_NO_CACHE=1（缓存开关在调用时读环境变量）"
    text = strip_note(io.open(DOCS[key], encoding="utf-8").read())
    title = os.path.basename(DOCS[key]).rsplit(".", 1)[0]
    print(f"=== {key}: {len(text)} 字 ===", flush=True)
    d, conf, method = deepread.classify_text(text)
    print(f"分类: {d}（{conf} · {method}）", flush=True)
    t0 = time.time()
    md, st = deepread.deepread_text(text, title, mode="deep", progress=prog)
    dt = time.time() - t0
    fn = f"reports/_TEST_real_{key}.md"
    io.open(fn, "w", encoding="utf-8").write(md)
    heads = re.findall(r"^## .+$", md, re.M)
    print(f"[{key}] {dt:.0f}s 报告{len(md)}字 dtype={st.get('dtype')} "
          f"path={'fast' if st.get('read_path')=='fast' else 'pipeline'}", flush=True)
    for h in heads:
        print("   ", h[:50], flush=True)
    return md


if __name__ == "__main__":
    which = sys.argv[1] if len(sys.argv) > 1 else "quantum"
    if which == "quantum":
        md = run("quantum")
        assert "全文直蒸" in md, "quantum 应走直蒸"
    elif which == "sop":
        md = run("sop", no_cache=True)
        assert "方法框架全景" in md, "SOP 报告缺方法框架全景节"
        assert "模板与提示词库" in md, "SOP 报告缺模板与提示词库节"
        assert "方法论/实操" in md, "SOP 未按 method 类型成稿"
        assert "Day" in md or "第1天" in md or "第一天" in md, "7 天结构未还原"
    elif which == "hayek":
        md = run("hayek")
        import deepread as _dr
        txt = strip_note(io.open(DOCS["hayek"], encoding="utf-8").read())
        outline = _dr.extract_outline(txt)
        subs = re.findall(r"^###\s+(.+?)\s*$", md, re.M)
        assert len(subs) >= len(outline), \
            f"逐章覆盖不足：仅 {len(subs)} 节 / 骨架 {len(outline)} 节"
        gap = _dr._outline_gap(md, txt)
        assert not gap, f"章节遗漏：{gap}"
        assert "章节覆盖自检" not in md, "仍有覆盖告警（章卡未装配完整）"
        assert "可检验的判断与反证条件" in md
        assert "结语" in md, "结语未覆盖"
        for term in ("分段小结", "数据清单", "预筛原文段落", "原文段",
                     "章卡", "中略"):
            assert term not in md, f"内部术语泄漏：{term}"
    print("PASS", which)
