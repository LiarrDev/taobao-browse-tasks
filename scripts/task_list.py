#!/usr/bin/env python3
"""任务弹层解析器：本地读 UI 树，按规则分类，只打印结论。

替代「mobile_list_elements_on_screen 整屏回传」：一次整屏 dump 十几 KB 全进对话历史，
本脚本在本地读同一棵树，输出每行一条压缩记录（标题 / 进度 / 判定 / 点击坐标）。

用法
----
    python3 scripts/task_list.py --device <serial>            # 给人看
    python3 scripts/task_list.py --device <serial> --module farm --json

输出（text）：
    BAL 肥料12301751 可施肥20502次
    #1 BROWSE  0/15  发现精选好物 | 浏览15秒得 +900 | tap 1005,945
    #2 DONE    1/1   农场百科问答 | 已完成
    #3 OTHER   0/1   百亿补贴双11大额肥料 | 页面下单赚5万+肥料 [下单] | skip
    SUMMARY browse=3 todo=3 other=4 done=1 rows=8

判定顺序与 references/task-classification.md 一致：DONE → THIRD_PARTY → GAME → OTHER → BROWSE。
默认结论是跳过：任何一条命中黑名单即停，只有明确浏览信号才给 BROWSE。
"""

import argparse
import json
import sys

import tbui

THIRD_PARTY = ("蚂蚁庄园", "蚂蚁森林", "支付宝", "头条", "百度", "UC", "夸克", "抖音",
               "快手", "京东", "拼多多", "唯品会", "微信", "淘宝特价版", "淘特", "闲鱼",
               "飞猪", "饿了么", "菜鸟", "网商银行", "高德", "携程", "一淘", "打开 ",
               "下载", "跳转")

GAME = ("去玩", "玩一玩", "游戏", "挑战", "抽奖", "转盘", "抽卡", "刮奖", "合成", "消除",
        "骰子", "投掷", "猜一猜", "答题", "对战", "组队", "喂养", "喂食", "除虫", "治病",
        "羊了个羊", "斗地主", "麻将", "赛车", "跳一跳", "消消乐", "叠叠乐", "占卜", "测一测",
        "捉虫", "杀虫")

OTHER = ("下单", "购买", "付款", "0元购", "试用", "买一送一", "先试后买", "加购",
         "加入购物车", "收藏", "关注", "订阅", "预约", "开播", "邀请", "分享", "助力",
         "拉人", "开通", "签约", "免密", "绑定", "实名", "授权", "提现",
         "发布", "评价", "晒单", "上传", "投票", "举报", "拍照", "直播", "看书", "听书",
         "有声小说", "书城", "小说", "买")

BROWSE_BTNS = {"去浏览", "去逛逛", "去逛", "去看看", "去逛店", "浏览", "看看",
               "去搜索", "去查看", "去完成", "去逛一逛", "去浏览一下"}
BROWSE_ONLY_BTNS = {"去浏览", "去逛逛", "去逛", "去看看", "去逛店", "去搜索", "去查看"}
DONE_BTNS = {"已完成", "已领取", "已收下", "明日再来", "已参与"}
# 行按钮全集：无 (n/N) 的模块（拍拍乐）靠它切行，别漏「去搜商品」等变体
BUTTON_LABELS = BROWSE_BTNS | DONE_BTNS | {
    "去下单", "去玩", "去添加", "立即领取", "领取", "去开通", "去邀请",
    "去看看直播", "去围观", "去搜商品", "去兑换", "去领取"}
BROWSE_WORDS = ("浏览", "逛逛", "沉浸", "搜一搜", "搜索", "逛店", "去看看")

# 全局例外：按 STATIC 浏览处理（判定改了，执行照旧）
BROWSE_EXCEPTIONS = ("玩薅羊毛免费领话费",)

