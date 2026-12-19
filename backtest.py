# -*- coding: utf-8 -*-
"""スイングのルールを過去3年の全上場株で検証する（バックテスト）

ルールは trade.py と同じ形：
  反発確認   … 上昇トレンドで25日線にタッチ後、25日線の上で前日高値超え（陽線）
  押し目     … 同じ形で、反発を待たずに買った場合（比較用）
  高値ブレイク … 60日高値を出来高2倍以上で更新
  25日線上抜け … 25日線の下から出来高1.5倍以上で上抜け
売買：
  シグナルの翌営業日の寄付で買う（滑り0.1%）
  損切り＝逆指値（窓を開けて下回ったら寄付で決済）、目標＝直近高値（初動は損切り幅の2倍）
  同じ日に両方に届いた時は損切りとみなす（厳しめ）
  20営業日（約4週間）で目標にも損切りにも届かなければ終値で決済（時間切れ）
  費用：売買の滑り各0.1%＋信用金利 年2.8%
注意：今上場している銘柄だけで検証している（上場廃止した銘柄を含まない）ため、成績はやや良く出ます。
"""
import json, math, os, time, datetime as dt

import numpy as np
import pandas as pd

import screen
import trade

OUT = trade.BASE / "backtest.json"
log = screen.log
HOLD = int(os.getenv("BT_HOLD") or 20)
SLIP = 0.001
RATE = 0.028
MIN_TV = float(os.getenv("BT_MIN_TV") or 5e8)        # 厳選プランと同じ：売買代金5億円以上
SIGS = ["反発確認", "押し目", "高値ブレイク", "25日線上抜け"]


def market_states(d):
    """日ごとの地合い（追い風／どちらでもない／逆風）"""
    c = d["Close"].astype(float)
    m = c.rolling(25).mean()
    up, rising = c > m, m > m.shift(5)
    s = pd.Series("どちらでもない", index=c.index)
    s[up & rising] = "追い風"
    s[~up & ~rising] = "逆風"
    s[m.isna()] = None
    return s


def signals(d):
    """日ごとのシグナル（翌日に買う）。戻り値：[(位置, 種類, 損切り, 目標)]"""
    o, h, l, c, v = (d[k].astype(float).to_numpy() for k in ("Open", "High", "Low", "Close", "Volume"))
    v = np.nan_to_num(v)
    C = pd.Series(c)
    ma25, ma75 = C.rolling(25).mean().to_numpy(), C.rolling(75).mean().to_numpy()
    tv = (C * v).rolling(20).mean().to_numpy()
    v20 = pd.Series(v).shift(1).rolling(20).mean().to_numpy()
    hi60p = pd.Series(h).shift(1).rolling(60).max().to_numpy()     # 前日までの60日高値
    hi60 = pd.Series(h).rolling(60).max().to_numpy()               # 当日を含む60日高値（目標）
    ratio = C / pd.Series(ma25)
    above = ratio.shift(3).rolling(17).max().to_numpy()            # t-19〜t-3 の最大乖離
    touch = (pd.Series(l) <= pd.Series(ma25) * 1.01).astype(float).rolling(3).max().to_numpy()
    out = []
    n = len(c)
    for t in range(80, n - 1):
        C_, M, M75 = c[t], ma25[t], ma75[t]
        if not (np.isfinite(M) and np.isfinite(M75) and C_ >= trade.MIN_PRICE and tv[t] >= MIN_TV):
            continue
        s25 = M / ma25[t - 5] - 1
        s75 = M75 / ma75[t - 5] - 1
        up = M > M75 and s25 > 0 and s75 >= 0
        vr = v[t] / v20[t] if v20[t] > 0 else 0
        d25 = (C_ / M - 1) * 100
        if up and touch[t] == 1 and above[t] >= 1.03 and M * 0.98 <= C_ <= M * 1.06:
            stop, tgt = M * 0.97, hi60[t]
            if tgt > C_ * 1.02 and C_ > stop and (tgt - C_) / (C_ - stop) >= 1.5:
                conf = C_ > M and C_ > h[t - 1] and C_ >= o[t]
                out.append((t, "反発確認" if conf else "押し目", stop, tgt))
                continue
        if C_ > hi60p[t] and vr >= 2 and C_ >= o[t] and d25 <= 10 and s25 >= 0:
            stop = max(hi60p[t] * 0.97, M)
            if C_ > stop:
                out.append((t, "高値ブレイク", stop, C_ + 2 * (C_ - stop)))
        elif c[t - 1] <= ma25[t - 1] and C_ > M and vr >= 1.5 and C_ > o[t] and M >= ma25[t - 1] and M >= M75 * 0.97:
            stop = min(l[t], M * 0.97)
            if C_ > stop:
                out.append((t, "25日線上抜け", stop, C_ + 2 * (C_ - stop)))
    return out


