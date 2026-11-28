from __future__ import annotations
import json, sqlite3
from datetime import date
from pathlib import Path
from typing import Any
from openai import OpenAI
from .db import insert_llm_call, utc_now
from .extraction import response_text, usage_and_price

def ensure_schema(con):
 c=con.cursor()
 c.execute('''CREATE TABLE IF NOT EXISTS analysis_results(id INTEGER PRIMARY KEY,run_id INTEGER,metric_type TEXT,segment TEXT,value_json TEXT,seasonal_flags TEXT,created_at TEXT)''')
 c.execute('''CREATE TABLE IF NOT EXISTS findings(id INTEGER PRIMARY KEY,run_id INTEGER,competitor_product_id INTEGER,ws_product_id INTEGER,kind TEXT,severity TEXT,title TEXT,value_json TEXT,evidence_json TEXT,created_at TEXT)''')
 c.execute('''CREATE TABLE IF NOT EXISTS reports(id INTEGER PRIMARY KEY,run_id INTEGER,report_type TEXT,markdown_path TEXT,model TEXT,status TEXT,cost_usd REAL,created_at TEXT)''')
 con.commit()

def seasonal(d:date):
 md=d.strftime('%m-%d'); f=[]
 if '11-20'<=md<='12-31': f.append('black_friday_christmas')
 if '01-10'<=md<='02-15': f.append('back_to_school')
 return f

def add_find(con,run_id,cid,wid,kind,sev,title,val,ev):
 con.execute('INSERT INTO findings(run_id,competitor_product_id,ws_product_id,kind,severity,title,value_json,evidence_json,created_at) VALUES(?,?,?,?,?,?,?,?,?)',(run_id,cid,wid,kind,sev,title,json.dumps(val),json.dumps(ev),utc_now()))

def analyze(con,run_id):
 ensure_schema(con)
 rows=con.execute('''select pm.*,c.name cn,c.product_url curl,w.name wn,w.product_url wurl,w.evidence_text wev from product_matches pm join products c on c.id=pm.competitor_product_id left join products w on w.id=pm.ws_product_id where pm.run_id=? order by c.id''',(run_id,)).fetchall()
 out={'accepted':0,'needs_checking':[],'gaps_confirmed':[],'gaps_possible':[],'price_gaps':[],'categories':{},'trend_metrics':'n/a — only one run available','hit_score':'low-confidence/n/a — insufficient history'}
 flags=seasonal(date.today()); out['seasonal_flags']=flags
 for r in rows:
  ev={'competitor_url':r['curl'],'ws_url':r['wurl'],'screenshot':'unavailable — search evidence','llm_response':r['llm_response_path']}
  accepted=r['status']=='auto_matched'
  if r['status']=='manual_review': out['needs_checking'].append({'product':r['cn'],'candidate':r['wn'],'confidence':r['confidence'],'evidence':ev})
  if accepted:
   out['accepted']+=1
   basis='unit' if r['unit_type'] and r['unit_price_delta'] is not None else 'shelf'
   delta=r['unit_price_delta'] if basis=='unit' else r['shelf_price_delta']
   pct=None
   if basis=='shelf': pct=r['shelf_price_pct_delta']
   elif r['competitor_unit_price']: pct=round(100*r['unit_price_delta']/r['competitor_unit_price'],2)
   if delta is not None:
    typ=r['llm_product_type'] or 'unknown'; direction='ws_dearer' if delta>0 else 'ws_cheaper' if delta<0 else 'equal'
    item={'product':r['cn'],'ws_candidate':r['wn'],'type':typ,'basis':basis,'delta':delta,'pct_delta':pct,'direction':direction,'evidence':ev}
    out['price_gaps'].append(item); add_find(con,run_id,r['competitor_product_id'],r['ws_product_id'],'price_gap','info',r['cn'],item,ev)
    cat=out['categories'].setdefault(typ,{'rows':0,'ws_cheaper':0,'ws_dearer':0,'equal':0,'deltas':[]});cat['rows']+=1;cat[direction]+=1;cat['deltas'].append(delta)
  elif r['status']=='no_match':
   if r['llm_is_equivalent']==0 and r['llm_reason']:
    gap={'product':r['cn'],'type':r['llm_product_type'],'reason':r['llm_reason'],'evidence':ev};out['gaps_confirmed'].append(gap);add_find(con,run_id,r['competitor_product_id'],None,'confirmed_assortment_gap','medium',r['cn'],gap,ev)
   elif not r['llm_product_type']:
    gap={'product':r['cn'],'reason':'search found nothing','evidence':ev};out['gaps_possible'].append(gap);add_find(con,run_id,r['competitor_product_id'],None,'possible_assortment_gap','low',r['cn'],gap,ev)
 # Limited promotional frequency/hit-score observations. Dedupe to one
 # observation per normalized product per extraction run before scoring.
 promo_rows=con.execute('select run_id,product_name,product_url,source_page_url from promotions').fetchall()
 grouped={}
 for pr in promo_rows:
  key=(int(pr['run_id']), (pr['product_url'] or pr['product_name'] or '').strip().lower())
  if not key[1]: continue
  g=grouped.setdefault(key,{'run_id':int(pr['run_id']),'product':pr['product_name'],'url':pr['product_url'],'pages':set()})
  if pr['source_page_url']: g['pages'].add(pr['source_page_url'])
 total_promo_runs=len({int(r['run_id']) for r in promo_rows})
 runs_by_product={}
 for g in grouped.values(): runs_by_product.setdefault((g['url'] or g['product'] or '').lower(),set()).add(g['run_id'])
 out['promotion_observations']=[]
 for g in sorted(grouped.values(),key=lambda x:(x['run_id'],x['product'] or '')):
  pkey=(g['url'] or g['product'] or '').lower(); runs_seen=len(runs_by_product.get(pkey,set()))
  freq=(runs_seen/total_promo_runs) if total_promo_runs else 0
  hit=round(.4*freq+.25*min(1.0,max(0,len(g['pages'])-1)/3)+.2*0+.15*0,4)
  item={'product':g['product'],'promotion_run_id':g['run_id'],'deal_pages':len(g['pages']),'runs_seen':runs_seen,'promotion_runs_total':total_promo_runs,'promo_frequency':'n/a — insufficient independent weekly history','hit_score':hit,'hit_score_confidence':'low — insufficient independent weekly history'}
  out['promotion_observations'].append(item)
  add_find(con,run_id,None,None,'hit_score','low',g['product'],item,{'competitor_url':g['url'],'screenshot':'unavailable — search evidence'})
 for cat in out['categories'].values():
  ds=cat.pop('deltas');cat['mean_abs_delta']=round(sum(ds)/len(ds),4)
 con.execute('INSERT INTO analysis_results(run_id,metric_type,segment,value_json,seasonal_flags,created_at) VALUES(?,?,?,?,?,?)',(run_id,'summary','all',json.dumps(out),json.dumps(flags),utc_now()));con.commit()
 return out

