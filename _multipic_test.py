# -*- coding: utf-8 -*-
"""8 张分页图片 → 合并 OCR → 一篇 deep 精读，端到端实测。"""
import json
import os
import time
import urllib.parse
import urllib.request

BASE = "http://127.0.0.1:8790"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
SRC = os.environ.get("DEEPREAD_TEST_PIC_DIR", "D:/语料夹/认知")
PREFIX = os.environ.get("DEEPREAD_TEST_PIC_PREFIX", "耶鲁：去执行而不是构建")
NAMES = [PREFIX + ".jpg"] + ["%s-%d.jpg" % (PREFIX, i) for i in range(1, 8)]
BOUND = "----DeepReadMultiPicBoundary"

T0 = time.time()
body = b""


def add_field(k, v):
    global body
    body += ("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
             % (BOUND, k, v)).encode("utf-8")


MODE = os.environ.get("DEEPREAD_TEST_MODE", "deep")
add_field("mode", MODE)
add_field("critique", "0")
add_field("story", "1")
add_field("merge", "1")
for fn in NAMES:
    blob = open(os.path.join(SRC, fn), "rb").read()
    body += ("--%s\r\nContent-Disposition: form-data; name=\"file\"; "
             "filename=\"%s\"\r\nContent-Type: image/jpeg\r\n\r\n"
             % (BOUND, fn)).encode("utf-8") + blob + b"\r\n"
body += ("--%s--\r\n" % BOUND).encode("utf-8")

req = urllib.request.Request(
    BASE + "/api/batch", data=body,
    headers={"Content-Type": "multipart/form-data; boundary=" + BOUND})
j = json.loads(OPENER.open(req, timeout=3600).read().decode("utf-8"))
print("SUBMIT", json.dumps(j, ensure_ascii=False)[:400], flush=True)
if j.get("error"):
    raise SystemExit(j["error"])
bid = j["id"]

while True:
    time.sleep(15)
    try:
        st = json.loads(OPENER.open(
            BASE + "/api/batch/status?id=" + bid, timeout=30).read().decode("utf-8"))
    except Exception as e:          # 偶发 socket 10013/10054 不该中断整轮实测
        print("POLL retry:", e, flush=True)
        continue
    it = st["items"][0]
    print("POLL", round(time.time() - T0), "s", st["state"], it.get("stage"),
          it.get("sdone"), "/", it.get("stotal"), flush=True)
    if st["state"] == "done":
        print("FINAL", json.dumps(it, ensure_ascii=False)[:900], flush=True)
        if it.get("state") != "done":
            raise SystemExit("task failed: " + str(it.get("error")))
        break

fname = urllib.parse.quote(it["file"])
raw = OPENER.open(BASE + "/api/file?name=" + fname, timeout=30).read().decode("utf-8")
try:
    obj = json.loads(raw)
    md = obj["md"] if isinstance(obj, dict) and "md" in obj else raw
except json.JSONDecodeError:
    md = raw
default_out = ("E:/Workbuddy/DeepRead/reports/耶鲁_去执行去构建_精读.md" if MODE == "deep"
               else "E:/Workbuddy/DeepRead/reports/想赚100万_六小时闭环_蒸馏.md")
out = os.environ.get("DEEPREAD_TEST_OUT", default_out)
open(out, "w", encoding="utf-8").write(md)
print("SAVED", out, len(md), "chars", "elapsed", round(time.time() - T0), "s", flush=True)
print("DISTILL_DIR", it.get("distill_dir"), "SKILL_FILES", it.get("skill_files"),
      flush=True)
