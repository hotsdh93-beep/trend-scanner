#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
보유 종목 감시 알림 (텔레그램)

트렌드 스캔이 끝난 뒤 실행해서, 미리 정해 둔 규칙에 걸린 것만 텔레그램으로 보낸다.
분석은 전부 규칙 기반이라 LLM 호출(토큰 비용)이 없다.

사용법
  python portfolio_watch.py kr|us|all          규칙 확인 후 알림 전송
  python portfolio_watch.py kr --dry-run       전송하지 않고 화면에만 출력 (PC에서 시험용)

설정 (공개 저장소이므로 보유 정보는 코드·data/에 절대 넣지 않는다)
  - GitHub Actions: 저장소 Settings → Secrets and variables → Actions 에
      PORTFOLIO_JSON      감시 규칙(아래 형식)
      TELEGRAM_BOT_TOKEN  텔레그램 봇 토큰
      TELEGRAM_CHAT_ID    알림 받을 채팅 ID
      KIS_ACCOUNT  (선택) 한국투자증권 계좌번호. 있으면 잔고를 조회(주간 자금현황, 손절 알림)
      KIS_APP_KEY, KIS_APP_SECRET  (선택) 한국투자증권 API 키. 있으면 감시 종목 시세를 증권사 공식 시세로 확인
  - PC: 같은 이름의 환경 변수, 또는 이 폴더의 portfolio.json (.gitignore에 포함됨)

PORTFOLIO_JSON 형식 예시
{
  "price_rules": [
    {"s": "043260.KQ", "n": "성호전자", "above": 63600, "above_msg": "목표가 도달: 절반 매도",
     "below": 19000, "below_msg": "정리 기준 이탈: 투자 이유가 틀렸다고 보고 정리", "warn_pct": 5}
  ],
  "trend_watch": [{"s": "000660.KS", "n": "SK하이닉스"}, {"s": "005930.KS", "n": "삼성전자"}],
  "exclude_industries": ["Semiconductors", "Semiconductor Equipment & Materials"],
  "holdings": [{"s": "043260.KQ", "n": "성호전자", "qty": 1000, "avg": 31800, "acct": "토스", "tag": "반도체·전자"}],
  "stop_pct": 7
}
holdings: API로 못 가져오는 계좌(토스 등)의 보유 내역. 주간 자금현황(weekly)에 한투 잔고와 합쳐서 보여 준다.
stop_pct: 한투 계좌 보유 종목이 평단 대비 이만큼(%) 내려간 날 손절 알림.
한투 잔고를 쓰려면 Secrets에 KIS_ACCOUNT(12345678-01)도 넣는다.
미국 종목은 "excd"(한국투자증권 거래소 코드: NAS 나스닥, NYS 뉴욕, AMS 아멕스·Arca)를 적으면 증권사 조회가 빨라진다.

알림 종류 (모두 '어제→오늘' 사이에 상태가 바뀐 날에만 보낸다. 매일 같은 알림이 반복되지 않게)
  1. 가격 규칙: above/below 기준가를 넘거나 깨는 날, 그리고 기준가 warn_pct% 이내로 처음 들어온 날
  2. 추세 이탈·회복: 보유 종목 종가가 50일선·200일선을 아래로 깨거나 다시 올라선 날
  3. 시장 추세 변화: 판정 지수 상태(상승 추세/조정 중/하락 추세)가 바뀐 날
  4. 새 '매수 검토' 종목: 미너비니 판정이 '매수 검토'로 새로 들어온 종목 (exclude_industries 업종은 제외)
