#!/usr/bin/env python3
"""Full weekly pipeline with stop-on-failure and optional WhatsApp notice.

Notification is opt-in. Use --notify --notify-target <E.164> only after approval.
"""
from __future__ import annotations
import argparse,json,os,subprocess,sys,time
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
PYBIN=ROOT/'.venv/bin/python'
LOGROOT=ROOT/'data/pipeline_runs'

def run_step(name,cmd,cwd,logdir):
 p=subprocess.run(cmd,cwd=cwd,text=True,capture_output=True)
 (logdir/f'{name}.stdout.log').write_text(p.stdout)
 (logdir/f'{name}.stderr.log').write_text(p.stderr)
 return {'name':name,'cmd':cmd,'returncode':p.returncode,'stdout':p.stdout,'stderr':p.stderr}

def notify(target,message):
 cmd=['openclaw','message','send','--channel','whatsapp','--target',target,'--message',message,'--json']
 return subprocess.run(cmd,text=True,capture_output=True,timeout=60)

def main():
 ap=argparse.ArgumentParser()
 ap.add_argument('--notify',action='store_true',help='Send WhatsApp success/failure notice; disabled by default')
 ap.add_argument('--notify-target',default=os.environ.get('WS_NOTIFY_WHATSAPP_TARGET',''))
 ap.add_argument('--fresh-search',action='store_true',default=True,help='Use fresh Tavily search results (default true)')
 args=ap.parse_args()
 if args.notify and not args.notify_target:
  raise SystemExit('--notify requires --notify-target or WS_NOTIFY_WHATSAPP_TARGET')
 stamp=time.strftime('%Y%m%dT%H%M%S');logdir=LOGROOT/stamp;logdir.mkdir(parents=True,exist_ok=True)
 steps=[
  ('collect',[str(PYBIN),'scripts/run_milestone2.py','--retailers','officemax','--skip-discovery']),
  ('extract_enrich',[str(PYBIN),'scripts/run_milestone3.py','--retailer','officemax','--skip-ws-fetch']),
 ]
 search_cmd=[str(PYBIN),'scripts/run_search_matching.py']
 if args.fresh_search:search_cmd.append('--no-cache')
 steps.append(('search_match',search_cmd))
 results=[];failed=None;brief_path=None;analysis_run=None
 for name,cmd in steps:
  r=run_step(name,cmd,ROOT,logdir);results.append({k:v for k,v in r.items() if k not in ('stdout','stderr')})
  if r['returncode']!=0:
   failed={'step':name,'returncode':r['returncode']};break
  if name=='search_match':
   try:analysis_run=json.loads(r['stdout'])['run_id']
   except Exception as e:failed={'step':'parse_search_output','returncode':1,'error':str(e)};break
 if not failed and analysis_run:
  r=run_step('analyse_brief',[str(PYBIN),'scripts/run_analysis_report.py',str(analysis_run)],ROOT,logdir)
  results.append({k:v for k,v in r.items() if k not in ('stdout','stderr')})
  if r['returncode']!=0:failed={'step':'analyse_brief','returncode':r['returncode']}
  else:
   try:brief_path=json.loads(r['stdout'])['brief']
   except Exception:brief_path=None
 status='failed' if failed else 'completed'
 summary={'status':status,'failed':failed,'results':results,'analysis_run_id':analysis_run,'brief':brief_path,'logdir':str(logdir),'notification':'disabled'}
 (logdir/'summary.json').write_text(json.dumps(summary,indent=2))
 if args.notify:
  if failed:msg=f"WS weekly pipeline FAILED at {failed['step']} (rc {failed.get('returncode')}). Logs: {logdir}"
  else:msg=f"WS weekly brief ready. Run {analysis_run}. Brief: {brief_path}. Logs: {logdir}"
  n=notify(args.notify_target,msg);summary['notification']={'returncode':n.returncode,'stdout':n.stdout[:1000],'stderr':n.stderr[:1000]}
  (logdir/'summary.json').write_text(json.dumps(summary,indent=2))
 print(json.dumps(summary,indent=2))
 return 1 if failed else 0
if __name__=='__main__':raise SystemExit(main())
