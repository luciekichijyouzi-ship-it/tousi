# -*- coding: utf-8 -*-
"""トレード候補の自動判定（短期売買の候補探し）

  python trade.py daily   … 毎日16時（大引け後）。全上場株の日足から
                            ・スイング：上昇トレンド中の25日線タッチ（押し目・反発確認）
                            ・初動：60日高値ブレイク／25日線上抜け（出来高増加つき）
                            ・デイトレ監視リスト：売買代金が大きく値幅も大きい銘柄（翌日用）
                            を trade.json に保存
  python trade.py live    … 場中30分ごと。監視リストの5分足から当日の勢いを trade_live.json に保存

データは Yahoo Finance（yfinance）。場中のデータは約20分遅れです。
本スクリプトは候補を機械的に抽出するだけで、売買を勧めるものではありません。
"""
import json, math, os, sys, time, datetime as dt
from pathlib import Path

import pandas as pd
import yfinance as yf

import screen  # 上場銘柄一覧の取得・ログ・再試行を共用
import earn    # 決算発表予定日（JPXの公開Excel）

BASE = Path("docs") if Path("docs/index.html").exists() else Path(".")
OUT_DAILY = BASE / "trade.json"
OUT_LIVE = BASE / "trade_live.json"
OUT_QUOTES = BASE / "trade_quotes.json"
OUT_EARN = BASE / "trade_earn.json"
PEAD_AGE = 5             # 合図から5営業日までは参考として残す
QUOTE_DAYS = 15          # デモ記録の判定用に、直近15営業日の高値・安値・終値を残す
QUOTE_KEEP = 75          # 候補に出てから75日（最長8週間の保有＋余裕）は株価を残す
JST = dt.timezone(dt.timedelta(hours=9))
log = screen.log

SWING_MIN_TV = float(os.getenv("SWING_MIN_TV") or 1e8)     # スイング：20日平均売買代金 1億円以上
DAY_MIN_TV = float(os.getenv("DAY_MIN_TV") or 5e8)         # デイトレ：5億円以上
DAY_MIN_ATR = float(os.getenv("DAY_MIN_ATR") or 2.5)       # デイトレ：1日の平均値幅 2.5%以上
WATCH_N = int(os.getenv("WATCH_N") or 150)
REF = os.getenv("TRADE_REF") or "285A"                      # 値動きを比べる基準の銘柄（キオクシア）
SIM_MIN_TV = float(os.getenv("SIM_MIN_TV") or 2e9)         # 似た動き：売買代金20億円以上
SIM_MIN_PRICE = float(os.getenv("SIM_MIN_PRICE") or 1000)
SIM_N = 30
MARKET = "1306.T"                                           # 地合いの判定（TOPIX連動ETF）
LIST_N = 60
MIN_PRICE = 100


def r(v, nd=None):
    """JSON用に丸める（NaN・無限大は None）"""
    if v is None:
        return None
    try:
        v = float(v)
    except Exception:
        return None
    if not math.isfinite(v):
        return None
    if nd is None:
        nd = 1 if abs(v) < 1000 else 0
    v = round(v, nd)
    return int(v) if nd == 0 else v


def _frame(data, t):
    d = data[t] if isinstance(data.columns, pd.MultiIndex) else data
    d = d[["Open", "High", "Low", "Close", "Volume"]].dropna(subset=["Close"])
    return d[d["Close"] > 0]


def download(tickers, **kw):
    """一括取得。取れなかった銘柄は小分けで1回だけ取り直す"""
    out = {}

    def chunk(ts, label):
        data = screen.retry(lambda: yf.download(ts, group_by="ticker", auto_adjust=False, actions=False,
                                                threads=True, progress=False, **kw), label=label)
        if data is None or data.empty:
            return
        for t in ts:
            try:
                d = _frame(data, t)
                if len(d):
                    out[t] = d
            except Exception:
                pass

    for i in range(0, len(tickers), 200):
        chunk(tickers[i:i + 200], f"取得 {i}")
        time.sleep(1)
    miss = [t for t in tickers if t not in out]
    if miss and len(miss) < len(tickers):
        log(f"取り直し：{len(miss)}銘柄")
        time.sleep(20)
        for i in range(0, len(miss), 50):
            chunk(miss[i:i + 50], f"取り直し {i}")
            time.sleep(3)
    log(f"取得 {len(out)} / {len(tickers)} 銘柄")
    return out