# 模块级规则（与 references 各模块文件一致）
MODULE_GRAY = {          # 文档明确「灰区默认跳过」：副标题写浏览也不做
    "blackbox": ("逛花花卡",),
}
MODULE_BROWSE_STATIC = {  # 文档内用户实测确认可做（标题无「浏览」字样也做）
    "blackbox": ("逛里程中心", "遛小狗", "点点淘宝店铺"),
    "welfare": ("逛有好券",),
    # 2026-12-04 用户指定：副标题「先浏览…下单再得」也按浏览静置类执行
    "farm": ("浏览淘宝秒杀", "浏览全场1元淘工厂"),
}


class Row:
    def __init__(self, idx, title, progress, subtitle, reward, button, tap):
        self.idx = idx
        self.title = title
        self.progress = progress        # (n, N) or None
        self.subtitle = subtitle
        self.reward = reward
        self.button = button
        self.tap = tap                  # (x, y) 按钮中心
        self.verdict = "SKIP"
        self.reason = ""
        self.subtype = ""

    @property
    def n(self):
        return self.progress[0] if self.progress else 0

    @property
    def total(self):
        return self.progress[1] if self.progress else 0

    @property
    def todo(self):
        return self.verdict == "BROWSE" and (self.progress is None or self.n < self.total)

    def as_dict(self):
        return {
            "idx": self.idx, "title": self.title,
            "progress": f"{self.n}/{self.total}" if self.progress else "",
            "subtitle": self.subtitle, "reward": self.reward,
            "button": self.button, "tap": self.tap,
            "verdict": self.verdict, "subtype": self.subtype, "reason": self.reason,
        }


def _pair_rows(nodes, w):
    """把标题节点和同一视觉行的副标题 / 奖励 / 按钮配对。"""
    texts = [n for n in nodes if n.label.strip() and n.h < 200]
    # 标题在左列；右列的「去逛逛/去完成」是按钮，放进来会造出重复的幽灵行
    titles = [n for n in texts if (tbui.progress_of(n.label)
                                   or n.label.strip() in BROWSE_ONLY_BTNS)
              and n.w > 100 and n.x < w * 0.55]
    if not titles:
        # 拍拍乐等模块行内没有 (n/N)：改以按钮为锚点切行
        return _pair_rows_by_button(texts, w)
    titles.sort(key=lambda n: (n.y, n.x))

    rows, seen = [], set()
    for t in titles:
        if any(abs(t.cy - s.cy) < 24 and t.label == s.label for s in titles if s is not t):
            # 同标题双层节点（容器 + 文本），只留面积大的那个
            pass
        if (t.label, t.cy) in seen:
            continue
        seen.add((t.label, t.cy))

        btn = None
        for b in texts:
            if b.label.strip() in (BROWSE_BTNS | DONE_BTNS | {"去下单", "去玩", "去添加",
                                                              "立即领取", "领取", "去开通",
                                                              "去邀请", "去看看直播", "去围观"}):
                if abs(b.cy - t.cy) < 80 and b.x > w * 0.55:
                    if btn is None or b.x < btn.x:
                        btn = b
        subs = [s for s in texts
                if s is not t and s is not btn
                and t.x - 20 <= s.x and s.x < (btn.x - 10 if btn else w * 0.60)
                and s.w < w * 0.55
                and t.bottom - 8 <= s.y <= t.bottom + 95]
        subs.sort(key=lambda s: (abs(s.x - t.x), s.y))
        subtitle = subs[0].label.strip() if subs else ""
        reward = ""
        for s in subs:
            if s.label.strip().startswith("+"):
                reward = s.label.strip()
                break
        if not reward and subs:
            reward = subs[-1].label.strip() if subs[-1] is not subs[0] else ""

        prog = tbui.progress_of(t.label)
        title = tbui._PROGRESS_RE.sub("", t.label).strip(" ·-")
        tap = (btn.cx, btn.cy) if btn else None
        rows.append(Row(len(rows) + 1, title or t.label.strip(), prog,
                        subtitle, reward, btn.label.strip() if btn else "", tap))
    return rows


