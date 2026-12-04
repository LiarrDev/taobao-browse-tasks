#!/usr/bin/env python3
"""浏览轮次执行器：点任务行的按钮列 -> 判落地形态 -> 按形态浏览 -> 回任务弹层。

只做浏览类。绝不下单／加购／关注／授权／安装／离开淘宝；命中验证弹窗立即停手。

处理的落地形态（每轮重判，不沿用上一轮）：
    STATIC        详情页 / 整屏内容流       -> 静置 N 秒不滑动 -> BACK
    IRP           拍立淘双列图片结果页      -> 停留 6 秒 -> BACK
    SEARCH        TMS「搜索有福利」中间页 / 原生搜索门
                  -> 点「搜索发现」中性品类词 -> 结果页滑 1 次 -> 点普通商品卡
                  -> 详情静置 N 秒 -> 逐次 BACK 判落点回弹层
    GRID/GRID>DETAIL  网格 / 会场 / feeds -> 试点卡进详情，进不去改长行程慢推
    UNKNOWN       未知容器 -> 停手，留证交人工

两种用法（同一份实现）：
    一批一调用（默认，低 token）：
      python3 scripts/browse_round.py --device <serial> --run-dir <dir> \
        --y 1989 --rounds 2 --batch 1 --module 淘金币 \
        --name "搜一搜你心仪的宝贝" --progress-from 0/4 --expect-ys 922,1136,..."
    单轮试探：--rounds 1，会在结束回读 (n/N) 与余额并输出 verify 字段。

本脚本**不判断这一行是什么任务**——y 必须由调用方从 tasks/task_list 确认是 BROWSE 行；
弹层每轮会重排，跨轮不能沿用旧 y。

批次结束输出（单行 JSON）：
    {"batch":1,"rounds":[{"n":1,"form":"STATIC","status":"OK","stay":18.4}],
     "ok":2,"stopped":null,"verify":{"progress":"3/5","advanced":true},
     "sheet":null,"log":{"done":2}}

判定口径不变：脚本只保证「按形态把停留做够并回到弹层」；
是否真入账由回读确认——批次内每轮完成后先回读同一行（轮询 2 次），
分子没动的轮次不记完成、也不在未确认的槽位上继续点，
stopped 会出现 NOT_CONFIRMED / LEFT_LIST / ROW_GONE / ROW_MOVED / NOT_ON_LIST。

前置闸门：点之前先确认当前屏还是任务弹层（像素色块列 + (n/N) 文本双判据），
不在弹层就返回 NOT_ON_LIST 拒点；白底 TMS 页按文字复核是不是搜索门，
不是就返回 MISFORM。两者都不做停留，交给调用方回读/重试。
"""

import argparse
import json
import os
import random
import shutil
import subprocess
import sys
import time
from datetime import datetime
from io import BytesIO

try:
    from PIL import Image
except ImportError:  # pragma: no cover
    sys.exit("需要 Pillow：python3 -m pip install pillow")

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
KEEPALIVE = os.path.join(SCRIPTS_DIR, "keepalive_swipe.py")
sys.path.insert(0, SCRIPTS_DIR)

try:
    import tbui  # 文本判据：弹层里 ≥2 行带 (n/N)，比像素判据稳
except Exception:  # noqa: BLE001  缺 mobilecli / adb 时降级为纯像素
    tbui = None

try:
    import task_list as tl  # noqa: E402  文本对账：进度 / 余额
except Exception:  # noqa: BLE001
    tl = None

# 权限/验证/登录类容器：一出现就停手，交人工
BAD_CONTAINERS = (
    "Ext2ContainerActivity", "Permission", "packageinstaller",
    "GrantPermissions", "UserLoginActivity", "LoginActivity",
)


def find_adb():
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


ADB = find_adb()


