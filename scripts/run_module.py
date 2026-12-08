#!/usr/bin/env python3
"""整模块执行器：解析任务列表 -> 选 BROWSE 行 -> 连做若干轮 -> 文本对账 -> 换下一行。

模型只需要做两件事：进到任务弹层、跑这一条命令、读最后的 JSON。
列表解析、点击、形态分流、静置/滑动、逐次 BACK、进度回读、写日志全在进程内完成，
中途不回传截图、不回传整屏元素树。

用法
----
    python3 scripts/run_module.py --device <serial> --run-dir <dir> \
      --module 芭芭农场 --module-key farm --max-rounds 24 --per-pick 2

输出（单行 JSON）：
    {"rounds":12,"ok":12,"slots":[{"name":"发现精选好物","progress":"8/15","rounds":6}],
     "skipped":[{"title":"百亿补贴…","reason":"OTHER:下单"}],"stopped":"EXHAUSTED","secs":512}

边界
----
- 只跑分类器判为 BROWSE 且 n<N 的行；其余原样跳过并汇报理由。
- 单槽位连续 2 轮进度不动 -> 拉黑该槽位；全局连续 3 轮失败 -> 停。
- 验证码 / 离开淘宝 / 账号登录 -> 立即停，不重试。
- 弹层滚动后 dump 冻结（画面动了、行一字不差）-> 截图 OCR 重新识屏继续，
  不按旧坐标点；OCR 也读不出可做的行才收尾。本机没有 OCR 后端
  （macOS Vision / Windows.Media.Ocr 之外的平台）时退回旧行为，停手记 LIST_FROZEN。
"""

import argparse
import json
import os
import random
import re
import subprocess
import sys
import time
from datetime import datetime
from types import SimpleNamespace

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPTS_DIR)

import task_list as tl  # noqa: E402
import tbui  # noqa: E402
from browse_round import (ADB, Device, back_until_layer, button_centers,  # noqa: E402
                          do_round, swipe_batch)
from log_task import load_tasks, write_report  # noqa: E402

try:
    from PIL import ImageChops
except ImportError:  # pragma: no cover
    ImageChops = None

STOP_STATUS = {"ALERT", "LEFT_APP", "CAPTCHA", "SWIPE_FAIL"}


def row_sig(rows):
    return [(r.title, r.tap[1]) for r in rows if r.progress and r.tap]


def avoided(row, keys):
    return any(k and k in row.title for k in keys or [])


def match_row(rows, row):
    """同槽位按标题前缀匹配；别的行顶到同一 y 不算——那是点错行的入口。

    换名的槽位按「消失」处理，由下一轮重新读列表选行，宁可停也不误认。
    """
    return next((x for x in rows if x.tap and x.title[:8] == row.title[:8]), None)


_BAL_RE = re.compile(r"肥料(\d{4,})")
_CANSHI_RE = re.compile(r"可施肥(\d+)次")
_NUM_RE = re.compile(r"\d{3,}")


def panel_anchors(nodes, w, h):
    """余额类即时锚点：金币顶栏数字 / 农场肥料数与可施肥次数。

    (n/N) 行文案有显示缓存，回列表那刻常还是旧值；余额随任务即时刷新。
    弹层顶部的「完成进度 x/y」是每日累计奖励轨，不是任务总进度，不能当
    入账依据（2026-12-04 用户确认）。余额只在 OR 里加分，不单独判失败。
    """
    bal, fert = None, None
    for n in nodes or []:
        lab = n.label.strip()
        if bal is None:
            m = _BAL_RE.search(lab)   # 农场：肥料数可能在正文任意位置
            if m:
                bal = int(m.group(1))
            elif n.y < h * 0.12 and n.x < w * 0.75 and _NUM_RE.fullmatch(lab):
                bal = int(lab)        # 金币：顶栏纯数字
        if fert is None:
            m = _CANSHI_RE.search(lab)
            if m:
                fert = int(m.group(1))  # 农场肥料文案有缓存时看这个
    return {"bal": bal, "fert": fert}


def anchor_hit(base, now):
    """余额类锚点比开跑前变大 → 本轮已入账。返回 'bal' / 'fert' / None。"""
    if not base or not now:
        return None
    for k in ("bal", "fert"):
        a, b = base.get(k), now.get(k)
        if a is not None and b is not None and b > a:
            return k
    return None


