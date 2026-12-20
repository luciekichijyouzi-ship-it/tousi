# -*- coding: utf-8 -*-
"""決算発表予定日（JPXが公開しているExcel）を集めて trade_earn.json にためる
出典：日本取引所グループ「決算発表予定日」 https://www.jpx.co.jp/listing/event-schedules/financial-announcement/
（上場会社から連絡のあった予定。変更されることがあります）"""
import io, json, re, datetime as dt
from pathlib import Path
import pandas as pd
import requests
import screen

PAGE = "https://www.jpx.co.jp/listing/event-schedules/financial-announcement/index.html"
log = screen.log
CODE = re.compile(r"^\d{3}[0-9A-Z]$")
KEEP_DAYS = 400


def _date(v):
    if isinstance(v, (dt.datetime, pd.Timestamp)):
        return v.date() if not pd.isna(v) else None
    if isinstance(v, dt.date):
        return v
    s = str(v).strip()
    m = re.search(r"(20\d{2})[年/\-.](\d{1,2})[月/\-.](\d{1,2})", s)
    if m:
        try:
            return dt.date(int(m[1]), int(m[2]), int(m[3]))
        except ValueError:
            return None
    return None


def _code(v):
    if isinstance(v, float) and v == int(v):
        v = int(v)
    s = str(v).strip().upper()
    return s if CODE.match(s) else None


def parse(content):
    """Excelの中から（コード, 発表予定日）の組を拾う。列の並びが変わっても拾えるよう、行ごとに探す"""
    out = []
    for name, df in pd.read_excel(io.BytesIO(content), sheet_name=None, header=None).items():
        head = None                                         # 表の上にある「○年○月○日開示予定」
        for v in df.head(6).to_numpy().ravel():
            if isinstance(v, str) and "開示予定" in v and _date(v):
                head = _date(v)
                break
        col = None                                          # 「発表予定日」の列
        for row in df.head(15).itertuples(index=False):
            for k, v in enumerate(row):
                if isinstance(v, str) and "予定日" in v.replace("\n", "") and len(v) < 30 and "開示予定分" not in v:
                    col = k
                    break
            if col is not None:
                break
        for row in df.itertuples(index=False):
            code = next((c for c in (_code(v) for v in row[:5] if not pd.isna(v)) if c), None)
            if not code:
                continue
            if col is not None:
                d = None if pd.isna(row[col]) else _date(row[col])
            elif head:
                d = head
            else:                                           # 列名が見つからない時：行の最初の日付
                d = next((x for x in (_date(v) for v in row if not pd.isna(v) and not isinstance(v, (int, float))) if x), None)
            if d and 2020 <= d.year <= 2100:
                out.append((code, d))
    return out


def update(path, today=None):
    """JPXのページからExcelを全部読み、これまでの分に足して保存。戻り値：{コード: [日付…]}"""
    today = today or dt.datetime.now(screen.JST).date()
    p = Path(path)
    store = {}
    if p.exists():
        try:
            store = json.loads(p.read_text(encoding="utf-8")).get("dates", {})
        except Exception:
            store = {}
    got = 0
    try:
        html = screen.retry(lambda: requests.get(PAGE, timeout=60, headers={"User-Agent": "Mozilla/5.0"}), label="JPX 決算発表予定日").text
        links = sorted(set(re.findall(r'href="([^"]+\.xlsx?)"', html)))
        log(f"決算発表予定日：Excel {len(links)}件")
        for href in links:
            url = href if href.startswith("http") else "https://www.jpx.co.jp" + href
            try:
                r = requests.get(url, timeout=60, headers={"User-Agent": "Mozilla/5.0"})
                r.raise_for_status()
                rows = parse(r.content)
                log(f"  {url.rsplit('/', 1)[-1]}: {len(rows)}社")
                for code, d in rows:
                    s = store.setdefault(code, [])
                    if d.isoformat() not in s:
                        s.append(d.isoformat()); got += 1
            except Exception as e:
                log(f"  {url.rsplit('/', 1)[-1]}: 読めません {str(e)[:100]}")
    except Exception as e:
        log(f"決算発表予定日を取得できません（前回までの分で続行）: {str(e)[:120]}")
    lim = (today - dt.timedelta(days=KEEP_DAYS)).isoformat()
    store = {c: sorted(x for x in v if x >= lim) for c, v in store.items()}
    store = {c: v for c, v in store.items() if v}
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({"updated": today.isoformat(), "source": "JPX 決算発表予定日", "dates": store}, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    tmp.replace(p)
    log(f"決算発表予定日：{len(store)}社分（今回の追加 {got}件）")
    return store
