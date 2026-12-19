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
KIND_HB = "反発→高値抜け"          # 反発確認のあと、直近20日高値を10日以内に抜けたら買う
LEND = 0.0115                       # 空売りの貸株料（年）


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


def indicators(d):
    c = d["Close"].astype(float)
    h, l = d["High"].astype(float), d["Low"].astype(float)
    tr = pd.concat([h - l, (h - c.shift(1)).abs(), (l - c.shift(1)).abs()], axis=1).max(axis=1)
    return {"atr": tr.rolling(14).mean().to_numpy(), "ma10": c.rolling(10).mean().to_numpy(),
            "ma25": c.rolling(25).mean().to_numpy(), "ret60": (c / c.shift(60) - 1).to_numpy()}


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


EXITS = {
    "E1": "今のルール（25日線の3%下で損切り・直近高値で利確・4週間）",
    "E2": "値幅の2倍で損切り・3倍で利確・4週間",
    "E3": "値幅の2倍で損切り・終値が25日線を割ったら売る・最長8週間",
    "E4": "値幅の2倍で損切り・終値が10日線を割ったら売る・最長8週間",
}


def simulate(d, sigs, mode="E1", ind=None):
    o, h, l, c = (d[k].astype(float).to_numpy() for k in ("Open", "High", "Low", "Close"))
    idx = d.index
    ind = ind or indicators(d)
    trades, busy_until = [], -1
    hold = HOLD if mode in ("E1", "E2") else HOLD * 2
    for t, kind, stop, tgt in sigs:
        if t <= busy_until or t + 1 >= len(c):
            continue
        e = t + 1
        entry = o[e] * (1 + SLIP)
        a = ind["atr"][t]
        if mode != "E1":
            if not np.isfinite(a) or a <= 0:
                continue
            stop = c[t] - 2 * a
            tgt = c[t] + 3 * a if mode == "E2" else float("inf")
        if not np.isfinite(entry) or entry <= stop or entry >= tgt:
            continue                                     # 窓で損切りの下・目標の上に飛んだら見送り
        exit_p, why, k = None, None, e
        trail = ind["ma25"] if mode == "E3" else ind["ma10"] if mode == "E4" else None
        for k in range(e, min(e + hold, len(c))):
            if l[k] <= stop:
                exit_p, why = (min(o[k], stop) if k > e else stop), "損切り"
                break
            if h[k] >= tgt:
                exit_p, why = (max(o[k], tgt) if k > e else tgt), "目標"
                break
            if trail is not None and k > e and np.isfinite(trail[k]) and c[k] < trail[k]:
                exit_p, why = c[k], "線割れ"
                break
        if exit_p is None:
            if k < e + hold - 1:                         # データの終わり（まだ保有中）は数えない
                continue
            exit_p, why = c[k], "時間切れ"
        exit_p *= (1 - SLIP)
        days = int(k - e + 1)
        cal = (idx[k] - idx[e]).days + 1
        ret = exit_p / entry - 1 - RATE * cal / 365
        risk = entry / stop - 1
        gross = exit_p / (1 - SLIP) / (entry / (1 + SLIP)) - 1           # 費用を引く前の値動き
        sret = -gross - 2 * SLIP - LEND * cal / 365                        # 同じ所で逆に売った（空売り）場合
        trades.append({"kind": kind, "date": idx[t], "ret": ret, "sret": sret, "r": ret / risk if risk > 0 else 0,
                       "why": why, "days": days, "rs": ind["ret60"][t]})
        busy_until = k
    return trades


EXITS_HB = {
    "X1": "25日線で損切り（逆指値）・終値が25日線を割ったら売る・最長8週間",
    "X2": "25日線で損切り（逆指値）・損切り幅の2倍で利確・4週間",
}