def confirm_progress(args, row, start_n, tries=3, base=None, w=1080, h=2400):
    """每轮结束后回读面板确认入账：行 (n/N) 或余额/总进度任一推进即算。

    返回 (row2, rows, hit)：row2=None 且 rows 非空 = 该行消失；rows 为空 =
    弹层不在屏上——绝不能当成「做满」（旧逻辑这样把离开弹层记成了 N/N）。
    """
    row2, rows, hit = None, None, None
    for i in range(tries):
        if i:
            time.sleep(0.8 if i == 1 else 1.8)
        after = read_rows(args)
        if after is None:
            continue
        rows, nodes = after
        if not rows:
            return None, rows, None
        row2 = match_row(rows, row)
        hit = anchor_hit(base, panel_anchors(nodes, w, h))
        if hit or row2 is None or (row2.progress and row2.n > start_n):
            return row2, rows, hit
    return row2, rows, hit


def pending_verdict(rows, pending, now=None):
    """挂起轮的延迟复核（平台入账滞后可达数十秒，即时轮询常来不及）。

    返回 (verdict, row2, why)：advanced / done_gone / fail / lost；
    why 是确认依据（n / bal / fert / gone），写进日志备查。
    """
    if not rows:
        return "lost", None, None
    row = pending["row"]
    row2 = match_row(rows, row)
    hit = anchor_hit(pending.get("base"), now)
    if row2 is None:
        if hit:
            return "advanced", None, hit
        return ("done_gone" if row.total == 0 or row.n >= row.total - 1 else "fail"), None, "gone"
    if row2.progress and row2.n > pending["start_n"]:
        return "advanced", row2, "n"
    if hit:
        return "advanced", row2, hit
    return "fail", row2, None


def list_moved(im_a, im_b, thresh=0.05):
    """弹层滚动是否真的动了：只比列表主体区（静态时实测 0.0% 变化）。"""
    if ImageChops is None:
        return False
    box = (0, int(im_a.height * 0.28), im_a.width, int(im_a.height * 0.95))
    d = ImageChops.difference(im_a.crop(box), im_b.crop(box))
    px = list(d.getdata())
    changed = sum(1 for r, g, b in px if r + g + b > 30)
    return changed / max(1, len(px)) > thresh


def make_cfg(args, w, h, batch):
    def pairs(s, default):
        if not s.strip():
            return default
        return [tuple(int(v) for v in p.replace(" ", "").split(","))
                for p in s.split(";") if p.strip()]

    return SimpleNamespace(
        batch=batch, run_dir=args.run_dir,
        settle=args.settle, static_min=args.static_min, static_max=args.static_max,
        search_wr=0.86,
        back_tries=3, swipes_min=args.swipes_min, swipes_max=args.swipes_max,
        tap_x=None,
        words=pairs(args.words, [(int(w * 0.255), int(h * r)) for r in (0.533, 0.635, 0.733, 0.833)]
                    + [(int(w * 0.734), int(h * r)) for r in (0.533, 0.635, 0.733, 0.833)]),
        cards=pairs(args.cards, [(int(w * 0.255), int(h * 0.325)), (int(w * 0.734), int(h * 0.325)),
                                 (int(w * 0.255), int(h * 0.65)), (int(w * 0.734), int(h * 0.65))]),
    )


def read_rows(args):
    last = None
    for _ in range(3):
        try:
            return tl.parse(args.device, args.module_key)
        except tbui.DumpUnavailable as e:
            last = e
            time.sleep(3)
    print(json.dumps({"error": f"dump 不可用: {last}"}, ensure_ascii=False))
    return None


def find_slot(slots, row):
    """同一槽位可能轮换标题：先按标题前缀，再按点击位置就近匹配。"""
    key = row.title[:8]
    for s in slots:
        if s["key"] == key:
            return s
    for s in slots:
        if s.get("y") and abs(s["y"] - (row.tap[1] if row.tap else -999)) <= 70:
            return s
    return None


def pick_row(todo, slots):
    """选第一个未拉黑的待办行，返回 (row, slot)。"""
    for r in todo:
        s = find_slot(slots, r)
        if s is None or not s["black"]:
            return r, s
    return None, None