def _pair_rows_by_button(texts, w):
    """无 (n/N) 的行（拍拍乐）：按钮为锚，按钮间距中线切行，行内最上文本作标题。"""
    btns = [b for b in texts if b.label.strip() in BUTTON_LABELS
            and b.x > w * 0.55 and b.w > 80]
    btns.sort(key=lambda b: b.cy)
    rows = []
    for i, b in enumerate(btns):
        top = (btns[i - 1].cy + b.cy) / 2 if i > 0 else b.cy - 200
        bottom = (btns[i + 1].cy + b.cy) / 2 if i + 1 < len(btns) else b.cy + 200
        left = [t for t in texts if t is not b and t.x < w * 0.55 and t.w > 80
                and top < t.cy < bottom]
        left.sort(key=lambda t: (t.y, t.x))
        if not left:
            continue
        title = left[0]
        subs = [s for s in left[1:] if s.y <= title.bottom + 95]
        subtitle = subs[0].label.strip() if subs else ""
        reward = next((s.label.strip() for s in subs
                       if s.label.strip().startswith("+")), "")
        prog = tbui.progress_of(title.label)
        name = tbui._PROGRESS_RE.sub("", title.label).strip(" ·-")
        rows.append(Row(len(rows) + 1, name or title.label.strip(), prog,
                        subtitle, reward, b.label.strip(), (b.cx, b.cy)))
    # 商品详情 / 会场也有「领取」「去开通」这类按钮：不足 3 行视为不是任务抽屉
    return rows if len(rows) >= 3 else []


def classify(row, module=""):
    title, sub, btn = row.title, row.subtitle, row.button
    blob = f"{title} {sub} {btn}"

    if btn in DONE_BTNS:
        return "DONE", f"按钮「{btn}」"

    for kw in BROWSE_EXCEPTIONS:
        if kw in title:
            row.subtype = "STATIC"
            return "BROWSE", "全局例外"

    if module in ("welfare", "福利购") and "去芭芭农场施肥" in title:
        row.subtype = "STATIC"
        return "BROWSE", "福利购例外"

    for kw in MODULE_GRAY.get(module, ()):
        if kw in title:
            return "SKIP", f"灰区:{kw}（文档默认跳过）"

    # 白名单须在 OTHER 之前：农场两行副标题含「下单再得」，但用户要求按浏览静置执行
    for kw in MODULE_BROWSE_STATIC.get(module, ()):
        if kw in title:
            row.subtype = "STATIC"
            return "BROWSE", "模块内实测可浏览"

    for kw in THIRD_PARTY:
        if kw in blob:
            return "SKIP", f"THIRD_PARTY:{kw}"
    for kw in GAME:
        if kw in blob:
            return "SKIP", f"GAME:{kw}"
    for kw in OTHER:
        if kw in blob:
            return "SKIP", f"OTHER:{kw}"

    if btn in BROWSE_ONLY_BTNS and "已完成" not in blob:
        row.subtype = _guess_subtype(title, sub)
        return "BROWSE", f"按钮「{btn}」"

    if any(k in blob for k in BROWSE_WORDS):
        row.subtype = _guess_subtype(title, sub)
        return "BROWSE", "浏览信号"

    return "SKIP", "无明确浏览信号"


def _guess_subtype(title, sub):
    if "AI搜索" in title or "AI 搜索" in title:
        return "SEARCH-AI"
    if "语音" in title:
        return "SEARCH-VOICE"
    if "搜一搜" in title or "搜索" in title:
        return "SEARCH"
    if "沉浸" in title or "看严选" in title or "拍立淘" in title:
        return "STATIC"
    return ""