def simulate(d, sigs):
    o, h, l, c = (d[k].astype(float).to_numpy() for k in ("Open", "High", "Low", "Close"))
    idx = d.index
    trades, busy_until = [], -1
    for t, kind, stop, tgt in sigs:
        if t <= busy_until or t + 1 >= len(c):
            continue
        e = t + 1
        entry = o[e] * (1 + SLIP)
        if not np.isfinite(entry) or entry <= stop or entry >= tgt:
            continue                                     # 窓で損切りの下・目標の上に飛んだら見送り
        exit_p, why, k = None, None, e
        for k in range(e, min(e + HOLD, len(c))):
            if l[k] <= stop:
                exit_p, why = (min(o[k], stop) if k > e else stop), "損切り"
                break
            if h[k] >= tgt:
                exit_p, why = (max(o[k], tgt) if k > e else tgt), "目標"
                break
        if exit_p is None:
            if k < e + HOLD - 1:                         # データの終わり（まだ保有中）は数えない
                continue
            exit_p, why = c[k], "時間切れ"
        exit_p *= (1 - SLIP)
        days = int(k - e + 1)
        cal = (idx[k] - idx[e]).days + 1
        ret = exit_p / entry - 1 - RATE * cal / 365
        risk = entry / stop - 1
        trades.append({"kind": kind, "date": idx[t], "ret": ret, "r": ret / risk if risk > 0 else 0,
                       "why": why, "days": days})
        busy_until = k
    return trades


def summarize(df):
    if df is None or df.empty:
        return None
    df = df.assign(ret=df.ret.astype(float), r=df.r.astype(float))
    w = df[df.ret > 0]
    gross_w, gross_l = df.ret[df.ret > 0].sum(), -df.ret[df.ret <= 0].sum()
    return {"n": int(len(df)), "win": round(len(w) / len(df) * 100, 1), "avg": round(df.ret.mean() * 100, 2),
            "med": round(df.ret.median() * 100, 2), "avg_r": round(df.r.mean(), 2),
            "pf": round(gross_w / gross_l, 2) if gross_l > 0 else None,
            "avg_win": round(w.ret.mean() * 100, 2) if len(w) else None,
            "avg_loss": round(df.ret[df.ret <= 0].mean() * 100, 2) if (df.ret <= 0).any() else None,
            "days": round(df.days.mean(), 1),
            "exit": {k: round(v * 100, 1) for k, v in df.why.value_counts(normalize=True).items()}}


def main():
    t0 = time.time()
    uni = screen.load_universe()
    tickers = list(uni["code"].astype(str) + ".T")
    data = trade.download(tickers + [trade.MARKET], period="3y", interval="1d")
    mk = data.pop(trade.MARKET, None)
    regime = market_states(mk) if mk is not None else None
    rows, base = [], []
    for t, d in data.items():
        if len(d) < 150:
            continue
        try:
            # 比較の基準：条件なしで10日おきに翌日寄付で買い、20営業日後の終値で売った場合
            o_, c_ = d["Open"].astype(float).to_numpy(), d["Close"].astype(float).to_numpy()
            tv_ = (d["Close"] * d["Volume"].fillna(0)).rolling(20).mean().to_numpy()
            for i in range(80, len(c_) - HOLD - 1, 10):
                if tv_[i] >= MIN_TV and c_[i] >= trade.MIN_PRICE and o_[i + 1] > 0:
                    base.append(c_[i + HOLD] * (1 - SLIP) / (o_[i + 1] * (1 + SLIP)) - 1 - RATE * 28 / 365)
            for x in simulate(d, signals(d)):
                x["code"] = t[:-2]
                x["regime"] = regime.get(x["date"]) if regime is not None else None
                rows.append(x)
        except Exception as e:
            log(f"{t}: 検証できません {str(e)[:80]}")
    df = pd.DataFrame(rows)
    log(f"取引 {len(df)} 件")
    res = {"updated": dt.datetime.now(trade.JST).strftime("%Y-%m-%d %H:%M"), "stocks": len(data),
           "hold": HOLD, "min_tv": MIN_TV,
           "period": [str(df.date.min())[:10], str(df.date.max())[:10]] if len(df) else None,
           "baseline": {"n": len(base), "avg": round(float(np.mean(base)) * 100, 2) if base else None,
                        "win": round(float(np.mean(np.array(base) > 0)) * 100, 1) if base else None},
           "by_kind": {}, "by_kind_regime": {}, "by_year": {}}
    for k in SIGS:
        s = df[df.kind == k] if len(df) else df
        res["by_kind"][k] = summarize(s)
        res["by_kind_regime"][k] = {g: summarize(s[s.regime == g]) for g in ("追い風", "どちらでもない", "逆風")} if len(s) else {}
        res["by_year"][k] = {str(y): summarize(s[s.date.dt.year == y]) for y in sorted(s.date.dt.year.unique())} if len(s) else {}
    trade.save(OUT, res)
    log(f"完了（{(time.time() - t0) / 60:.1f}分）")
    log("基準（条件なし）", res["baseline"])
    for k in SIGS:
        log(k, res["by_kind"][k])


if __name__ == "__main__":
    main()