class Device:
    def __init__(self, serial, run_dir, width, height):
        self.serial = serial
        self.run_dir = run_dir
        self.shots = os.path.join(run_dir, "shots")
        os.makedirs(self.shots, exist_ok=True)
        self.w = width
        self.h = height
        self.batch = 1

    # ---------- 基础注入 ----------
    def adb(self, *args, binary=False):
        p = subprocess.run([ADB, "-s", self.serial, *map(str, args)], capture_output=True)
        return p.stdout if binary else p.stdout.decode("utf-8", "ignore").strip()

    def shell(self, *args):
        return self.adb("shell", *args)

    def focus(self):
        # 只用 grep -m1 取整行：grep -oE 会命中更靠前的 mFocusedApp，读数永远对不上
        out = subprocess.run(
            f"{ADB} -s {self.serial} shell dumpsys window | grep -m1 mCurrentFocus",
            shell=True, capture_output=True, text=True,
        ).stdout
        return out.strip()

    def tap(self, x, y):
        """坐标点击：框内随机偏几像素，不次次命中同一像素"""
        self.shell("input", "tap", int(x) + random.randint(-8, 8), int(y) + random.randint(-8, 8))

    def back(self):
        self.shell("input", "keyevent", 4)

    def shot(self, name):
        path = os.path.join(self.shots, name)
        with open(path, "wb") as fp:
            fp.write(self.adb("exec-out", "screencap", "-p", binary=True))
        return path

    def grab(self, name):
        data = self.adb("exec-out", "screencap", "-p", binary=True)
        path = os.path.join(self.shots, name)
        with open(path, "wb") as fp:
            fp.write(data)
        return Image.open(BytesIO(data)).convert("RGB")


# ---------- 图像判据 ----------
def button_centers(im, x_from=None):
    """按钮列色块中心 y 列表（默认扫右侧 x∈[0.80W, 0.95W]）

    淘宝各模块弹层的按钮配色不同：淘金币是红色/橙色，芭芭农场是绿色，
    所以红、绿、橙三族都算，只看「高饱和纯色块」这层共性。

    行按钮必须**贴右**：色块最左端要在 0.72W 右侧。
    「今日累计奖励」那排 +30/+50/+100 药丸左端在 0.55~0.65W，不设这条会被多算出一行，
    后面整列 y 全部错位一行（实测点 1775 落到了下单任务页）。
    阈值 2026-12-04 从 0.78W 下调：农场新版按钮加宽到左端 ≈0.756W，
    0.78W 会把整列真按钮丢掉，row_alive 恒为 False（误报 ROW_GONE）。
    """
    w, h = im.size
    x0 = x_from if x_from is not None else int(w * 0.80)
    x1 = int(w * 0.95)
    px = im.load()

    def lit(x, y):
        r, g, b = px[x, y]
        red = r > 170 and g < 120 and b < 120 and r - g > 70
        green = g > 140 and r < 130 and b < 140 and g - r > 60
        # 淘金币弹层的「去完成/去逛逛」是橙黄渐变（g≈120~170），
        # 纯红/绿两族都漏判；补一族橙色，弹层返回判定才认得出按钮列。
        orange = r > 200 and 60 < g < 200 and b < 130 and r - g > 55 and r - b > 120
        return red or green or orange

    segs, cur = [], None
    for y in range(int(h * 0.15), h):
        cnt = sum(1 for x in range(x0, x1, 4) if lit(x, y))
        if cnt >= 10:
            cur = [y, y] if cur is None else [cur[0], y]
        else:
            if cur:
                segs.append(tuple(cur))
                cur = None
    if cur:
        segs.append(tuple(cur))

    out = []
    for a, b in segs:
        if b - a <= 30:
            continue
        mid = (a + b) // 2
        left = next((x for x in range(int(w * 0.55), x1, 2) if lit(x, mid)), x1)
        if left < int(w * 0.72):        # 药丸/横幅等非行按钮
            continue
        out.append(mid)
    return out


def is_popup_layer(im, expect_ys=None, tol=40):
    """任务弹层判定。

    弹层特征：右侧按钮列有 ≥4 个高饱和色块，且相邻中心间距是同一行距的整数倍
    （「已完成」的行按钮变灰、色块消失，间距就会变成 2×/3× 行距，所以要按行距拟合）。
    会场 / feeds / 搜索结果页不会有这种等距按钮列——这比「黑进度条」更通用。
    给了 expect_ys（该模块实测行位）时，命中 ≥4 个直接判弹层（弹层滚动会有 ±30px 平移）。
    """
    ys = button_centers(im)
    if expect_ys:
        hit = sum(1 for y in ys if any(abs(y - e) < tol for e in expect_ys))
        if hit >= 4:
            return True, ys
    if len(ys) < 4:
        return False, ys
    gaps = [b - a for a, b in zip(ys, ys[1:]) if b - a >= 100]
    if len(gaps) < 3:
        return False, ys
    # 行距取「最小间距」而不是中位数：弹层里灰掉的行会让间距变成 2×/3× 行距，
    # 一半的间距是倍数时中位数会翻倍，反而全部拟合失败。
    pitch = min(gaps)
    if not (120 <= pitch <= 400):
        return False, ys
    slack = max(6.0, pitch * 0.04)
    fits = sum(1 for g in gaps if min(abs(g - k * pitch) for k in (1, 2, 3)) <= slack)
    return fits >= 3 and fits >= len(gaps) - 1, ys


