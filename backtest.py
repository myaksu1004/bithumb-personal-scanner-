"""코인 저점상승 탐색기 백테스트 (v5.4)

app.py의 score_all()을 과거 15분봉마다 그대로 다시 실행해서,
'B형 진입 검토'가 떴을 때 계획대로(진입·규칙 손절·1차 목표) 매매했다면 어땠는지 계산한다.

사용 예:
  python backtest.py --markets ELSA,PROS,STABLE --days 30
  python backtest.py --top 10 --days 30 --fee 0.04
  python backtest.py --markets ELSA --days 30 --no-range-floor   # 당일 고저폭 손절 하한을 끈 비교군

v5.3 백테스트와 달라진 점
  · 체결강도를 아예 쓰지 않으므로 '과거 데이터 없어 중립값' 처리가 사라졌다.
    실시간 판정과 백테스트 판정의 괴리가 그만큼 줄었다.
  · 60분봉을 받지 않는다 (캔들 요청 4종 → 3종).
  · 남은 괴리는 호가뿐이고, 호가에 걸린 항목(유동성 배수·사다리·매도벽 위치)은
    물량 조절과 돌파선 미세 조정용이라 판정 자체를 바꾸지 않는다.

여전히 실시간과 다른 점
  · 24시간 등락률·거래대금은 캔들로 근사한다.
  · '거래대금 상위 40 → 14개' 선별은 재현하지 않고, 지정한 종목 전체를 본다.
  · 같은 15분봉 안에서 손절과 목표가 모두 닿으면 손절로 처리한다(보수적).
  · 기본은 실제 방식대로 원금 회수(1R)에서 절반 익절 후 손절을 진입가로 올린다.
  · 슬리피지는 수수료 외에 반영하지 않는다.
  · BTC 한 줄 필터는 적용하지 않는다(종목별 과거 BTC 상태를 봉마다 맞추지 않음).
"""
import argparse, bisect, csv, json, os, time
from datetime import datetime, timedelta

import app as sc   # strategy_config.json과 전략 로직을 그대로 사용

KST = sc.KST
CACHE_DIR = os.path.join(sc.HERE, "bt_cache")
ENTRY_DECISIONS = ("B형 진입 검토", "B형 지정가 대기")   # 돌파 확인 진입 / 눌림 지정가 진입
ENTRY_DECISION = "B형 진입 검토"


def opened(bar):
    return datetime.fromisoformat(bar["candle_date_time_kst"]).replace(tzinfo=KST)


