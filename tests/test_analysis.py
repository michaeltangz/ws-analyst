import sys,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from ws_analyst.analysis import seasonal
from datetime import date
class AnalysisTests(unittest.TestCase):
 def test_seasonal_flags(self):
  self.assertIn('black_friday_christmas',seasonal(date(2026,11,28)))
  self.assertIn('back_to_school',seasonal(date(2026,1,20)))
  self.assertEqual(seasonal(date(2026,3,1)),[])
if __name__=='__main__':unittest.main()