def short_market(m):
    m = str(m)
    for k in ("プライム", "スタンダード", "グロース"):
        if k in m:
            return k
    return m[:6]


# ---------- 日足の判定 ----------
def corr_ref(c, ref_ret, n=60):
    """基準銘柄との日々の値動きの相関（直近60日・同じ日付どうし）"""
    if ref_ret is None:
        return None
    a = c.pct_change().iloc[-n:]
    j = pd.concat([a, ref_ret], axis=1, join="inner").dropna()
    if len(j) < 40 or j.iloc[:, 0].std() == 0:
        return None
    return float(j.iloc[:, 0].corr(j.iloc[:, 1]))


def analyze(d, ref_ret=None, m60=None):
    """1銘柄の日足から指標とシグナルを計算。条件に合わなければ None"""
    if len(d) < 90:
        return None
    o, h, l, c, v = (d[k].astype(float) for k in ("Open", "High", "Low", "Close", "Volume"))
    v = v.fillna(0)
    ma25, ma75 = c.rolling(25).mean(), c.rolling(75).mean()
    tv = (c * v).rolling(20).mean()                         # 20日平均の売買代金
    v20 = v.shift(1).rolling(20).mean()                     # 当日を除く20日平均の出来高
    tr = pd.concat([h - l, (h - c.shift(1)).abs(), (l - c.shift(1)).abs()], axis=1).max(axis=1)
    atr = (tr.rolling(14).mean() / c * 100)
    C, O, H, L = c.iloc[-1], o.iloc[-1], h.iloc[-1], l.iloc[-1]
    M25, M75 = ma25.iloc[-1], ma75.iloc[-1]
    if not all(map(math.isfinite, (C, M25, M75))) or C < MIN_PRICE:
        return None
    TV, ATR = tv.iloc[-1], atr.iloc[-1]
    VR = v.iloc[-1] / v20.iloc[-1] if v20.iloc[-1] > 0 else None
    slope25 = (M25 / ma25.iloc[-6] - 1) * 100
    slope75 = (M75 / ma75.iloc[-6] - 1) * 100
    d25 = (C / M25 - 1) * 100
    prev = c.iloc[-2]
    up = M25 > M75 and slope25 > 0 and slope75 >= 0
    trend = "上昇" if up else ("下降" if M25 < M75 and slope25 < 0 else "横ばい")
    hi60 = h.iloc[-61:-1].max()
    base = {
        "c": r(C), "chg": r((C / prev - 1) * 100, 2), "ma25": r(M25), "ma75": r(M75), "d25": r(d25, 1),
        "s25": r(slope25, 2), "vr": r(VR, 2), "tv": r(TV / 1e8, 1), "atr": r(ATR, 2), "trend": trend,
        "h": r(H), "l": r(L), "v20": r(v20.iloc[-1], 0), "hi60": r(hi60),
        # 1日前の値（場中の処理が判定日と同じ日を読んだ時に、前日比を正しく出すため）
        "pc": r(prev), "ph": r(h.iloc[-2]), "pl": r(l.iloc[-2]), "pv20": r(v20.iloc[-2], 0),
        "kx": r(corr_ref(c, ref_ret), 2),
        # TOPIXより強いか：60日の値上がり率の差（%）。検証済みルールは +5 以上
        "rs": r(((C / c.iloc[-61] - 1) - m60) * 100, 1) if m60 is not None and len(c) > 61 else None,
    }
    res = {"base": base, "swing": None, "brk": None, "day": None}

    # スイング：上昇トレンド中に25日線まで押した
    if up and TV >= SWING_MIN_TV:
        touched = bool((l.iloc[-3:] <= ma25.iloc[-3:] * 1.01).any())
        above_before = (c.iloc[-20:-3] / ma25.iloc[-20:-3]).max() >= 1.03
        if touched and above_before and M25 * 0.98 <= C <= M25 * 1.06:     # 25日線の近く（離れすぎは追いかけない）
            stop = M25 * 0.97
            confirmed = C > M25 and C > h.iloc[-2] and C >= O
            tgt = h.iloc[-60:].max()
            tgt = tgt if tgt > C * 1.02 else None
            rr = (tgt - C) / (C - stop) if tgt and C > stop else None
            res["swing"] = {"sig": "反発確認" if confirmed else "押し目", "stop": r(stop), "tgt": r(tgt), "rr": r(rr, 1)}

    # 初動：60日高値ブレイク（出来高2倍以上）／25日線上抜け（出来高1.5倍以上）
    if TV >= SWING_MIN_TV and VR is not None:
        if C > hi60 and VR >= 2 and C >= O and d25 <= 15 and slope25 >= 0:
            res["brk"] = {"sig": "高値ブレイク", "stop": r(max(hi60 * 0.97, M25)), "line": r(hi60)}
        elif c.iloc[-2] <= ma25.iloc[-2] and C > M25 and VR >= 1.5 and C > O and M25 >= ma25.iloc[-2] and M25 >= M75 * 0.97:
            res["brk"] = {"sig": "25日線上抜け", "stop": r(min(L, M25 * 0.97)), "line": r(M25)}

    # デイトレ監視：売買代金と値幅の両方が大きい
    if TV >= DAY_MIN_TV and ATR >= DAY_MIN_ATR:
        res["day"] = {"score": r(ATR * math.sqrt(TV / 1e8), 2)}

    # 基準銘柄（キオクシア）と似た動き：相関0.5以上・売買代金20億円以上・株価1000円以上
    kx = base["kx"]
    if kx is not None and kx >= 0.5 and TV >= SIM_MIN_TV and C >= SIM_MIN_PRICE:
        res["sim"] = True

    if res["swing"] or res["brk"] or res["day"] or res.get("sim"):
        n = 60
        res["spark"] = {"c": [r(x) for x in c.iloc[-n:]], "m": [r(x) for x in ma25.iloc[-n:]]}
        return res
    return None


