"""백테스트 웹 화면 (폰·패드·PC 공용) — v5.4

backtest.py의 run_market()/summarize()를 그대로 불러 서버에서 돌리고 결과를 /backtest에 보여준다.
계산 로직은 여기 없다 — PC에서 `python backtest.py`를 돌린 것과 같은 결과가 나온다.

v5.3에서 고친 것
  · args에 partial이 빠져 있어 run_market()이 AttributeError로 죽던 문제. 웹 백테스트가
    종목마다 '건너뜀'으로만 나왔다면 이것이 원인이다.
  · '당일 고저폭 손절 하한' 켜고/끄고 두 번 돌려 비교할 수 있는 체크박스를 넣었다.

app.py 맨 아래(if __name__ 위)에 두 줄이 있어야 한다:
    from backtest_web import bp as backtest_bp
    app.register_blueprint(backtest_bp)
"""
import re, threading, time
from types import SimpleNamespace

from flask import Blueprint, jsonify, request

bp = Blueprint("backtest_web", __name__)
MAX_MARKETS, MAX_DAYS = 5, 180
JOB_LOCK = threading.Lock()
JOB = {"state": "idle"}          # idle | running | done | error


def _avg(a):
    return round(sum(a) / len(a), 2) if a else None


def _work(markets, days, args, ratio):
    import app as sc
    import backtest as bt        # 여기서 불러와야 app.py와 서로 불러오다 꼬이지 않는다
    saved = sc.CFG["risk"]["min_stop_daily_range_ratio"]
    sc.CFG["risk"]["min_stop_daily_range_ratio"] = ratio
    all_trades, all_dec, per = [], {}, []
    all_diag = {'rr': [], 'stop_pct': [], 'range_pct': [], 'target_pct': [], 'floor_pct': [],
                'rr_valid': [], 'why': {}}
    try:
        for m in markets:
            JOB["current"] = m.replace("KRW-", "")
            t0 = time.time()
            try:
                trades, dec, errors, dg = bt.run_market(m, days, args)
            except Exception as e:
                msg = f"{type(e).__name__}: {str(e)[:120]}"
                if isinstance(e, TypeError):
                    msg = "거래소에 없는 종목 이름입니다. 티커를 확인해 주세요."
                per.append({"market": JOB["current"], "error": msg})
                JOB["markets"] = list(per)
                continue
            all_trades += trades
            for k in all_diag:
                if k == 'why':
                    for kk, vv in dg['why'].items():
                        all_diag['why'][kk] = all_diag['why'].get(kk, 0) + vv
                else:
                    all_diag[k] += [x for x in dg[k] if x is not None]
            for k, v in dec.items():
                a = all_dec.setdefault(k, {"n": 0, "fwd4h": [], "fwd24h": []})
                a["n"] += v["n"]; a["fwd4h"] += v["fwd4h"]; a["fwd24h"] += v["fwd24h"]
            per.append({"market": JOB["current"], "trades": len(trades), "seconds": round(time.time() - t0),
                        "skipped_bars": sum(errors.values()), "skip_reasons": list(errors)[:3]})
            JOB["markets"] = list(per)
        why = {}
        for t in all_trades:
            why[t["사유"]] = why.get(t["사유"], 0) + 1
        def q(a, p):
            a = sorted(a); return round(a[min(len(a) - 1, int(len(a) * p))], 2) if a else None
        rr = all_diag['rr']; rv = all_diag['rr_valid']; base = rv or rr
        diag = None
        if rr:
            diag = {'n': len(rr), 'p50': q(rr, .5), 'p75': q(rr, .75), 'p90': q(rr, .9),
                    'max': round(max(rr), 2), 'vn': len(rv),
                    'vp50': q(rv, .5), 'vp75': q(rv, .75), 'vp90': q(rv, .9),
                    'why': sorted(all_diag['why'].items(), key=lambda x: -x[1]),
                    'stop': [q(all_diag['stop_pct'], x) for x in (.25, .5, .75)],
                    'floor': [q(all_diag['floor_pct'], x) for x in (.25, .5, .75)],
                    'target': [q(all_diag['target_pct'], x) for x in (.25, .5, .75)],
                    'range': [q(all_diag['range_pct'], x) for x in (.25, .5, .75)],
                    'pass': [{'th': t, 'n': sum(1 for x in base if x >= t), 'd': len(base)} for t in (1.0, 1.2, 1.3, 1.5, 2.0)],
                    'cur': sc.CFG['targets']['min_rr']}
        JOB.update(state="done", current=None, finished=time.time(), diag=diag,
                   summary=bt.summarize(all_trades), exits=why,
                   decisions=[{"name": k, "n": v["n"], "fwd4h": _avg(v["fwd4h"]), "fwd24h": _avg(v["fwd24h"])}
                              for k, v in sorted(all_dec.items(), key=lambda kv: -kv[1]["n"])],
                   trades=all_trades)
    except Exception as e:
        JOB.update(state="error", current=None, error=f"{type(e).__name__}: {str(e)[:200]}")
    finally:
        sc.CFG["risk"]["min_stop_daily_range_ratio"] = saved


