"""코인 저점상승 탐색기 v5.4 — B형 전용 군살 제거판

v5.3에서 뺀 것 (무료 서버 속도 + 11/18 지표 세팅 정리)
  · 체결강도 틱 수집 전체  : 탐색기 값이 호가창 실측과 최대 4배까지 벌어졌다(11/19·11/24·11/27·12/01·12/03 5회).
                             틀린 숫자는 보이면 판단에 섞인다 → 탐색기가 아예 내지 않는다.
                             체결강도는 호가창에서 직접 본 값만 쓴다. 일지 블록에 빈칸으로 나간다.
                             종목당 API 호출 3회가 줄어 스캔이 빨라지는 효과도 같이 있다.
  · 60분봉                 : 분석은 4시간봉·15분봉·일봉으로 한다. 1시간봉은 보유·익절 판단용이라 탐색기 몫이 아니다.
  · 볼린저밴드 / RSI        : 11/18에 차트에서 끈 지표. 상시 세팅은 이평 20/60/180 + 거래량 + MACD.
  · 반등 태그 5종           : 30회 이상 검증 전에는 진입 근거로 쓰지 않기로 했고, 아직 검증되지 않았다.
  · 패턴 4종 점수           : A/C형은 주력이 아니다(11/21). B형 하나만 본다.
  · 7개 점수판              : 점수 대신 B형 5단계 ○/✕ 체크리스트로 바꿨다(11/23 단순화 원칙).

v5.4에서 고친 것
  ① 이평 기준을 4시간봉 20/60/180으로 통일 (v5.3은 MA7/14/30 = 1.2일/2.3일/5일)
  ② 1차 목표 R:R이 기준 미만이면 다음 저항으로 이월, 끝까지 없으면 '구조상 먹을 게 적음'
  ③ 손절폭 하한에 '당일 고저폭의 절반'을 추가 — ATR만으로는 무작위 흔들림에 꺼진다
  ④ 돌파 진입가와 눌림 진입가를 함께 계산해 둘의 R을 같이 보여준다
  ⑤ 돌파선을 호가 매도벽 덩어리 바깥쪽에 잡는다
  ⑥ 유동성은 거래대금 절대금액이 아니라 ±1% 호가 잔량 ÷ 1회 진입금액 배수로 본다
  ⑦ 꼬리 플래그 (윗꼬리 > 몸통 + 거래량 2배 → 추격 금지)
  ⑧ 진입 금지 차트 5형
  ⑨ BTC 한 줄을 스캔 맨 앞에
  ⑩ 측정 시각과 분석 기준가를 카드 맨 위에 — 탐색기 출력은 스냅샷이다
"""
from flask import Flask, jsonify, render_template_string
import requests, time, math, statistics, json, os, threading
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

app = Flask(__name__)
EXCHANGE = os.getenv("EXCHANGE", "bithumb").strip().lower()
if EXCHANGE not in ("bithumb", "upbit"):
    raise ValueError("EXCHANGE must be bithumb or upbit")
BASE = "https://api.bithumb.com" if EXCHANGE == "bithumb" else "https://api.upbit.com"
S = requests.Session()
S.headers.update({"accept": "application/json", "user-agent": "CoinStructureScanner/5.4"})

HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(HERE, "strategy_config.json"), "r", encoding="utf-8") as f:
    CFG = json.load(f)

VERSION = "v5.5.0"
KST = ZoneInfo("Asia/Seoul")

# ───────────────────────── 거래소 API ─────────────────────────
API_LOCK = threading.Lock()
SCAN_LOCK = threading.Lock()
LAST_CALL = {}

def get(path, params=None):
    group = ('candle' if '/candles/' in path else
             'ticker' if '/ticker' in path else
             'orderbook' if '/orderbook' in path else 'market')
    r = None
    for attempt in range(4):
        with API_LOCK:
            gap = 0.14 if group == 'candle' else 0.12
            remaining = gap - (time.monotonic() - LAST_CALL.get(group, 0))
            if remaining > 0:
                time.sleep(remaining)
            LAST_CALL[group] = time.monotonic()
            try:
                r = S.get(BASE + path, params=params, timeout=15)
            except requests.RequestException:
                if attempt == 3:
                    raise
                r = None
        if r is not None and r.status_code not in (429, 500, 502, 503, 504):
            r.raise_for_status()
            return r.json()
        if attempt < 3:
            time.sleep(min(2 ** attempt, 4))
    if r is not None:
        r.raise_for_status()
    raise RuntimeError('거래소 시세 API 연결 실패')

# ───────────────────────── 기본 계산 ─────────────────────────
def f(x, default=0.0):
    try: return float(x)
    except: return default

def closes(c): return [f(x['trade_price']) for x in c]
def highs(c):  return [f(x['high_price']) for x in c]
def lows(c):   return [f(x['low_price']) for x in c]
def vals(c, k): return [f(x[k]) for x in c]
def ma(a, n):  return sum(a[-n:]) / n if len(a) >= n else None
def bullish(x): return f(x['trade_price']) > f(x['opening_price'])

def ema_series(a, n):
    if not a: return []
    k = 2 / (n + 1); out = [a[0]]
    for x in a[1:]: out.append(x * k + out[-1] * (1 - k))
    return out

def macd_hist(a):
    e12, e26 = ema_series(a, 12), ema_series(a, 26)
    m = [x - y for x, y in zip(e12, e26)]
    sig = ema_series(m, 9)
    return [x - y for x, y in zip(m, sig)]

def atr(c, n=14):
    tr = []
    for i, x in enumerate(c):
        h, l = f(x['high_price']), f(x['low_price'])
        if i == 0: tr.append(h - l)
        else:
            pc = f(c[i - 1]['trade_price'])
            tr.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(tr[-n:]) / n if len(tr) >= n else (sum(tr) / len(tr) if tr else 0)

def rvol(c, n=20):
    v = vals(c, 'candle_acc_trade_price')
    if len(v) < n + 1: return 1.0
    base = sum(v[-n - 1:-1]) / n
    return v[-1] / base if base else 1.0

def completed_candles(raw, minutes=None):
    """미완성 봉 제외. 맨 오른쪽 진행 중인 봉으로는 판단하지 않는다(11/18)."""
    now = datetime.now(KST); out = []
    dur = timedelta(minutes=minutes) if minutes else timedelta(days=1)
    for bar in raw:
        stamp = bar.get('candle_date_time_kst')
        if not stamp: raise ValueError('거래소 캔들 시각 누락')
        if datetime.fromisoformat(stamp).replace(tzinfo=KST) + dur <= now:
            out.append(bar)
    return out

def candles(market, unit, count=200):
    return completed_candles(list(reversed(get(f'/v1/candles/minutes/{unit}', {'market': market, 'count': count}))), unit)

def days(market, count=200):
    return completed_candles(list(reversed(get('/v1/candles/days', {'market': market, 'count': count}))))

# ───────────────────────── 구조 ─────────────────────────
def confirmed_pivots(c, kind='low', lookback=110):
    """오른쪽 봉이 이미 마감된 확정 피벗만."""
    left = CFG['structure']['pivot_left']; right = CFG['structure']['pivot_right']
    a = vals(c, 'low_price' if kind == 'low' else 'high_price'); out = []
    for i in range(max(left, len(a) - lookback), len(a) - right):
        before, after = a[i - left:i], a[i + 1:i + right + 1]
        if kind == 'low' and a[i] < min(before) and a[i] <= min(after): out.append((i, a[i]))
        if kind == 'high' and a[i] > max(before) and a[i] >= max(after): out.append((i, a[i]))
    return out

def merge_levels(levels, ref, tol_pct=0.8):
    out = []
    for x in sorted(levels):
        if not out or abs(x - out[-1]) / max(ref, 1) * 100 > tol_pct: out.append(x)
        else: out[-1] = (out[-1] + x) / 2
    return out

def nearest_above(levels, price):
    a = [x for x in levels if x > price * 1.002]
    return min(a) if a else None

def nearest_below(levels, price):
    a = [x for x in levels if x < price * 0.998]
    return max(a) if a else None

