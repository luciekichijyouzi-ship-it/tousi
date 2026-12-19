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
    try:
        res.update(robustness(data, uni, regime, mret60, mk))
        log(f'近い条件でプラス {res["sens_pos"]}%・両期間プラス {res["sens_both"]}%・滑り3倍 {res["stress"]}')
        for g in res["sens"][:12]:
            log("近い条件", g["vr"], g["atr"], g["ma"], g["tp"], "n", g["n"], "平均", g["avg"], "勝", g["win"], "PF", g["pf"], "〜25", g["is"], "26", g["oos"])
        for g in res["portfolio"]:
            log("口座", g["rule"][:12], g["risk"], g["slots"], "年率", g["cagr"], "最大DD", g["maxdd"], "最悪月", g["worst_m"], "勝ち月", g["pos_m"], "取引", g["trades"], "連敗", g["streak"], "投資率", g["expo"], g["by_year"])
    except Exception as e:
        import traceback
        log(f"頑健性・口座シミュレーションで失敗（続行）: {e}")
        log(traceback.format_exc(limit=4)[-800:])
    try:
        res["exit_study"] = exit_study(data, regime, mret60)
        for g in res["exit_study"]:
            log("売り方", g["id"], g["name"], "n", g["n"], "勝", g["win"], "平均", g["avg"], "中央", g["med"], "勝ち", g["avg_win"], "負け", g["avg_loss"], "PF", g["pf"], "日", g["days"], "回数", g["legs"], "〜25", g["is"], "26", g["oos"])
    except Exception as e:
        log(f"売り方の比較で失敗（続行）: {e}")
    trade.save(OUT, res)
    log(f"完了（{(time.time() - t0) / 60:.1f}分）")
    log("基準（条件なし）", res["baseline"])
    for g in [g for g in res["grid"] if g["n"] >= 100][:30] + [g for g in res["grid"] if g["kind"] == KIND_HB or g["side"] == "short" and g["filter"] == "F0"]:
        log(f'{g["side"]} {g["kind"]} {g["ex"]} {g["filter"]} n={g["n"]} 勝率{g["win"]} 平均{g["avg"]} PF{g["pf"]} 日数{g["days"]} | 〜2025 {g["is"]} | 2026 {g["oos"]}')
    for k in SIGS:
        log(k, res["by_kind"][k])



# ---------- 頑健性（近い条件でも勝てるか）と口座シミュレーション ----------
def sim_up(d, ind, vr_th=1.5, atr_m=2.0, trail=25, tp_r=None, slip=SLIP, hold=None):
    """25日線上抜けの買い。損切り＝終値−ATR×atr_m、売り＝終値が trail日線割れ、tp_r があれば +tp_r R で半分利確し残りは建値で守る"""
    hold = hold or HOLD * 2
    o, h, l, c = (d[k].astype(float).to_numpy() for k in ("Open", "High", "Low", "Close"))
    v = np.nan_to_num(d["Volume"].astype(float).to_numpy())
    idx = d.index
    C = pd.Series(c)
    ma25, ma75 = ind["ma25"], C.rolling(75).mean().to_numpy()
    tr_ma = C.rolling(trail).mean().to_numpy()
    tv = (C * v).rolling(20).mean().to_numpy()
    v20 = pd.Series(v).shift(1).rolling(20).mean().to_numpy()
    atr = ind["atr"]
    out, busy = [], -1
    for t in range(80, len(c) - 1):
        if t <= busy:
            continue
        M = ma25[t]
        if not (np.isfinite(M) and np.isfinite(ma75[t]) and c[t] >= trade.MIN_PRICE and tv[t] >= MIN_TV and v20[t] > 0):
            continue
        if not (c[t - 1] <= ma25[t - 1] and c[t] > M and v[t] / v20[t] >= vr_th and c[t] > o[t] and M >= ma25[t - 1] and M >= ma75[t] * 0.97):
            continue
        a = atr[t]
        if not (np.isfinite(a) and a > 0):
            continue
        e = t + 1
        entry = o[e] * (1 + slip)
        stop = c[t] - atr_m * a
        if not (np.isfinite(entry) and entry > stop):
            continue
        risk = entry - stop
        tp = entry + tp_r * risk if tp_r else float("inf")
        half, part, exit_p, why, k = False, 0.0, None, None, e
        for k in range(e, min(e + hold, len(c))):
            if l[k] <= stop:
                exit_p, why = (min(o[k], stop) if k > e else stop), ("建値" if half else "損切り")
                break
            if not half and h[k] >= tp:
                part = 0.5 * ((max(o[k], tp) if k > e else tp) * (1 - slip) / entry - 1)
                half, stop = True, max(stop, entry)
            if k > e and np.isfinite(tr_ma[k]) and c[k] < tr_ma[k]:
                exit_p, why = c[k], "線割れ"
                break
        if exit_p is None:
            if k < e + hold - 1:
                continue
            exit_p, why = c[k], "時間切れ"
        cal = (idx[k] - idx[e]).days + 1
        rest = exit_p * (1 - slip) / entry - 1
        ret = (part + 0.5 * rest if half else rest) - RATE * cal / 365
        out.append({"date": idx[t], "ed": idx[e], "xd": idx[k], "entry": entry, "stop0": c[t] - atr_m * a,
                    "ret": ret, "r": ret / (risk / entry), "why": why, "days": int(k - e + 1), "rs": ind["ret60"][t]})
        busy = k
    return out