def white_ratio(im):
    """顶部横幅区全白像素占比：搜索中间页 ≥0.86，会场/结果页 ≤0.36"""
    w, h = im.size
    box = (0, int(h * 0.167), w, int(h * 0.458))
    crop = im.crop(box)
    px = list(crop.getdata())
    return sum(1 for r, g, b in px if r > 235 and g > 235 and b > 235) / max(1, len(px))


def widget_box(w, h):
    """金币/肥料浮动挂件大致区域（右下）。入账最快的判据就在这块里。"""
    return (int(w * 0.66), int(h * 0.41), w, int(h * 0.61))


def overlay_suspect(im):
    """疑似领券/红包浮层：中段大片纯白卡片（详情页中段通常是商品图，不会这么白）。

    只标记不处置 —— 自动点「关闭」在白色会场上有误触下单按钮的风险（交易红线），
    所以把判定交回调用方，看拼图里那一格自己决定。
    """
    w, h = im.size
    band = im.crop((int(w * 0.10), int(h * 0.42), int(w * 0.90), int(h * 0.58)))
    small = band.resize((80, 40))
    px = list(small.getdata())
    white = sum(1 for r, g, b in px if r > 238 and g > 238 and b > 238)
    return white / max(1, len(px)) > 0.93


def row_alive(im, y, expect_ys=None, tol=42):
    """这一行还在不在：按钮色块仍落在 y 附近 = 槽位未满，可继续用它。"""
    ys = button_centers(im)
    return any(abs(v - y) <= tol for v in ys), ys


# ---------- 动作 ----------
def swipe_batch(dev, run_dir, swipes_min=8, swipes_max=12, dist=(260, 330), dur=(520, 780)):
    cmd = [
        sys.executable, KEEPALIVE, "--device", dev.serial, "--run-dir", run_dir,
        "--swipes-min", str(swipes_min), "--swipes-max", str(swipes_max),
        "--pause-min", "1", "--pause-max", "3",
        "--x-min", str(int(dev.w * 0.31)), "--x-max", str(int(dev.w * 0.37)),
        "--y-min", str(int(dev.h * 0.70)), "--y-max", str(int(dev.h * 0.73)),
        "--dist-min", str(dist[0]), "--dist-max", str(dist[1]),
        "--duration-min", str(dur[0]), "--duration-max", str(dur[1]),
        "--check-every", "3",
    ]
    p = subprocess.run(cmd, capture_output=True, text=True)
    tail = (p.stdout.strip().splitlines() or [""])[-1]
    print(f"  swipe: {tail[-160:]}", flush=True)
    return p.returncode


def swipe_wake(dev, run_dir):
    """双列 feeds 唤醒：单次短行程，只为触发滚动、把新卡带进视口"""
    cmd = [
        sys.executable, KEEPALIVE, "--device", dev.serial, "--run-dir", run_dir,
        "--swipes", "1", "--pause-min", "1", "--pause-max", "2",
        "--x-min", str(int(dev.w * 0.30)), "--x-max", str(int(dev.w * 0.38)),
        "--y-min", str(int(dev.h * 0.70)), "--y-max", str(int(dev.h * 0.74)),
        "--dist-min", "200", "--dist-max", "265", "--duration-min", "460", "--duration-max", "660",
    ]
    return subprocess.run(cmd, capture_output=True, text=True).returncode


def card_points(w, h):
    """双列网格里「大概率是商品卡、不像 banner/Tab/悬浮球」的候选点"""
    return [
        (int(w * 0.25), int(h * 0.45)), (int(w * 0.75), int(h * 0.45)),
        (int(w * 0.25), int(h * 0.62)), (int(w * 0.75), int(h * 0.62)),
        (int(w * 0.25), int(h * 0.78)), (int(w * 0.75), int(h * 0.78)),
        (int(w * 0.25), int(h * 0.35)), (int(w * 0.75), int(h * 0.35)),
    ]


def text_is_layer(serial, tries=1):
    """文本判据：当前屏是不是任务弹层。dump 不可用返回 None（调用方回落到像素）。"""
    if tbui is None:
        return None
    try:
        return tbui.is_task_list(tbui.dump(serial, tries=tries))
    except Exception:  # noqa: BLE001
        return None