def brief(con,run_id,analysis,env,data_dir):
 client=OpenAI(base_url=env['OPENROUTER_BASE_URL'],api_key=env['OPENROUTER_API_KEY'],timeout=180)
 prompt='''Write a one-page Markdown weekly competitive brief for Warehouse Stationery using ONLY this JSON analysis. We are Warehouse Stationery; competitor is OfficeMax. Do not invent trends. Accepted matches only are findings; manual_review belongs in Needs checking. Split confirmed gaps from possible gaps, and never call possible gaps confirmed range gaps. State that WS prices come from search snippets and may be out of date until hand-checked CSV accuracy exists. Sections: What competitors are pushing; Where we are cheaper or dearer; Gaps in our range; Needs checking; 3-5 recommendations explicitly marked as manager suggestions; Evidence appendix. Every finding must cite source URL/artifact evidence from the JSON.\n\nJSON:\n'''+json.dumps(analysis,ensure_ascii=False)[:24000]
 resp=client.chat.completions.create(model=env['OPENROUTER_MODEL'],messages=[{'role':'user','content':prompt}],max_tokens=6000,temperature=.2,reasoning_effort='none',extra_body={'usage':{'include':True}})
 usage,cost=usage_and_price(resp,env['OPENROUTER_MODEL']);insert_llm_call(con,run_id,'weekly_brief',env['OPENROUTER_MODEL'],usage,cost)
 text=response_text(resp);path=Path(data_dir)/'reports'/f'run_{run_id}';path.mkdir(parents=True,exist_ok=True);f=path/'weekly_brief.md';f.write_text(text)
 con.execute('INSERT INTO reports(run_id,report_type,markdown_path,model,status,cost_usd,created_at) VALUES(?,?,?,?,?,?,?)',(run_id,'weekly_brief',str(f),env['OPENROUTER_MODEL'],'completed',cost,utc_now()));con.commit()
 return str(f),cost,usage