@bp.get("/backtest/start")
def start():
    # 쉼표·마침표·빈칸·슬래시 아무거나 구분자로 받는다 (아이패드 자동완성이 쉼표를 마침표로 바꾸는 경우가 있다)
    raw = request.args.get("markets", "")
    markets = []
    for m in re.split(r"[,.\s;/|]+", raw):
        m = m.strip().upper().replace("KRW-", "")
        if m and "KRW-" + m not in markets:
            markets.append("KRW-" + m)
    if not markets:
        return jsonify(ok=False, detail="종목을 입력해 주세요."), 400
    if len(markets) > MAX_MARKETS:
        return jsonify(ok=False, detail=f"한 번에 {MAX_MARKETS}개까지 가능합니다."), 400
    try:
        days = int(request.args.get("days", 14)); fee = float(request.args.get("fee", 0.04))
    except ValueError:
        return jsonify(ok=False, detail="기간·수수료 숫자를 확인해 주세요."), 400
    if not 1 <= days <= MAX_DAYS or not 0 <= fee <= 1:
        return jsonify(ok=False, detail=f"기간은 1~{MAX_DAYS}일, 수수료는 0~1% 사이로 입력해 주세요."), 400
    try: ratio = float(request.args.get("ratio", "0"))
    except ValueError: ratio = 0.0
    ratio = min(1.0, max(0.0, ratio))
    partial = request.args.get("partial", "1") != "0"
    with JOB_LOCK:
        if JOB.get("state") == "running":
            return jsonify(ok=False, detail="이미 백테스트가 진행 중입니다."), 429
        JOB.clear()
        JOB.update(state="running", started=time.time(), days=days, fee=fee, markets=[],
                   ratio=ratio, partial=partial,
                   requested=[m.replace("KRW-", "") for m in markets], current=None)
    args = SimpleNamespace(cache=True, max_hold=192, entry_wait=4, fee=fee, partial=partial)
    threading.Thread(target=_work, args=(markets, days, args, ratio), daemon=True).start()
    return jsonify(ok=True)


@bp.get("/backtest/status")
def status():
    out = dict(JOB)
    if out.get("started"):
        out["elapsed"] = round((out.get("finished") or time.time()) - out["started"])
    return jsonify(out)


@bp.get("/backtest")
def page():
    return PAGE