SEARCH_DOOR_WORDS = ("搜索发现", "历史搜索", "搜索有福利", "猜你想搜", "大家都在搜")


def search_door_ok(serial):
    """白底 TMS 页不一定是搜索门（店铺/会场也可能白底）：按文字复核。

    dump 读不到时返回 True —— 维持原流程，不因判据缺失就把可做的轮次拦掉。
    """
    if tbui is None:
        return True
    try:
        nodes = tbui.dump(serial, tries=1)
    except Exception:  # noqa: BLE001
        return True
    return any(k in n.label for n in nodes for k in SEARCH_DOOR_WORDS)


def back_until_layer(dev, tag, expect_ys=None, tries=5, settle=2.1):
    """逐次 BACK 并判落点，回弹层即停（不连按，弹层 dump 会冻结）。

    像素判据先跑（便宜）；判否时再看文本判据——按钮配色变化 / 已完成行置灰
    会让像素判据漏判，这时文本里的 (n/N) 行依然在。
    """
    for i in range(1, tries + 1):
        dev.back()
        time.sleep(settle + i * 0.25)
        im = dev.grab(f"{tag}_back_{i}.png")
        ok_pixel, _ = is_popup_layer(im, expect_ys)
        ok = ok_pixel
        if not ok:
            ok = bool(text_is_layer(dev.serial))
            if ok:
                # 文本已确认回弹层，但截图可能拍在淡入中（按钮列还没着色），
                # 直接拿它判 row_alive 会误报「槽位消失」
                time.sleep(0.9)
                im = dev.grab(f"{tag}_back_{i}b.png")
        f = dev.focus()
        print(f"  back{i}: layer={ok} focus={f.split('/')[-1][:-1][:44]}", flush=True)
        if ok:
            return im
        if "com.taobao.taobao/" not in f:
            print(f"  back{i}: 已离开淘宝，补一次 BACK", flush=True)
            dev.back()
            time.sleep(2.4)
    return None


# ---------- 单轮 ----------
def static_wait(cfg):
    """静置时长按 15~30 秒随机，避免每轮停留时长固定成特征。"""
    return random.uniform(cfg.static_min, cfg.static_max)