def portfolio(tr, closes, dates, sectors, start=6e6, risk=0.01, slots=5):
    """口座シミュレーション：資金600万円・現物相当（借入なし）。1回の損切りで資金の risk% を失う株数（100株単位）、
    1銘柄は資金÷slots まで、同じ業種は同時に持たない。毎日の終値で評価して最大の落ち込みを測る"""
    tr = tr.sort_values(["ed", "rs"], ascending=[True, False])
    by_ed = {k: g for k, g in tr.groupby("ed")}
    cash, eq, pos, curve, res_tr = start, start, [], [], []
    for dday in dates:
        for _, x in (by_ed.get(dday, pd.DataFrame()).iterrows() if dday in by_ed else []):
            if len(pos) >= slots or any(p["code"] == x.code or p["sec"] == sectors.get(x.code) for p in pos):
                continue
            rk = 1 - x.stop0 / x.entry
            if rk <= 0:
                continue
            val = min(eq * risk / rk, eq / slots, cash)
            sh = math.floor(val / x.entry / 100) * 100
            if sh < 100:
                continue
            cost = sh * x.entry
            cash -= cost
            pos.append({"code": x.code, "sec": sectors.get(x.code), "cost": cost, "entry": x.entry, "xd": x.xd, "ret": x.ret})
        keep = []
        for p in pos:
            if p["xd"] <= dday:
                cash += p["cost"] * (1 + p["ret"])
                res_tr.append(p["ret"] * p["cost"])
            else:
                keep.append(p)
        pos = keep
        mtm = sum(p["cost"] * (closes[p["code"]].get(dday, p["entry"]) / p["entry"]) for p in pos)
        eq = cash + mtm
        curve.append((dday, eq, mtm / eq if eq > 0 else 0))
    if not curve:
        return None
    s = pd.Series([e for _, e, _ in curve], index=[d for d, _, _ in curve])
    dd = (s / s.cummax() - 1).min()
    yrs = max((s.index[-1] - s.index[0]).days / 365.25, 0.1)
    m = s.resample("ME").last().pct_change().dropna()
    streak = cur = 0
    for v in res_tr:
        cur = cur + 1 if v <= 0 else 0
        streak = max(streak, cur)
    pnl = np.array(res_tr)
    return {"risk": risk, "slots": slots, "final": round(float(s.iloc[-1])), "cagr": round(((s.iloc[-1] / start) ** (1 / yrs) - 1) * 100, 1),
            "maxdd": round(float(dd) * 100, 1), "worst_m": round(float(m.min()) * 100, 1) if len(m) else None,
            "pos_m": round(float((m > 0).mean()) * 100) if len(m) else None, "trades": len(res_tr),
            "win": round(float((pnl > 0).mean()) * 100, 1) if len(pnl) else None, "streak": streak,
            "expo": round(float(np.mean([x for _, _, x in curve])) * 100), "years": round(yrs, 1),
            "by_year": {str(y): round((g.iloc[-1] / g.iloc[0] - 1) * 100, 1) for y, g in s.groupby(s.index.year)}}


