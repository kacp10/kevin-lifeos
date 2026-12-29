"""Vacation dates, real routine progress, streak neutrality, and weekend Gym."""
import ast
import datetime
import json
import logging
import re
import shutil
import sqlite3
import subprocess
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

class VacationBackendTests(unittest.TestCase):
    def setUp(self):
        self.con = sqlite3.connect(':memory:')
        self.con.row_factory = sqlite3.Row
        self.con.executescript("""
            CREATE TABLE study_profile(key TEXT PRIMARY KEY,value TEXT);
            CREATE TABLE week_shifts(weekday INTEGER PRIMARY KEY,shift TEXT);
            CREATE TABLE habit_marks(habit_id INTEGER,day TEXT,PRIMARY KEY(habit_id,day));
            CREATE TABLE routine_done(day TEXT,activity TEXT,note TEXT,PRIMARY KEY(day,activity));
            CREATE TABLE routine_extra(id INTEGER PRIMARY KEY,effective_from TEXT);
            CREATE TABLE habit_recoveries(
                id INTEGER PRIMARY KEY,habit_id INTEGER,original_day TEXT,activity TEXT,title TEXT,
                status TEXT,added_to_day TEXT,recovered_day TEXT,created_at TEXT,updated_at TEXT,
                UNIQUE(habit_id,original_day,activity));
            INSERT INTO week_shifts VALUES(0,'8-17'),(5,'descanso');
            INSERT INTO habit_marks VALUES(1,'2026-12-26'),(1,'2026-12-28');
            INSERT INTO routine_done VALUES('2026-12-28','leer','');
            INSERT INTO habit_recoveries VALUES
                (1,1,'2026-12-25','leer','Read','pending','','','',''),
                (2,1,'2026-12-28','gym','Gym','pending','','','',''),
                (3,1,'2026-12-24','ingles','English','scheduled','2026-12-28','','','');
        """)
        self.today='2026-12-28'
        self.request=types.SimpleNamespace(json={},get_json=lambda **kw:self.request.json)
        funcs={'todo_life_date','habit','routine','profile_set','recovery_sync',
               'recovery_schedule','recovery_complete','recovery_reopen','recovery_unrest_day'}
        nodes=[]
        for n in ast.parse((ROOT/'app.py').read_text()).body:
            if isinstance(n,ast.FunctionDef) and (n.name in funcs or n.name.startswith('life_vacation_')):
                n.decorator_list=[];nodes.append(n)
        self.ns=dict(db=lambda:self.con,request=self.request,jsonify=lambda **kw:kw,
            date=datetime.date,datetime=datetime.datetime,timedelta=datetime.timedelta,json=json,re=re,
            todo_life_today=lambda:self.today,logger=logging.getLogger(__name__),
            life_shift_ensure=lambda d,t:{},life_shift_profile=lambda d:{},
            life_shift_resolve=lambda p,day:'libre')
        exec(compile(ast.Module(body=nodes,type_ignores=[]),'app.py','exec'),self.ns)

    def tearDown(self): self.con.close()
    def call(self,name,body,*args):
        self.request.json=body
        return self.ns[name](*args)
    def state(self): return self.ns['life_vacation_state'](self.con)
    def toggle(self,on): return self.call('life_vacation_set',{'active':on})
    def protected(self,day): return self.ns['life_vacation_contains'](self.state(),day)
    def rows(self,sql): return [tuple(r) for r in self.con.execute(sql)]
    def status(self,i): return self.con.execute('SELECT status FROM habit_recoveries WHERE id=?',(i,)).fetchone()[0]

    def test_immediate_override_archive_and_idempotence(self):
        marks=self.rows('SELECT * FROM habit_marks')
        shifts=self.rows('SELECT * FROM week_shifts')
        self.assertFalse(self.protected(self.today))
        for _ in range(2): self.assertEqual(self.toggle(True)['vacation']['since'],self.today)
        self.assertTrue(self.protected(self.today))
        self.assertFalse(self.protected('2026-12-27'))
        self.assertEqual(self.status(2),'vacation_exempt')
        self.assertEqual(self.status(1),'pending')
        self.assertEqual(self.status(3),'scheduled')
        self.today='2027-01-04' # no app visits required on intervening days
        self.assertTrue(self.protected('2027-01-01'))
        for _ in range(2): self.toggle(False)
        self.assertEqual(self.state(),{'active':False,'since':None,'periods':[{'start':'2026-12-28','end':'2027-01-04'}]})
        self.assertTrue(self.protected(self.today))
        self.assertFalse(self.protected('2027-01-05'))
        self.assertEqual(self.rows('SELECT * FROM habit_marks'),marks)
        self.assertEqual(self.rows('SELECT * FROM week_shifts'),shifts)
        self.assertEqual(self.rows('SELECT * FROM routine_done'),[('2026-12-28','leer','')])
        # Same-day reactivation merges contiguous intervals; a real gap stays a gap.
        self.toggle(True);self.toggle(False)
        self.today='2027-01-07';self.toggle(True);self.toggle(False)
        self.assertFalse(self.protected('2027-01-05'))
        self.assertEqual(len(self.state()['periods']),2)

    def test_optional_routine_and_recovery_preserve_real_data(self):
        self.toggle(True)
        self.assertEqual(self.call('habit',{'habit_id':1,'day':self.today})[1],409)
        self.assertEqual(self.call('habit',{'habit_id':2,'day':self.today})[1],409)
        for act in ('gym','ingles','estudio'):
            self.assertTrue(self.call('routine',{'day':self.today,'activity':act})['ok'])
        self.assertEqual(self.rows('SELECT COUNT(*) FROM routine_done'),[(4,)])
        self.assertEqual(self.rows('SELECT COUNT(*) FROM habit_marks'),[(2,)])
        self.assertEqual(self.call('recovery_schedule',{'day':self.today},2)[1],409)
        self.assertTrue(self.call('recovery_schedule',{'day':self.today},1)['ok'])
        self.assertTrue(self.call('recovery_complete',{'day':self.today,'confirm_complete':True},1)['ok'])
        self.assertEqual(self.status(1),'recovered')
        self.assertIn((1,'2026-12-25'),self.rows('SELECT * FROM habit_marks'))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM habit_marks WHERE day='2026-12-28'"),[(1,)])
        self.toggle(False)
        self.assertEqual(self.call('habit',{'habit_id':2,'day':self.today})[1],409)
        self.today='2026-12-29'
        self.assertTrue(self.call('habit',{'habit_id':2,'day':self.today})['marked'])
        self.assertTrue(self.call('recovery_unrest_day',{'day':'2026-12-28'})['ok'])
        self.assertTrue(self.protected('2026-12-28'))

    def test_stale_recovery_sync_cannot_create_debt_and_profile_guard(self):
        self.toggle(True);self.today='2026-12-31';self.toggle(False)
        expected=[{'habit_id':2,'original_day':day,'activity':'estudio','title':'Study'}
                  for day in ('2026-12-23','2026-12-28','2026-12-29','2026-12-31')]
        r=self.call('recovery_sync',{'expected':expected})
        self.assertTrue(r['ok'])
        self.assertEqual(r['inserted'],1)
        self.assertEqual(self.rows("SELECT original_day FROM habit_recoveries WHERE activity='estudio'"),[('2026-12-23',)])
        self.assertEqual(self.call('profile_set',{'key':'life_vacation_v227','value':'{}'})[1],400)
        self.assertEqual(self.call('life_vacation_set',{'active':'false'})[1],400)
        self.assertTrue(self.protected('2026-12-30'))