def do_round(dev, n, y, cfg, expect_ys):
    tag = f"b{dev.batch}f{n}"
    t0 = time.time()
    # 前置闸门：点之前先确认还站在任务弹层上。不在就拒点——
    # 固定 (tap_x, y) 落在任何页面都能「走完流程」，那正是点错行还照做一轮的根源。
    im0 = dev.grab(f"{tag}_pre.png")
    on_layer, _ = is_popup_layer(im0, expect_ys)
    if not on_layer:
        on_layer = bool(text_is_layer(dev.serial))
    if not on_layer:
        return {"n": n, "status": "NOT_ON_LIST", "form": "-",
                "focus": dev.focus().split("/")[-1][:40]}
    dev.tap(cfg.tap_x or int(dev.w * 0.87), y)
    time.sleep(cfg.settle)
    f = dev.focus()
    if "Welcome" in f:                      # 窗口切换竞态，等一拍再取
        time.sleep(4.3)
        f = dev.focus()
    im = dev.grab(f"{tag}_land.png")

    if any(k in f for k in BAD_CONTAINERS):
        return {"n": n, "status": "ALERT", "form": "-", "focus": f.split("/")[-1][:40]}
    if "com.taobao.taobao/" not in f:
        time.sleep(3.5)
        f = dev.focus()
    if "com.taobao.taobao/" not in f:
        dev.back()
        return {"n": n, "status": "LEFT_APP", "form": "-", "focus": f.split("/")[-1][:40]}

    landed_popup, _ = is_popup_layer(im, expect_ys)
    if not landed_popup and text_is_layer(dev.serial):
        landed_popup = True       # 配色换了一族也别当没跳转
    if landed_popup:
        return {"n": n, "status": "NO_JUMP", "form": "-", "focus": f.split("/")[-1][:40]}

    short = f.split("/")[-1].rstrip("}")[:44]

    # --- 按形态分流 ---
    if "SearchActivity" in f or ("TMSActivity" in f and white_ratio(im) >= cfg.search_wr):
        if not search_door_ok(dev.serial):
            # 不是搜索门：固定词块坐标在别的页面上就是盲点，退回弹层记本轮失败
            back_until_layer(dev, tag, expect_ys, tries=2)
            return {"n": n, "status": "MISFORM", "form": "SEARCH", "focus": short}
        form = "SEARCH"
        wx = random.choice(cfg.words)
        dev.tap(wx[0], wx[1])
        time.sleep(4.9)
        swipe_wake(dev, cfg.run_dir)
        cx = random.choice(cfg.cards)
        dev.tap(cx[0], cx[1])
        time.sleep(5.0)
        f2 = dev.focus()
        if "Welcome" in f2:
            time.sleep(3.6)
            f2 = dev.focus()
        if "TTDetailActivity" in f2 or "NewDetailActivity" in f2:
            stay = static_wait(cfg)
        else:
            stay = 3.0
    elif "IrpActivity" in f:
        form = "IRP"
        stay = max(6.0, static_wait(cfg) * 0.45)
    elif "NewDetailActivity" in f or "TTDetailActivity" in f:
        form = "STATIC"
        stay = static_wait(cfg)
    else:
        # 非详情页统一按网格处理：先试「点卡进详情」，进不去再长行程慢推。
        # 双列商品网格、店铺、会场内商品卡都能进详情；只连滑不点卡实测零入账，
        # 所以「能不能点进详情」比像素分类更可靠地决定动作。
        form = "GRID"
        swipe_wake(dev, cfg.run_dir)
        time.sleep(1.1)
        got_detail = False
        for cx, cy in random.sample(card_points(dev.w, dev.h), 3):
            dev.tap(cx, cy)
            time.sleep(5.0)
            f2 = dev.focus()
            if "Welcome" in f2:
                time.sleep(3.4)
                f2 = dev.focus()
            if "TTDetailActivity" in f2 or "NewDetailActivity" in f2:
                got_detail = True
                break
            dev.back()          # 点到 banner/无效区，回原页再换点，本轮不计入
            time.sleep(2.4)
        if got_detail:
            form = "GRID>DETAIL"
            stay = static_wait(cfg)
        else:
            # 只滚动不点卡：长行程 + 慢速才推得动会场，短行程会纹丝不动
            rc = swipe_batch(dev, cfg.run_dir, cfg.swipes_min, cfg.swipes_max,
                             dist=(700, 900), dur=(760, 1000))
            if rc == 42:
                return {"n": n, "status": "CAPTCHA", "form": form}
            if rc == 1:
                return {"n": n, "status": "SWIPE_FAIL", "form": form}
            stay = 0.0

    if stay > 0:
        time.sleep(stay)

    # 停留结束先留证：浮标状态（「浏览得 N」/「已得 N」/「任务已完成」）就在这一屏
    im_stay = dev.grab(f"{tag}_stay.png")
    box = widget_box(dev.w, dev.h)
    im_stay.crop(box).save(os.path.join(dev.shots, f"{tag}_widget.png"))
    flag_overlay = overlay_suspect(im_stay)

    layer = back_until_layer(dev, tag, expect_ys, tries=cfg.back_tries)
    if layer is None:
        return {"n": n, "status": "BACK_FAIL", "form": form, "focus": short,
                "overlay": flag_overlay}

    alive, ys = row_alive(layer, y, expect_ys)
    return {
        "n": n, "form": form, "status": "OK",
        "stay": round(time.time() - t0, 1),
        "back": cfg.back_tries, "row_alive": alive,
        "overlay": flag_overlay,
        "focus": short,
        "_layer": layer,
    }


# ---------- 对账 ----------
def build_sheet(dev, rounds, last_layer, path):
    """一张图交代整批：每轮落地缩略图 + 顶部余额条 + 任务行区。

    缩略图用「停留结束那一屏」而不是挂件小图：挂件在不少落地页根本不存在
    （会场 / 下单页 / 秒杀详情都没有），缩略图至少能看出落在什么页面、
    有没有领券浮层，出问题时不用回头翻原始截图。
    """
    w, h = dev.w, dev.h
    tiles = []
    for r in rounds:
        p = os.path.join(dev.shots, f"b{dev.batch}f{r['n']}_stay.png")
        if not os.path.exists(p):
            continue
        im = Image.open(p).convert("RGB")
        s = 150 / im.width
        tiles.append(im.resize((150, int(im.height * s))))

    top_h = max((t.height for t in tiles), default=0)
    row_w = 150 * max(1, len(tiles)) + 8 * max(0, len(tiles) - 1)

    strips = []
    if last_layer is not None:
        # 余额条贴在状态栏下方（实测 y≈0.036~0.088H）；再往下就被弹层盖住了
        bal = last_layer.crop((0, int(h * 0.036), int(w * 0.52), int(h * 0.088)))
        bal = bal.resize((520, int(bal.height * 520 / bal.width)))
        rows = last_layer.crop((0, int(h * 0.28), int(w * 0.80), int(h * 0.965)))
        rows = rows.resize((520, int(rows.height * 520 / rows.width)))
        strips = [bal, rows]

    total_w = max(row_w, 520 if strips else 0)
    total_h = top_h + 8 + sum(s.height for s in strips) + (8 if strips else 0)
    canvas = Image.new("RGB", (total_w, total_h), "white")
    x = 0
    for t in tiles:
        canvas.paste(t, (x, 0))
        x += t.width + 8
    yy = top_h + 8
    for s in strips:
        canvas.paste(s, (0, yy))
        yy += s.height + 8
    canvas.save(path)
    return path