def daily():
    t0 = time.time()
    uni = screen.load_universe()
    uni["yft"] = uni["code"].astype(str) + ".T"
    info = {row.yft: row for row in uni.itertuples()}
    data = download(list(info) + [MARKET], period="1y", interval="1d")
    mk = data.pop(MARKET, None)
    m60 = float(mk["Close"].iloc[-1] / mk["Close"].iloc[-61] - 1) if mk is not None and len(mk) > 61 else None
    ref = data.get(REF + ".T")
    ref_ret = ref["Close"].astype(float).pct_change().iloc[-60:] if ref is not None and len(ref) > 60 else None
    if ref_ret is None:
        log(f"基準銘柄 {REF} の株価が取れないため、似た動きの判定を飛ばします")
    swing, brk, day, sim, asof = [], [], [], [], None
    for t, d in data.items():
        try:
            a = analyze(d, ref_ret, m60)
        except Exception as e:
            log(f"{t}: 計算できません {str(e)[:80]}")
            continue
        last = d.index[-1]
        asof = max(asof, last) if asof is not None else last
        if not a:
            continue
        row = info[t]
        item = {"code": str(row.code), "name": str(row.name), "sector": str(row.sector),
                "mkt": short_market(row.market), "date": str(last)[:10], **a["base"], "spark": a["spark"]}
        if a["swing"]:
            swing.append({**item, **a["swing"]})
        if a["brk"]:
            brk.append({**item, **a["brk"]})
        if a.get("sim"):
            sim.append(item)
        if a["day"]:
            day.append({**item, **a["day"], "tags": [x for x, ok in (("押し目", a["swing"]), (a["brk"] and a["brk"]["sig"], a["brk"])) if ok]})
    # 最新の営業日のデータだけ（取引が止まっている銘柄を除く）
    asof_s = str(asof)[:10] if asof is not None else None
    keep = lambda xs: [x for x in xs if x["date"] == asof_s]
    swing = sorted(keep(swing), key=lambda x: (x["sig"] != "反発確認", -(x["rr"] or 0), -(x["s25"] or 0)))[:LIST_N]
    brk = sorted(keep(brk), key=lambda x: -(x["vr"] or 0))[:LIST_N]
    day = sorted(keep(day), key=lambda x: -x["score"])[:WATCH_N]
    sim = sorted(keep(sim), key=lambda x: -(x["kx"] or 0))[:SIM_N]
    try:
        pead, upcoming, n_earn = pead_all(data, info, mk, asof)
    except Exception as e:
        log(f"決算後の上昇の判定に失敗（続行）: {str(e)[:150]}")
        pead, upcoming, n_earn = [], [], 0
    out = {"updated": dt.datetime.now(JST).strftime("%Y-%m-%d %H:%M"), "asof": asof_s,
           "scanned": len(data), "universe": int(len(uni)),
           "pead": pead, "upcoming": upcoming, "earn_stocks": n_earn,
           "params": {"swing_min_tv": SWING_MIN_TV, "day_min_tv": DAY_MIN_TV, "day_min_atr": DAY_MIN_ATR},
           "ref": REF, "market": market_state(mk),
           "swing": swing, "breakout": brk, "daywatch": day, "similar": sim}
    save(OUT_DAILY, out)
    safe_quotes(data, asof_s, [x["code"] for x in swing + brk + day + sim + pead])
    log(f"決算後の上昇 {len(pead)}件（うち今日の合図 {sum(1 for x in pead if x['age'] == 0)}）・決算待ち {len(upcoming)}社")
    log(f"完了：スイング{len(swing)}・初動{len(brk)}・デイトレ監視{len(day)}・似た動き{len(sim)}（{asof_s}、{(time.time() - t0) / 60:.1f}分）")


