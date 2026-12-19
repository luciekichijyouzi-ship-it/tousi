import yfinance as yf, pandas as pd
pd.set_option("display.width", 200)
for t in ["1980.T", "7203.T", "6758.T", "285A.T", "2914.T"]:
    tk = yf.Ticker(t)
    print("=====", t)
    try:
        ed = tk.get_earnings_dates(limit=24)
        print("earnings_dates", None if ed is None else ed.shape); print(ed.head(24) if ed is not None else "")
    except Exception as e:
        print("earnings_dates ERR", e)
    try:
        q = tk.quarterly_income_stmt
        print("quarterly_income_stmt cols", list(q.columns)); print(q.loc[[i for i in q.index if "EPS" in i or "Net Income" == i]] if len(q) else "")
    except Exception as e:
        print("quarterly ERR", e)
    try:
        eh = tk.earnings_history
        print("earnings_history", eh)
    except Exception as e:
        print("earnings_history ERR", e)