def row_at(rows, y, tol=45):
    """按点击 y 找行：槽位会轮换标题，按位置比按名字可靠。"""
    for r in rows:
        if r.tap and abs(r.tap[1] - y) <= tol:
            return r
    return None


def confirm_round(cfg, prev_n, tries=2):
    """轮与轮之间的回读：上一轮没核实前不开下一轮。

    返回 (row, verdict)：
      ADVANCED  行还在且分子变大（行位变了就跟着新 y 走）
      STALE     行还在但分子没动（滞后或未入账，停止本批）
      GONE      列表在线但该行没了 → 做满/轮换
      LOST      列表读不到（不在弹层）
      UNREAD    无文本通道，无法判断（维持原批量行为）
    """
    if tl is None:
        return None, "UNREAD"
    row = None
    for i in range(tries):
        if i:
            time.sleep(0.8 if i == 1 else 1.8)
        try:
            rows, _ = tl.parse(cfg.device, cfg.module_key)
        except Exception:  # noqa: BLE001
            continue
        if not rows:
            return None, "LOST"
        pref = (cfg.name or "")[:8]
        if pref:
            # 名称优先：别的行顶到同一 y 时不能认成原槽位，那是点错行的入口
            row = next((r for r in rows if r.tap and r.title[:8] == pref), None)
        else:
            row = row_at(rows, cfg.y)
        if row is None:
            return None, "GONE"
        if row.progress and row.n > prev_n:
            return row, "ADVANCED"
    return row, "STALE"


def verify_batch(cfg, ok_rounds):
    """文本对账：回读行进度 + 余额锚点。dump 不可用返回 None。"""
    if tl is None:
        return None
    try:
        rows, nodes = tl.parse(cfg.device, cfg.module_key)
    except Exception:  # noqa: BLE001
        return None
    if not rows:
        # 列表为空多半是不在弹层：不能当「行消失 = 做满」
        return {"row": None, "progress": None, "advanced": None,
                "note": "列表为空（可能不在任务弹层）"}
    pref = (cfg.name or "")[:8]
    row = next((r for r in rows if r.tap and r.title[:8] == pref), None) if pref else None
    if row is None:
        row = row_at(rows, cfg.y)
    bal = [n.label for n in nodes if len(n.label) < 40 and "/" not in n.label and (
        "肥料" in n.label and any(c.isdigit() for c in n.label)
        or "元宝" in n.label and any(c.isdigit() for c in n.label)
        or "金币" in n.label and any(c.isdigit() for c in n.label))]
    out = {"row": row.title if row else None,
           "progress": f"{row.n}/{row.total}" if row and row.progress else None,
           "balances": bal[:2]}
    if row and row.progress:
        out["advanced"] = row.n >= cfg.start_n + ok_rounds
    elif row is None:
        out["advanced"] = cfg.start_n + ok_rounds > 1     # 行消失只在已有入账时才像「做满」
    return out