@unittest.skipUnless(shutil.which('node'),'Node required')
class VacationFrontendTests(unittest.TestCase):
    def run_node(self,code):
        script=r"""
const fs=require('fs'),vm=require('vm'),assert=require('assert/strict');
const src=fs.readFileSync(process.argv[1],'utf8');
let current='2026-12-28';class FixedDate extends Date{constructor(...args){super(...(args.length?args:[current+'T12:00:00Z']));}}
const S={profile:{life_shift_seed:JSON.stringify({start:'2026-12-20',defaults:{0:'8-17',5:'libre',6:'descanso'}})},shifts:{},marks:['1|2026-12-24','1|2026-12-25','1|2026-12-26','1|2026-12-28'],habits:[{id:1,name:'Read'}],rdone:['2026-12-28|leer'],habit_recoveries:[],routine_extra:[],gym_sets:[]};
const calls=[];
const ctx=vm.createContext({S,assert,console,Date:FixedDate,localISO:d=>d.toISOString().slice(0,10),hoyLocal:()=>current,
  moveDay:d=>current=d,SHIFTS:{libre:{},descanso:{},'8-17':{}},DIAS:['Monday','Tuesday','Wednesday','Thursday','Friday','Saturday','Sunday'],
  document:{addEventListener(){},querySelectorAll:()=>[{dataset:{ex:'bench',plannedSets:'2'}}]},
  hunterInternalIcon:()=>'',esc:String, HUNTER_ACTIVITY_ICONS:{},immersionDay:()=>null,englishWeeklyRoute:d=>'Route '+d,englishDailyName:x=>x,
  actividadesDelDia:()=>({rest:false,acts:[{key:'leer',title:'Read',t:'18:00'},{key:'work',title:'Work',t:'8:00'}]}),
  applyLifeActivityOverride:a=>a,effTime:(_k,_iso,t)=>t,horaOrden:()=>0, todoLifeVisible:(x,iso)=>x.day===iso,
  fmtFecha:x=>x,recoveryDayLabel:x=>x,habitosDeActividad:act=>act==='leer'?['Read']:[],getLifeActivityOverrides:()=>({}),ACT_TO_HABIT:{leer:['Read']},
  api:async(...args)=>calls.push(args),calls,EXERCISE_DB:{},MEASURES:[],getGymPrefs:()=>({}),getGym:()=>({}),
});
function part(a,b){vm.runInContext(src.slice(src.indexOf(a),src.indexOf(b,src.indexOf(a))),ctx);}
part('function lifeRestDates()','let habitViewMonth');
part('let lifeVacationBusy=false;','function renderLife() {');
part('function monthlyHakiSnapshot(','function renderHabitos(');
part('function recoveryRows()','async function syncRecoveryMissions(');
part('const LIFE_CHORES_START=','function renderRoutineDay()');
part('async function sincronizarHabito(','// Rediferir cuotas');
vm.runInContext(fs.readFileSync(process.argv[2],'utf8'),ctx);
Promise.resolve(vm.runInContext(process.argv[3],ctx)).catch(e=>{console.error(e);process.exit(1)});
"""
        r=subprocess.run(['node','-e',script,str(ROOT/'static/app.js'),str(ROOT/'static/gym_v225.js'),code],
                         capture_output=True,text=True,timeout=20)
        self.assertEqual(r.returncode,0,r.stderr)

    def test_streak_plan_and_sync(self):
        self.run_node(r"""
(async()=>{
const state=(active,since,periods=[])=>S.profile={...S.profile,life_vacation_v227:JSON.stringify({active,since,periods})};
const marks=new Set(S.marks);
assert.equal(rachaHabito(1,marks),4);
state(true,'2026-12-28');
assert.equal(lifeShiftForDate('2026-12-28'),'8-17');
assert.equal(rachaHabito(1,marks),3);
assert.equal(isLifeRestDate('2026-12-28'),true);
assert.equal(maxHistoricalHabitStreak(S.habits[0],marks),3);
assert.equal(monthlyHakiSnapshot('2026-12').done,3);
S.habit_recoveries=[{id:1,habit_id:1,status:'scheduled',activity:'leer',original_day:'2026-12-23',added_to_day:'2026-12-28'},{id:2,habit_id:1,status:'pending',activity:'leer',original_day:'2026-12-28'}];
const plan=lifeRoutinePlan('2026-12-28',0);
assert.deepEqual(plan.lista.filter(x=>!x.recoveryId).map(x=>x.key),['leer','gym','ingles','estudio']);
assert.ok(plan.lista.filter(x=>!x.recoveryId).every(x=>x.optional));
assert.ok(plan.lista.some(x=>x.recoveryId===1));
assert.ok(!plan.lista.some(x=>x.recoveryId===2||x.key==='work'));
assert.equal(recoveryPending().length,1);
await sincronizarHabito('leer','2026-12-28',true);
await sincronizarHabito('leer','2026-12-28',false);
assert.equal(calls.length,0);
moveDay('2027-01-02');
assert.ok(expectedRecoveryMissions(30).every(x=>x.original_day<'2026-12-28'));
assert.equal(rachaHabito(1,marks),3);
assert.equal(monthlyHakiSnapshot('2027-01').denominator,0);
state(false,null,[{start:'2026-12-28',end:'2027-01-02'}]);
assert.ok(lifeRoutinePlan('2027-01-02',5).lista.some(x=>x.key==='work'));
assert.equal(rachaHabito(1,marks),3);
moveDay('2027-01-04');
marks.add('1|2027-01-04');
assert.equal(rachaHabito(1,marks),4);
assert.equal(isLifeRestDate('2027-01-04'),false);
// No fixed 400-day scanning limit can destroy a streak during a long trip.
state(true,'2026-12-28');moveDay('2028-03-01');
assert.equal(rachaHabito(1,new Set(S.marks)),3);
})()
""")

    def test_switch_renders_and_saves_explicit_state(self):
        self.run_node(r"""
(async()=>{
const elements={},button={},box={querySelector:()=>button};
elements.routineDay={before:x=>elements[x.id]=x};
elements.dayPick={options:[{value:'2026-12-28|0'},{value:'2026-12-29|1'}],value:'2026-12-29|1'};
document.getElementById=id=>elements[id];document.createElement=()=>box;
globalThis._routineBusy=false;globalThis.recoverySyncedFor='today';globalThis.recoverySyncFailedFor='';
globalThis.renderRoutineDay=()=>{};globalThis.renderHabitos=()=>{};globalThis.renderRecoverySummary=()=>{};globalThis.renderGym=()=>{};globalThis.toast=()=>{};globalThis.load=async()=>{};
let saved=[];
globalThis.api=async(path,opts)=>{
 assert.equal(path,'/api/life/vacation');
 saved.push(opts.body.active);
 return {vacation:opts.body.active?{active:true,since:'2026-12-28',periods:[]}:
 {active:false,since:null,periods:[{start:'2026-12-28',end:'2026-12-28'}]}};
};
renderLifeVacation();
assert.match(box.innerHTML,/role="switch"/);assert.match(box.innerHTML,/aria-checked="false"/);
await button.onclick();
assert.match(box.innerHTML,/aria-checked="true"/);assert.equal(elements.dayPick.value,'2026-12-28|0');
assert.equal(lifeVacationMode('2026-12-28'),true);
await button.onclick();
assert.match(box.innerHTML,/aria-checked="false"/);assert.match(box.innerHTML,/Today is protected/);
assert.deepEqual(saved,[true,false]);
assert.equal(lifeVacationProtected('2026-12-28'),true);
assert.equal(lifeVacationMode('2026-12-28'),false);
globalThis.api=async()=>{throw Error('offline')};await button.onclick();
assert.match(box.innerHTML,/aria-checked="false"/);
assert.equal(lifeVacationProtected('2026-12-28'),true);
})()
""")

    def test_gym_weekend_permission_and_cycle(self):
        self.run_node(r"""
const sat='2027-01-02', sun='2027-01-03', monday='2027-01-04';
const p={routineMode:'classic',cycle225:{mode:'classic',slot:3}};
assert.equal(gym225CycleSlot(sat,p),6);
assert.equal(gym227MakeupLogAllowed(sat,'today',p),false);
S.profile.life_vacation_v227=JSON.stringify({active:true,since:'2026-12-28',periods:[]});
assert.equal(gym225CycleSlot(sat,p),3);
assert.equal(gym227MakeupLogAllowed(sat,'today',p),true);
assert.equal(gym227MakeupLogAllowed(sat,'2',p),false);
assert.equal(gym225CycleSlot(sun,p),3);
moveDay(sat);
S.gym_sets=[{date:sat,exercise:'bench',set_type:'work',reps:8},{date:sat,exercise:'bench',set_type:'work',reps:8}];
gym225RecordCycle(p);
assert.equal(p.cycle225.date,sat);
assert.equal(gym225CycleSlot(sun,p),4);
S.profile.life_vacation_v227=JSON.stringify({active:false,since:null,periods:[{start:'2026-12-28',end:sat}]});
assert.equal(gym225CycleSlot(sun,p),0);
assert.equal(gym225CycleSlot(monday,p),4);
assert.equal(gym227MakeupLogAllowed(sun,'today',p),false);
""")

if __name__=='__main__':unittest.main()
