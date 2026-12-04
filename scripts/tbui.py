#!/usr/bin/env python3
"""本地 UI 树读取：给脚本用，零模型 token。

为什么不用 mobile_list_elements_on_screen
------------------------------------------
那是模型侧工具：一次整屏 dump 十几 KB 全进对话历史，且每轮都重发（O(n²)）。
同一棵树的文字锚点（余额、`(n/N)`、按钮 bounds）脚本本地就能读，
模型只需要看脚本压缩后的几行结论。

两条通道
--------
1. `mobilecli dump ui --format json`（mobile-mcp 同款 agent，本机实测稳定）
2. `uiautomator dump /sdcard/..` + `exec-out cat`（部分机型 `/dev/tty` 会被 Killed，
   落文件反而能用；反过来也有机型只有 /dev/tty 可用，所以两条都试）

都不通时抛 DumpUnavailable，调用方回落到像素判据（browse_round 原有逻辑）。
"""

import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

_BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")
_PROGRESS_RE = re.compile(r"[（(]\s*(\d+)\s*/\s*(\d+)\s*[)）]")


class DumpUnavailable(RuntimeError):
    pass


class Node:
    __slots__ = ("text", "desc", "cls", "ref", "x", "y", "w", "h")

    def __init__(self, text="", desc="", cls="", ref="", x=0, y=0, w=0, h=0):
        self.text = text or ""
        self.desc = desc or ""
        self.cls = cls or ""
        self.ref = ref or ""
        self.x, self.y, self.w, self.h = int(x), int(y), int(w), int(h)

    @property
    def label(self):
        return self.text or self.desc

    @property
    def cx(self):
        return self.x + self.w // 2

    @property
    def cy(self):
        return self.y + self.h // 2

    @property
    def right(self):
        return self.x + self.w

    @property
    def bottom(self):
        return self.y + self.h

    def __repr__(self):
        return f"Node({self.label[:24]!r} @{self.cx},{self.cy} {self.w}x{self.h})"


def _find_adb():
    p = shutil.which("adb")
    if p:
        return p
    for cand in (
        os.path.expanduser("~/Library/Android/sdk/platform-tools/adb"),
        os.path.expanduser("~/Android/Sdk/platform-tools/adb"),
        "/usr/local/bin/adb", "/opt/homebrew/bin/adb",
    ):
        if os.path.exists(cand):
            return cand
    sys.exit("找不到 adb：把它放进 PATH，或设置 ANDROID_HOME")


ADB = _find_adb()


def _find_mobilecli():
    p = shutil.which("mobilecli")
    if p:
        return [p]
    pats = [
        os.path.expanduser("~/.npm/_npx/*/node_modules/mobilecli/index.js"),
        "/usr/local/lib/node_modules/mobilecli/index.js",
        "/opt/homebrew/lib/node_modules/mobilecli/index.js",
    ]
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA", os.path.expanduser("~"))
        roaming = os.environ.get("APPDATA", os.path.expanduser("~"))
        pats += [
            os.path.join(local, "npm-cache", "_npx", "*", "node_modules", "mobilecli", "index.js"),
            os.path.join(roaming, "npm", "node_modules", "mobilecli", "index.js"),
            os.path.join(local, "npm", "node_modules", "mobilecli", "index.js"),
        ]
    hits = [f for pat in pats for f in glob.glob(pat)]
    if not hits:
        return None
    hits.sort(key=os.path.getmtime, reverse=True)
    return ["node", hits[0]]


_MOBILECLI = _find_mobilecli()


def _run(cmd, timeout=25):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _dump_mobilecli(serial):
    if not _MOBILECLI:
        raise DumpUnavailable("mobilecli 未安装")
    p = _run(_MOBILECLI + ["dump", "ui", "--device", serial, "--format", "json"])
    if p.returncode != 0:
        raise DumpUnavailable((p.stderr or p.stdout).strip()[:200])
    data = json.loads(p.stdout)
    if data.get("status") != "ok":
        raise DumpUnavailable(f"mobilecli status={data.get('status')}")

    out = []

    def walk(n):
        r = n.get("rect") or {}
        out.append(Node(
            text=n.get("text") or "",
            desc=n.get("label") or "",
            cls=n.get("type") or "",
            ref=n.get("ref") or "",
            x=r.get("x", 0), y=r.get("y", 0),
            w=r.get("width", 0), h=r.get("height", 0),
        ))
        for c in n.get("children") or []:
            walk(c)

    for e in data["data"]["elements"]:
        walk(e)
    return out


def _dump_uiautomator(serial):
    # /dev/tty 在部分机型恒定 Killed，先试落文件
    p = _run([ADB, "-s", serial, "shell", "uiautomator", "dump", "/sdcard/tb_ui.xml"])
    msg = (p.stdout or "") + (p.stderr or "")
    if "dumped to" not in msg and "Killed" not in msg:
        raise DumpUnavailable(msg.strip()[:200])
    raw = _run([ADB, "-s", serial, "exec-out", "cat", "/sdcard/tb_ui.xml"])
    xml_text = raw.stdout
    if not xml_text.startswith("<?xml"):
        raise DumpUnavailable("dump 文件读取失败")
    root = ET.fromstring(xml_text)
    out = []
    for n in root.iter("node"):
        m = _BOUNDS_RE.match(n.get("bounds") or "")
        if not m:
            continue
        l, t, r, b = map(int, m.groups())
        out.append(Node(
            text=n.get("text") or "",
            desc=n.get("content-desc") or "",
            cls=n.get("class") or "",
            x=l, y=t, w=r - l, h=b - t,
        ))
    return out