PAGE = r'''<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>탐색기 백테스트 v5.4</title>
<style>
:root{--bg:#f4f5f7;--card:#fff;--text:#16181c;--sub:#667085;--line:#e5e7eb;--good:#067647;--warn:#b54708;--bad:#b42318}
*{box-sizing:border-box}body{font-family:-apple-system,BlinkMacSystemFont,"Noto Sans KR",sans-serif;background:var(--bg);margin:0;color:var(--text)}
header{background:#fff;padding:20px 16px;border-bottom:1px solid var(--line)}h1{font-size:22px;margin:0 0 5px}.sub{font-size:12px;color:var(--sub);line-height:1.55}
main{max-width:980px;margin:auto;padding:14px}.card{background:var(--card);border-radius:17px;padding:15px;margin:13px 0;box-shadow:0 1px 5px #0001}
label{display:block;font-size:12px;color:var(--sub);margin:10px 0 4px}input,select{width:100%;padding:12px;border:1px solid var(--line);border-radius:11px;font-size:16px;background:#fff;color:inherit}
.two{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.chk{display:flex;align-items:flex-start;gap:9px;margin-top:13px;font-size:13px;line-height:1.5}.chk input{width:22px;height:22px;flex:none;margin-top:1px}
.btn{width:100%;margin-top:14px;padding:16px;border:0;border-radius:14px;background:#111;color:#fff;font-size:17px;font-weight:800}.btn:disabled{opacity:.45}
#status{text-align:center;color:var(--sub);margin:12px;font-size:13px;line-height:1.6}h2{font-size:15px;margin:0 0 10px}
.grid{display:grid;grid-template-columns:repeat(2,1fr);gap:6px}.s{background:#f7f8fa;border-radius:11px;padding:9px 10px}.s span{display:block;font-size:11px;color:var(--sub)}.s b{font-size:17px}
table{width:100%;border-collapse:collapse;font-size:12px}th,td{padding:7px 4px;border-bottom:1px solid var(--line);text-align:right;white-space:nowrap}th:first-child,td:first-child{text-align:left}th{color:var(--sub);font-weight:600}
.scroll{overflow-x:auto}.good{color:var(--good)}.bad{color:var(--bad)}.warn{color:var(--warn)}.note{font-size:12px;color:var(--sub);line-height:1.6;margin-top:10px}a{color:#175cd3}
@media(min-width:700px){.grid{grid-template-columns:repeat(4,1fr)}}
</style></head><body><header><h1>🧪 탐색기 백테스트 v5.4</h1>
<div class="sub">과거 15분봉마다 탐색기 판정을 다시 돌려, 'B형 진입 검토'대로 매매했다면 어땠는지 계산합니다. · <a href="/">탐색기로 돌아가기</a></div></header><main>
<div class="card"><label for="m">종목 (쉼표로 구분, 최대 5개)</label><input id="m" value="ELSA, PROS, STABLE, WLD" autocapitalize="characters" autocomplete="off">
<div class="two"><div><label for="d">검증 기간</label><select id="d"><option value="7">최근 7일</option><option value="14">최근 14일</option><option value="30">최근 30일</option><option value="60">최근 60일</option><option value="90" selected>최근 90일 (하락장 구간)</option><option value="180">최근 180일 (상승·하락 섞임, 10분 안팎)</option></select></div>
<div><label for="f">편도 수수료 %</label><input id="f" type="number" step="0.01" min="0" max="1" value="0.04"></div></div>
<label for="ratio">당일 고저폭 손절 하한 (v5.4 핵심 수정)</label>
<select id="ratio"><option value="0" selected>끔 (기본 — 12/04 검증값)</option><option value="0.15">당일 고저폭 × 0.15</option><option value="0.25">× 0.25</option><option value="0.5">× 0.5 (예전 기본값)</option></select>
<div class="note">값을 바꿔 두세 번 돌리면 "거래 수가 얼마나 줄고 평균 R이 얼마나 올라가는지"가 숫자로 나옵니다. 그 표가 이번 수정의 검증입니다.</div>
<label class="chk"><input type="checkbox" id="partial" checked><span><b>원금 회수(1R) 분할 익절</b><br>끄면 1차 목표 전량 청산으로 계산합니다.</span></label>
<button class="btn" id="go">▶ 백테스트 시작</button></div>
<div id="status">종목당 수십 초~몇 분 걸립니다(90일은 5분 안팎). 진행 중에는 이 화면을 열어 두세요.</div><div id="out"></div>
<div class="note">실시간과 다른 점: 호가 데이터가 과거에 없어 유동성 배수·사다리·매도벽은 중립 처리, BTC 한 줄 필터 미적용, 같은 봉에서 손절과 목표가 모두 닿으면 손절 처리, 수수료 외 슬리피지 미반영. 과거 결과는 미래 수익을 보장하지 않습니다.</div></main>
<script>
const $=q=>document.querySelector(q),esc=t=>String(t==null?'':t).replace(/&/g,'&amp;').replace(/</g,'&lt;');
const sign=v=>v==null?'-':(v>0?'+':'')+v+'%',cls=v=>v==null?'':v>0?'good':v<0?'bad':'';
const num=v=>v==null?'-':Number(v).toLocaleString('ko-KR',{maximumFractionDigits:4});
const row=d=>`<tr><td>${esc(d.name)}</td><td>${d.n}</td><td class="${cls(d.fwd4h)}">${sign(d.fwd4h)}</td><td class="${cls(d.fwd24h)}">${sign(d.fwd24h)}</td></tr>`;
let timer=null;
$('#go').onclick=async()=>{const q=new URLSearchParams({markets:$('#m').value,days:$('#d').value,fee:$('#f').value,
  ratio:$('#ratio').value,partial:$('#partial').checked?'1':'0'});$('#out').innerHTML='';
  try{const r=await fetch('/backtest/start?'+q),d=await r.json();if(!d.ok&&r.status!==429){$('#status').textContent=d.detail||'시작 실패';return}}
  catch(e){$('#status').textContent='서버 연결 실패: '+e.message;return}
  poll()};
async function poll(){clearTimeout(timer);let j;try{j=await(await fetch('/backtest/status')).json()}catch(e){$('#status').textContent='연결이 잠시 끊겼습니다. 다시 확인 중…';timer=setTimeout(poll,5000);return}
  const done=(j.markets||[]).map(x=>x.error?`${x.market} 건너뜀`:`${x.market} ${x.trades}건`).join(' · ');
  if(j.state==='running'){$('#go').disabled=true;$('#status').innerHTML=`진행 중 · ${j.elapsed}초 경과 · 지금 ${esc(j.current||'준비')} 계산 중 (${(j.markets||[]).length}/${j.requested.length})`+(done?'<br>'+esc(done):'');timer=setTimeout(poll,3000);return}
  $('#go').disabled=false;
  if(j.state==='error'){$('#status').innerHTML='<span class="bad">실패: '+esc(j.error)+'</span>';return}
  if(j.state==='done'){$('#status').textContent=`완료 · ${j.requested.join(', ')} · 최근 ${j.days}일 · 수수료 ${j.fee}% · 손절하한 ${j.ratio>0?'당일폭×'+j.ratio:'꺼짐'} · 분할익절 ${j.partial?'켜짐':'꺼짐'} · ${j.elapsed}초`;render(j)}}
function render(j){let h='';const s=j.summary;
  const bad=(j.markets||[]).filter(x=>x.error||x.skipped_bars);
  if(bad.length)h+='<div class="card"><h2>확인 필요</h2><div class="note">'+bad.map(x=>x.error?`${esc(x.market)}: ${esc(x.error)}`:`${esc(x.market)}: 분석 불가 봉 ${x.skipped_bars}개 (${esc(x.skip_reasons.join(', '))})`).join('<br>')+'</div></div>';
  h+='<div class="card"><h2>진입 신호대로 매매한 결과 (돌파 확인 + 눌림 지정가)</h2>';
  if(!s)h+='<div class="note">체결된 거래가 없습니다. 기간을 늘리거나 손절 하한을 꺼서 비교해 보세요.</div>';
  else{h+='<div class="grid">'+Object.entries(s).map(([k,v])=>`<div class="s"><span>${esc(k)}</span><b class="${/^(수익률 합계|평균 수익률|평균 R|R 합계)/.test(k)?cls(v):''}">${v==null?'-':v}</b></div>`).join('')+'</div>';
    h+='<div class="note">청산 사유: '+Object.entries(j.exits).map(([k,v])=>`${esc(k)} ${v}건`).join(' · ')+(s['거래 수']<30?'<br><span class="warn">※ 거래 수가 30건 미만이라 통계적으로 믿기 어렵습니다. 방향만 참고하세요.</span>':'')+'</div>'}
  h+='</div>';
  const d=j.diag;
  if(d){h+='<div class="card"><h2>진단 — 5단계·손절 통과 봉에서 가능했던 최대 R</h2>'
   +`<div class="note">아래 윗줄은 손절 성립 여부를 무시한 값, <b>★줄이 실제로 쓸 수 있는 R</b>입니다.</div>`
   +`<div class="grid"><div class="s"><span>표본</span><b>${d.n}건</b></div><div class="s"><span>중앙값</span><b>${d.p50}R</b></div><div class="s"><span>75%</span><b>${d.p75}R</b></div><div class="s"><span>90%</span><b>${d.p90}R</b></div></div>`
   +(d.vn?`<div class="grid" style="margin-top:6px"><div class="s"><span>★손절 성립 표본</span><b>${d.vn}건</b></div><div class="s"><span>★중앙값</span><b>${d.vp50}R</b></div><div class="s"><span>★75%</span><b>${d.vp75}R</b></div><div class="s"><span>★90%</span><b>${d.vp90}R</b></div></div>`:'<div class="note"><b>손절이 성립하는 진입안이 한 건도 없었습니다.</b></div>')
   +'<div class="scroll"><table><tr><th>진입안이 떨어진 이유</th><th>건수</th></tr>'+d.why.map(([k,v])=>`<tr><td>${esc(k)}</td><td>${v}건</td></tr>`).join('')+'</table></div>'
   +'<div class="scroll"><table><tr><th>항목</th><th>25%</th><th>중앙값</th><th>75%</th></tr>'
   +[['손절폭',d.stop],['손절 하한',d.floor],['1차 목표 거리',d.target],['당일 고저폭',d.range]].map(([k,v])=>`<tr><td>${k}</td><td>${v[0]}%</td><td>${v[1]}%</td><td>${v[2]}%</td></tr>`).join('')
   +'</table></div><div class="scroll"><table><tr><th>min_rr 기준</th><th>통과 봉</th><th>비율</th></tr>'
   +d.pass.map(p=>`<tr${p.th===d.cur?' style="font-weight:800;background:#fffaeb"':''}><td>${p.th}${p.th===d.cur?' ← 현재':''}</td><td>${p.n}건</td><td>${(100*p.n/p.d).toFixed(1)}%</td></tr>`).join('')
   +'</table></div><div class="note">중앙값이 현재 기준보다 한참 낮으면 그 문턱은 구조적으로 통과할 수 없는 값입니다. 손절폭과 당일 고저폭의 비율도 같이 보세요.</div></div>'}
  h+='<div class="card"><h2>판정별 빈도와 이후 평균 등락률</h2><div class="scroll"><table><tr><th>판정</th><th>횟수</th><th>4시간 뒤</th><th>24시간 뒤</th></tr>'+(j.decisions||[]).map(row).join('')+'</table></div><div class="note">\'B형 진입 검토\'의 이후 등락률이 다른 판정보다 높아야 판정에 구분력이 있는 것입니다.</div></div>';
  if((j.trades||[]).length)h+='<div class="card"><h2>거래 내역 ('+j.trades.length+'건)</h2><div class="scroll"><table><tr><th>종목</th><th>판정</th><th>진입</th><th>사유</th><th>수익률</th><th>R</th><th>손절폭</th><th>당일폭</th><th>비중</th><th>이월</th><th>5단계</th></tr>'+j.trades.map(t=>`<tr><td>${esc(t['종목'])}</td><td>${esc(t['판정']||'').replace('B형 ','')}</td><td>${esc(t['진입시각']).slice(5)}</td><td>${esc(t['사유'])}</td><td class="${cls(t['수익률%'])}">${sign(t['수익률%'])}</td><td>${t['R']}</td><td>${t['손절폭%']}%</td><td>${t['당일고저폭%']}%</td><td>${num(t['비중배수'])}</td><td>${t['목표이월']==null?'-':t['목표이월']}</td><td>${t['5단계통과']}</td></tr>`).join('')+'</table></div></div>';
  $('#out').innerHTML=h}
poll();
</script></body></html>'''
