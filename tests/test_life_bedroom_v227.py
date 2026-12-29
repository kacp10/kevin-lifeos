"""Exercise the real Life planner with simulated saved activities."""
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

@unittest.skipUnless(shutil.which('node'), 'Node required')
class BedroomPlannerTests(unittest.TestCase):
    def test_bedroom_single_occurrence_and_weekend_carry(self):
        js = r"""
const fs=require('fs'),vm=require('vm'),assert=require('assert/strict');
const src=fs.readFileSync(process.argv[1],'utf8');
const S={routine_extra:[],rdone:[],profile:{}};
const c=vm.createContext({S,console,assert,HUNTER_ACTIVITY_ICONS:{},isLifeRestDate:()=>false,lifeShiftForDate:()=>'libre',
  actividadesDelDia:()=>({rest:false,acts:[],msg:''}), recoveryPending:()=>[],
  applyLifeActivityOverride:a=>a, effTime:(_k,_iso,t)=>t, horaOrden:()=>0,
  todoLifeVisible:(x,iso)=>x.day===iso, esc:String});
vm.runInContext(src.slice(src.indexOf('function lifeVacationState()'),src.indexOf('// Work week uses Colombia time')),c);
vm.runInContext(src.slice(src.indexOf('const LIFE_CHORES_START='),src.indexOf('function renderRoutineDay()')),c);
vm.runInContext(`
const sat='2026-12-19',sun='2026-12-20',mon='2026-12-21',next='2026-12-26';
const plan=(iso)=>lifeRoutinePlan(iso,(new Date(iso+'T12:00:00Z').getUTCDay()+6)%7).lista;
const bedroom=(iso)=>plan(iso).filter(a=>/clean (?:my |the )?(?:bedroom|room)/i.test(a.title));
const row=(id,extra={})=>({id,title:'Clean Bedroom',descr:'General Clean',time:'10:00',weekday:5,day:'',habit:'',scheduled:0,effective_from:'2026-12-01',...extra});
const one=(iso,key)=>{const a=bedroom(iso);assert.equal(a.length,1,iso);if(key)assert.equal(a[0].key,key);return a[0];};
S.routine_extra=[row(21),row(22)];
assert.equal(one(sat,'extra_21').d,'General Clean');assert.equal(one(sun,'extra_21').t,'10:00');assert.equal(bedroom(mon).length,0);
S.rdone=[sat+'|extra_22'];one(sat,'extra_22');assert.equal(bedroom(sun).length,0);one(next,'extra_21');
S.rdone=[sat+'|cleanbedroom'];one(sat,'cleanbedroom');assert.equal(bedroom(sun).length,0);
S.rdone=[]; S.routine_extra=[row(21,{title:'🧹 Clean Bedroom'})];one(sat,'extra_21');one(sun,'extra_21');
S.routine_extra=[row(21,{habit:'Cleaning'})];one(sat,'extra_21');one(sun,'extra_21');
S.routine_extra=[row(21,{effective_from:next})];one(sat,'cleanbedroom');one(next,'extra_21');
S.routine_extra=[row(21),row(23,{day:sat,todo_id:7}),row(24,{title:'Room reset',weekday:5})];
assert.equal(bedroom(sat).length,2,'explicit independent to-do must remain');
assert(plan(sat).some(a=>a.key==='extra_24'));
S.routine_extra=[row(21),row(22)];assert.equal(bedroom('2026-12-12').length,2,'pre-hotfix history unchanged');
S.routine_extra=[];one(sat,'cleanbedroom');one(sun,'cleanbedroom');
S.rdone=[sat+'|cleanbedroom'];assert.equal(bedroom(sun).length,0);one(next,'cleanbedroom');
S.rdone=[]; S.profile.life_periodic_chores_v226=JSON.stringify({cleanbedroom:[{from:sat,mode:'interval',anchor:sat,days:9}]});
one(mon,'cleanbedroom'); S.rdone=[mon+'|cleanbedroom'];assert.equal(bedroom('2026-12-22').length,0);one('2026-12-28','cleanbedroom');
`,c);
"""
        result = subprocess.run(['node','-e',js,str(ROOT/'static/app.js')],capture_output=True,text=True,timeout=15)
        self.assertEqual(result.returncode,0,result.stderr)

if __name__=='__main__': unittest.main()