def auto_log(cfg, rounds, final_progress=None):
    """直接写 tasks.jsonl 并重算 report.md，省掉每轮一次的外部调用。"""
    try:
        from log_task import load_tasks, write_report
    except ImportError:
        return {"error": "log_task 不可用"}

    total = None
    try:
        if "/" in cfg.progress_from:
            total = int(cfg.progress_from.split("/", 1)[1])
    except ValueError:
        total = None

    ok = [r for r in rounds if r["status"] == "OK" and r.get("confirmed", True)]
    if not ok or not cfg.name:
        return {"done": 0}

    tasks_log = os.path.join(cfg.run_dir, "tasks.jsonl")
    report_path = os.path.join(cfg.run_dir, "report.md")
    tasks = load_tasks(tasks_log)
    for i, r in enumerate(ok):
        if total:
            start = min(cfg.start_n + r["n"] - 1, total - 1)
            prog = f"{start}/{total}"
            last = start + 1 >= total
            note = (f"{r['form']}形态，脚本内执行，挂钟 {r['stay']}s；"
                    + (f"第{r['n']}轮做满 {total}/{total}" if last else f"第{r['n']}轮"))
        else:
            prog = cfg.progress_from
            note = f"{r['form']}形态，脚本内执行，挂钟 {r['stay']}s"
        if final_progress and i == len(ok) - 1:
            prog = final_progress          # 以回读的 (n/N) 为准
            note += f"；回读 {final_progress}"
        tasks.append({
            "at": datetime.now().isoformat(timespec="seconds"),
            "module": cfg.module, "name": cfg.name,
            "verdict": "BROWSE", "result": "完成",
            "seconds": int(round(r["stay"])), "progress": prog, "note": note,
        })
    with open(tasks_log, "a", encoding="utf-8") as fh:
        for t in tasks[-len(ok):]:
            fh.write(json.dumps(t, ensure_ascii=False) + "\n")

    meta = {}
    if os.path.exists(os.path.join(cfg.run_dir, "meta.json")):
        with open(os.path.join(cfg.run_dir, "meta.json"), encoding="utf-8") as fh:
            meta = json.load(fh)
    counts = write_report(report_path, meta, tasks)
    return {"done": len(ok), "progress": tasks[-1]["progress"]}


