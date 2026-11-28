import sys,json
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from ws_analyst.config import DB_PATH,DATA_DIR,load_environment
from ws_analyst.db import connect,init_db
from ws_analyst.analysis import analyze,brief
con=connect(DB_PATH);init_db(con);env=load_environment();run_id=int(sys.argv[1]) if len(sys.argv)>1 else con.execute('select max(id) from runs').fetchone()[0]
a=analyze(con,run_id);p,c,u=brief(con,run_id,a,env,DATA_DIR)
print(json.dumps({'run_id':run_id,'brief':p,'cost':c,'usage':u,'analysis_counts':{'accepted':a['accepted'],'confirmed_gaps':len(a['gaps_confirmed']),'possible_gaps':len(a['gaps_possible']),'needs_checking':len(a['needs_checking'])}},indent=2))