# ---------- 決算後の上昇（10年の検証で選んだスイングのルール） ----------
def _arr(d):
    o, h, l, c, v = (d[k].astype(float).to_numpy() for k in ("Open", "High", "Low", "Close", "Volume"))
    v = pd.Series(v).fillna(0).to_numpy()
    v20 = pd.Series(v).shift(1).rolling(20).mean().to_numpy()
    vr = [(a / b if b == b and b > 0 else 0.0) for a, b in zip(v, v20)]
    return o, h, l, c, v, vr


def pead_signal(o, c, vr, d, t):
    """発表日 d と翌日 t(=d+1) のうち出来高の倍率が大きい日を反応日とし、その日が 前日比プラス・陽線・出来高1.5倍以上"""
    if d < 1 or t >= len(c):
        return None
    k = d if vr[d] >= vr[t] else t
    if c[k] > c[k - 1] and c[k] > o[k] and vr[k] >= 1.5:
        return k
    return None


def prior_dates_yf(ticker):
    """前回の決算日が手元にない時だけ、Yahoo Finance から探す（取れない銘柄もある）"""
    try:
        ed = yf.Ticker(ticker).get_earnings_dates(limit=8)
        return [x.tz_convert(JST).date() for x in ed.index] if ed is not None and len(ed) else []
    except Exception:
        return []


