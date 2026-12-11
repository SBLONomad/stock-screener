"""평일 장마감 후 실행: 국장 전 종목 일봉으로 지표 계산 → 후보·보유종목을 data/latest.json에 저장."""
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import FinanceDataReader as fdr

from indicators import MIN_MARCAP, MIN_RR, compute, passes, plan
from sectors import analyze as analyze_sectors

KST = timezone(timedelta(hours=9))
HOLDINGS = {"011930": "신성이엔지", "042660": "한화오션", "IREN": "IREN"}
TOP_N = 20
OUT = Path(__file__).parent / "data" / "latest.json"


UNI_CACHE = Path(__file__).parent / "data" / "universe_cache.csv"


def _listing():
    """종목 목록. GitHub 예약 실행이 늦어 다음 날 오전에 돌면 그날 목록 파일이 아직 없어 404가 난다(2026-12-11).
    그래서 KRX → KOSPI+KOSDAQ → 지난번 성공 때 저장한 목록 순서로 시도한다."""
    import pandas as pd
    cols = ["Code", "Name", "Market", "Marcap"]
    for get in (lambda: fdr.StockListing("KRX"),
                lambda: pd.concat([fdr.StockListing("KOSPI").assign(Market="KOSPI"),
                                   fdr.StockListing("KOSDAQ").assign(Market="KOSDAQ")])):
        try:
            lst = get()
            if len(lst) and set(cols) <= set(lst.columns):
                lst[cols].to_csv(UNI_CACHE, index=False)
                return lst
        except Exception as e:
            print("종목 목록 받기 실패, 다음 방법 시도:", type(e).__name__, e)
    if UNI_CACHE.exists():
        print("저장해 둔 종목 목록 사용:", UNI_CACHE)
        return pd.read_csv(UNI_CACHE, dtype={"Code": str})
    raise RuntimeError("종목 목록을 받을 수 없고 저장해 둔 목록도 없음")


def load_universe():
    lst = _listing()
    lst = lst[lst["Market"].isin(["KOSPI", "KOSDAQ", "KOSDAQ GLOBAL"])]
    lst = lst[~lst["Name"].str.contains("스팩|리츠|우$|우B$|우C$", regex=True)]
    lst = lst[lst["Marcap"] >= MIN_MARCAP]
    try:  # 업종 정보 (없어도 진행)
        desc = fdr.StockListing("KRX-DESC")[["Code", "Sector"]]
        lst = lst.merge(desc, on="Code", how="left")
    except Exception:
        lst["Sector"] = None
    return lst


def _get(symbol, start):
    try:
        df = fdr.DataReader(symbol, start)
        return df if df is not None and len(df) else None
    except Exception:
        return None


def naver_ok(start):
    """네이버 금융(FinanceDataReader 기본 경로)이 이 서버에 주가를 주는지 한 번 확인.
    2026-12-02부터 GitHub 서버(해외)에서 빈 값만 와서, 안 되면 처음부터 Yahoo로 받는다."""
    return _get("005930", start) is not None


def yahoo_symbol(code, market=None):
    if not code.isdigit():
        return f"YAHOO:{code}"  # 미국 종목(IREN 등)
    return f"YAHOO:{code}.{'KS' if market == 'KOSPI' else 'KQ'}"


def fetch(code, start, market=None, naver=True):
    """네이버 → Yahoo 순서. 시장을 모르면(보유 종목) 코스피(.KS) 다음 코스닥(.KQ)을 시도."""
    df = _get(code, start) if naver else None
    if df is not None:
        return df
    if market is None and code.isdigit():
        df = _get(yahoo_symbol(code, "KOSPI"), start)
        return df if df is not None else _get(yahoo_symbol(code, "KOSDAQ"), start)
    return _get(yahoo_symbol(code, market), start)


def main():
    today = datetime.now(KST)
    # 예약 실행이 두 번(본 실행+백업) 걸려 있어서, 오늘 데이터가 이미 있으면 건너뜀
    if os.getenv("GITHUB_EVENT_NAME") == "schedule" and OUT.exists():
        prev = json.loads(OUT.read_text())
        if prev.get("data_date") == today.strftime("%Y-%m-%d"):
            print("오늘 데이터 이미 있음 → 건너뜀")
            Path(os.getenv("GITHUB_OUTPUT", os.devnull)).open("a").write("skip=true\n")
            return
    start = (today - timedelta(days=170)).strftime("%Y-%m-%d")
    uni = load_universe()
    rows = uni.to_dict("records")

    print("종목 수:", len(rows))
    naver = naver_ok(start)
    print("주가 출처:", "네이버" if naver else "Yahoo(네이버가 빈 값)")
    with ThreadPoolExecutor(max_workers=8) as ex:
        dfs = list(ex.map(lambda r: fetch(r["Code"], start, r["Market"], naver), rows))

    cands, reasons, scanned, data_date = [], {}, 0, None
    for r, df in zip(rows, dfs):
        ind = compute(df)
        if not ind:
            continue
        scanned += 1
        data_date = max(data_date or ind["date"], ind["date"])
        ok, why = passes(ind, r["Marcap"])
        if not ok:
            reasons[why] = reasons.get(why, 0) + 1
            continue
        p = plan(ind)
        if p["rr"] < MIN_RR:
            reasons["손익비"] = reasons.get("손익비", 0) + 1
            continue
        cands.append({"code": r["Code"], "name": r["Name"], "market": r["Market"],
                      "sector": r.get("Sector"), "marcap_eok": round(r["Marcap"] / 1e8),
                      **ind, **p})

    cands.sort(key=lambda x: x["tech_score"], reverse=True)

    # 코스피 시총 상위 100 업종 분석 (이미 받은 일봉 재사용)
    sectors = {}
    try:
        closes = {r["Code"]: df["Close"] for r, df in zip(rows, dfs) if df is not None and len(df)}
        top = uni[uni["Market"] == "KOSPI"].nlargest(100, "Marcap")
        kospi = fdr.DataReader("KS11", start)["Close"].dropna()
        if kospi.index[-1].strftime("%Y-%m-%d") != data_date:   # 지수 데이터가 하루 늦으면 KODEX200으로 대체
            print("KS11 지연 → KODEX200(069500) 사용")
            kospi = fetch("069500", start, "KOSPI", naver)["Close"].dropna()
        sectors = analyze_sectors(top, closes, kospi)
    except Exception as e:
        print("업종 분석 실패:", e)

    holdings = {}
    for code, name in HOLDINGS.items():
        ind = compute(fetch(code, start, naver=naver))
        holdings[name] = ({"code": code, **ind} if ind else {"code": code, "error": "데이터 없음"})

    result = {
        "generated_at": today.strftime("%Y-%m-%d %H:%M KST"),
        "data_date": data_date,
        "stale": data_date != today.strftime("%Y-%m-%d"),
        "stats": {"universe": len(rows), "scanned": scanned, "passed": len(cands), "rejected": reasons},
        "note": "tech_score는 70점 만점(추세25+눌림25+거래량20). 모멘텀 30점은 리포트에서 뉴스로 판단.",
        "holdings": holdings,
        "candidates": cands[:TOP_N],
        "sectors": sectors,
    }
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(result, ensure_ascii=False, indent=1))
    print(f"scanned={scanned} passed={len(cands)} date={data_date}")
    if scanned == 0:
        sys.exit("데이터를 하나도 받지 못함")


if __name__ == "__main__":
    main()