def fetch_history(market, unit, bars, use_cache=True):
    """unit: 15/240(분) 또는 'days'. 과거→최신 순, 미완성 봉 제외."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    cache = os.path.join(CACHE_DIR, f"{sc.EXCHANGE}_{market}_{unit}_{bars}_{datetime.now(KST):%Y%m%d}.json")
    if use_cache and os.path.exists(cache):
        with open(cache, encoding="utf-8") as fh:
            return json.load(fh)
    path = "/v1/candles/days" if unit == "days" else f"/v1/candles/minutes/{unit}"
    seen, to = {}, None
    while len(seen) < bars:
        params = {"market": market, "count": 200}
        if to:
            params["to"] = to
        page = sc.get(path, params)
        if not page:
            break
        before = len(seen)
        for bar in page:
            seen.setdefault(bar["candle_date_time_kst"], bar)
        if len(seen) == before:
            break
        to = min(seen).replace("T", " ")
    out = sc.completed_candles([seen[k] for k in sorted(seen)], None if unit == "days" else unit)[-bars:]
    if use_cache:
        with open(cache, "w", encoding="utf-8") as fh:
            json.dump(out, fh)
    return out


def close_times(c, minutes=None):
    d = timedelta(minutes=minutes) if minutes else timedelta(days=1)
    return [opened(x) + d for x in c]


def simulate_exit(c15, start, fill, stop, target, max_hold, recover=None, portion=0.0):
    """recover가 있으면 그 가격에서 portion을 먼저 팔아 원금을 회수하고,
    남은 물량은 손절을 진입가로 올린 뒤 목표까지 끌고 간다.
    같은 봉 안에서는 손절 → 원금회수 → 목표 순으로 보수적으로 처리한다."""
    end = min(len(c15) - 1, start + max_hold - 1)
    if not (recover and portion > 0 and recover > fill and (not target or recover < target)):
        recover, portion = None, 0.0
    took = 0.0; realized = 0.0; cur_stop = stop
    for j in range(start, end + 1):
        o, h, l = (sc.f(c15[j][k]) for k in ("opening_price", "high_price", "low_price"))
        if l <= cur_stop:
            px = (min(o, cur_stop) if j > start else cur_stop)
            return j, realized + px * (1 - took), ("손절" if took == 0 else "원금회수 후 잔여 본전청산")
        if recover and took == 0 and h >= recover:
            px = max(o, recover) if j > start else recover
            realized += px * portion; took = portion; cur_stop = max(cur_stop, fill)
        if target and h >= target:
            px = max(o, target) if j > start else target
            return j, realized + px * (1 - took), ("1차 목표" if took == 0 else "원금회수 후 목표")
    px = sc.f(c15[end]["trade_price"])
    return end, realized + px * (1 - took), ("기간 종료" if end == len(c15) - 1 else "보유시간 초과")


def run_market(market, days, args):
    n15 = days * 96 + 200
    c15 = fetch_history(market, 15, n15, args.cache)
    c4 = fetch_history(market, 240, days * 6 + 230, args.cache)
    cd = fetch_history(market, "days", days + 140, args.cache)
    t4, td = close_times(c4, 240), close_times(cd)
    slip = sc.CFG["risk"]["max_entry_slippage_pct"]
    trades, decisions, errors = [], {}, {}
    # 진단: 5단계와 손절을 통과한 봉에서 '그 자리에서 얻을 수 있었던 최대 R'을 모은다.
    # 진입 신호가 0건일 때 어느 기준이 막고 있는지는 이 분포가 말해 준다.
    diag = {'rr': [], 'stop_pct': [], 'range_pct': [], 'target_pct': [], 'floor_pct': [],
            'rr_valid': [], 'why': {}}   # rr_valid: 손절이 성립하는 안에서만 잰 R
    REACHED = ('B형 진입 검토', 'B형 지정가 대기', 'B형 진입봉 대기', '구조상 먹을 게 적음', '기준가 낡음')
    turn = sc.vals(c15, "candle_acc_trade_price")
    i = max(160, len(c15) - days * 96)
    while i < len(c15) - 1:
        T = opened(c15[i]) + timedelta(minutes=15)
        w4 = c4[:bisect.bisect_right(t4, T)][-200:]
        wd = cd[:bisect.bisect_right(td, T)][-200:]
        w15 = c15[i - 159:i + 1]
        close = sc.f(c15[i]["trade_price"])
        prev_close = sc.f(wd[-1]["trade_price"]) if wd else close
        tick = {"market": market, "trade_price": close,
                "signed_change_rate": (close - prev_close) / prev_close if prev_close else 0,
                "acc_trade_price_24h": sum(turn[max(0, i - 95):i + 1])}
        try:
            r = sc.score_all(tick, w4, w15, wd, now_dt=T, book=dict(sc.EMPTY_BOOK), btc=None)
        except Exception as e:
            key = str(e)[:40] or type(e).__name__
            errors[key] = errors.get(key, 0) + 1
            i += 1
            continue
        d = decisions.setdefault(r["decision"], {"n": 0, "fwd4h": [], "fwd24h": []})
        d["n"] += 1
        for key, ahead in (("fwd4h", 16), ("fwd24h", 96)):
            if i + ahead < len(c15):
                d[key].append((sc.f(c15[i + ahead]["trade_price"]) - close) / close * 100)
        if r["decision"] in REACHED or r["decision"] == "손절 거리 부족":
            cands = [p for p in (r.get("plan"), r.get("pullback")) if p and p.get("rr") is not None]
            if cands:
                best = max(cands, key=lambda p: p["rr"])
                diag['rr'].append(best["rr"])
                diag['stop_pct'].append(best.get("stop_pct"))
                diag['target_pct'].append(best.get("target_dist_pct"))
            ok_c = [p for p in cands if p.get("stop_eligible")]
            if ok_c:
                diag['rr_valid'].append(max(p["rr"] for p in ok_c))
            diag['range_pct'].append(r.get("daily_range_pct"))
            diag['floor_pct'].append(r.get("noise_floor_pct"))
            # 두 진입안이 각각 어디서 떨어졌는지 건수로 센다
            for nm, p in (("돌파", r.get("plan")), ("눌림", r.get("pullback"))):
                if not p:
                    key = f"{nm}: 자리 없음"
                elif not p.get("stop_eligible"):
                    key = f"{nm}: 손절 하한 미달"
                elif p.get("target1") is None:
                    key = f"{nm}: 상한 안에 저항 없음"
                elif not p.get("rr_met"):
                    key = f"{nm}: R 미달"
                else:
                    key = f"{nm}: 통과"
                diag['why'][key] = diag['why'].get(key, 0) + 1
        if r["decision"] not in ENTRY_DECISIONS:
            i += 1
            continue
        limit = r["decision"] == "B형 지정가 대기"
        plan = (r["pullback"] if limit else r["plan"]) or {}
        entry, stop, target = plan.get("entry"), plan.get("stop"), plan.get("target1")
        if not (entry and stop and target):
            i += 1
            continue
        recover = plan.get("recover") if args.partial else None
        portion = sc.CFG.get("exit", {}).get("recover_portion_pct", 50) / 100 if args.partial else 0.0
        fill_idx = fill = None
        if limit:                                        # 눌림 지정가: 가격이 내려와 닿아야 체결
            for j in range(i + 1, min(len(c15), i + 1 + args.entry_wait)):
                o, l = sc.f(c15[j]["opening_price"]), sc.f(c15[j]["low_price"])
                if l <= stop:
                    break
                if l <= entry:
                    fill_idx, fill = j, min(o, entry)
                    break
        elif entry <= close * (1 + slip / 100):          # 현재가 진입: 다음 봉 시가에 체결
            o = sc.f(c15[i + 1]["opening_price"])
            if abs(o - entry) / entry * 100 <= slip and o > stop:
                fill_idx, fill = i + 1, o
        else:                                            # 돌파 대기: 진입가에 닿아야 체결
            for j in range(i + 1, min(len(c15), i + 1 + args.entry_wait)):
                o, h, l = (sc.f(c15[j][k]) for k in ("opening_price", "high_price", "low_price"))
                if l <= stop:
                    break
                if h >= entry:
                    if o <= entry * (1 + slip / 100):
                        fill_idx, fill = j, max(o, entry)
                    break
        if fill_idx is None or (target and target <= fill):
            i += 1
            continue
        x, exit_price, why = simulate_exit(c15, fill_idx, fill, stop, target, args.max_hold, recover, portion)
        risk_pct = (fill - stop) / fill * 100
        net = (exit_price - fill) / fill * 100 - 2 * args.fee
        trades.append({"종목": market.replace("KRW-", ""),
                       "신호시각": T.strftime("%Y-%m-%d %H:%M"),
                       "진입시각": opened(c15[fill_idx]).strftime("%Y-%m-%d %H:%M"),
                       "청산시각": (opened(c15[x]) + timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M"),
                       "진입가": fill, "손절가": stop, "목표가": target,
                       "원금회수가": recover, "청산가": exit_price,
                       "판정": r["decision"], "진입유형": plan.get("entry_type"), "손절근거": plan.get("stop_source") or "구조 지지",
                       "진입봉": (r.get("entry_check") or {}).get("state"),
                       "사유": why, "손절폭%": round(risk_pct, 2),
                       "당일고저폭%": r.get("daily_range_pct"), "손절하한%": r.get("noise_floor_pct"),
                       "비중배수": plan.get("size_factor"), "목표이월": plan.get("carried"),
                       "수익률%": round(net, 3), "R": round(net / risk_pct, 2) if risk_pct > 0 else 0,
                       "계획RR": plan.get("rr"), "5단계통과": r["stages_ok"],
                       "구름": r.get("cloud_pos"), "거래대금추이": r.get("turnover_ratio")})
        i = x + 1                                        # 보유 중에는 같은 종목 신규 진입 없음
    return trades, decisions, errors, diag


def summarize(trades):
    if not trades:
        return None
    rs = [t["R"] for t in trades]; pct = [t["수익률%"] for t in trades]
    wins = [p for p in pct if p > 0]; losses = [p for p in pct if p <= 0]
    streak = worst = 0
    for p in pct:
        streak = streak + 1 if p <= 0 else 0
        worst = max(worst, streak)
    equity = peak = mdd = 0.0
    for p in pct:
        equity += p; peak = max(peak, equity); mdd = max(mdd, peak - equity)
    return {"거래 수": len(trades), "승률%": round(100 * len(wins) / len(trades), 1),
            "평균 수익률%": round(sum(pct) / len(pct), 3), "수익률 합계%": round(sum(pct), 2),
            "평균 R": round(sum(rs) / len(rs), 2), "R 합계": round(sum(rs), 2),
            "평균 이익%": round(sum(wins) / len(wins), 2) if wins else 0,
            "평균 손실%": round(sum(losses) / len(losses), 2) if losses else 0,
            "손익비(PF)": round(sum(wins) / -sum(losses), 2) if losses and sum(losses) < 0 else None,
            "최대 연속 손실": worst, "최대 낙폭(수익률 합 기준)%": round(mdd, 2)}


def main():
    ap = argparse.ArgumentParser(description="저점상승 탐색기 백테스트 v5.4")
    ap.add_argument("--markets", help="쉼표로 구분한 종목 (예: ELSA,PROS,STABLE)")
    ap.add_argument("--top", type=int, default=10, help="--markets가 없을 때 현재 거래대금 상위 N개")
    ap.add_argument("--days", type=int, default=30, help="검증 기간(일)")
    ap.add_argument("--fee", type=float, default=0.04, help="편도 수수료 %% (본인 계정 수수료율)")
    ap.add_argument("--max-hold", type=int, default=192, help="최대 보유 15분봉 수 (192=2일)")
    ap.add_argument("--entry-wait", type=int, default=4, help="돌파형 진입가 대기 15분봉 수")
    ap.add_argument("--no-partial", dest="partial", action="store_false",
                    help="원금 회수 분할 익절 없이 1차 목표 전량 청산으로 계산")
    ap.add_argument("--no-range-floor", action="store_true",
                    help="당일 고저폭 손절 하한을 끈다 (--range-ratio 0 과 같다)")
    ap.add_argument("--range-ratio", type=float, default=None,
                    help="당일 고저폭 손절 하한 배수. 0=끔, 0.35·0.5 등으로 바꿔 돌려 비교한다")
    ap.add_argument("--out", default="backtest_trades.csv")
    ap.add_argument("--no-cache", dest="cache", action="store_false", help="캔들 캐시(bt_cache/) 미사용")
    args = ap.parse_args()

    if args.range_ratio is not None:
        sc.CFG["risk"]["min_stop_daily_range_ratio"] = max(0.0, args.range_ratio)
    if args.no_range_floor:
        sc.CFG["risk"]["min_stop_daily_range_ratio"] = 0.0

    if args.markets:
        markets = ["KRW-" + m.strip().upper().replace("KRW-", "") for m in args.markets.split(",") if m.strip()]
    else:
        names = [x["market"] for x in sc.get("/v1/market/all", {"is_details": "true"})
                 if x["market"].startswith("KRW-") and x.get("market_warning") != "CAUTION"]
        ticks = []
        for k in range(0, len(names), 40):
            ticks.extend(sc.get("/v1/ticker", {"markets": ",".join(names[k:k + 40])}))
        ticks.sort(key=lambda x: sc.f(x.get("acc_trade_price_24h")), reverse=True)
        markets = [x["market"] for x in ticks[:args.top]]

    mode = "원금 회수(1R) 분할 익절" if args.partial else "1차 목표 전량 청산"
    ratio = sc.CFG['risk']['min_stop_daily_range_ratio']
    floor = "꺼짐(비교군)" if ratio <= 0 else f"당일 고저폭 × {ratio}"
    print(f"[{sc.EXCHANGE}] v5.4 · {len(markets)}개 종목 · 최근 {args.days}일 · 편도 수수료 {args.fee}% · {mode}")
    print(f"  손절 하한: {floor}")
    all_trades, all_dec = [], {}
    all_diag = {'rr': [], 'stop_pct': [], 'range_pct': [], 'target_pct': [], 'floor_pct': [],
                'rr_valid': [], 'why': {}}
    for m in markets:
        t0 = time.time()
        try:
            trades, dec, errors, dg = run_market(m, args.days, args)
        except Exception as e:
            print(f"  {m}: 건너뜀 ({type(e).__name__}: {str(e)[:80]})")
            continue
        all_trades += trades
        for k, v in dec.items():
            a = all_dec.setdefault(k, {"n": 0, "fwd4h": [], "fwd24h": []})
            a["n"] += v["n"]; a["fwd4h"] += v["fwd4h"]; a["fwd24h"] += v["fwd24h"]
        for k in all_diag:
            if k == 'why':
                for kk, vv in dg['why'].items(): all_diag['why'][kk] = all_diag['why'].get(kk, 0) + vv
            else:
                all_diag[k] += [x for x in dg[k] if x is not None]
        note = f" · 분석 불가 봉 {sum(errors.values())}개({', '.join(errors)})" if errors else ""
        print(f"  {m}: 거래 {len(trades)}건 · {time.time() - t0:.0f}초{note}")

    print("\n■ 판정별 빈도와 이후 평균 등락률 (판정에 구분력이 있는지 확인용)")
    avg = lambda a: f"{sum(a) / len(a):+.2f}%" if a else "-"
    for k, v in sorted(all_dec.items(), key=lambda kv: -kv[1]["n"]):
        print(f"  {k:<16} {v['n']:>6}회 · 4시간 뒤 {avg(v['fwd4h'])} · 24시간 뒤 {avg(v['fwd24h'])}")

    if all_diag['rr']:
        print("\n■ 진단 — 5단계·손절을 통과한 봉에서 '그 자리에서 가능했던 최대 R'")
        def pct(a, q):
            a = sorted(a); return a[min(len(a) - 1, int(len(a) * q))]
        rr = all_diag['rr']; rv = all_diag['rr_valid']
        print(f"  (손절 성립 무시) 표본 {len(rr)}건 · 중앙값 {pct(rr,.5):.2f}R · 75% {pct(rr,.75):.2f}R · 90% {pct(rr,.9):.2f}R")
        if rv:
            print(f"  ★손절이 성립하는 안만  표본 {len(rv)}건 · 중앙값 {pct(rv,.5):.2f}R · 75% {pct(rv,.75):.2f}R · 90% {pct(rv,.9):.2f}R")
        for k, v in sorted(all_diag['why'].items(), key=lambda x: -x[1]):
            print(f"    {k:<22} {v}건")
        for name, key, unit in (("손절폭", 'stop_pct', '%'), ("손절 하한", 'floor_pct', '%'),
                                ("1차 목표 거리", 'target_pct', '%'), ("당일 고저폭", 'range_pct', '%')):
            a = all_diag[key]
            if a: print(f"  {name:<10} 중앙값 {pct(a,.5):.2f}{unit} · 25% {pct(a,.25):.2f}{unit} · 75% {pct(a,.75):.2f}{unit}")
        cur = sc.CFG['targets']['min_rr']
        base = rv or rr
        for th in (1.0, 1.2, 1.3, 1.5, 2.0):
            n = sum(1 for x in base if x >= th)
            print(f"  min_rr {th}: {n}건 통과 ({100*n/len(base):.1f}%)" + ("  ← 현재 설정" if abs(th - cur) < 1e-9 else ""))

    s = summarize(all_trades)
    print(f"\n■ {' / '.join(ENTRY_DECISIONS)} 신호대로 매매한 결과")
    if not s:
        print("  체결된 거래 없음. 기간(--days)이나 종목 수를 늘려 보세요.")
        return
    for k, v in s.items():
        print(f"  {k}: {v}")
    if s["거래 수"] < 30:
        print("  ※ 거래 수가 30건 미만이라 통계적으로 믿기 어렵습니다. 방향만 참고하세요.")
    why = {}
    for t in all_trades:
        why[t["사유"]] = why.get(t["사유"], 0) + 1
    print("  청산 사유: " + " · ".join(f"{k} {v}건" for k, v in why.items()))
    with open(args.out, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=list(all_trades[0].keys()))
        w.writeheader(); w.writerows(all_trades)
    print(f"\n거래 내역 저장: {args.out}")


if __name__ == "__main__":
    main()