def pead_scan(ticker, d, dates, mk_close, today_i=None):
    """直近の決算に対する合図を探す。戻り値：合図の内容（なければ None）と、今日時点の強さ・売買代金"""
    n = len(d)
    if n < 120:
        return None, None
    idx = [x.date() for x in d.index]
    o, h, l, c, v, vr = _arr(d)
    C = pd.Series(c)
    tv = float((C * pd.Series(v)).rolling(20).mean().iloc[-1])
    mk = mk_close.reindex(d.index).ffill() if mk_close is not None else None

    def rs_at(i):
        if mk is None or i < 61 or not c[i - 60] or not mk.iloc[i - 60]:
            return None
        return ((c[i] / c[i - 60] - 1) - (float(mk.iloc[i]) / float(mk.iloc[i - 60]) - 1)) * 100

    quick = {"tv": r(tv / 1e8, 1), "rs": r(rs_at(n - 1), 1)}
    pos = lambda day: next((i for i, x in enumerate(idx) if x >= day), None)
    hit = None
    for day in sorted(dates, reverse=True):
        di = pos(day)
        if di is None:
            continue
        t = di + 1
        if t > n - 1 or n - 1 - t > PEAD_AGE:
            continue
        k = pead_signal(o, c, vr, di, t)
        if k is not None:
            hit = (di, t, k, day)
        break                                   # 一番新しい決算だけを見る
    if not hit:
        return None, quick
    di, t, k, day = hit
    tr = pd.concat([d["High"] - d["Low"], (d["High"] - d["Close"].shift(1)).abs(), (d["Low"] - d["Close"].shift(1)).abs()], axis=1).max(axis=1)
    atr = float(tr.rolling(14).mean().iloc[t])
    ma25 = C.rolling(25).mean()
    if not (math.isfinite(atr) and atr > 0 and c[t] >= MIN_PRICE and tv >= SWING_MIN_TV):
        return None, quick
    # 初回かどうか：前の決算（40〜90営業日前）でも合図が出ていたら「2回連続」
    first, src = None, None
    prev = [x for x in dates if x < day]
    cand = [pos(x) for x in prev]
    cand = [x for x in cand if x is not None and 40 <= t - (x + 1) <= 90]
    if not cand and (rs_at(t) or -99) >= 5 and tv >= 20e8:
        cand = [pos(x) for x in prior_dates_yf(ticker) if x < day]
        cand = [x for x in cand if x is not None and 40 <= t - (x + 1) <= 90]
        src = "Yahoo" if cand else None
    else:
        src = "JPX" if cand else None
    if cand:
        pd_ = max(cand)
        first = pead_signal(o, c, vr, pd_, pd_ + 1) is None
    else:                                       # 前回の決算日が分からない：大きく買われた日があったかで推定
        lo, hi = max(1, t - 90), t - 40
        spike = any(c[i] > c[i - 1] * 1.03 and c[i] > o[i] and vr[i] >= 2 for i in range(lo, hi + 1))
        first, src = (not spike), "推定"
    sig = {"sig": "決算後の上昇", "earn": day.isoformat(), "sig_date": str(idx[t]), "age": int(n - 1 - t), "ct": r(c[t]),
           "stop": r(c[t] - 2 * atr), "atr": r(atr / c[t] * 100, 2), "vr": r(vr[k], 2), "run": r((c[t] / c[di - 1] - 1) * 100, 1),
           "rs": r(rs_at(t), 1), "tv": r(tv / 1e8, 1), "first": bool(first), "first_src": src,
           "c": r(c[-1]), "chg": r((c[-1] / c[-2] - 1) * 100, 2), "ma25": r(float(ma25.iloc[-1])),
           "spark": {"c": [r(x) for x in c[-60:]], "m": [r(x) for x in ma25.iloc[-60:]]}}
    return sig, quick


def pead_all(data, info, mk, asof):
    """決算後の上昇の合図と、これから決算を迎える監視銘柄"""
    try:
        store = earn.update(OUT_EARN)
    except Exception as e:
        log(f"決算発表予定日の更新に失敗（続行）: {str(e)[:120]}")
        store = {}
    mk_close = mk["Close"].astype(float) if mk is not None else None
    today = asof.date() if asof is not None else dt.datetime.now(JST).date()
    sigs, upcoming = [], []
    for t, d in data.items():
        code = t[:-2]
        ds = [dt.date.fromisoformat(x) for x in store.get(code, [])]
        if not ds or str(d.index[-1])[:10] != str(asof)[:10]:
            continue
        try:
            sig, quick = pead_scan(t, d, [x for x in ds if x <= today], mk_close)
        except Exception as e:
            log(f"{t}: 決算後の判定ができません {str(e)[:80]}")
            continue
        row = info[t]
        meta = {"code": code, "name": str(row.name), "sector": str(row.sector), "mkt": short_market(row.market)}
        if sig:
            sigs.append({**meta, **sig})
        nxt = [x for x in ds if today < x <= today + dt.timedelta(days=10)]
        if nxt and quick and (quick["tv"] or 0) >= 20 and (quick["rs"] or -99) >= 5:
            upcoming.append({**meta, "date": min(nxt).isoformat(), **quick})
    sigs.sort(key=lambda x: (x["age"], not x["first"], -(x["rs"] or -99)))
    upcoming.sort(key=lambda x: (x["date"], -(x["rs"] or 0)))
    return sigs[:80], upcoming[:60], len(store)