def dump(serial, tries=3, prefer="auto"):
    """读当前屏 UI 树。返回 Node 列表（含无文字容器节点，调用方自己过滤）。"""
    order = [_dump_mobilecli, _dump_uiautomator] if prefer == "auto" else (
        [_dump_uiautomator] if prefer == "uiautomator" else [_dump_mobilecli])
    errs = []
    for _ in range(tries):
        for fn in order:
            try:
                nodes = fn(serial)
                if nodes:
                    return nodes
            except Exception as e:  # noqa: BLE001  两种通道都可能临时失败
                errs.append(f"{fn.__name__}: {e}")
        time.sleep(1.0)
    raise DumpUnavailable("; ".join(errs[-3:]) or "未知原因")


# ---------------- 常用取数 ----------------

def with_text(nodes):
    return [n for n in nodes if n.label.strip()]


def find(nodes, *needles):
    """label 包含任一 needle 的节点（按视觉顺序 y,x 排序）。"""
    hits = [n for n in nodes if any(k in n.label for k in needles)]
    return sorted(hits, key=lambda n: (n.y, n.x))


def first_text(nodes, *needles):
    hits = find(nodes, *needles)
    return hits[0].label if hits else None


def progress_of(text):
    """'发现精选好物(0/15)' -> (0, 15)；没有进度返回 None。"""
    m = _PROGRESS_RE.search(text or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def rows_with_progress(nodes):
    return [n for n in nodes if progress_of(n.label)]


def is_task_list(nodes):
    """任务弹层判据：整屏 ≥2 行带 (n/N)。

    比像素判据稳：各行按钮配色随模块变（红/绿/橙），还会因「已完成」置灰断开，
    而 (n/N) 文字是弹层独有的结构特征。落地页（详情/feeds/会场）没有这种行。
    """
    return len(rows_with_progress(nodes)) >= 2


def balance_line(nodes, patterns):
    """按给定正则列表抓页面上的数字锚点，返回去重后的 label 列表。"""
    out = []
    for n in nodes:
        lab = n.label
        for pat in patterns:
            if re.search(pat, lab):
                out.append(lab)
                break
    seen, uniq = set(), []
    for s in out:
        if s not in seen:
            seen.add(s)
            uniq.append(s)
    return uniq


def screen_size(serial):
    out = _run([ADB, "-s", serial, "shell", "wm", "size"]).stdout
    dims = out.strip().splitlines()[-1].split(":")[-1].strip().split("x")
    return int(dims[0]), int(dims[1])


# ---------------- 截图 OCR（弹层 dump 冻结时的兜底通道） ----------------

class OcrUnavailable(DumpUnavailable):
    """本机没有可用的 OCR 后端（平台不支持 / 引擎缺失），不是临时失败。"""


_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))

# 形如「浏 览 15 秒」的逐词空格会把中文关键词拆开，分类前先去掉 CJK 相邻空白
_CJK_GAP = re.compile(r"(?<=[\u4e00-\u9fff])\s+|\s+(?=[\u4e00-\u9fff])")


def _ocr_mac(png_path):
    jxa = os.path.join(_SCRIPTS_DIR, "ocr_text.jxa")
    try:
        p = _run(["/usr/bin/osascript", "-l", "JavaScript", jxa, png_path], timeout=40)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise DumpUnavailable(f"osascript 不可用: {e}")
    if p.returncode != 0:
        raise DumpUnavailable((p.stderr or p.stdout).strip()[:200])
    return json.loads(p.stdout.strip() or "[]")


def _ocr_windows(png_path):
    ps1 = os.path.join(_SCRIPTS_DIR, "ocr_text.ps1")
    out = png_path + ".ocr.json"
    try:
        p = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", ps1, png_path, out],
            capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise OcrUnavailable(f"powershell 不可用: {e}")
    if p.returncode != 0 or not os.path.exists(out):
        raise OcrUnavailable((p.stderr or p.stdout).strip()[:200] or "Windows OCR 失败")
    try:
        with open(out, encoding="utf-8-sig") as fh:
            return json.load(fh)
    finally:
        try:
            os.remove(out)
        except OSError:
            pass


def read_ocr(png_path, w, h):
    """截图 OCR，返回 Node 列表（文字 + 像素框位，左上原点）。

    弹层内部滚动后 mobilecli / uiautomator 的树会冻结在滚动前，此时这是唯一
    能读到滚动后新行文字的通道。只给冻结兜底用，不进热路径：一次约 1~3 秒。
    后端按平台选：macOS 用 Vision（ocr_text.jxa），Windows 用系统自带
    Windows.Media.Ocr（ocr_text.ps1 / PowerShell）；都没有抛 OcrUnavailable。
    """
    if sys.platform == "darwin":
        items = _ocr_mac(png_path)
    elif sys.platform.startswith("win"):
        items = _ocr_windows(png_path)
    else:
        raise OcrUnavailable(f"无 OCR 后端（{sys.platform}）：仅支持 macOS / Windows")
    out = []
    for it in items:
        text = _CJK_GAP.sub("", it["t"] or "")
        if not text.strip():
            continue
        out.append(Node(
            text=text,
            x=int(it["bx"] * w),
            y=int((1.0 - it["by"] - it["bh"]) * h),
            w=int(it["bw"] * w), h=int(it["bh"] * h),
        ))
    return out


if __name__ == "__main__":  # 调试：python3 tbui.py <serial>
    serial = sys.argv[1] if len(sys.argv) > 1 else "2KE0219B16002658"
    t0 = time.time()
    for n in with_text(dump(serial)):
        print(f"{n.cx:5d},{n.cy:5d} {n.w:4d}x{n.h:<4d} {n.label[:60]}")
    print(f"-- {time.time() - t0:.1f}s", file=sys.stderr)
