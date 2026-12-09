# -*- coding: utf-8 -*-
"""
采集数据汇总（随时可看，不影响正在进行的采集）
================================================================
用法：
    python 汇总统计.py

自动跳过备注里含「作废」的记录，并区分两类动作：
    · 真实日常动作：站立/走动/坐立/弯腰/卧姿 —— 算真实误报率
    · 剧烈动作：快速坐下/跳跃 —— 算算法边界，不计入误报率
"""

import csv
import os
from collections import OrderedDict

HERE = os.path.dirname(os.path.abspath(__file__))
CSV = os.path.join(HERE, "跌倒实验数据.csv")

DAILY_REAL = ["站立静止", "正常走动", "坐下/站起", "弯腰捡物", "躺下/起身"]


def load():
    if not os.path.exists(CSV):
        print("还没有数据文件：%s" % CSV)
        return [], 0
    rows = list(csv.DictReader(open(CSV, encoding="utf-8-sig")))
    valid = [r for r in rows if "作废" not in (r.get("备注") or "")]
    return valid, len(rows) - len(valid)


def main():
    rows, dropped = load()
    if not rows:
        print("暂无有效采集数据，先采集一轮再统计")
        return

    print("=" * 66)
    print(" 采集数据汇总（有效 %d 条，作废 %d 条已排除）" % (len(rows), dropped))
    print("=" * 66)

    daily = [r for r in rows if r.get("类别") == "日常"]
    drop = [r for r in rows if r.get("类别") == "跌倒"]

    # ---------- 逐动作 ----------
    by_action = OrderedDict()
    for r in daily:
        s = by_action.setdefault(r["动作"], [0, 0])
        s[1] += 1
        if r["是否触发跌倒"] == "是":
            s[0] += 1

    print("\n【日常动作】")
    print("%-26s %6s %6s %8s" % ("动作", "误报", "总次数", "误报率"))
    print("-" * 66)
    for a, (t, n) in sorted(by_action.items(), key=lambda x: -x[1][0] * 1.0 / x[1][1]):
        flag = "  ← 误报" if t else ""
        print("%-26s %6d %6d %7.1f%%%s" % (a, t, n, t * 100.0 / n, flag))

    real = [r for r in daily if r["动作"] in DAILY_REAL]
    hard = [r for r in daily if r["动作"] not in DAILY_REAL]
    fp = lambda rs: sum(1 for r in rs if r["是否触发跌倒"] == "是")

    print("\n【日常类分组指标】")
    if real:
        print("  真实日常动作  %2d 次，误报 %d 次 → 误报率 %.1f%%  ← 主指标"
              % (len(real), fp(real), fp(real) * 100.0 / len(real)))
    if hard:
        print("  剧烈动作      %2d 次，误报 %d 次 → 误报率 %.1f%%  ← 算法边界，写局限性"
              % (len(hard), fp(hard), fp(hard) * 100.0 / len(hard)))

    # ---------- 跌落 ----------
    print("\n【跌落 / 跌倒试验】")
    if not drop:
        print("  暂无数据")
    else:
        print("%-4s %-24s %8s %4s %s" % ("序号", "动作", "峰值g", "触发", "备注"))
        print("-" * 66)
        for r in drop:
            print("%-4s %-24s %8s %4s %s" % (
                r["序号"], r["动作"], r["采样峰值g(1Hz,参考)"],
                r["是否触发跌倒"], r.get("备注", "")))
        hit = fp(drop)
        print("-" * 66)
        print("  有效试验 %d 次，触发 %d 次 → 检出率 = %.1f%%"
              % (len(drop), hit, hit * 100.0 / len(drop)))
        miss = [r for r in drop if r["是否触发跌倒"] == "否"]
        if miss:
            print("  未触发 %d 次：序号 %s" % (len(miss), "、".join(r["序号"] for r in miss)))

    print("\n【进度】日常 %d 次（真实日常 %d / 剧烈 %d），跌落 %d 次"
          % (len(daily), len(real), len(hard), len(drop)))
    print("建议：真实日常 ≥30 次、跌落 ≥15 次")


if __name__ == "__main__":
    main()