def main():
    ap = argparse.ArgumentParser(description="浏览轮次执行器（一批一调用 / 单轮试探共用）")
    ap.add_argument("--device", required=True, help="adb serial（mobile_list_available_devices 的 id）")
    ap.add_argument("--run-dir", required=True, help="init_run.py 生成的运行目录")
    ap.add_argument("--y", type=int, required=True, help="已确认为 BROWSE 的行按钮中心 y")
    ap.add_argument("--rounds", type=int, default=1, help="本批连做几轮（单轮试探=1，建议 2~3）")
    ap.add_argument("--batch", type=int, default=1, help="批次号，只用于文件名/日志")
    ap.add_argument("--rest-min", type=float, default=1.0, help="轮间休息下限秒数")
    ap.add_argument("--rest-max", type=float, default=6.0, help="轮间休息上限秒数")
    ap.add_argument("--static-min", type=float, default=15.0, help="静置停留下限秒数")
    ap.add_argument("--static-max", type=float, default=30.0, help="静置停留上限秒数")
    ap.add_argument("--settle", type=float, default=5.2, help="点击后等落地秒数")
    ap.add_argument("--search-wr", type=float, default=0.86)
    ap.add_argument("--expect-ys", default="", help="弹层按钮行 y 列表（并集，弹层判定用）")
    ap.add_argument("--words", default="", help="搜索发现词块坐标 x,y;x,y")
    ap.add_argument("--cards", default="", help="结果页商品卡坐标 x,y;x,y")
    ap.add_argument("--swipes-min", type=int, default=8)
    ap.add_argument("--swipes-max", type=int, default=12)
    ap.add_argument("--back-tries", type=int, default=3)
    ap.add_argument("--module", default="", help="给了 module+name 就在脚本内写日志")
    ap.add_argument("--name", default="", help="槽位名（同一槽位全程用首名）")
    ap.add_argument("--progress-from", default="", help="本轮开始时行上读到的进度，如 4/6")
    ap.add_argument("--module-key", default="",
                    help="分类器模块键 farm/coins/...（默认按 --module 名猜）")
    ap.add_argument("--stop-on-any-fail", action="store_true",
                    help="任一轮非 OK 立即停批（默认只在槽位消失/离开淘宝/验证时停）")
    ap.add_argument("--tap-x", type=int, default=0, help="按钮中心 x（默认 0.87W）")
    ap.add_argument("--sheet", choices=["auto", "always", "never"], default="auto",
                    help="对账拼图：auto=异常才出图，always=每次都出，never=不出")
    cfg = ap.parse_args()

    cfg.tap_x = cfg.tap_x or None
    cfg.module_key = cfg.module_key or ("coins" if "金币" in cfg.module else
                                        "farm" if "农场" in cfg.module else "")

    sz = subprocess.run([ADB, "-s", cfg.device, "shell", "wm", "size"],
                        capture_output=True, text=True).stdout
    dims = sz.strip().splitlines()[-1].split(":")[-1].strip().split("x")
    w, h = int(dims[0]), int(dims[1])
    cfg.run_dir = os.path.abspath(cfg.run_dir)
    dev = Device(cfg.device, cfg.run_dir, w, h)
    dev.batch = cfg.batch

    def pairs(s, default):
        if not s.strip():
            return default
        return [tuple(int(v) for v in p.replace(" ", "").split(","))
                for p in s.split(";") if p.strip()]

    cfg.words = pairs(cfg.words, [(int(w * 0.255), int(h * r)) for r in (0.533, 0.635, 0.733, 0.833)]
                      + [(int(w * 0.734), int(h * r)) for r in (0.533, 0.635, 0.733, 0.833)])
    cfg.cards = pairs(cfg.cards, [(int(w * 0.255), int(h * 0.325)), (int(w * 0.734), int(h * 0.325)),
                                  (int(w * 0.255), int(h * 0.65)), (int(w * 0.734), int(h * 0.65))])
    expect_ys = [int(v) for v in cfg.expect_ys.split(",") if v.strip()] or None
    try:
        cfg.start_n = int(str(cfg.progress_from).split("/")[0]) if cfg.progress_from else 1
    except ValueError:
        cfg.start_n = 1

    rounds, stopped, row_gone_suspect, last_layer = [], None, False, None
    t_start = time.time()
    credited = 0

    for i in range(cfg.rounds):
        if i:
            time.sleep(random.uniform(cfg.rest_min, cfg.rest_max))
        r = do_round(dev, i + 1, cfg.y, cfg, expect_ys)
        last_layer = r.pop("_layer", last_layer)
        rounds.append(r)
        if r["status"] == "NOT_ON_LIST":
            stopped = "NOT_ON_LIST"
            break
        if r["status"] == "OK" and not r.get("row_alive", True):
            # 槽位做满/消失时下方行上移，再点就会误触；像素判据可能拍在淡入中，
            # 先记疑点，由回读的列表确认到底是「做满」还是「还在但行位变了」
            row_gone_suspect = True
            break
        if r["status"] in ("ALERT", "LEFT_APP", "CAPTCHA"):
            stopped = r["status"]
            break
        if cfg.stop_on_any_fail and r["status"] != "OK":
            stopped = r["status"]
            break
        if r["status"] == "OK":
            # 轮间回读：确认上一轮真入账再开下一轮，且把 y 跟到行位变化后
            row, verdict = confirm_round(cfg, cfg.start_n + credited)
            if verdict == "ADVANCED":
                credited += 1
                cfg.y = row.tap[1]
            elif verdict == "UNREAD":
                credited += 1          # 无文本通道，维持原批量行为
            elif verdict == "GONE":
                credited += 1          # 行消失 = 做满，批末 verify 再细分 ROW_GONE/ROW_MOVED
                row_gone_suspect = True
                break
            else:
                r["confirmed"] = False  # STALE / LOST：这一轮不再记为完成
                stopped = "NOT_CONFIRMED" if verdict == "STALE" else "LEFT_LIST"
                break

    ok_n = sum(1 for r in rounds if r["status"] == "OK")
    verify = verify_batch(cfg, credited) if rounds else None
    if row_gone_suspect:
        stopped = "ROW_GONE" if (verify or {}).get("row") is None else "ROW_MOVED"

    sheet = None
    need_sheet = cfg.sheet == "always" or (
        cfg.sheet == "auto" and (
            stopped is not None
            or any(r["status"] != "OK" for r in rounds)
            or (verify or {}).get("advanced") is False))
    if need_sheet:
        sheet = os.path.join(cfg.run_dir, "shots", f"batch{cfg.batch}_sheet.png")
        os.makedirs(os.path.dirname(sheet), exist_ok=True)
        build_sheet(dev, rounds, last_layer, sheet)

    out = {
        "batch": cfg.batch, "y": cfg.y,
        "rounds": [{k: v for k, v in r.items()} for r in rounds],
        "ok": ok_n,
        "stopped": stopped,
        "verify": verify,
        "sheet": sheet,
        "secs": round(time.time() - t_start, 1),
    }
    if cfg.module and cfg.name:
        out["log"] = auto_log(cfg, rounds, (verify or {}).get("progress"))
    print(json.dumps(out, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