def robustness(data, uni, regime, mret60, mk):
    """近い条件81通り × F3（追い風×TOPIXより強い）。2026年は答え合わせ用"""
    sectors = dict(zip(uni["code"].astype(str), uni["sector"].astype(str)))
    combos = [(vr, am, tm, tp) for vr in (1.3, 1.5, 2.0) for am in (1.5, 2.0, 3.0) for tm in (20, 25, 30) for tp in (None, 2, 3)]
    rows = {cb: [] for cb in combos}
    stress = []
    for t, d in data.items():
        if len(d) < 150:
            continue
        try:
            ind = indicators(d)
            for cb in combos:
                for x in sim_up(d, ind, *cb):
                    x["code"] = t[:-2]
                    rows[cb].append(x)
            for x in sim_up(d, ind, slip=SLIP * 3):
                x["code"] = t[:-2]
                stress.append(x)
        except Exception as e:
            log(f"{t}: 頑健性の検証を飛ばします {str(e)[:80]}")

    def f3(lst):
        df = pd.DataFrame(lst)
        if df.empty:
            return df
        df["regime"] = [regime.get(x) for x in df.date] if regime is not None else None
        df["m60"] = [mret60.get(x) for x in df.date] if mret60 is not None else np.nan
        df["strong"] = (df.rs - df.m60) > 0.05
        return df[(df.regime == "追い風") & df.strong]

    sens = []
    base = None
    for cb, lst in rows.items():
        df = f3(lst)
        al = summarize(df) if len(df) else None
        if not al:
            continue
        a, b = summarize(df[df.date.dt.year < 2026]), summarize(df[df.date.dt.year >= 2026])
        item = {"vr": cb[0], "atr": cb[1], "ma": cb[2], "tp": cb[3], **al, "is": a and a["avg"], "oos": b and b["avg"]}
        sens.append(item)
        if cb == (1.5, 2.0, 25, None):
            base = df
    sens.sort(key=lambda g: -min(g["is"] if g["is"] is not None else -99, g["oos"] if g["oos"] is not None else -99))
    st = f3(stress)
    res = {"sens": sens, "sens_pos": round(sum(1 for g in sens if g["avg"] > 0) / max(len(sens), 1) * 100),
           "sens_both": round(sum(1 for g in sens if (g["is"] or -1) > 0 and (g["oos"] or -1) > 0) / max(len(sens), 1) * 100),
           "stress": summarize(st) if len(st) else None}
    # 口座シミュレーション（採用ルール、と近い条件で一番安定していたもの）
    closes = {c: {i: float(v) for i, v in data[c + ".T"]["Close"].items()} for c in set(base.code)} if base is not None and len(base) else {}
    dates = [x for x in mk.index if base is not None and len(base) and x >= base.ed.min()] if mk is not None else []
    port = []
    if base is not None and len(base):
        for rk in (0.005, 0.01, 0.02):
            for sl in (3, 5, 8):
                p = portfolio(base, closes, dates, sectors, risk=rk, slots=sl)
                if p:
                    port.append({"rule": "採用ルール", **p})
        best = sens[0] if sens else None
        if best and (best["vr"], best["atr"], best["ma"], best["tp"]) != (1.5, 2.0, 25, None):
            bdf = f3(rows[(best["vr"], best["atr"], best["ma"], best["tp"])])
            closes.update({c: {i: float(v) for i, v in data[c + ".T"]["Close"].items()} for c in set(bdf.code) if c not in closes})
            for rk in (0.005, 0.01):
                p = portfolio(bdf, closes, dates, sectors, risk=rk, slots=5)
                if p:
                    port.append({"rule": f'近い条件の最安定（出来高{best["vr"]}倍・損切り値幅×{best["atr"]}・{best["ma"]}日線・利確{best["tp"] or "なし"}）', **p})
    res["portfolio"] = port
    return res


# ---------- 売り方の比較（5日線・10日線・半分売り・買い直し） ----------
EXIT_STUDY = {
    "V0": ("今のルール：25日線割れで全部売る", 25, None, False),
    "V1": ("5日線割れで全部売る", 5, None, False),
    "V2": ("5日線割れで売り、高値を抜けたら買い直す", 5, None, True),
    "V3": ("5日線割れで半分、25日線割れで残りを売る", 25, 5, False),
    "V4": ("5日線割れで半分・25日線割れで残り＋買い直し", 25, 5, True),
    "V5": ("10日線割れで全部売る", 10, None, False),
    "V6": ("10日線割れで売り、高値を抜けたら買い直す", 10, None, True),
    "V7": ("10日線割れで半分、25日線割れで残りを売る", 25, 10, False),
}