def safe_quotes(data, asof_s, codes):
    try:
        quotes(data, asof_s, codes)
    except Exception as e:
        log(f"デモ記録用の株価を保存できません（続行）: {str(e)[:150]}")


def quotes(data, asof_s, codes):
    """デモ記録の判定用：候補に出た銘柄の直近の高値・安値・終値（銘柄は45日間残す）"""
    old = {}
    if OUT_QUOTES.exists():
        try:
            old = json.loads(OUT_QUOTES.read_text(encoding="utf-8")).get("seen", {})
        except Exception:
            old = {}
    today = dt.date.fromisoformat(asof_s) if asof_s else dt.date.today()
    seen = {c: d for c, d in old.items() if (today - dt.date.fromisoformat(d)).days <= QUOTE_KEEP}
    for c in codes:
        seen[c] = asof_s
    dates = None
    ref = data.get(REF + ".T")
    if ref is not None:
        dates = [str(x)[:10] for x in ref.index[-QUOTE_DAYS:]]
    if not dates:
        dates = sorted({str(x)[:10] for d in data.values() for x in d.index[-QUOTE_DAYS:]})[-QUOTE_DAYS:]
    q = {}
    for c in sorted(seen):
        d = data.get(c + ".T")
        if d is None:
            continue
        ma25 = d["Close"].astype(float).rolling(25).mean()
        m = {str(i)[:10]: (r(row.High), r(row.Low), r(row.Close), r(ma25.loc[i])) for i, row in d.iloc[-QUOTE_DAYS - 5:].iterrows()}
        q[c] = [list(m[x]) if x in m else None for x in dates]
    save(OUT_QUOTES, {"asof": asof_s, "dates": dates, "seen": seen, "q": q})


def market_state(d):
    """地合い：TOPIX連動ETFが25日線の上で25日線が上向きなら「追い風」、両方とも逆なら「逆風」"""
    if d is None or len(d) < 80:
        return None
    c = d["Close"].astype(float)
    m25, m75 = c.rolling(25).mean(), c.rolling(75).mean()
    C, M, s = c.iloc[-1], m25.iloc[-1], (m25.iloc[-1] / m25.iloc[-6] - 1) * 100
    up, rising = C > M, s > 0
    state = "追い風" if up and rising else "逆風" if not up and not rising else "どちらでもない"
    return {"state": state, "c": r(C), "ma25": r(M), "ma75": r(m75.iloc[-1]), "d25": r((C / M - 1) * 100, 1),
            "s25": r(s, 2), "chg": r((C / c.iloc[-2] - 1) * 100, 2)}


# ---------- 場中の判定 ----------
SESSION_MIN = 150 + 180          # 前場 9:00-11:30、後場 12:30-15:30


def elapsed_min(ts):
    m = ts.hour * 60 + ts.minute + 5                     # 5分足は始まりの時刻なので5分足す
    am = min(max(m - 540, 0), 150)
    pm = min(max(m - 750, 0), 180)
    return am + pm


