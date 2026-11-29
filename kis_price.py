# -*- coding: utf-8 -*-
"""
한국투자증권 KIS Open API 일봉 종가 조회 (시세 조회 전용, 주문 기능 없음)

portfolio_watch.py가 감시 종목의 종가를 증권사 공식 시세로 확인할 때 쓴다.
키가 없거나 조회에 실패한 종목은 None을 돌려주고, 호출한 쪽이 야후 시세로 대신한다.

필요한 환경 변수 (GitHub Actions에서는 저장소 Secrets)
  KIS_APP_KEY, KIS_APP_SECRET   KIS Developers에서 발급한 실전투자 앱키·시크릿

참고: 한국투자증권 공식 샘플 https://github.com/koreainvestment/open-trading-api
  - 토큰      POST /oauth2/tokenP  (재발급 1분당 1회, 유효 1일)
  - 국내 일봉 GET  /uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice  tr_id FHKST03010100 (1회 최대 100건)
  - 해외 일봉 GET  /uapi/overseas-price/v1/quotations/dailyprice  tr_id HHDFS76240000
"""
import datetime as dt
import json
import logging
import os
import time
import urllib.parse
import urllib.request

log = logging.getLogger("kis")

DOMAIN = "https://openapi.koreainvestment.com:9443"
US_EXCHANGES = ("AMS", "NYS", "NAS")   # 거래소를 모르면 이 순서로 시도 (ETF는 대부분 AMS)
PAUSE = 0.15                            # 호출 간격(초). 초당 호출 제한(EGW00201) 회피용


class KIS:
    def __init__(self, key, secret):
        self.key, self.secret, self.token = key, secret, None

    _shared = None

    @classmethod
    def from_env(cls):
        """실행 한 번에 객체(=접근토큰)를 하나만 쓴다. 토큰 재발급은 1분당 1회로 제한돼 있어
        국내·미국을 잇달아 조회할 때 새로 발급받으면 두 번째가 거절된다."""
        key, secret = os.environ.get("KIS_APP_KEY", "").strip(), os.environ.get("KIS_APP_SECRET", "").strip()
        if not (key and secret):
            return None
        if cls._shared is None or (cls._shared.key, cls._shared.secret) != (key, secret):
            cls._shared = cls(key, secret)
        return cls._shared

    # ------------------------------------------------------------ 공통
    def _auth(self):
        body = json.dumps({"grant_type": "client_credentials", "appkey": self.key, "appsecret": self.secret}).encode()
        req = urllib.request.Request(DOMAIN + "/oauth2/tokenP", data=body, method="POST",
                                     headers={"content-type": "application/json"})
        self.token = json.loads(urllib.request.urlopen(req, timeout=20).read())["access_token"]

    def _get(self, path, tr_id, params):
        if not self.token:
            self._auth()
        url = DOMAIN + path + "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={
            "content-type": "application/json; charset=utf-8", "authorization": f"Bearer {self.token}",
            "appkey": self.key, "appsecret": self.secret, "tr_id": tr_id, "custtype": "P", "tr_cont": ""})
        time.sleep(PAUSE)
        data = json.loads(urllib.request.urlopen(req, timeout=20).read())
        if str(data.get("rt_cd", "0")) != "0":
            raise RuntimeError(f"KIS 응답 오류 {data.get('msg_cd', '')}")
        return data

    # ------------------------------------------------------------ 국내
    def kr_closes(self, code, days=300):
        """국내 종목 일봉 종가 {YYYYMMDD: 종가}. 100건씩 기간을 나눠 조회."""
        out, end = {}, dt.date.today()
        for _ in range(4):
            start = end - dt.timedelta(days=140)       # 영업일 약 100일
            d = self._get("/uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice", "FHKST03010100", {
                "FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code,
                "FID_INPUT_DATE_1": start.strftime("%Y%m%d"), "FID_INPUT_DATE_2": end.strftime("%Y%m%d"),
                "FID_PERIOD_DIV_CODE": "D", "FID_ORG_ADJ_PRC": "0"})
            rows = [r for r in d.get("output2") or [] if r.get("stck_bsop_date") and r.get("stck_clpr")]
            if not rows:
                break
            for r in rows:
                out[r["stck_bsop_date"]] = float(r["stck_clpr"])
            if len(out) >= days:
                break
            end = start - dt.timedelta(days=1)
        return out

    # ------------------------------------------------------------ 해외
    def us_closes(self, symbol, excd=None, days=300):
        """미국 종목 일봉 종가 {YYYYMMDD: 종가}. 거래소 코드를 모르면 AMS→NYS→NAS 순서로 시도."""
        for ex in ([excd] if excd else US_EXCHANGES):
            out, bymd = {}, ""
            for _ in range(4):
                d = self._get("/uapi/overseas-price/v1/quotations/dailyprice", "HHDFS76240000", {
                    "AUTH": "", "EXCD": ex, "SYMB": symbol, "GUBN": "0", "BYMD": bymd, "MODP": "1"})
                rows = [r for r in d.get("output2") or [] if r.get("xymd") and r.get("clos")]
                if not rows:
                    break
                for r in rows:
                    out[r["xymd"]] = float(r["clos"])
                if len(out) >= days:
                    break
                oldest = min(r["xymd"] for r in rows)
                bymd = (dt.datetime.strptime(oldest, "%Y%m%d") - dt.timedelta(days=1)).strftime("%Y%m%d")
            if out:
                return out
        return {}