def sim_chain(d, ind, full_ma=25, half_ma=None, reentry=False, vr_th=2.0, atr_m=2.0, max_legs=5, wait=20, hold=None):
    """25日線上抜け（出来高vr_th倍）で買い、終値が full_ma日線を割ったら全部売る。
    half_ma があれば、終値がその線を割った日に半分売る。
    reentry なら、全部売った後 wait日以内に、それまでの最高値を抜けたら（逆指値で）買い直す。
    25日線を終値で割ったら買い直しは打ち切り。1つの取引（買い直しを含む）の損益を返す"""
    hold = hold or HOLD * 2
    o, h, l, c = (d[k].astype(float).to_numpy() for k in ("Open", "High", "Low", "Close"))
    v = np.nan_to_num(d["Volume"].astype(float).to_numpy())
    idx = d.index
    C = pd.Series(c)
    ma = {n: C.rolling(n).mean().to_numpy() for n in {5, 10, 25, full_ma, half_ma or 5}}
    ma25, ma75 = ma[25], C.rolling(75).mean().to_numpy()
    tv = (C * v).rolling(20).mean().to_numpy()
    v20 = pd.Series(v).shift(1).rolling(20).mean().to_numpy()
    atr = ind["atr"]
    out, busy, n = [], -1, len(c)

    def leg(e, entry, stop):
        """1回の保有。戻り値：(損益率, 終わった位置, 最高値, 理由)"""
        half, part, peak, k = False, 0.0, h[e], e
        for k in range(e, min(e + hold, n)):
            peak = max(peak, h[k])
            if l[k] <= stop:
                px = min(o[k], stop) if k > e else stop
                rest = px * (1 - SLIP) / entry - 1
                return (part + 0.5 * rest if half else rest), k, peak, "損切り"
            if k > e and half_ma and not half and np.isfinite(ma[half_ma][k]) and c[k] < ma[half_ma][k]:
                part, half = 0.5 * (c[k] * (1 - SLIP) / entry - 1), True
            if k > e and np.isfinite(ma[full_ma][k]) and c[k] < ma[full_ma][k]:
                rest = c[k] * (1 - SLIP) / entry - 1
                return (part + 0.5 * rest if half else rest), k, peak, "線割れ"
        if k < e + hold - 1:
            return None
        rest = c[k] * (1 - SLIP) / entry - 1
        return (part + 0.5 * rest if half else rest), k, peak, "時間切れ"

    for t in range(80, n - 1):
        if t <= busy:
            continue
        M = ma25[t]
        if not (np.isfinite(M) and np.isfinite(ma75[t]) and c[t] >= trade.MIN_PRICE and tv[t] >= MIN_TV and v20[t] > 0):
            continue
        if not (c[t - 1] <= ma25[t - 1] and c[t] > M and v[t] / v20[t] >= vr_th and c[t] > o[t] and M >= ma25[t - 1] and M >= ma75[t] * 0.97):
            continue
        a = atr[t]
        e = t + 1
        if not (np.isfinite(a) and a > 0 and e < n):
            continue
        entry = o[e] * (1 + SLIP)
        stop = c[t] - atr_m * a
        if not (np.isfinite(entry) and entry > stop):
            continue
        total, legs, start, first_risk = 0.0, 0, e, (entry - stop) / entry
        r = leg(e, entry, stop)
        if r is None:
            continue
        why0 = r[3]
        while True:
            ret, k, peak, why = r
            cal = (idx[k] - idx[e]).days + 1
            total += ret - RATE * cal / 365
            legs += 1
            end = k
            if not reentry or legs >= max_legs or why == "時間切れ":
                break
            j = next((j for j in range(k + 1, min(k + 1 + wait, n))
                      if (np.isfinite(ma25[j - 1]) and c[j - 1] < ma25[j - 1]) or h[j] >= peak), None)
            if j is None or (np.isfinite(ma25[j - 1]) and c[j - 1] < ma25[j - 1]):
                end = j if j is not None else end
                break
            e = j
            entry = max(o[j], peak) * (1 + SLIP)
            a = atr[j - 1]
            if not (np.isfinite(a) and a > 0):
                break
            stop = entry - atr_m * a
            r = leg(e, entry, stop)
            if r is None:
                break
        out.append({"date": idx[t], "ret": total, "r": total / first_risk, "legs": legs, "why": why0,
                    "days": int(end - start + 1), "rs": ind["ret60"][t]})
        busy = end
    return out


def exit_study(data, regime, mret60):
    rows = {k: [] for k in EXIT_STUDY}
    for t, d in data.items():
        if len(d) < 150:
            continue
        try:
            ind = indicators(d)
            for k, (_, fm, hm, re_) in EXIT_STUDY.items():
                for x in sim_chain(d, ind, fm, hm, re_):
                    rows[k].append(x)
        except Exception as e:
            log(f"{t}: 売り方の比較を飛ばします {str(e)[:80]}")
    out = []
    for k, lst in rows.items():
        df = pd.DataFrame(lst)
        if df.empty:
            continue
        df["regime"] = [regime.get(x) for x in df.date] if regime is not None else None
        df["m60"] = [mret60.get(x) for x in df.date] if mret60 is not None else np.nan
        df = df[(df.regime == "追い風") & ((df.rs - df.m60) > 0.05)]
        al = summarize(df)
        if not al:
            continue
        a, b = summarize(df[df.date.dt.year < 2026]), summarize(df[df.date.dt.year >= 2026])
        out.append({"id": k, "name": EXIT_STUDY[k][0], **al, "legs": round(float(df.legs.mean()), 2),
                    "is": a and a["avg"], "oos": b and b["avg"], "is_pf": a and a["pf"], "oos_pf": b and b["pf"]})
    return out


if __name__ == "__main__":
    main()