매매 추천이 아니라, 미리 정한 계획을 지킬 수 있게 알려 주는 도구다.
"""
import argparse
import json
import logging
import os
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"
LOCAL_PORTFOLIO = BASE / "portfolio.json"

log = logging.getLogger("portfolio_watch")

KR_SUFFIX = (".KS", ".KQ")


# ---------------------------------------------------------------- 설정
def load_portfolio():
    # 1순위: 저장소의 암호화 파일(portfolio.enc) + Secrets의 복호화 키(PORTFOLIO_KEY)
    raw = ""
    try:
        import portfolio_crypto
        raw = (portfolio_crypto.load_encrypted() or "").strip()
    except Exception as e:
        log.error("암호화된 보유 내역을 풀지 못했습니다 (%s). PORTFOLIO_JSON으로 대신합니다.", type(e).__name__)
    # 2순위: Secrets의 PORTFOLIO_JSON, 3순위: PC의 portfolio.json
    raw = raw or os.environ.get("PORTFOLIO_JSON", "").strip()
    if not raw and LOCAL_PORTFOLIO.exists():
        raw = LOCAL_PORTFOLIO.read_text(encoding="utf-8")
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError as e:
        # 공개 로그에 내용이 찍히지 않도록 위치만 알린다
        log.error("감시 규칙(PORTFOLIO_JSON) 형식 오류: %d번째 줄 %d번째 글자", e.lineno, e.colno)
        return None


def market_of(sym):
    return "kr" if sym.upper().endswith(KR_SUFFIX) else "us"


def _load(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


# ---------------------------------------------------------------- 시세
def closes(symbols, market, excd_map=None):
    """종목별 일봉 종가 배열(오래된 → 최신).
    한국투자증권 API 키가 있으면 증권사 공식 시세를 먼저 쓰고, 없거나 실패한 종목만 야후 시세로 받는다.
    야후 한국 종목은 마지막 봉을 KRX 공식 종가로 맞춘다."""
    if not symbols:
        return {}
    import numpy as np
    import kis_price
    got = {s: np.array(v, float) for s, v in kis_price.closes(sorted(symbols), excd_map).items()}
    rest = [s for s in symbols if s not in got]
    if not rest:
        return got
    import trend_scanner as ts
    prices = ts.download_prices(rest)
    if market == "kr":
        lst = None
        try:
            lst = ts.krx_listing()
        except Exception as e:
            log.warning("KRX 시세 확인 실패: %s", e)
        if lst is not None:
            by_code = {str(r.Code).zfill(6): r for r in lst.itertuples()}
            for s in list(prices):
                r = by_code.get(s.split(".")[0])
                if r is not None:
                    prices[s] = ts.apply_krx_close(prices[s], (r.date, r.Open, r.High, r.Low, r.Close, r.Volume))
    got.update({s: df["Close"].dropna().to_numpy(float) for s, df in prices.items()})
    return got


def sma(a, n, end):
    if end + 1 < n:
        return None
    return float(a[end - n + 1:end + 1].mean())


def won(v, sym):
    return f"{v:,.0f}원" if market_of(sym) == "kr" else f"${v:,.2f}"


# ---------------------------------------------------------------- 규칙
def check_price_rules(rules, C):
    out = []
    for r in rules:
        s, n = r["s"], r.get("n", r["s"])
        c = C.get(s)
        if c is None or len(c) < 2:
            out.append(f"⚠️ {n}: 시세를 받지 못해 오늘은 확인하지 못했습니다.")
            continue
        prev, cur = c[-2], c[-1]
        warn = float(r.get("warn_pct", 5)) / 100
        hi, lo = r.get("above"), r.get("below")
        if hi:
            if prev < hi <= cur:
                out.append(f"🎯 {n} {won(cur, s)}: {r.get('above_msg', '상단 기준가 도달')} (기준 {won(hi, s)})")
            elif prev < hi * (1 - warn) <= cur < hi:
                out.append(f"🔔 {n} {won(cur, s)}: 상단 기준가 {won(hi, s)}까지 {(hi / cur - 1) * 100:.1f}% 남았습니다.")
        if lo:
            if prev >= lo > cur:
                out.append(f"🛑 {n} {won(cur, s)}: {r.get('below_msg', '하단 기준가 이탈')} (기준 {won(lo, s)})")
            elif prev > lo * (1 + warn) >= cur > lo:
                out.append(f"🔔 {n} {won(cur, s)}: 하단 기준가 {won(lo, s)}까지 {(cur / lo - 1) * 100:.1f}% 남았습니다.")
    return out


def check_trend(watch, C):
    out = []
    for w in watch:
        s, n = w["s"], w.get("n", w["s"])
        c = C.get(s)
        if c is None or len(c) < 202:
            continue
        e = len(c) - 1
        for days in (50, 200):
            m_prev, m_cur = sma(c, days, e - 1), sma(c, days, e)
            if c[e - 1] >= m_prev and c[e] < m_cur:
                out.append(f"📉 {n} {won(c[e], s)}: {days}일선({won(m_cur, s)}) 아래로 내려왔습니다.")
            elif c[e - 1] < m_prev and c[e] >= m_cur:
                out.append(f"📈 {n} {won(c[e], s)}: {days}일선({won(m_cur, s)}) 위로 다시 올라섰습니다.")
    return out


def check_market(market):
    cur, prev = _load(DATA / f"{market}_latest.json"), _load(DATA / f"{market}_prev.json")
    try:
        a, b = prev["summary"]["mkt"], cur["summary"]["mkt"]
    except (TypeError, KeyError):
        return []
    if a and b and a.get("state") != b.get("state"):
        return [f"🧭 {b['name']} 시장 추세: {a['label']} → {b['label']}"]
    return []


def industry_of(sym):
    try:
        import yfinance as yf
        return yf.Ticker(sym).info.get("industry") or ""
    except Exception:
        return ""


def check_new_buys(market, exclude):
    cur, prev = _load(DATA / f"{market}_latest.json"), _load(DATA / f"{market}_prev.json")
    if not cur:
        return []
    was = {r["s"] for r in (prev or {}).get("rows", []) if (r.get("view") or {}).get("setup") == "매수 검토"}
    out = []
    for r in cur["rows"]:
        v = r.get("view") or {}
        if v.get("setup") != "매수 검토" or r["s"] in was:
            continue
        ind = industry_of(r["s"])
        time.sleep(0.3)
        if ind and ind in exclude:
            continue
        held = " (지수 하락 추세라 판정은 보류)" if v.get("v") == "보류" else ""
        piv = f", 피벗 {won(v['pivot'], r['s'])}" if v.get("pivot") else ""
        stop = f", 손절 {won(v['stop'], r['s'])}" if v.get("stop") else ""
        out.append(f"🆕 {r['n']} {won(r['p'], r['s'])}: 매수 검토 자리{held}{piv}{stop} [{ind or '업종 미확인'}]")
    return out


# ---------------------------------------------------------------- 전송
def send_telegram(text):
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN", ""), os.environ.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat:
        log.warning("텔레그램 설정(TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID)이 없어 전송하지 않았습니다.")
        return False
    body = urllib.parse.urlencode({"chat_id": chat, "text": text, "disable_web_page_preview": "true"}).encode()
    for attempt in range(3):
        try:
            urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=body, timeout=20).read()
            return True
        except Exception as e:
            # 토큰이 URL에 있으므로 예외 메시지는 그대로 찍지 않는다
            log.warning("텔레그램 전송 실패(%d회째): %s", attempt + 1, type(e).__name__)
            time.sleep(3 * (attempt + 1))
    return False


def check_kis_stops(market, holdings, stop_pct):
    """한투 계좌 보유 종목(미너비니 매매용)이 평단 대비 손절선 아래로 내려간 날 알림."""
    import kis_price
    kis = kis_price.KIS.from_env()
    out = []
    for h in holdings:
        if h["mkt"] != market or not h.get("avg"):
            continue
        stop = h["avg"] * (1 - stop_pct / 100)
        try:
            m = kis.kr_closes(h["s"], days=5) if market == "kr" else kis.us_closes(h["s"], h.get("excd"), days=5)
        except Exception:
            m = {}
        c = [m[k] for k in sorted(m)]
        if len(c) < 2:
            continue
        sym = h["s"] + (".KS" if market == "kr" else "")
        if c[-2] >= stop > c[-1]:
            out.append(f"🛑 {h['n']} {won(c[-1], sym)}: 손절선 {won(stop, sym)}(평단 -{stop_pct:g}%) 아래로 내려왔습니다. 미너비니 규칙대로 손절을 확인하세요.")
    return out


def kis_balance():
    try:
        import kis_price
        return kis_price.balance()
    except Exception as e:
        log.warning("한투 잔고 확인 실패 (%s)", type(e).__name__)
        return None


def take_profit_rules(pf):
    """holdings의 take_profit([{"pct": 5, "msg": "절반 익절"}, ...])을 평단 기준 가격 규칙으로 바꾼다.
    추가 매수로 평단이 바뀌어도 holdings만 고치면 기준가가 따라간다."""
    out = []
    for h in pf.get("holdings", []):
        for tp in h.get("take_profit", []):
            if not h.get("avg"):
                continue
            pct = float(tp.get("pct", 0))
            price = round(float(h["avg"]) * (1 + pct / 100), 4)
            label = "평단 회복" if pct == 0 else f"평단 +{pct:g}%"
            out.append({"s": h["s"], "n": h.get("n", h["s"]), "excd": h.get("excd"), "above": price,
                        "above_msg": f"{label}: {tp.get('msg', '')}".rstrip(": "), "warn_pct": tp.get("warn_pct", 0)})
    return out


def run(market, dry_run=False):
    pf = load_portfolio()
    if pf is None:
        log.info("감시 규칙이 없어 건너뜁니다.")
        return 0
    markets = ["kr", "us"] if market == "all" else [market]
    pf = {**pf, "price_rules": pf.get("price_rules", []) + take_profit_rules(pf)}
    bal = kis_balance()
    sections = []
    for m in markets:
        rules = [r for r in pf.get("price_rules", []) if market_of(r["s"]) == m]
        watch = [w for w in pf.get("trend_watch", []) if market_of(w["s"]) == m]
        C = closes({x["s"] for x in rules + watch}, m, {x["s"]: x["excd"] for x in rules + watch if x.get("excd")})
        lines = (check_market(m) + check_price_rules(rules, C) + check_trend(watch, C)
                 + (check_kis_stops(m, bal["holdings"], float(pf.get("stop_pct", 7))) if bal else [])
                 + check_new_buys(m, set(pf.get("exclude_industries", []))))
        if lines:
            title = "🇰🇷 한국장" if m == "kr" else "🇺🇸 미국장"
            sections.append(title + "\n" + "\n".join(lines))
    # 공개 로그에는 건수만 남긴다
    log.info("알림 %d건", sum(s.count("\n") for s in sections))
    if not sections:
        return 0
    text = "📌 투자 계획 알림\n\n" + "\n\n".join(sections) + "\n\n규칙으로 자동 확인한 알림이며 투자 권유가 아닙니다."
    return _deliver(text, dry_run)


def _deliver(text, dry_run):
    if dry_run:
        print(text)
        return 0
    return 0 if send_telegram(text) else 1


# ---------------------------------------------------------------- 주간 자금현황
def usd_krw():
    try:
        import yfinance as yf
        df = yf.download("KRW=X", period="10d", interval="1d", progress=False, timeout=20)
        v = df["Close"].dropna()
        return float(v.iloc[-1].iloc[0] if hasattr(v.iloc[-1], "iloc") else v.iloc[-1])
    except Exception:
        return None


def eok(v):
    return f"{v / 1e8:.2f}억" if abs(v) >= 1e8 else f"{v / 1e4:,.0f}만"


def weekly(dry_run=False):
    """적어 둔 보유 내역(토스 등) + 한투 잔고(API)를 합친 주간 자금현황."""
    pf = load_portfolio()
    if pf is None:
        log.info("감시 규칙이 없어 건너뜁니다.")
        return 0
    items = []
    for h in pf.get("holdings", []):
        m = market_of(h["s"])
        items.append({"s": h["s"], "n": h.get("n", h["s"]), "qty": float(h["qty"]), "avg": h.get("avg"),
                      "price": None, "cur": "KRW" if m == "kr" else "USD", "acct": h.get("acct", "기타"),
                      "mkt": m, "tag": h.get("tag", ""), "excd": h.get("excd")})
    for m in ("kr", "us"):
        need = [i for i in items if i["mkt"] == m]
        if need:
            C = closes({i["s"] for i in need}, m, {i["s"]: i["excd"] for i in need if i.get("excd")})
            for i in need:
                c = C.get(i["s"])
                i["price"] = float(c[-1]) if c is not None and len(c) else None
    bal = kis_balance()
    tags = {h["s"]: h.get("tag", "") for h in pf.get("holdings", [])}
    tags.update({t["s"]: t.get("tag", "") for t in pf.get("tags", [])})
    if bal:
        for h in bal["holdings"]:
            h["tag"] = tags.get(h["s"], tags.get(h["s"] + ".KS", tags.get(h["s"] + ".KQ", "")))
            items.append(h)
    fx = usd_krw()
    rows, missing = [], []
    for i in items:
        if not i.get("price"):
            missing.append(i["n"])
            continue
        rate = 1.0 if i["cur"] == "KRW" else fx
        if rate is None:
            missing.append(i["n"])
            continue
        val = i["qty"] * i["price"] * rate
        cost = i["qty"] * i["avg"] * rate if i.get("avg") else None
        rows.append({**i, "val": val, "cost": cost})
    cash = (bal or {}).get("cash_krw") or 0
    if bal and bal.get("cash_usd") and fx:
        cash += bal["cash_usd"] * fx
    total = sum(r["val"] for r in rows) + cash
    if total <= 0:
        log.info("주간 자금현황: 계산할 보유 내역 없음")
        return 0
    cost_rows = [r for r in rows if r["cost"]]
    pnl = sum(r["val"] - r["cost"] for r in cost_rows)
    cost = sum(r["cost"] for r in cost_rows)
    lines = [f"📊 주간 자금현황 ({__import__('datetime').date.today():%Y-%m-%d})", "",
             f"총평가 {eok(total)}원" + (f" · 평가손익 {'+' if pnl >= 0 else ''}{eok(pnl)}원 ({pnl / cost * 100:+.1f}%)" if cost else "")]
    accts = {}
    for r in rows:
        accts[r["acct"]] = accts.get(r["acct"], 0) + r["val"]
    if cash:
        accts["한투"] = accts.get("한투", 0) + cash
    lines.append(" · ".join(f"{a} {eok(v)}원" for a, v in sorted(accts.items(), key=lambda x: -x[1]))
                 + (f" (한투 예수금 {eok(cash)}원 포함)" if cash else ""))
    if fx:
        lines.append(f"환율 {fx:,.0f}원/$")
    lines += ["", "종목별 (비중 · 손익률)"]
    for r in sorted(rows, key=lambda x: -x["val"]):
        pr = f" · {(r['val'] / r['cost'] - 1) * 100:+.1f}%" if r["cost"] else ""
        warn = " ⚠️" if r["val"] / total > 0.3 else ""
        lines.append(f"- {r['n']} {eok(r['val'])}원 {r['val'] / total * 100:.0f}%{pr}{warn}")
    by_tag = {}
    for r in rows:
        if r.get("tag"):
            by_tag[r["tag"]] = by_tag.get(r["tag"], 0) + r["val"]
    if by_tag:
        lines += ["", "묶음별 비중: " + " · ".join(f"{k} {v / total * 100:.0f}%" for k, v in sorted(by_tag.items(), key=lambda x: -x[1]))]
    if missing:
        lines += ["", "시세를 받지 못해 빠진 종목: " + ", ".join(missing)]
    lines += ["", "⚠️는 한 종목 비중 30% 초과. 규칙으로 계산한 현황이며 투자 권유가 아닙니다."]
    log.info("주간 자금현황 %d종목", len(rows))
    return _deliver("\n".join(lines), dry_run)


def main():
    ap = argparse.ArgumentParser(description="보유 종목 감시 알림")
    ap.add_argument("market", choices=["kr", "us", "all", "weekly"], nargs="?", default="all",
                    help="kr/us/all: 감시 알림, weekly: 주간 자금현황")
    ap.add_argument("--dry-run", action="store_true", help="전송하지 않고 출력만")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    logging.getLogger("yfinance").setLevel(logging.CRITICAL)
    logging.getLogger("scanner").setLevel(logging.WARNING)
    logging.getLogger("kis").setLevel(logging.INFO)
    if args.market == "weekly":
        return weekly(args.dry_run)
    return run(args.market, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
