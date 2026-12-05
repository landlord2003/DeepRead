# -*- coding: utf-8 -*-
"""sop7/直蒸快速通道 E2E：短文 deep 两条路径对比（直蒸 vs 完整管线）"""
import os, sys, time, io
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.chdir(os.path.dirname(os.path.abspath(__file__)))


def _tool_text():
    return io.open("_sop7test.py", encoding="utf-8").read()[:0] or _mk()


def _mk():
    parts = []
    for i in range(1, 9):
        parts.append(f"""
## {i}. 决策第{i}步：界定问题边界

混沌工程的第一原则是"先界定稳态"。所谓稳态，是指系统在正常流量下的可观测行为
基线：p99 延迟 120ms、错误率 0.1%、每秒 8000 笔订单。没有基线，实验就无从对照。
2026 年双十一大促前，某支付平台把基线错设为压测值（p99 300ms），导致演练期间
误判了 17 次正常抖动，浪费了两周排查时间。

**实操检查表**：
1. 拉取最近 30 天监控，取 p50/p95/p99 三档；
2. 与业务方确认大促预期流量倍数；
3. 把基线写进演练预案，任何偏离超过 20% 触发熔断。

反面案例：某团队直接在生产环境拔网线，没有预设中止条件，结果订单积压 40 万单。
正面案例：Netflix 的 CHAP 每次注入前自动核对基线，偏离即自动回滚。
""")
    return "".join(parts)


def prog(stage, done, total):
    print(f"  [progress] {stage} {done}/{total}", flush=True)


def run(tag, fast_env):
    os.environ["DEEPREAD_FAST_MAX"] = fast_env
    import importlib
    import deepread
    importlib.reload(deepread)
    text = _mk()
    t0 = time.time()
    md, st = deepread.deepread_text(text, f"混沌工程决策手册（{tag}）",
                                    mode="deep", progress=prog)
    dt = time.time() - t0
    fn = f"reports/_TEST_fast_{tag}.md"
    io.open(fn, "w", encoding="utf-8").write(md)
    print(f"[{tag}] {dt:.0f}s  report {len(md)} 字  read_path={st.get('read_path','-')}"
          f"  nchunks={st.get('nchunks')}", flush=True)
    print("  header:", md.splitlines()[0], flush=True)
    print("  meta:", md.splitlines()[2][:120], flush=True)
    assert "精读方法" in md, "报告头部缺少精读方法标注"
    if fast_env != "0":
        assert st.get("read_path") == "fast", "应走直蒸通道"
        assert "全文直蒸" in md
    else:
        assert st.get("read_path") != "fast", "应走完整管线"
    return dt


if __name__ == "__main__":
    which = sys.argv[1] if len(sys.argv) > 1 else "both"
    if which in ("fast", "both"):
        run("fast", "6000")
    if which in ("full", "both"):
        run("full", "0")
    print("PASS")