def ichimoku(c):
    """구름 위/안/아래만 본다. 양운 전환은 26봉 뒤에 오므로 가점으로만(11/23)."""
    cf = CFG['ichimoku']; t, k, b, sh = cf['tenkan'], cf['kijun'], cf['senkou_b'], cf['shift']
    hi, lo = highs(c), lows(c); n = len(c)
    if n < b + sh + 2: return None
    def span(i):
        a = (max(hi[i - t + 1:i + 1]) + min(lo[i - t + 1:i + 1])) / 2
        kj = (max(hi[i - k + 1:i + 1]) + min(lo[i - k + 1:i + 1])) / 2
        return (a + kj) / 2, (max(hi[i - b + 1:i + 1]) + min(lo[i - b + 1:i + 1])) / 2
    sa, sb = span(n - 1 - sh)      # 지금 봉 자리에 걸려 있는 구름
    fa, fb = span(n - 1)           # 26봉 앞 구름 (양운 전환 확인용)
    price = closes(c)[-1]; top, bot = max(sa, sb), min(sa, sb)
    return {'pos': '위' if price > top else ('아래' if price < bot else '안'),
            'top': top, 'bottom': bot, 'bull_cloud': sa > sb, 'future_bull': fa > fb,
            'kijun': (max(hi[-k:]) + min(lo[-k:])) / 2}

def volume_nodes(c, bins=60, lookback=160):
    """체결이 쌓인 매물대. 역할 전환(저항→지지)은 호가벽이 아니라 여기서만 일어난다(11/23 ICNT)."""
    w = c[-lookback:]
    hi, lo = max(highs(w)), min(lows(w))
    if hi <= lo: return []
    step = (hi - lo) / bins; acc = [0.0] * bins
    for bar in w:
        h, l, v = f(bar['high_price']), f(bar['low_price']), f(bar['candle_acc_trade_price'])
        a = max(0, min(bins - 1, int((l - lo) / step)))
        z = max(0, min(bins - 1, int((h - lo) / step)))
        share = v / (z - a + 1)
        for q in range(a, z + 1): acc[q] += share
    peaks = []
    for q in range(bins):
        if acc[q] <= 0: continue
        left = acc[q - 1] if q else 0; right = acc[q + 1] if q < bins - 1 else 0
        if acc[q] >= left and acc[q] >= right: peaks.append((lo + (q + 0.5) * step, acc[q]))
    peaks.sort(key=lambda x: -x[1])
    return sorted(p for p, _ in peaks[:8])

def turnover_trend(c4):
    """B형 5단계 ④ — 거래량이 꾸준히 붙는가. 가격만 오르고 거래액이 제자리면 '떠 있는 것'(11/19)."""
    cf = CFG['turnover_trend']; v = vals(c4, 'candle_acc_trade_price')
    r, b = cf['recent_bars'], cf['base_bars']
    if len(v) < r + b: return None, 0.0
    recent = sum(v[-r:]) / r; base = sum(v[-r - b:-r]) / b
    if base <= 0: return None, 0.0
    ratio = recent / base
    return ratio >= cf['min_ratio'], round(ratio, 2)

def daily_range_pct(c15):
    """당일 고저폭 %. 손절선이 이 폭 안에 통째로 들어가면 R은 성립하지 않는다(11/24·11/25·11/27)."""
    n = CFG['risk']['daily_range_bars_15m']; w = c15[-n:]
    hi, lo = max(highs(w)), min(lows(w))
    return (hi - lo) / lo * 100 if lo else 0.0

def wick_flags(c15):
    """꼬리 플래그 — 윗꼬리가 몸통보다 길고 거래량이 터진 봉. 윗꼬리 고가는 저항이지 목표가 아니다."""
    cf = CFG['wick']; v = vals(c15, 'candle_acc_trade_price'); out = []; hits = 0
    look = cf['lookback_bars']
    for i in range(max(1, len(c15) - look), len(c15)):
        o, c = f(c15[i]['opening_price']), f(c15[i]['trade_price'])
        h, l = f(c15[i]['high_price']), f(c15[i]['low_price'])
        body = abs(c - o) or (h - l) * 0.001
        upper = h - max(o, c)
        prev = v[max(0, i - 10):i]
        mult = v[i] / (sum(prev) / len(prev)) if prev and sum(prev) > 0 else 0
        if upper >= body * cf['upper_body_mult'] and mult >= cf['volume_mult']:
            hits += 1
            if i >= len(c15) - 4: out.append(f'{h:,.4f} 윗꼬리(거래량 {mult:.1f}배) — 추격 금지')
    if hits >= cf['repeat_min']:
        out.append(f'최근 {look}봉에서 윗꼬리 봉 {hits}회 반복 — 같은 구간에서 매번 되밀리는 중')
    return out, hits

# ───────────────────────── 호가 ─────────────────────────
EMPTY_BOOK = {'ok': False, 'ratio': 1.0, 'ask_wall': None, 'bid_wall': None, 'ladder': None,
              'depth_krw': None, 'depth_multiple': None, 'asks': [], 'bids': []}

def ladder_block(levels, tol_pct, min_levels):
    """소수점까지 크기가 거의 같은 호가가 연속으로 깔린 구간 = 봇 사다리. 지지로 치지 않는다."""
    if len(levels) < min_levels: return 0, 0.0, 0.0
    best = (0, 0.0, 0.0); i = 0
    while i < len(levels):
        base = levels[i][1]
        if base <= 0:
            i += 1; continue
        j = i + 1
        while j < len(levels) and abs(levels[j][1] - base) / base * 100 <= tol_pct: j += 1
        if j - i >= min_levels and j - i > best[0]:
            best = (j - i, sum(x[1] for x in levels[i:j]), base)
        i = j if j > i + 1 else i + 1
    return best

def orderbook(market, price):
    """호가 1회 호출. 체결 틱은 받지 않는다 — 체결강도는 호가창에서 직접 본다."""
    co = CFG['orderbook']; lq = CFG['liquidity']
    out = dict(EMPTY_BOOK)
    try:
        book = get('/v1/orderbook', {'markets': market})[0]
        ask_tot, bid_tot = f(book.get('total_ask_size')), f(book.get('total_bid_size'))
        out['ratio'] = bid_tot / ask_tot if ask_tot else 1.0
        units = book.get('orderbook_units', [])[:co['wall_top_n']]
        asks = [(f(u.get('ask_price')), f(u.get('ask_size'))) for u in units if f(u.get('ask_size')) > 0]
        bids = [(f(u.get('bid_price')), f(u.get('bid_size'))) for u in units if f(u.get('bid_size')) > 0]
        if not (asks and bids): return out
        out.update(ok=True, asks=asks, bids=bids, ask_total=ask_tot, bid_total=bid_tot)
        a = max(asks, key=lambda x: x[1]); b = max(bids, key=lambda x: x[1])
        out['ask_wall'] = {'price': a[0], 'size': a[1], 'share': a[1] / ask_tot if ask_tot else 0}
        out['bid_wall'] = {'price': b[0], 'size': b[1], 'share': b[1] / bid_tot if bid_tot else 0}
        n, sz, unit = ladder_block(bids, co['ladder_tolerance_pct'], co['ladder_min_levels'])
        if n and bid_tot and sz / bid_tot >= co['ladder_share_warn']:
            out['ladder'] = {'levels': n, 'share': sz / bid_tot, 'unit': unit}
        # ±1% 구간 원화 잔량. 사고 파는 양쪽이 다 되어야 하므로 작은 쪽을 쓴다.
        band = lq['depth_pct'] / 100
        up = sum(p * s for p, s in asks if p <= price * (1 + band))
        dn = sum(p * s for p, s in bids if p >= price * (1 - band))
        depth = min(up, dn)
        out['depth_krw'] = depth
        out['depth_multiple'] = round(depth / lq['entry_krw'], 1) if lq['entry_krw'] else None
    except Exception:
        pass
    return out