def pick_ocr_row(im, png_path, args, slots, w, h):
    """dump 冻结兜底：截图 OCR 识屏，返回第一个可做且未被拉黑的行。

    滚动后的新行只存在于像素里（旧树里没有），所以这里从截图重建 Node，
    复用同一套配对 + 分类规则；按钮位置再和像素色块列对一遍，防止 OCR 框位飘了。
    返回 "UNAVAILABLE" 表示本机没有 OCR 后端（此时调用方按旧行为停手）。
    """
    try:
        nodes = tbui.read_ocr(png_path, w, h)
    except tbui.OcrUnavailable as e:
        print(json.dumps({"ocr_unavailable": str(e)[:120]}, ensure_ascii=False), flush=True)
        return "UNAVAILABLE"
    except tbui.DumpUnavailable as e:
        print(json.dumps({"ocr_fail": str(e)[:120]}, ensure_ascii=False), flush=True)
        return None
    rows = tl.parse_nodes(nodes, args.module_key, w, h)
    ys = button_centers(im)
    for r in rows:
        if not (r.todo and r.tap):
            continue
        if avoided(r, getattr(args, "avoid", None)):
            continue
        s = find_slot(slots, r)
        if s is not None and s["black"]:
            continue
        if not (h * 0.30 <= r.tap[1] <= h * 0.90):
            continue
        if not any(abs(y - r.tap[1]) <= 26 for y in ys):
            continue
        return r, s
    return None


def log_round(args, name, progress, result, seconds, note):
    tasks_log = os.path.join(args.run_dir, "tasks.jsonl")
    tasks = load_tasks(tasks_log)
    tasks.append({
        "at": datetime.now().isoformat(timespec="seconds"),
        "module": args.module, "name": name,
        "verdict": "BROWSE", "result": result,
        "seconds": int(round(seconds)), "progress": progress, "note": note,
    })
    with open(tasks_log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(tasks[-1], ensure_ascii=False) + "\n")