def closes(symbols, excd_map=None):
    """{야후식 종목코드: 종가 리스트(오래된→최신)}. 키가 없거나 실패한 종목은 결과에서 빠진다."""
    kis = KIS.from_env()
    if kis is None or not symbols:
        return {}
    res = {}
    for s in symbols:
        try:
            if s.upper().endswith((".KS", ".KQ")):
                m = kis.kr_closes(s.split(".")[0])
            else:
                m = kis.us_closes(s.upper(), (excd_map or {}).get(s))
            if len(m) >= 2:
                res[s] = [m[k] for k in sorted(m)]
        except Exception as e:
            # 키·토큰이 섞일 수 있어 예외 내용은 찍지 않는다
            code = getattr(e, "code", "")
            log.warning("증권사 시세 조회 실패 1건 (%s %s)", type(e).__name__, code)
    log.info("증권사 시세 %d/%d종목", len(res), len(symbols))
    return res


# ---------------------------------------------------------------- 잔고 (조회 전용)
EXCG_TO_EXCD = {"NASD": "NAS", "NAS": "NAS", "NYSE": "NYS", "NYS": "NYS", "AMEX": "AMS", "AMS": "AMS"}


def _num(row, *names):
    """응답 필드명이 버전마다 조금씩 달라 후보 이름을 차례로 본다. 없으면 None."""
    for n in names:
        v = row.get(n)
        if v not in (None, ""):
            try:
                return float(v)
            except ValueError:
                pass
    return None


def balance():
    """한국투자증권 본인 계좌 잔고. KIS_ACCOUNT(12345678-01)가 없으면 None.
    반환: {"holdings": [{"s","n","qty","avg","price","cur","acct"}], "cash_krw", "cash_usd"}
    (마이데이터로 연결한 다른 증권사 계좌는 API로 조회되지 않는다)"""
    kis = KIS.from_env()
    acct = os.environ.get("KIS_ACCOUNT", "").replace("-", "").strip()
    if kis is None or len(acct) != 10:
        return None
    cano, prdt = acct[:8], acct[8:]
    out = {"holdings": [], "cash_krw": None, "cash_usd": None}
    try:
        d = kis._get("/uapi/domestic-stock/v1/trading/inquire-balance", "TTTC8434R", {
            "CANO": cano, "ACNT_PRDT_CD": prdt, "AFHR_FLPR_YN": "N", "OFL_YN": "", "INQR_DVSN": "02",
            "UNPR_DVSN": "01", "FUND_STTL_ICLD_YN": "N", "FNCG_AMT_AUTO_RDPT_YN": "N", "PRCS_DVSN": "00",
            "CTX_AREA_FK100": "", "CTX_AREA_NK100": ""})
        for r in d.get("output1") or []:
            qty = _num(r, "hldg_qty")
            if qty and qty > 0:
                out["holdings"].append({"s": r.get("pdno", ""), "n": r.get("prdt_name", r.get("pdno", "")), "qty": qty,
                                        "avg": _num(r, "pchs_avg_pric"), "price": _num(r, "prpr"),
                                        "cur": "KRW", "acct": "한투", "mkt": "kr"})
        o2 = d.get("output2") or []
        o2 = o2[0] if isinstance(o2, list) and o2 else (o2 if isinstance(o2, dict) else {})
        out["cash_krw"] = _num(o2, "dnca_tot_amt")
    except Exception as e:
        log.warning("한투 국내 잔고 조회 실패 (%s %s)", type(e).__name__, getattr(e, "code", ""))
    try:
        d = kis._get("/uapi/overseas-stock/v1/trading/inquire-present-balance", "CTRP6504R", {
            "CANO": cano, "ACNT_PRDT_CD": prdt, "WCRC_FRCR_DVSN_CD": "02", "NATN_CD": "840",
            "TR_MKET_CD": "00", "INQR_DVSN_CD": "00"})
        for r in d.get("output1") or []:
            qty = _num(r, "cblc_qty13", "ccld_qty_smtl1", "ovrs_cblc_qty")
            if qty and qty > 0:
                out["holdings"].append({"s": r.get("pdno", ""), "n": r.get("prdt_name", r.get("pdno", "")), "qty": qty,
                                        "avg": _num(r, "avg_unpr3", "pchs_avg_pric"),
                                        "price": _num(r, "ovrs_now_pric1", "now_pric2"), "cur": "USD", "acct": "한투",
                                        "mkt": "us", "excd": EXCG_TO_EXCD.get(r.get("ovrs_excg_cd", ""), None)})
        for r in d.get("output2") or []:
            if r.get("crcy_cd", "USD") == "USD":
                out["cash_usd"] = _num(r, "frcr_dncl_amt_2", "frcr_dncl_amt1")
    except Exception as e:
        log.warning("한투 해외 잔고 조회 실패 (%s %s)", type(e).__name__, getattr(e, "code", ""))
    log.info("한투 잔고 %d종목", len(out["holdings"]))
    return out