def parse_nodes(nodes, module="", w=1080, h=2400, min_y=None, max_y=None):
    """把任意来源的 Node 列表（dump 或截图 OCR）配成行并分类。"""
    rows = _pair_rows(nodes, w)
    for r in rows:
        r.verdict, r.reason = classify(r, module)
        if r.tap and ((min_y is not None and r.tap[1] < min_y * h)
                      or (max_y is not None and r.tap[1] > max_y * h)):
            r.verdict, r.reason = "SKIP", "可视区外（贴顶栏/贴底）"
    return rows


def parse(serial, module="", tries=3, min_y=None, max_y=None):
    nodes = tbui.dump(serial, tries=tries)
    # 用真实屏宽，不要用节点 right 最大值：个别节点会越界（实测 2400+），比例全错
    w, h = tbui.screen_size(serial)
    return parse_nodes(nodes, module, w, h, min_y, max_y), nodes


def fmt_row(r):
    prog = f"{r.n}/{r.total}" if r.progress else "--"
    meta = f"{r.title} | {r.subtitle}"
    if r.reward:
        meta += f" {r.reward}"
    if r.verdict != "BROWSE" and r.reason:
        meta += f" [{r.reason}]"
    tap = f"tap {r.tap[0]},{r.tap[1]}" if r.tap else "no-btn"
    return f"#{r.idx:<2d} {r.verdict:<6s} {prog:>6s}  {meta} | {tap}"


def main():
    ap = argparse.ArgumentParser(description="任务弹层解析（本地 UI 树，零 token）")
    ap.add_argument("--device", required=True)
    ap.add_argument("--module", default="", help="farm/coins/signin/blackbox/welfare/paipaile")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--balances", default="",
                    help="额外抓取的正则（分号分隔），命中即输出 BAL 行，如 肥料\\d+")
    ap.add_argument("--min-y", type=float, default=None,
                    help="行按钮中心 y 下限（屏高比例）：默认农场系 0.34 / 拍拍乐 0.28（首行起得高）")
    ap.add_argument("--max-y", type=float, default=0.95,
                    help="行按钮中心 y 上限（屏高比例）：贴底会点到导航，默认 0.95")
    cfg = ap.parse_args()

    min_y = cfg.min_y if cfg.min_y is not None else (
        0.28 if cfg.module == "paipaile" else 0.34)
    if cfg.balances:
        pats = [p for p in cfg.balances.split(";") if p]
    else:
        pats = [r"肥料\d{4,}", r"可施肥\d+次", r"再攒\d+元宝", r"已攒\s*\d+", r"余额\d+"]

    try:
        rows, nodes = parse(cfg.device, cfg.module, min_y=min_y, max_y=cfg.max_y)
    except tbui.DumpUnavailable as e:
        print(json.dumps({"error": f"dump 不可用: {e}"}, ensure_ascii=False))
        return 2

    # 只要短标签：长文案多半是商品卡标题，会把 BAL 行刷成噪音
    bal = tbui.balance_line([n for n in nodes if len(n.label) < 40], pats)
    if cfg.json:
        print(json.dumps({
            "balances": bal,
            "rows": [r.as_dict() for r in rows],
            "summary": {
                "browse": sum(1 for r in rows if r.verdict == "BROWSE"),
                "todo": sum(1 for r in rows if r.todo),
                "other": sum(1 for r in rows if r.verdict == "SKIP"),
                "done": sum(1 for r in rows if r.verdict == "DONE"),
                "rows": len(rows),
            },
        }, ensure_ascii=False))
        return 0

    if bal:
        print("BAL " + " | ".join(bal[:4]))
    for r in rows:
        print(fmt_row(r))
    print(f"SUMMARY browse={sum(1 for r in rows if r.verdict == 'BROWSE')} "
          f"todo={sum(1 for r in rows if r.todo)} "
          f"other={sum(1 for r in rows if r.verdict == 'SKIP')} "
          f"done={sum(1 for r in rows if r.verdict == 'DONE')} rows={len(rows)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