def wall_cluster_top(book, trigger):
    """돌파선이 매도벽 덩어리 한가운데 잡히지 않게, 덩어리 위로 밀어 올린다(11/24 WLD 334.3)."""
    ce = CFG['entry_level']
    if not (book.get('ok') and trigger): return trigger, None
    tot = book.get('ask_total') or sum(s for _, s in book['asks'])
    if tot <= 0: return trigger, None
    sizes = sorted(s for _, s in book['asks'] if s > 0)
    if not sizes: return trigger, None
    med = sizes[len(sizes) // 2]
    lim = trigger * (1 + ce['wall_cluster_span_pct'] / 100)
    # '벽'은 절대 크기가 아니라 주변 호가 대비 크기다. 중앙값의 2배를 넘고 전체에서 유의미한 비중일 때만.
    big = [p for p, s in book['asks']
           if trigger * 0.995 <= p <= lim and s >= med * 2 and s / tot >= ce['wall_cluster_share']]
    if not big: return trigger, None
    top = max(big) * (1 + ce['trigger_buffer_pct'] / 100)
    return (top, {'from': trigger, 'to': top, 'levels': len(big)}) if top > trigger else (trigger, None)

# ───────────────────────── B형 5단계 ─────────────────────────
def b_stages(c4, cd, c15, nodes):
    cs = CFG['structure']
    p4 = closes(c4); last = p4[-1]
    piv = confirmed_pivots(c4, 'low', lookback=110)
    stages = []

    # ① 4시간봉 저점이 연속 상승하는가 — 하락 멈춤·바닥권 확인을 한 항목으로 합친 것(11/23)
    ok1 = False; support = None; note = '확정 스윙 저점 3개 미만'
    if len(piv) >= 3:
        v3 = [x[1] for x in piv[-3:]]; support = v3[-1]
        th = cs['min_higher_low_pct'] / 100
        steps = sum(v3[i] > v3[i - 1] * (1 + th) for i in (1, 2))
        tail = c4[piv[-1][0] + 1:]
        intact = (min(lows(tail)) >= support * (1 - cs['support_wick_tolerance_pct'] / 100)) if tail else True
        ok1 = steps >= cs['min_higher_lows'] and last > support and intact
        note = f'저점 {v3[0]:,.4f} → {v3[1]:,.4f} → {v3[2]:,.4f} ({steps}단 상승)'
        if not intact: note += ' · 저점 이탈'
        elif last <= support: note += ' · 지지 아래'
    stages.append({'no': 1, 'name': '4H 저점 연속 상승', 'ok': ok1, 'note': note})

    # ② 가격이 일목 구름 위인가 (양운 전환은 가점)
    ic4 = ichimoku(c4); icd = ichimoku(cd)
    ok2 = bool(ic4 and ic4['pos'] == '위')
    n2 = '일목 계산 불가' if not ic4 else f"4H 구름 {ic4['pos']} ({ic4['bottom']:,.4f}~{ic4['top']:,.4f})"
    if ic4 and ic4['future_bull']: n2 += ' · 양운 전환'
    if icd: n2 += f" / 일봉 구름 {icd['pos']}"
    stages.append({'no': 2, 'name': '일목 구름 위', 'ok': ok2, 'note': n2})

    # ③ 깨진 저항이 지지로 바뀌었나 — 호가벽이 아니라 체결이 쌓인 매물대에서만(11/23 ICNT)
    ok3 = False; n3 = '전환 자리 없음'
    hp = confirmed_pivots(c4, 'high', lookback=80)
    broken = [v for _, v in hp if v < last]
    if broken and nodes:
        lvl = max(broken)
        near = [x for x in nodes if abs(x - lvl) / lvl * 100 <= 1.0]
        if near:
            ok3 = True; n3 = f'{lvl:,.4f} 저항 돌파 후 매물대({near[0]:,.4f})가 아래에 있음'
        else:
            n3 = f'{lvl:,.4f}를 넘었으나 그 자리에 체결 매물대가 없음 (호가벽일 수 있음)'
    stages.append({'no': 3, 'name': '저항→지지 역할 전환', 'ok': ok3, 'note': n3})

    # ④ 거래량이 꾸준히 붙는가
    t_ok, t_ratio = turnover_trend(c4)
    stages.append({'no': 4, 'name': '거래량 증가 추이', 'ok': bool(t_ok),
                   'note': f'4H 최근 3봉 ÷ 직전 6봉 = {t_ratio:.2f}배' if t_ratio else '거래대금 데이터 부족'})

    # ⑤ 체결강도 70% 이상 — 탐색기가 판정하지 않는다(값이 호가창과 어긋나 11/28에 제거)
    stages.append({'no': 5, 'name': '체결강도 70% 이상', 'ok': None,
                   'note': '호가창에서 직접 확인 (탐색기 미산정)'})

    ok_cnt = sum(1 for s in stages if s['ok'] is True)
    margin = (last - support) / support * 100 if support else None
    return {'stages': stages, 'ok_count': ok_cnt, 'stage1': ok1, 'support': support,
            'margin_pct': round(margin, 2) if margin is not None else None,
            'valid': ok1 and ok_cnt >= cs['min_stages'], 'cloud4': ic4, 'cloud_d': icd,
            'turnover_ratio': t_ratio,
            'score': min(100, ok_cnt * 25 + (10 if ok1 else 0))}

# ───────────────────────── 금지 차트 5형 ─────────────────────────
def forbidden_flags(c4, c15, t, cloud4, wick_hits):
    """12/01 진입 금지 5형. 공통 뿌리는 '손절선이 규칙에서 안 나오는 자리'."""
    cf = CFG['forbidden']; out = []
    p4, p15 = closes(c4), closes(c15)
    v15 = vals(c15, 'candle_acc_trade_price')
    look = cf['spike_lookback_15m']
    # ① 급등 직후 장대양봉 / ⑤ 수직 상승 — 직전 지지가 너무 아래라 리스크 계산이 성립하지 않는다
    if len(c15) > look + 21:
        base = sum(v15[-look - 21:-look]) / 21
        seg = c15[-look:]
        jump = (max(highs(seg)) - min(lows(seg))) / min(lows(seg)) * 100
        hot = max((v15[i] / base) if base else 0 for i in range(len(v15) - look, len(v15)))
        if jump >= cf['spike_pct'] and hot >= cf['spike_rvol']:
            out.append(f'최근 {look}봉 {jump:.1f}% 수직 상승 + 거래량 {hot:.1f}배 — 기준선 없는 자리')
    rise = f(t.get('signed_change_rate')) * 100
    hist = macd_hist(p15)
    if rise >= cf['rise24_block_pct'] and len(hist) > 2 and hist[-1] < hist[-2]:
        out.append(f'24H +{rise:.1f}% 급등 후 모멘텀 둔화')
    # ③ 윗꼬리 반복
    if wick_hits >= CFG['wick']['repeat_min']:
        out.append('같은 구간에서 윗꼬리 반복 — 돌파 전까지 추격 금지')
    # ④ 4시간봉은 하락인데 15분봉만 반등 (v5.4 신규 — 과하게 조일 수 있는 항목)
    if cf['lower_tf_only_rebound']:
        m20, m60, m180 = ma(p4, 20), ma(p4, 60), ma(p4, 180)
        prev = [ma(p4[:-1], n) for n in (20, 60, 180)]
        cur = [m20, m60, m180]
        if all(x is not None for x in cur + prev):
            falling = all(c < p for c, p in zip(cur, prev))
            below = p4[-1] < min(cur)
            reb15 = len(p15) > 61 and p15[-1] > (ma(p15, 20) or 0)
            if falling and below and reb15:
                out.append('4H 이평 20·60·180 전부 우하향인데 15분봉만 반등 — 하락 중 숨 고르기')
    # 구름 아래면 B형 전제 자체가 아니다
    if cloud4 and cloud4['pos'] == '아래':
        out.append(f"4H 일목 구름 아래 ({cloud4['bottom']:,.4f} 이 위로 올라와야 후보)")
    return out

# ───────────────────────── 진입 계획 ─────────────────────────
def carry_target(levels, entry, stop, max_dist_pct=None):
    """1차 목표가 바로 위 저항이라 R이 0.5 미만으로 나오던 문제를 이월로 해결(11/25 PROS, 11/26 BABY).
    단 이월에는 거리 상한이 있어야 한다 — 상한이 없으면 반대 방향으로 틀린다(12/04 O: 1차 목표 +51%, 9.41R).
    '1차 목표'는 하루 안에 닿을 자리를 말하지, 멀리 있는 전고점을 말하는 게 아니다."""
    tg = CFG['targets']; up = sorted(x for x in levels if x > entry * 1.002)
    if max_dist_pct:
        up = [x for x in up if (x - entry) / entry * 100 <= max_dist_pct]
    risk = entry - stop
    if risk <= 0 or not up: return None, None, False
    for i, x in enumerate(up[:tg['carry_max_steps']]):
        if (x - entry) / risk >= tg['min_rr']:
            return x, i, True
    return up[min(len(up), tg['carry_max_steps']) - 1], None, False

def stop_from_support(entry, support, atrv, noise):
    """손절은 규칙에서만 뽑는다. 너무 좁으면(노이즈 하한 미달) 진입 자체가 성립하지 않고,
    너무 넓으면 손절을 넓히는 대신 비중을 줄인다(11/18)."""
    buf = max(entry * 0.001, atrv * CFG['risk']['stop_buffer_atr'])
    stop = (support - buf) if support and support < entry else entry - CFG['risk']['stop_atr_mult'] * atrv
    if stop <= 0 or stop >= entry: return None, None, False, 1.0
    pct = (entry - stop) / entry * 100
    cap = CFG['risk']['max_stop_pct']
    size = round(min(1.0, cap / pct), 2) if pct > 0 else 1.0
    return stop, pct, pct >= noise, size

def entry_trigger_check(c15, trigger):
    """진입봉 3조건(11/18). 확인봉 마감이 진입 시점이고 돌파봉은 추격하지 않는다."""
    cf = CFG['entry_trigger']
    out = {'state': '선 미설정', 'vol_mult': None, 'confirm_low': None, 'trigger': trigger, 'detail': ''}
    if not trigger or len(c15) < 25: return out
    v = vals(c15, 'candle_acc_trade_price'); need = cf['volume_mult']; soft = cf['volume_mult_min']
    out['state'] = '대기'
    out['detail'] = f'{trigger:,.4f} 위로 몸통 마감 + 거래량 {need:.1f}배를 기다리는 자리'
    last = len(c15) - 1
    for i in range(max(1, last - cf['lookback_bars'] + 1), last + 1):
        o, c = f(c15[i]['opening_price']), f(c15[i]['trade_price'])
        if not (c > trigger and o <= trigger): continue     # 윗꼬리만 걸친 봉은 제외
        prev = v[max(0, i - cf['vol_base_bars']):i]
        mult = v[i] / (sum(prev) / len(prev)) if prev and sum(prev) > 0 else 0
        out['vol_mult'] = round(mult, 2)
        if mult < soft:
            out.update(state='돌파봉 거래량 미달',
                       detail=f'몸통 돌파는 나왔지만 거래량 {mult:.2f}배로 기준({need:.1f}배) 미달')
        elif i == last:
            out.update(state='돌파봉 발생',
                       detail=f'거래량 {mult:.2f}배 몸통 돌파. 다음 15분봉이 {trigger:,.4f} 위에서 마감하면 진입')
        elif f(c15[i + 1]['trade_price']) > trigger:
            out.update(state='확인 완료', confirm_low=f(c15[i + 1]['low_price']),
                       detail=f'거래량 {mult:.2f}배 돌파 + 확인봉 마감 완료. 진입 조건 충족')
        else:
            out.update(state='돌파 실패', detail=f'확인봉이 {trigger:,.4f} 아래 마감. 재돌파까지 보류')
        return out
    return out

def make_plans(c4, c15, struct, book, nodes, trig_state=None):
    """돌파 진입가와 눌림 진입가를 함께 계산한다. 같은 손절·목표에서 진입가 몇 원 차이로
    R이 3배까지 벌어지는 것을 11/24 CAP·11/25 PROS에서 확인했다."""
    ce = CFG['entry_level']; cr = CFG['risk']
    now = closes(c15)[-1]; atrv = atr(c15, cr['atr_period']) or now * 0.01
    drange = daily_range_pct(c15)
    comp = {'최소 손절폭 기준': cr['min_stop_pct'],
            'ATR 기준': (atrv / now * 100) * cr['min_stop_atr_mult'],
            f"당일 고저폭 {drange:.2f}%의 {cr['min_stop_daily_range_ratio']:g}배": drange * cr['min_stop_daily_range_ratio']}
    noise_src = max(comp, key=comp.get); noise = comp[noise_src]
    tg = CFG['targets']
    max_dist = min(tg['max_target_distance_pct'], drange * tg['max_target_range_mult'])

    res = merge_levels([v for _, v in confirmed_pivots(c15, 'high', lookback=100)]
                       + [v for _, v in confirmed_pivots(c4, 'high', lookback=60)]
                       + [x for x in nodes if x > now], now)
    sup = merge_levels([v for _, v in confirmed_pivots(c15, 'low', lookback=80)]
                       + [x for x in nodes if x < now], now)
    # 규칙에서 나온 손절 근거는 병합에 맡기지 않는다 — merge_levels는 가까운 값들을 평균내며
    # 위로 끌어올려서, 4H 상승 저점처럼 멀리 있는 진짜 지지를 목록에서 지워버린다.
    for must in (struct.get('support'), ma(closes(c15), 60)):
        if must and must < now and all(abs(must - x) / now * 100 > 0.2 for x in sup):
            sup.append(must)
    sup.sort()

    # 돌파선: 현재가 위 가장 가까운 확정 스윙 고점, 없으면 최근 20봉 고점
    above = [v for _, v in confirmed_pivots(c15, 'high', lookback=ce['pivot_lookback_15m']) if v > now]
    buf = 1 + ce['trigger_buffer_pct'] / 100
    trigger = (min(above) * buf) if above else (max(highs(c15[-21:-1])) * buf if len(c15) >= 22 else None)
    trigger, moved = wall_cluster_top(book, trigger)

    plans = {}
    pb = nearest_below(nodes, now) or ma(closes(c15), 20)
    if pb and pb >= now: pb = None          # 눌림 자리는 현재가 아래에만 있다
    for kind, entry in (('돌파', trigger if trigger and trigger > now else now), ('눌림', pb)):
        if not entry or entry <= 0: continue
        # 가장 가까운 지지가 노이즈 하한에 못 미치면, 더 아래에 있는 '규칙에서 나온' 지지까지 내려가 본다.
        # 손절을 지어내는 게 아니라 실제 구조 지지 중 하한을 넘는 첫 자리를 고르는 것이다.
        below = sorted([x for x in sup if x < entry], reverse=True)
        base = stop = pct = None; ok = False; size = 1.0
        for cand in below:
            st, pc, okk, sz = stop_from_support(entry, cand, atrv, noise)
            if st is None: continue
            if base is None or okk:
                base, stop, pct, ok, size = cand, st, pc, okk, sz
            if okk: break
        if stop is None:
            stop, pct, ok, size = stop_from_support(entry, None, atrv, noise)
        if stop is None: continue
        t1, carried, met = carry_target(res, entry, stop, max_dist)
        higher = [x for x in res if t1 and t1 * 1.005 < x <= entry * (1 + max_dist * 2 / 100)]
        plans[kind] = {'entry': entry, 'stop': stop, 'stop_pct': round(pct, 2),
                       'stop_eligible': ok, 'stop_too_tight': pct < noise, 'size_factor': size,
                       'support': base, 'target1': t1, 'target2': (min(higher) if higher else None),
                       'rr': round((t1 - entry) / (entry - stop), 2) if t1 else None,
                       'carried': carried, 'rr_met': met, 'stop_source': '구조 지지'}
    pb_plan = plans.get('눌림') or {}
    if pb_plan:
        pb_plan['entry_type'] = '눌림 지정가'
        pb_plan['noise_floor_pct'] = round(noise, 2); pb_plan['noise_source'] = noise_src
        pb_plan['daily_range_pct'] = round(drange, 2); pb_plan['max_target_dist_pct'] = round(max_dist, 2)
        pb_plan['target_dist_pct'] = (round((pb_plan['target1'] - pb_plan['entry']) / pb_plan['entry'] * 100, 2)
                                      if pb_plan.get('target1') else None)
        rec = pb_plan['entry'] + (pb_plan['entry'] - pb_plan['stop']) * CFG['exit']['recover_r']
        pb_plan['recover'] = rec if not pb_plan.get('target1') or rec < pb_plan['target1'] else None
    out = plans.get('돌파') or {}
    if out:
        gap = (out['entry'] - now) / now * 100
        out['entry_type'] = ('현재가' if out['entry'] <= now else
                             ('돌파 확인선' if gap <= ce['max_trigger_distance_pct'] else '돌파선 원거리'))
        out['trigger'] = trigger; out['trigger_gap_pct'] = round(gap, 2)
        out['noise_floor_pct'] = round(noise, 2); out['daily_range_pct'] = round(drange, 2)
        out['noise_source'] = noise_src; out['max_target_dist_pct'] = round(max_dist, 2)
        out['target_dist_pct'] = round((out['target1'] - out['entry']) / out['entry'] * 100, 2) if out.get('target1') else None
        out['wall_shift'] = moved
        rec = out['entry'] + (out['entry'] - out['stop']) * CFG['exit']['recover_r']
        out['recover'] = rec if not out.get('target1') or rec < out['target1'] else None
    return out, (pb_plan or None), trigger, round(noise, 2), round(drange, 2)

def apply_rule_stop(plan, c15, trig):
    """확인봉이 나왔으면 손절을 본인 규칙으로 교체 — 확인봉 저가 아래 또는 15분 60이평 아래 중 가까운 쪽.
    '눈에 보이는 바닥'이나 호가 매수벽에서 찍지 않는다(11/26 LISTA 134)."""
    if not plan or trig.get('state') != '확인 완료' or trig.get('confirm_low') is None: return plan
    entry = plan['entry']; m60 = ma(closes(c15), 60)
    cands = [x for x in (trig['confirm_low'], m60) if x and 0 < x < entry]
    if not cands: return plan
    base = max(cands)
    atrv = atr(c15, CFG['risk']['atr_period']) or entry * 0.01
    stop = base - max(entry * 0.001, atrv * CFG['risk']['stop_buffer_atr'])
    if stop <= 0 or stop >= entry: return plan
    pct = (entry - stop) / entry * 100; noise = plan.get('noise_floor_pct', CFG['risk']['min_stop_pct'])
    plan = dict(plan)
    cap = CFG['risk']['max_stop_pct']
    plan.update(stop=stop, stop_pct=round(pct, 2),
                stop_source='확인봉 저가' if base == trig['confirm_low'] else '15분 60이평',
                stop_too_tight=pct < noise, stop_eligible=pct >= noise,
                size_factor=round(min(1.0, cap / pct), 2) if pct > 0 else 1.0)
    if plan.get('target1'):
        plan['rr'] = round((plan['target1'] - entry) / (entry - stop), 2)
        plan['rr_met'] = plan['rr'] >= CFG['targets']['min_rr']
    rec = entry + (entry - stop) * CFG['exit']['recover_r']
    plan['recover'] = rec if not plan.get('target1') or rec < plan['target1'] else None
    return plan

# ───────────────────────── BTC 한 줄 ─────────────────────────
def btc_context():
    """스캔 맨 앞. ③ 무효화 가격이 실행 기준이고 ①②는 맥락이다(11/24)."""
    c4 = candles(CFG['btc']['market'], 240, 200)
    p = closes(c4); m20, m60, m180 = ma(p, 20), ma(p, 60), ma(p, 180)
    prev20 = ma(p[:-1], 20)
    piv = confirmed_pivots(c4, 'low', lookback=40)
    invalid = piv[-1][1] if piv else min(lows(c4[-12:]))
    direction = '횡보'
    if m20 and prev20:
        direction = '상승' if m20 > prev20 * 1.0005 else ('하락' if m20 < prev20 * 0.9995 else '횡보')
    ok = p[-1] > invalid
    line = (f"BTC {p[-1]:,.0f} · {direction} · 4H 20선({m20:,.0f}) "
            f"{'위' if m20 and p[-1] > m20 else '아래'} · 무효화 {invalid:,.0f}")
    return {'price': p[-1], 'direction': direction, 'ma20': m20, 'ma60': m60, 'ma180': m180,
            'above_ma20': bool(m20 and p[-1] > m20), 'invalid': invalid, 'ok': ok,
            'line': line, 'closes': p}

def btc_corr(p4, btc_p4, n=None):
    """비트와 판박이로 움직이는 종목은 비트를 같이 봐야 한다(11/28, 11/20에서 조건부 수정)."""
    n = n or CFG['btc']['corr_lookback_4h']
    a = p4[-n - 1:]; b = btc_p4[-n - 1:]
    if len(a) < 20 or len(b) < 20: return None
    k = min(len(a), len(b))
    ra = [a[-k + i] / a[-k + i - 1] - 1 for i in range(1, k)]
    rb = [b[-k + i] / b[-k + i - 1] - 1 for i in range(1, k)]
    if len(ra) < 15: return None
    ma_, mb_ = sum(ra) / len(ra), sum(rb) / len(rb)
    cov = sum((x - ma_) * (y - mb_) for x, y in zip(ra, rb))
    va = math.sqrt(sum((x - ma_) ** 2 for x in ra)); vb = math.sqrt(sum((y - mb_) ** 2 for y in rb))
    return round(cov / (va * vb), 2) if va and vb else None

# ───────────────────────── 일지 블록 ─────────────────────────
def fmt_px(v):
    if v is None: return '-'
    return f'{v:,.0f}' if abs(v) >= 1000 else (f'{v:,.2f}' if abs(v) >= 1 else f'{v:,.4f}')

def journal_block(r):
    p = r['plan']; pb = r.get('pullback') or {}; ec = r['entry_check']
    st = ' / '.join(f"{s['no']}{'○' if s['ok'] else ('—' if s['ok'] is None else '✕')}" for s in r['stages'])
    liq = r['flow'].get('depth_multiple')
    lines = [
        f"측정: {r['measured_at']} · 기준가 {fmt_px(r['basis_price'])} (현재가 {r['price_gap_pct']:+.2f}%)",
        f"BTC: {r.get('btc_line') or '미확인 — 종목 분석 전에 먼저 확인할 것'}",
        f"추세: 4H 저점 상승 {'○' if r['stage1'] else '✕'} · 5단계 {st} · 구름 {r.get('cloud_pos') or '-'}",
        f"거래량: RVOL {r['rvol']:.2f} · 24H {r['turnover']/1e8:.2f}억 · 4H 거래대금 추이 {r.get('turnover_ratio') or '-'}배"
        + (f" · 돌파봉 거래량 {ec['vol_mult']:.2f}배" if ec.get('vol_mult') else ""),
        f"호가: 잔량비 {r['flow']['ratio']:.2f}배 · ±1% 잔량 {('%.1f배' % liq) if liq else '미측정'}"
        + (f" · {r['flow']['notes']}" if r['flow'].get('notes') else ""),
        "체결강도: ____% (호가창 실측값을 직접 적을 것 — 탐색기는 산정하지 않음)",
        f"지지·저항: 지지 {fmt_px(p.get('support'))} / 저항 {fmt_px(p.get('target1'))}"
        + (f" (진입가 +{p['target_dist_pct']:.2f}%, 상한 {p.get('max_target_dist_pct','-')}%)" if p.get('target_dist_pct') is not None else "")
        + f" · 2차 {fmt_px(p.get('target2'))}",
        f"손절폭 점검: {p.get('stop_pct','-')}% / 당일 고저폭 {r.get('daily_range_pct','-')}% "
        f"(하한 {p.get('noise_floor_pct','-')}% · {p.get('noise_source','-')}) → {'성립' if p.get('stop_eligible') else '성립 안 함'}"
        + (f" · 비중 {p['size_factor']*100:.0f}%로 축소" if p.get('size_factor', 1) < 1 else ""),
        f"돌파 진입: {fmt_px(p.get('entry'))}({p.get('entry_type','-')}) / 손절 {fmt_px(p.get('stop'))}"
        + (f"[{p['stop_source']}]" if p.get('stop_source') else "")
        + f" / 원금회수 {fmt_px(p.get('recover'))} → 목표 {fmt_px(p.get('target1'))}"
        + (f" ({p['rr']:.2f}R)" if p.get('rr') else ""),
        f"눌림 진입: {fmt_px(pb.get('entry'))} / 손절 {fmt_px(pb.get('stop'))} → 목표 {fmt_px(pb.get('target1'))}"
        + (f" ({pb['rr']:.2f}R)" if pb.get('rr') else "") if pb else "눌림 진입: 아래 매물대 없음",
        f"판단: {r['decision']}"
        + (f" · 진입안 {r['active_plan']}" if r.get('active_plan') else "")
        + f" · 진입봉 {ec.get('state','-')} ({ec.get('detail','')})",
        f"알림 2개: {r['alerts'].get('kind','상방')} {fmt_px(r['alerts'].get('up'))} / 무효화 {fmt_px(r['alerts'].get('down'))}",
        f"무효화: {' · '.join(r['invalidations'][:3]) if r['invalidations'] else '-'}",
    ]
    if r['flags']['forbidden']:
        lines.append('진입 금지: ' + ' · '.join(r['flags']['forbidden']))
    return lines

# ───────────────────────── 종합 ─────────────────────────
def score_all(t, c4, c15, cd, now_dt=None, book=None, btc=None):
    if len(c4) < 185 or len(c15) < 100 or len(cd) < 100:
        raise ValueError('확정봉 분석 데이터 부족')
    last_bar = datetime.fromisoformat(c15[-1]['candle_date_time_kst']).replace(tzinfo=KST)
    ref_now = now_dt or datetime.now(KST)
    if ref_now - last_bar > timedelta(minutes=45):
        raise ValueError('15분봉 데이터 오래됨 (45분 초과)')

    p4, p15 = closes(c4), closes(c15)
    now = p15[-1]; rv = rvol(c15); tv = f(t.get('acc_trade_price_24h'))
    nodes = volume_nodes(c15)
    bk = book if isinstance(book, dict) else (orderbook(t['market'], now) if book is None else dict(EMPTY_BOOK))

    struct = b_stages(c4, cd, c15, nodes)
    plan, pullback, trigger, noise, drange = make_plans(c4, c15, struct, bk, nodes)
    trig = entry_trigger_check(c15, trigger)
    plan = apply_rule_stop(plan, c15, trig)
    wicks, wick_hits = wick_flags(c15)
    forb = forbidden_flags(c4, c15, t, struct['cloud4'], wick_hits)

    warn = []; inval = []
    live = f(t.get('trade_price')) or now
    gap = (live - now) / now * 100 if now else 0
    price_moved = abs(gap) > CFG['risk']['max_entry_slippage_pct']
    if price_moved:
        warn.append(f'현재가가 분석 기준가 대비 {gap:+.2f}% — 탐색기 숫자는 스냅샷이다. 다음 15분봉 확정 후 재탐색')

    # 유동성: 거래대금으로 거르지 않고 물량으로 조절한다(11/30)
    lq = CFG['liquidity']; mult = bk.get('depth_multiple')
    notes = []
    if bk.get('ask_wall') and bk['ask_wall']['price'] > now:
        g = (bk['ask_wall']['price'] - now) / now * 100
        notes.append(f"매도벽 {bk['ask_wall']['price']:,.4f}(+{g:.2f}%)")
        if g <= CFG['orderbook']['near_wall_pct']:
            warn.append(f"{bk['ask_wall']['price']:,.4f} 바로 위 매도벽: 돌파에 물량 소화 필요")
    if bk.get('ladder'):
        notes.append(f"매수 사다리 {bk['ladder']['levels']}단({bk['ladder']['share']*100:.0f}%)")
        warn.append(f"매수잔량의 {bk['ladder']['share']*100:.0f}%가 사다리(봇) 주문 — 지지로 보지 않는다")
    if mult is not None and mult <= 0:
        warn.append(f'현재가 ±{lq["depth_pct"]:.0f}% 안에 호가가 없다 — 한 호가 간격이 1%보다 넓다. 시장가로 사면 그만큼 밀린다')
    elif mult is not None and mult < lq['depth_multiple_ok']:
        warn.append(f'±{lq["depth_pct"]:.0f}% 잔량이 1회 진입금액의 {mult:.1f}배 — 물량 줄일 것(기준 {lq["depth_multiple_ok"]}배)')
    if bk.get('ratio', 1.0) < 0.75:
        warn.append(f"매도잔량 우세 {1/bk['ratio']:.2f}배")
    if plan.get('wall_shift'):
        notes.append(f"돌파선을 매도벽 {plan['wall_shift']['levels']}겹 위로 이동")

    if plan.get('support'): inval.append(f"{plan['support']:,.4f} 손절 근거 지지 이탈")
    if struct.get('support'): inval.append(f"{struct['support']:,.4f} 4H 상승 저점 이탈 → B형 폐기")
    if struct['cloud4']: inval.append(f"4H 구름 하단 {struct['cloud4']['bottom']:,.4f} 재진입")
    inval.append('4H MA20이 MA60을 하향 교차')

    if plan.get('stop_too_tight'):
        warn.append(f"손절폭 {plan['stop_pct']:.2f}%가 하한 {noise:.2f}%({plan.get('noise_source','-')}) 미달 — "
                    f"무작위 흔들림에 꺼진다. 이 R은 쓸 수 없는 숫자")
    sf = plan.get('size_factor')
    if sf is not None and sf < 1.0:
        warn.append(f"손절폭 {plan['stop_pct']:.2f}%가 기준 {CFG['risk']['max_stop_pct']}%보다 넓다 — "
                    f"손절을 넓히지 말고 비중을 평소의 {sf*100:.0f}%로 줄일 것")
    if plan.get('carried'):
        warn.append(f"1차 목표를 바로 위 저항에서 {plan['carried']}칸 이월 (그 자리는 R이 기준 미만)")

    # ── 두 진입안 중 어느 쪽이 성립하는가 (11/25 규칙: R이 기준 미달이면 눌림 진입가를 따로 잡는다)
    ok_break = bool(plan and plan.get('stop_eligible') and plan.get('rr_met'))
    ok_pull = bool(pullback and pullback.get('stop_eligible') and pullback.get('rr_met'))
    # ── 판정
    dclass = 'warn'
    if tv < lq['min_turnover_krw']:
        decision, summary = '유동성 미달', f'24H 거래대금 {tv/1e8:.2f}억 — 1억 하한 미달. 선별이 아니라 사고 방지 하한선.'
        dclass = 'bad'
    elif forb:
        decision, summary, dclass = '진입 금지 차트', '손절선이 규칙에서 안 나오는 자리: ' + forb[0], 'bad'
    elif not struct['stage1']:
        decision, summary, dclass = '구조 미확인', '4시간봉 확정 저점 상승이 아직 아니다.', 'bad'
    elif btc and not btc['ok']:
        decision, summary = 'BTC 무효화 — 보류', f"BTC가 {btc['invalid']:,.0f} 아래. 알트 분석을 전부 무효로 보는 가격을 깼다."
    elif not struct['valid']:
        miss = [s['name'] for s in struct['stages'] if s['ok'] is False]
        decision, summary = 'B형 관찰', '저점 상승은 확인. 미달 단계: ' + ', '.join(miss)
    elif price_moved:
        decision, summary = '기준가 낡음', '계획은 유효하나 현재가가 기준가에서 벗어났다. 다음 봉 확정 후 재탐색.'
    elif ok_break and trig['state'] == '확인 완료':
        decision, summary, dclass = 'B형 진입 검토', (
            '5단계 통과 + 진입봉 3조건 확인 완료. 돌파 진입안으로 간다. 호가창에서 체결강도만 직접 확인.'), 'good'
    elif ok_break:
        decision, summary = 'B형 진입봉 대기', f"5단계 통과 · 돌파 진입안 성립. {trig['detail']}"
    elif ok_pull:
        decision, summary, dclass = 'B형 지정가 대기', (
            f"돌파 진입안은 R {plan.get('rr') if plan.get('rr') is not None else '-'}로 기준 미달이지만, "
            f"눌림 진입가 {fmt_px(pullback['entry'])}에서는 R {pullback['rr']:.2f}로 성립한다. "
            f"그 자리에 지정가를 걸어두고 기다린다 (돌파봉 추격 아님)."), 'good'
    elif not plan or not plan.get('stop_eligible'):
        decision, summary = '손절 거리 부족', '구조는 유효하지만 규칙에서 나온 손절이 성립하지 않는다.'
    elif not plan.get('target1'):
        decision, summary = '구조상 먹을 게 적음', (
            f"진입가 +{plan.get('max_target_dist_pct', 0):.1f}% 안에 근거 있는 저항이 없다. "
            f"더 멀리 있는 전고점을 1차 목표로 끌어오지 않는다 — 그건 1차 목표가 아니다.")
    else:
        decision, summary = '구조상 먹을 게 적음', (
            f"돌파·눌림 두 진입안 모두 R이 {CFG['targets']['min_rr']} 미만이다. 숫자를 지어내지 않고 넘긴다.")

    if decision not in ('B형 진입 검토',) and trigger:
        summary += f" · 재판단 시점: {fmt_px(trigger)} 위로 몸통 마감 + 거래량 {CFG['entry_trigger']['volume_mult']:.1f}배."

    act = pullback if (ok_pull and not ok_break) else plan
    alerts = {'up': (act.get('entry') if (ok_pull and not ok_break) else trigger),
              'down': (act.get('stop') or struct.get('support')),
              'kind': ('눌림 지정가' if (ok_pull and not ok_break) else '돌파선')}
    r = {'market': t['market'].replace('KRW-', ''), 'price': live, 'basis_price': now,
         'measured_at': ref_now.strftime('%m/%d %H:%M'), 'price_gap_pct': round(gap, 2),
         'change': f(t.get('signed_change_rate')) * 100, 'turnover': tv, 'rvol': rv,
         'stages': struct['stages'], 'stage1': struct['stage1'], 'stages_ok': struct['ok_count'],
         'structure': struct['score'], 'support_margin_pct': struct['margin_pct'],
         'turnover_ratio': struct['turnover_ratio'],
         'cloud_pos': (struct['cloud4'] or {}).get('pos'),
         'daily_range_pct': drange, 'noise_floor_pct': noise,
         'decision': decision, 'decision_class': dclass, 'summary': summary,
         'plan': plan, 'pullback': pullback, 'entry_check': trig,
         'active_plan': ('돌파' if ok_break else ('눌림' if ok_pull else None)),
         'flow': {'ratio': bk.get('ratio', 1.0), 'depth_krw': bk.get('depth_krw'),
                  'depth_multiple': mult, 'notes': ' · '.join(notes)},
         'flags': {'forbidden': forb, 'wick': wicks, 'warn': warn[:6]},
         'invalidations': inval[:4], 'alerts': alerts,
         'btc_line': (btc or {}).get('line'), 'btc_corr': None}
    r['journal'] = journal_block(r)
    return r

def preliminary(t):
    """1차 선별 — 4시간봉만 받아 20/60/180 배열과 확정 저점 상승만 본다."""
    c4 = candles(t['market'], 240, 200); p = closes(c4)
    m20, m60, m180 = ma(p, 20), ma(p, 60), ma(p, 180)
    s = 0
    if m20 and m60 and m20 > m60: s += 25
    if m60 and m180 and m60 > m180: s += 15
    if m20 and p[-1] > m20: s += 15
    if m180 and p[-1] > m180: s += 15
    piv = confirmed_pivots(c4, 'low', lookback=110)
    if len(piv) >= 3 and piv[-1][1] > piv[-2][1] > piv[-3][1]: s += 50
    if rvol(c4) >= 1.2: s += 5
    return s, c4

# ───────────────────────── 화면 ─────────────────────────
HTML = r'''<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"><title>코인 저점상승 탐색기 v5.4</title>
<style>
:root{--bg:#f4f5f7;--card:#fff;--text:#16181c;--sub:#667085;--line:#e5e7eb;--good:#067647;--warn:#b54708;--bad:#b42318;--blue:#175cd3}
*{box-sizing:border-box}body{font-family:-apple-system,BlinkMacSystemFont,"Noto Sans KR",sans-serif;background:var(--bg);margin:0;color:var(--text)}
header{background:#fff;padding:18px 16px;border-bottom:1px solid var(--line)}h1{font-size:21px;margin:0 0 5px}
.sub{font-size:12px;color:var(--sub);line-height:1.55}main{max-width:980px;margin:auto;padding:14px}
.btn{width:100%;padding:16px;border:0;border-radius:14px;background:#111;color:#fff;font-size:17px;font-weight:800}
.card{background:var(--card);border-radius:16px;padding:15px;margin:13px 0;box-shadow:0 1px 5px #0001}
.row{display:flex;justify-content:space-between;align-items:flex-start;gap:8px}
.coin{font-size:21px;font-weight:850}.badge{padding:6px 10px;border-radius:999px;background:#eef0f2;font-weight:800;font-size:12px;white-space:nowrap}
.badge.good{background:#ecfdf3;color:var(--good)}.badge.warn{background:#fffaeb;color:var(--warn)}.badge.bad{background:#fef3f2;color:var(--bad)}
.meta{font-size:11.5px;color:var(--sub);margin-top:6px;line-height:1.55}
.decision{margin-top:10px;padding:10px;border-radius:10px;background:#fafafa;font-size:13px;font-weight:700;line-height:1.55}
.stages{margin-top:11px;font-size:12px;line-height:1.7}
.stages div{display:flex;gap:7px;padding:3px 0;border-top:1px solid #f2f4f7}.stages div:first-child{border-top:0}
.st{flex:none;font-weight:800;width:17px}.ok{color:var(--good)}.no{color:var(--bad)}.na{color:var(--sub)}
.sname{flex:none;font-weight:700;width:118px}.snote{color:var(--sub)}
table{width:100%;border-collapse:collapse;font-size:12px;margin-top:11px}table.muted{opacity:.45}
th,td{padding:7px 4px;border-bottom:1px solid var(--line);text-align:right;white-space:nowrap}
th:first-child,td:first-child{text-align:left}th{color:var(--sub);font-weight:600}
.trig{margin-top:10px;font-size:12px;background:#f0f6ff;border-radius:10px;padding:9px;color:var(--blue);line-height:1.55;font-weight:600}
.alert{margin-top:9px;font-size:12px;background:#f7f8fa;border-radius:10px;padding:9px;line-height:1.6;font-weight:700}
.fl{font-size:12px;line-height:1.65;margin-top:9px}.fl .bad{color:var(--bad)}.fl .warn{color:var(--warn)}
.regime{margin:11px 0;padding:12px;border-radius:12px;background:#fff;font-size:13px;font-weight:800;text-align:center;border:1px solid var(--line);line-height:1.5}
#status{text-align:center;color:var(--sub);margin:12px;font-size:13px;line-height:1.6}
.jr{margin-top:10px;font-size:12px}.jr summary{cursor:pointer;font-weight:700;color:#475467}
.jr pre{white-space:pre-wrap;word-break:break-word;background:#f7f8fa;border-radius:10px;padding:10px;font-size:11px;line-height:1.7;margin:7px 0}
.jr button{padding:9px 14px;border:1px solid var(--line);border-radius:10px;background:#fff;font-weight:700;font-size:12px}
.foot{font-size:10px;color:#98a2b3;line-height:1.6;margin:14px 2px 28px}
</style></head><body>
<header><h1>📊 코인 저점상승 탐색기 v5.4</h1>
<div class="sub">B형(4시간봉 저점 상승) 전용 · 이평 20/60/180 · 5단계 체크리스트 · 진입봉 3조건 · 돌파/눌림 진입가 동시 산출<br>
체결강도는 산정하지 않습니다 — 호가창에서 직접 보세요.</div></header>
<main><button class="btn" onclick="scan()">🔍 지금 탐색</button>
<a href="/backtest" style="display:block;text-align:center;margin-top:10px;font-size:14px;font-weight:700;color:#175cd3">🧪 백테스트 화면 열기</a>
<div id="status">버튼을 누르면 BTC를 먼저 보고, 그다음 KRW 종목을 분석합니다.</div>
<div id="regime"></div><div id="list"></div>
<div class="foot">분석 보조용입니다. 점수·판정은 수익 확률이 아니고, 호가는 순간적으로 바뀝니다. 주문 실행 기능은 없습니다.</div></main>
<script>
const esc=t=>String(t==null?'':t).replace(/&/g,'&amp;').replace(/</g,'&lt;');
const won=v=>v>=1e8?(v/1e8).toFixed(2)+"억":Math.round(v).toLocaleString();
const px=v=>v==null?'-':(v>=1000?Math.round(v).toLocaleString():v>=1?v.toFixed(2):v.toFixed(4));
function cp(id,btn){const el=document.getElementById(id);if(!el)return;navigator.clipboard.writeText(el.textContent).then(()=>{btn.textContent='복사됨';setTimeout(()=>btn.textContent='복사',1500)}).catch(()=>{btn.textContent='길게 눌러 복사'})}
const mark=o=>o===null?'<span class="st na">—</span>':(o?'<span class="st ok">○</span>':'<span class="st no">✕</span>');
function planRow(name,p,on){if(!p)return `<tr><td>${name}</td><td colspan="4">자리 없음</td></tr>`;
 const s=on?' style="font-weight:800;background:#ecfdf3"':'';
 return `<tr${s}><td>${name}${on?' ◀':''}</td><td>${px(p.entry)}</td><td>${px(p.stop)}</td><td>${px(p.target1)}</td><td>${p.rr==null?'-':p.rr.toFixed(2)+'R'}</td></tr>`}
async function scan(){const s=document.querySelector('#status');s.textContent='BTC 확인 → B형 후보 선별 → 진입 타이밍 분석 중…';
 document.querySelector('#list').innerHTML='';document.querySelector('#regime').innerHTML='';
 try{const r=await fetch('/api/scan');const d=await r.json();if(!r.ok||d.ok===false)throw new Error(d.detail||d.error||'API 오류');
 s.innerHTML='완료 · '+esc(d.note);
 document.querySelector('#regime').innerHTML=`<div class="regime">₿ ${esc(d.btc?d.btc.line:'BTC 확인 불가')}<br><span style="font-weight:600;color:#667085">${d.btc&&d.btc.ok?'무효화 가격 위 — 알트 분석 유효':'무효화 가격 이탈 — 알트 분석 보류'}</span></div>`;
 document.querySelector('#list').innerHTML=d.items.map((x,i)=>`<div class="card">
 <div class="row"><div><span class="coin">${esc(x.market)}</span> ${px(x.price)}원
 <div class="meta">${x.change>=0?'+':''}${x.change.toFixed(2)}% · 24H ${won(x.turnover)} · RVOL ${x.rvol.toFixed(2)}<br>
 측정 ${esc(x.measured_at)} · 분석 기준가 ${px(x.basis_price)} (현재가 ${x.price_gap_pct>=0?'+':''}${x.price_gap_pct.toFixed(2)}%)${x.btc_corr!=null?' · BTC 상관 '+x.btc_corr.toFixed(2):''}</div></div>
 <span class="badge ${esc(x.decision_class)}">${esc(x.decision)}</span></div>
 <div class="decision">${esc(x.summary)}</div>
 <div class="stages">${x.stages.map(st=>`<div>${mark(st.ok)}<span class="sname">${esc(st.name)}</span><span class="snote">${esc(st.note)}</span></div>`).join('')}</div>
 <div class="trig">🎯 진입봉 3조건: ${esc(x.entry_check.state)} — ${esc(x.entry_check.detail)}</div>
 <table class="${x.decision_class==='bad'?'muted':''}"><tr><th>진입안</th><th>진입</th><th>손절</th><th>1차 목표</th><th>R:R</th></tr>
 ${planRow('돌파',x.plan,x.active_plan==='돌파')}${planRow('눌림',x.pullback,x.active_plan==='눌림')}</table>
 <div class="meta">1차 목표까지 ${x.plan&&x.plan.target_dist_pct!=null?'+'+x.plan.target_dist_pct.toFixed(2)+'%':'-'} (상한 ${x.plan&&x.plan.max_target_dist_pct!=null?x.plan.max_target_dist_pct.toFixed(1)+'%':'-'}) · 손절폭 ${x.plan&&x.plan.stop_pct!=null?x.plan.stop_pct.toFixed(2):'-'}% / 당일 고저폭 ${x.daily_range_pct.toFixed(2)}% · 하한 ${x.noise_floor_pct.toFixed(2)}% → <b>${x.plan&&x.plan.stop_eligible?'성립':'성립 안 함'}</b>
 ${x.plan&&x.plan.size_factor<1?' · <b>비중 '+(x.plan.size_factor*100).toFixed(0)+'%</b>':''}${x.plan&&x.plan.stop_source?' · 손절 근거 '+esc(x.plan.stop_source):''}${x.plan&&x.plan.recover?' · 원금회수 '+px(x.plan.recover):''}<br>
 호가 잔량비 ${x.flow.ratio.toFixed(2)}배 · ±1% 잔량 ${x.flow.depth_multiple==null?'미측정':x.flow.depth_multiple.toFixed(1)+'배(1회 진입금액 대비)'}${x.flow.notes?' · '+esc(x.flow.notes):''}</div>
 ${x.flags.forbidden.length?`<div class="fl"><span class="bad">⛔ 진입 금지: ${x.flags.forbidden.map(esc).join(' · ')}</span></div>`:''}
 ${x.flags.wick.length?`<div class="fl"><span class="warn">🪶 꼬리: ${x.flags.wick.map(esc).join(' · ')}</span></div>`:''}
 ${x.flags.warn.length?`<div class="fl"><span class="warn">⚠ ${x.flags.warn.map(esc).join(' · ')}</span></div>`:''}
 <div class="alert">🔔 알림 2개만 걸 것 — ${esc(x.alerts.kind||'상방')} ${px(x.alerts.up)} / 무효화 ${px(x.alerts.down)}</div>
 <div class="fl"><span class="bad">무효화: ${x.invalidations.map(esc).join(' · ')}</span></div>
 <details class="jr"><summary>📋 일지용 요약</summary><pre id="j${i}">${esc((x.journal||[]).join('\n'))}</pre><button onclick="cp('j'+${i},this)">복사</button></details>
 </div>`).join('')||'<div class="card">조건을 통과한 종목이 없습니다.</div>';
 }catch(e){s.textContent='탐색 실패: '+e.message}}
</script></body></html>'''

RANK = {'B형 진입 검토': 8, 'B형 진입봉 대기': 7, 'B형 관찰': 6, '구조상 먹을 게 적음': 5,
        '손절 거리 부족': 4, '기준가 낡음': 4, 'BTC 무효화 — 보류': 3, '진입 금지 차트': 2, '구조 미확인': 1}

@app.get('/')
def home(): return render_template_string(HTML.replace('<h1>📊', f'<h1>📊 [{EXCHANGE.upper()}]'))

@app.get('/api/config')
def config(): return jsonify(CFG)

@app.get('/health')
def health(): return {'ok': True, 'version': VERSION, 'strategy': 'B-higher-low-only', 'exchange': EXCHANGE}

@app.get('/api/scan')
def scan():
    if not SCAN_LOCK.acquire(blocking=False):
        return jsonify(ok=False, error='Busy', detail='다른 탐색이 진행 중입니다.'), 429
    try:
        # 0단계 — BTC 한 줄을 맨 먼저 (11/23·11/24)
        try: btc = btc_context()
        except Exception: btc = None

        markets = [x['market'] for x in get('/v1/market/all', {'is_details': 'true'})
                   if x['market'].startswith('KRW-') and x.get('market_warning') != 'CAUTION']
        allowed = set(markets); tickers = []
        for i in range(0, len(markets), 40):
            tickers.extend(t for t in get('/v1/ticker', {'markets': ','.join(markets[i:i + 40])})
                           if t.get('market') in allowed)
        tickers.sort(key=lambda x: f(x.get('acc_trade_price_24h')), reverse=True)

        thin = 0; first = []; skipped = []
        for t in tickers[:CFG['scan']['ticker_top_n']]:
            if f(t.get('acc_trade_price_24h')) < CFG['liquidity']['min_turnover_krw']:
                thin += 1; continue
            try:
                ps, c4 = preliminary(t); first.append((ps, t, c4))
            except Exception as e:
                skipped.append(f"{t.get('market')}:{type(e).__name__}")
        first.sort(key=lambda x: x[0], reverse=True)

        out = []
        for _, t, c4 in first[:CFG['scan']['deep_top_n']]:
            try:
                c15 = candles(t['market'], 15, 160); cd = days(t['market'], 200)
                r = score_all(t, c4, c15, cd, btc=btc)
                if btc: r['btc_corr'] = btc_corr(closes(c4), btc['closes'])
                if r['btc_corr'] is not None and r['btc_corr'] >= CFG['btc']['corr_high']:
                    r['flags']['warn'].insert(0, f"BTC 상관 {r['btc_corr']:.2f} — 비트 판박이. 비트 차트를 같이 볼 것")
                    r['journal'] = journal_block(r)
                out.append(r)
            except Exception as e:
                skipped.append(f"{t.get('market')}:{type(e).__name__}")
        out.sort(key=lambda x: (RANK.get(x['decision'], 0), x['stages_ok'], x['structure'],
                                (x['plan'] or {}).get('rr') or 0), reverse=True)
        out = out[:CFG['scan']['output_n']]
        note = (f"{VERSION} · {EXCHANGE} 거래대금 상위 {CFG['scan']['ticker_top_n']}개 중 "
                f"거래대금 1억 미만 {thin}개 제외 → {len(first)}개 1차 → {len(out)}개 정밀분석")
        return jsonify(ok=True, exchange=EXCHANGE, version=VERSION, btc=btc, items=out,
                       note=note, skipped=skipped[:10])
    except Exception as e:
        return jsonify(ok=False, error=type(e).__name__, detail=str(e)[:500]), 500
    finally:
        SCAN_LOCK.release()

# 백테스트 화면(/backtest). 위 함수들이 모두 정의된 뒤에 불러와야 한다.
from backtest_web import bp as backtest_bp
app.register_blueprint(backtest_bp)

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=int(os.getenv('PORT', '5000')), debug=False)