def live():
    if not OUT_DAILY.exists():
        log("trade.json がありません。先に daily を実行してください")
        return
    base = json.loads(OUT_DAILY.read_text(encoding="utf-8"))
    watch = {x["code"] + ".T": x for x in base.get("daywatch", []) + base.get("similar", [])}
    if not watch:
        log("デイトレ監視リストが空です")
        return
    data = download(list(watch), period="1d", interval="5m")
    items, last_ts = [], None
    for t, d in data.items():
        try:
            idx = d.index.tz_convert(JST) if d.index.tz is not None else d.index.tz_localize("UTC").tz_convert(JST)
            d = d.set_axis(idx)
            day0 = idx[-1].date()
            d = d[[x.date() == day0 for x in d.index]]
            if d.empty:
                continue
            w = watch[t]
            same = str(day0) == str(base.get("asof"))      # 判定日と同じ日 → その前日の値と比べる
            prev = w.get("pc") if same else w["c"]
            pH, pL, v20 = (w.get("ph"), w.get("pl"), w.get("pv20")) if same else (w.get("h"), w.get("l"), w.get("v20"))
            if not prev:
                continue
            O, H, L, C = float(d["Open"].iloc[0]), float(d["High"].max()), float(d["Low"].min()), float(d["Close"].iloc[-1])
            V = float(d["Volume"].fillna(0).sum())
            tp = (d["High"] + d["Low"] + d["Close"]) / 3
            vw = (tp * d["Volume"].fillna(0)).cumsum() / d["Volume"].fillna(0).cumsum().replace(0, float("nan"))
            VW = float(vw.iloc[-1]) if math.isfinite(vw.iloc[-1]) else C
            el = elapsed_min(idx[-1])
            pace = V / (v20 * el / SESSION_MIN) if v20 and el > 0 else None
            pos = (C - L) / (H - L) if H > L else 0.5
            tags = []
            if pH and C > pH:
                tags.append("前日高値超え")
            if pL and C < pL:
                tags.append("前日安値割れ")
            if pace and pace >= 2:
                tags.append("出来高急増")
            tags.append("VWAP上" if C >= VW else "VWAP下")
            if pos >= 0.8 and C > prev:
                tags.append("高値圏")
            gap = (O / prev - 1) * 100
            if gap >= 2:
                tags.append("ギャップアップ")
            elif gap <= -2:
                tags.append("ギャップダウン")
            items.append({"code": w["code"], "name": w["name"], "sector": w["sector"], "mkt": w["mkt"],
                          "c": r(C), "prev": prev, "chg": r((C / prev - 1) * 100, 2), "gap": r(gap, 2),
                          "rng": r((H - L) / prev * 100, 2), "pace": r(pace, 2), "vwd": r((C / VW - 1) * 100, 2),
                          "o": r(O), "hi": r(H), "lo": r(L), "vw": r(VW), "tv": r(C * V / 1e8, 1),
                          "atr": w.get("atr"), "trend": w.get("trend"), "kx": w.get("kx"), "tags": tags,
                          "spark": {"c": [r(x) for x in d["Close"]], "m": [r(x) for x in vw]}})
            last_ts = max(last_ts, idx[-1]) if last_ts is not None else idx[-1]
        except Exception as e:
            log(f"{t}: 計算できません {str(e)[:80]}")
    now = dt.datetime.now(JST)
    asof = (last_ts + dt.timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M") if last_ts is not None else None
    is_today = last_ts is not None and last_ts.date() == now.date()
    items.sort(key=lambda x: -((x["pace"] or 0) * max(x["chg"] or 0, 0.1)))
    refc = next((x["chg"] for x in items if x["code"] == base.get("ref")), None)
    for x in items:                                       # 基準銘柄（キオクシア）より強いか
        x["vsref"] = r(x["chg"] - refc, 2) if refc is not None and x["chg"] is not None else None
    out = {"updated": now.strftime("%Y-%m-%d %H:%M"), "asof": asof, "open": bool(is_today and elapsed_min(now) < SESSION_MIN),
           "ref": base.get("ref"), "ref_chg": refc,
           "watch_from": base.get("asof"), "count": len(items), "items": items}
    save(OUT_LIVE, out)
    log(f"完了：{len(items)}銘柄（{asof} 時点）")


def save(path, obj):
    obj = screen.scrub(obj)
    old = None
    if path.exists():
        try:
            old = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            old = None
    # データの時点が前回と同じなら書き換えない（休日・昼休みに無駄なコミットをしない）
    if old and old.get("asof") == obj.get("asof") and {k: v for k, v in old.items() if k != "updated"} == {k: v for k, v in obj.items() if k != "updated"}:
        log("前回と同じデータのため保存しません")
        return
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False), encoding="utf-8")
    tmp.replace(path)
    log(f"保存：{path}（{path.stat().st_size // 1024}KB）")


if __name__ == "__main__":
    mode = (sys.argv[1] if len(sys.argv) > 1 else "daily").lower()
    {"daily": daily, "live": live}[mode]()