def main():
    ap = argparse.ArgumentParser(description="整模块浏览任务执行器（单进程，只回 JSON）")
    ap.add_argument("--device", required=True)
    ap.add_argument("--run-dir", required=True)
    ap.add_argument("--module", required=True, help="记账用模块名，如 芭芭农场 / 淘金币")
    ap.add_argument("--module-key", default="", help="分类器键 farm/coins/...；留空按 --module 猜")
    ap.add_argument("--max-rounds", type=int, default=30)
    ap.add_argument("--max-minutes", type=float, default=45)
    ap.add_argument("--max-scrolls", type=int, default=3, help="连续滚动找任务的上限（冻结时也计数）")
    ap.add_argument("--per-pick", type=int, default=2, help="每选中一行连做几轮再重读列表")
    ap.add_argument("--static-min", type=float, default=15.0)
    ap.add_argument("--static-max", type=float, default=30.0)
    ap.add_argument("--settle", type=float, default=5.2)
    ap.add_argument("--swipes-min", type=int, default=8)
    ap.add_argument("--swipes-max", type=int, default=12)
    ap.add_argument("--words", default="")
    ap.add_argument("--cards", default="")
    ap.add_argument("--rest-min", type=float, default=1.0)
    ap.add_argument("--rest-max", type=float, default=6.0)
    ap.add_argument("--avoid", default="", help="逗号分隔的标题关键词黑名单（如 天猫），命中跳过不点")
    args = ap.parse_args()
    args.avoid = [k.strip() for k in args.avoid.split(",") if k.strip()]

    args.run_dir = os.path.abspath(args.run_dir)
    args.module_key = args.module_key or ("coins" if "金币" in args.module else
                                          "farm" if "农场" in args.module else "")
    w, h = tbui.screen_size(args.device)
    dev = Device(args.device, args.run_dir, w, h)

    t0 = time.time()
    rounds_total, ok_total, batch, scrolls = 0, 0, 0, 0
    slots, skipped, stopped = [], [], None
    fails_global = 0
    pending = None      # 已执行但未确认入账的一轮，下一轮开跑前挂起复核

    def elapsed():
        return time.time() - t0

    while True:
        if rounds_total >= args.max_rounds:
            stopped = "MAX_ROUNDS"
            break
        if elapsed() > args.max_minutes * 60:
            stopped = "MAX_MINUTES"
            break

        parsed = read_rows(args)
        if parsed is None:
            stopped = "DUMP_UNAVAILABLE"
            break
        rows, nodes = parsed

        if pending:
            # 平台入账滞后可达数十秒：隔 6~12 秒再读一次，确认没涨再记失败
            time.sleep(random.uniform(6, 12))
            re = read_rows(args)
            if re is None:
                stopped = "DUMP_UNAVAILABLE"
                break
            rows, nodes = re
            verdict, row2, why = pending_verdict(
                rows, pending, panel_anchors(nodes, w, h))
            p_slot, p_row = pending["slot"], pending["row"]
            if verdict == "advanced":
                ok_total += 1
                fails_global = 0
                p_slot["rounds"] += 1
                p_slot["fails"] = 0
                if row2 is not None:
                    p_slot["last"], p_slot["total"] = row2.n, row2.total
                    prog_txt = f"{row2.n}/{row2.total}"
                else:
                    p_slot["last"] = p_row.total
                    prog_txt = f"{p_row.total}/{p_row.total}"
                log_round(args, p_slot["name"], prog_txt, "完成",
                          pending["stay"],
                          f"{pending['form']}形态，脚本内执行（延迟复核确认：{why}）")
            elif verdict == "done_gone":
                ok_total += 1
                p_slot["rounds"] += 1
                p_slot["last"] = p_row.total
                log_round(args, p_slot["name"], f"{p_row.total}/{p_row.total}", "完成",
                          pending["stay"],
                          f"{pending['form']}形态，脚本内执行（行消失复核确认）")
            elif verdict == "lost":
                log_round(args, p_slot["name"], f"{p_row.n}/{p_row.total}", "失败",
                          pending["stay"], f"{pending['form']}形态执行后不在任务列表")
                stopped = "LEFT_LIST"
            else:
                p_slot["fails"] += 1
                fails_global += 1
                log_round(args, p_slot["name"], f"{p_row.n}/{p_row.total}", "失败",
                          pending["stay"], f"{pending['form']}形态进度未推进（轮询+延迟复核）")
                if p_slot["fails"] >= 2:
                    p_slot["black"] = True
                elif fails_global >= 3:
                    stopped = "ROW_FAILED"
            pending = None
            if stopped:
                break
        for r in rows:
            if r.verdict == "SKIP" and r.title not in [s["title"] for s in skipped]:
                skipped.append({"title": r.title, "reason": r.reason})
            elif r.todo and avoided(r, args.avoid) and r.title not in [s["title"] for s in skipped]:
                skipped.append({"title": r.title, "reason": "AVOID:名单"})

        ocr_pick = False
        todo = [r for r in rows if r.todo and r.tap and not avoided(r, args.avoid)]
        row, slot = pick_row(todo, slots)
        if row is None:
            scrolls += 1
            sig_before = row_sig(rows)
            im_before = dev.grab(f"scroll{scrolls}_pre.png")
            rc = swipe_list(dev, args)
            if rc:
                stopped = f"SWIPE_FAIL({rc})"
                break
            time.sleep(1.4)
            png_after = os.path.join(dev.shots, f"scroll{scrolls}_post.png")
            im_after = dev.grab(f"scroll{scrolls}_post.png")
            parsed2 = read_rows(args)
            # 农场/金币弹层滚动后 dump 会整块返回旧树（2026-12-04 复验：画面变 31.9%、
            # 行坐标一字不差，小行程滑动同样冻结）。旧树里没有新滚出来的行，
            # 改用截图 OCR 兜底重新识屏，读到可做的行就接着干；OCR 也没有才收尾。
            frozen = (parsed2 and row_sig(parsed2[0]) == sig_before
                      and list_moved(im_before, im_after))
            if frozen:
                pick = pick_ocr_row(im_after, png_after, args, slots, w, h)
                if pick == "UNAVAILABLE":
                    # 本机没有 OCR 后端（非 macOS/Windows）：退回旧行为，停手交人工
                    stopped = "LIST_FROZEN"
                    break
                if pick is None:
                    if scrolls >= args.max_scrolls:
                        stopped = "EXHAUSTED"
                        break
                    continue
                row, slot = pick
                ocr_pick = True
                scrolls = 0
            else:
                if scrolls >= args.max_scrolls:
                    stopped = "EXHAUSTED"
                    break
                continue

        if slot is None:
            slot = {"key": row.title[:8], "name": row.title, "y": row.tap[1],
                    "total": row.total, "last": row.n, "rounds": 0, "fails": 0,
                    "black": False}
            slots.append(slot)
        scrolls = 0

        slot["y"] = row.tap[1]
        # 开跑前的余额 / 总进度基线：轮后任一变大即确认入账，不必等 (n/N) 文案刷新。
        # OCR 兜底选出的行背后是冻结的旧树，基线置空（退回只看 n/N）。
        base = None if ocr_pick else panel_anchors(nodes, w, h)
        for k in range(args.per_pick):
            if rounds_total >= args.max_rounds or elapsed() > args.max_minutes * 60:
                break
            batch += 1
            start_n = row.n
            cfg = make_cfg(args, w, h, batch)
            cfg.tap_x = row.tap[0]
            r = do_round(dev, k + 1, row.tap[1], cfg, None)
            rounds_total += 1
            status = r["status"]
            form = r.get("form", "-")

            if status in STOP_STATUS:
                log_round(args, slot["name"], f"{row.n}/{row.total}", "失败",
                          r.get("stay", 0), f"{form}形态未完成（{status}）")
                stopped = status
                break

            row2, rows_now, hit = confirm_progress(args, row, start_n,
                                                   base=base, w=w, h=h)
            if rows_now is None:
                log_round(args, slot["name"], f"{row.n}/{row.total}", "失败",
                          r.get("stay", 0), f"{form}形态执行后回读失败（dump 不可用）")
                stopped = "DUMP_UNAVAILABLE"
                break
            if not rows_now:
                # 弹层不在屏上：补一次回弹层再审，仍不在就停；绝不把「读不到行」记成做满
                if back_until_layer(dev, f"b{batch}rec", None, tries=2) is not None:
                    row2, rows_now, hit = confirm_progress(args, row, start_n, tries=2,
                                                           base=base, w=w, h=h)
                if not rows_now:
                    log_round(args, slot["name"], f"{row.n}/{row.total}", "失败",
                              r.get("stay", 0), f"{form}形态执行后不在任务列表")
                    stopped = "LEFT_LIST"
                    break

            if row2 is None:
                # 弹层在线、该行彻底消失才认「做满」；读数还差两次以上则不认，
                # 防止「重排 + 换名」把别人的行消失记成本槽位做满
                if row.total == 0 or row.n >= row.total - 1 or hit:
                    ok_total += 1
                    slot["rounds"] += 1
                    slot["last"] = row.total
                    log_round(args, slot["name"], f"{row.total}/{row.total}", "完成",
                              r.get("stay", 0),
                              f"{form}形态，脚本内执行，第{slot['rounds']}轮做满 {row.total}/{row.total}"
                              f"（行消失{('，' + hit + ' 确认') if hit else ''}）")
                else:
                    slot["fails"] += 1
                    fails_global += 1
                    log_round(args, slot["name"], f"{row.n}/{row.total}", "失败",
                              r.get("stay", 0),
                              f"{form}形态行消失但读数是 {row.n}/{row.total}，未确认做满")
                    if slot["fails"] >= 2:
                        slot["black"] = True
                    elif fails_global >= 3:
                        stopped = "ROW_FAILED"
                break

            n_ok = row2.progress and row2.n > start_n
            advanced = n_ok or bool(hit)
            if advanced:
                ok_total += 1
                fails_global = 0
                slot["rounds"] += 1
                slot["fails"] = 0
                slot["last"] = row2.n
                slot["total"] = row2.total
                done = row2.progress and row2.n >= row2.total
                via = "" if n_ok else f"（余额锚点确认：{hit}）"
                log_round(args, slot["name"], f"{row2.n}/{row2.total}", "完成",
                          r.get("stay", 0),
                          f"{form}形态，脚本内执行" + via
                          + (f"，第{slot['rounds']}轮做满 {row2.total}/{row2.total}" if done else ""))
                row = row2
                if done:
                    break
            else:
                # 未推进不立即判死：入账可能滞后数十秒，先挂起，
                # 下一轮选行前隔 6~12 秒复核，确认没涨再记失败、再考虑拉黑
                pending = {"slot": slot, "row": row, "start_n": start_n,
                           "form": form, "stay": r.get("stay", 0), "base": base}
                break

        if stopped:
            break
        time.sleep(max(args.rest_min, random.uniform(args.rest_min, args.rest_max)))

    meta = {}
    meta_path = os.path.join(args.run_dir, "meta.json")
    if os.path.exists(meta_path):
        with open(meta_path, encoding="utf-8") as fh:
            meta = json.load(fh)
    try:
        write_report(os.path.join(args.run_dir, "report.md"), meta,
                     load_tasks(os.path.join(args.run_dir, "tasks.jsonl")))
    except Exception:  # noqa: BLE001
        pass

    out = {
        "rounds": rounds_total, "ok": ok_total,
        "slots": [{k: s[k] for k in ("name", "last", "total", "rounds", "black")} for s in slots],
        "skipped": skipped[:8],
        "stopped": stopped, "secs": round(elapsed(), 1),
    }
    print(json.dumps(out, ensure_ascii=False), flush=True)
    return 0


def swipe_list(dev, args):
    """列表滚到底：慢速长行程，只推弹层自身。"""
    return swipe_batch(dev, args.run_dir, 1, 1, dist=(780, 820), dur=(760, 1000))


if __name__ == "__main__":
    sys.exit(main())