def simulate_hb(d, sigs, mode="X1", ind=None):
    """反発確認の後、直近20日高値を10日以内に抜けたら（逆指値で）買う。損切りは買った日の25日線"""
    o, h, l, c = (d[k].astype(float).to_numpy() for k in ("Open", "High", "Low", "Close"))
    idx = d.index
    ind = ind or indicators(d)
    ma25 = ind["ma25"]
    hi20 = pd.Series(h).rolling(20).max().to_numpy()
    trades, busy_until = [], -1
    hold = HOLD * 2 if mode == "X1" else HOLD
    for t, kind, _s, _t in sigs:
        if kind != "反発確認" or t <= busy_until:
            continue
        trig = hi20[t]
        e = next((k for k in range(t + 1, min(t + 11, len(c))) if h[k] >= trig), None)
        if e is None:
            busy_until = min(t + 10, len(c) - 1)
            continue
        entry = max(o[e], trig) * (1 + SLIP)
        stop = ma25[e]
        if not (np.isfinite(stop) and entry > stop):
            continue
        tgt = entry + 2 * (entry - stop) if mode == "X2" else float("inf")
        exit_p, why, k = None, None, e
        for k in range(e, min(e + hold, len(c))):
            if k > e and l[k] <= stop:
                exit_p, why = min(o[k], stop), "損切り"
                break
            if k == e and l[k] <= stop and c[k] < stop:   # 買った日に25日線まで戻って引けた
                exit_p, why = c[k], "損切り"
                break
            if h[k] >= tgt and k > e:
                exit_p, why = max(o[k], tgt), "目標"
                break
            if mode == "X1" and k > e and np.isfinite(ma25[k]) and c[k] < ma25[k]:
                exit_p, why = c[k], "線割れ"
                break
        if exit_p is None:
            if k < e + hold - 1:
                continue
            exit_p, why = c[k], "時間切れ"
        exit_p *= (1 - SLIP)
        cal = (idx[k] - idx[e]).days + 1
        gross = exit_p / (1 - SLIP) / (entry / (1 + SLIP)) - 1
        ret = exit_p / entry - 1 - RATE * cal / 365
        risk = entry / stop - 1
        trades.append({"kind": KIND_HB, "date": idx[t], "ret": ret, "sret": -gross - 2 * SLIP - LEND * cal / 365,
                       "r": ret / risk if risk > 0 else 0, "why": why, "days": int(k - e + 1), "rs": ind["ret60"][t]})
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
    mret60 = (mk["Close"] / mk["Close"].shift(60) - 1) if mk is not None else None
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
            sg, ind = signals(d), indicators(d)
            runs = [(m, simulate(d, sg, m, ind)) for m in EXITS] + [(m, simulate_hb(d, sg, m, ind)) for m in EXITS_HB]
            for mode, trs in runs:
                for x in trs:
                    x["code"], x["exit_mode"] = t[:-2], mode
                    x["regime"] = regime.get(x["date"]) if regime is not None else None
                    m60 = mret60.get(x["date"]) if mret60 is not None else None
                    x["strong"] = bool(x["rs"] is not None and m60 is not None and np.isfinite(x["rs"]) and np.isfinite(m60) and x["rs"] > m60 + 0.05)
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
    # 64通りの比較（4つの形×4つの出口×4つの絞り込み）。2026年は答え合わせ用に分けて表示
    filt = {"F0": ("絞り込みなし", lambda x: x.kind == x.kind),
            "F1": ("地合いが追い風の時だけ", lambda x: x.regime == "追い風"),
            "F2": ("TOPIXより強い銘柄だけ（60日で+5%以上）", lambda x: x.strong),
            "F3": ("追い風かつTOPIXより強い", lambda x: (x.regime == "追い風") & x.strong)}
    grid = []
    if len(df):
        combos = [(k, e) for k in SIGS for e in EXITS] + [(KIND_HB, e) for e in EXITS_HB]
        for k, e in combos:
            for f, (fl, fn) in filt.items():
                s0 = df[(df.kind == k) & (df.exit_mode == e)]
                s0 = s0[fn(s0)]
                for side in ("long", "short"):
                    s = s0 if side == "long" else s0.assign(ret=s0.sret)
                    a, b = summarize(s[s.date.dt.year < 2026]), summarize(s[s.date.dt.year >= 2026])
                    al = summarize(s)
                    if al:
                        grid.append({**al, "kind": k, "ex": e, "filter": f, "side": side,
                                     "is": a and {"n": a["n"], "avg": a["avg"], "win": a["win"], "pf": a["pf"]},
                                     "oos": b and {"n": b["n"], "avg": b["avg"], "win": b["win"], "pf": b["pf"]}})
    res["exits"], res["filters"] = {**EXITS, **EXITS_HB}, {k: v[0] for k, v in filt.items()}
    res["grid"] = sorted(grid, key=lambda g: -(g["avg"] or -99))
    df = df[(df.exit_mode == "E1") & (df.kind != KIND_HB)] if len(df) else df          # これまでの集計は今のルール（E1）
    for k in SIGS:
        s = df[df.kind == k] if len(df) else df
        res["by_kind"][k] = summarize(s)
        res["by_kind_regime"][k] = {g: summarize(s[s.regime == g]) for g in ("追い風", "どちらでもない", "逆風")} if len(s) else {}
        res["by_year"][k] = {str(y): summarize(s[s.date.dt.year == y]) for y in sorted(s.date.dt.year.unique())} if len(s) else {}
    trade.save(OUT, res)
    log(f"完了（{(time.time() - t0) / 60:.1f}分）")
    log("基準（条件なし）", res["baseline"])
    for g in [g for g in res["grid"] if g["n"] >= 100][:30] + [g for g in res["grid"] if g["kind"] == KIND_HB or g["side"] == "short" and g["filter"] == "F0"]:
        log(f'{g["side"]} {g["kind"]} {g["ex"]} {g["filter"]} n={g["n"]} 勝率{g["win"]} 平均{g["avg"]} PF{g["pf"]} 日数{g["days"]} | 〜2025 {g["is"]} | 2026 {g["oos"]}')
    for k in SIGS:
        log(k, res["by_kind"][k])


if __name__ == "__main__":
    main()
