"""Weekend make-up permission, sequence, and Life checks; offline tests."""
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]

@unittest.skipUnless(shutil.which('node'),'Node required')
class GymMakeupTests(unittest.TestCase):
    def run_node(self,code):
        script=r"""
const vm=require('node:vm'),fs=require('node:fs'),assert=require('node:assert/strict');
const src=fs.readFileSync(process.argv[1],'utf8');
const ctx=vm.createContext({assert,console,document:{addEventListener(){},querySelectorAll:()=>[{dataset:{ex:'bench',plannedSets:'2'}}]},S:{profile:{},gym_sets:[],habit_recoveries:[]},hoyLocal:()=> '2026-12-19',esc:x=>String(x??''),hunterInternalIcon:()=>'',getGym:()=>({}),getGymPrefs:()=>({}),EXERCISE_DB:{},isLifeRestDate:d=>d==='2026-12-17'});
vm.runInContext(src,ctx);Promise.resolve(vm.runInContext(process.argv[2],ctx)).catch(e=>{console.error(e);process.exit(1)});
"""
        r=subprocess.run(['node','-e',script,str(ROOT/'static/gym_v225.js'),code],capture_output=True,text=True,timeout=20)
        self.assertEqual(r.returncode,0,r.stderr)

    def test_eligibility_and_permission(self):
        self.run_node(r"""
const sat='2026-12-19',sun='2026-12-20',fri='2026-12-18';
const row=(id,original_day,status='pending',activity='gym',added_to_day='')=>({id,original_day,status,activity,added_to_day});
S.habit_recoveries=[row(1,fri),row(2,'2026-12-14'),row(3,'2026-12-17'),row(4,'2026-12-13'),row(5,'2026-12-15','recovered'),row(6,'2026-12-16','pending','ingles'),row(7,'2026-12-21')];
const p={routineMode:'classic',cycle225:{mode:'classic',slot:5}};
assert.deepEqual(Array.from(gym227MakeupCandidates(sat,p),x=>x.id),[2,1]);
assert.equal(gym225CycleSlot(sat,p),6);assert.equal(gym225CycleSlot(sun,p),0);
assert.equal(gym227MakeupLogAllowed(sat,'today',p),false);
p.makeup227={[sat]:{missionId:1,original:fri,mode:'classic',slot:5}};
assert.equal(gym225CycleSlot(sat,p),6,'pending but not scheduled cannot unlock');
S.habit_recoveries[0]=row(1,fri,'scheduled','gym',sat);
assert.equal(gym225CycleSlot(sat,p),5);
assert.equal(gym227MakeupLogAllowed(sat,'today',p),true);
assert.equal(gym227MakeupLogAllowed(sat,null,p),true);
assert.equal(gym227MakeupLogAllowed(sat,'1',p),false);
assert.equal(gym227MakeupLogAllowed(sat,'5',p),false,'preview is not logging');
assert.equal(gym225CycleSlot(sun,p),0,'permission expires at midnight');
S.habit_recoveries[0].status='recovered';
assert.equal(gym225CycleSlot(sat,p),6);
assert.equal(gym227MakeupLogAllowed(sat,'today',p),false);
""")

    def test_finish_advance_and_life_no_double_check(self):
        self.run_node(r"""
const sat='2026-12-19',sun='2026-12-20',mon='2026-12-21',fri='2026-12-18';
let today=sat;hoyLocal=()=>today;
const mission={id:1,original_day:fri,activity:'gym',status:'scheduled',added_to_day:sat};
const other={id:2,original_day:'2026-12-14',activity:'gym',status:'pending'};
S.habit_recoveries=[mission,other];
const p={routineMode:'classic',cycle225:{mode:'classic',slot:5},makeup227:{[sat]:{missionId:1,original:fri,mode:'classic',slot:5}}};
getGymPrefs=()=>p;
const work=date=>({date,exercise:'bench',reps:10,weight:20,set_type:'work'});
S.gym_sets=[work(sat),{...work(sat),set_type:'warmup'}];
gym225RecordCycle(p);assert.equal(p.makeup227[sat].required,undefined);
assert.match(gym227MakeupLifeError(mission,sat,p),/Complete/);
assert.match(gym227MakeupLifeError(other,sat,p),/different/);
assert.equal(gym227MakeupLifeError({...other,activity:'ingles'},sat,p),'');
S.gym_sets.push(work(sat));gym225RecordCycle(p);
assert.equal(p.cycle225.date,sat);assert.equal(p.cycle225.slot,5);
assert.equal(gym227MakeupLifeError(mission,sat,p),'');
assert.equal(gym225CycleSlot(mon,p),1);
assert.deepEqual(Array.from(gym227MakeupCandidates(sun,p),x=>x.id),[2],'session cannot train same mission twice');
mission.status='recovered';
today=sun;other.status='scheduled';other.added_to_day=sun;
p.makeup227[sun]={missionId:2,original:other.original_day,mode:'classic',slot:1};
assert.equal(gym225CycleSlot(sun,p),1);
S.gym_sets.push(work(sun),work(sun));gym225RecordCycle(p);
assert.equal(p.cycle225.date,sun);assert.equal(gym225CycleSlot(mon,p),2);
p.cycle225Disabled=true;assert.equal(gym225CycleSlot(mon,p),1,'fixed schedule unchanged');
const old=JSON.stringify(p.cycle225);gym225RecordCycle(p);assert.equal(JSON.stringify(p.cycle225),old);
""")

    def test_modal_schedules_real_mission_and_persists_only_today(self):
        self.run_node(r"""
(async()=>{
const sat='2026-12-19',fri='2026-12-18';const row={id:7,original_day:fri,status:'pending',activity:'gym',added_to_day:''};
S.habit_recoveries=[row];let p={routineMode:'classic',cycle225:{mode:'classic',slot:4}},calls=[],closed=false,rendered=false;
getGymPrefs=()=>JSON.parse(JSON.stringify(p));globalThis.saveGymPrefs=async q=>{p=q;};
globalThis.GYM_PLAN_SEL='rest'; globalThis.activeWorkoutPlan=()=>Object.fromEntries([1,2,3,4,5].map(i=>[i,{title:'Slot '+i}]));
globalThis.api=async (url,opts)=>{calls.push([url,opts.body.day]);return {recovery:{...row,status:'scheduled',added_to_day:sat}}};
globalThis.renderWorkout=()=>{rendered=true;};globalThis.toast=()=>{};
const fields={'[name=mode]':{value:'cycle'},'[name=slot]':{value:'5'},'[name=makeup]':{value:'7'},'[data-save]':{}};
let html='';g225modal=(t,h)=>{html=h;return {body:{querySelector:q=>fields[q]},close(){closed=true;}};};
gym225OpenCycle();assert.match(html,/Make-up workout/);assert.match(html,/2026-12-18/);
await fields['[data-save]'].onclick({currentTarget:fields['[data-save]']});
assert.equal(calls[0][0],'/api/recovery/7/schedule');assert.equal(calls[0][1],sat);
assert.equal(p.cycle225.slot,4,'starting workout does not advance sequence');
assert.equal(p.makeup227[sat].slot,5);assert.equal(gym225CycleSlot(sat,p),5);
assert.equal(GYM_PLAN_SEL,'today');assert.ok(closed&&rendered);
})()
""")

    def test_actual_ui_guards_linked_to_existing_handlers(self):
        app=(ROOT/'static/app.js').read_text(encoding='utf-8')
        self.assertIn('gym227MakeupLogAllowed(hoyLocal(),GYM_PLAN_SEL)',app)
        self.assertIn('gym227MakeupLifeError(recovery,day)',app)
        self.assertIn("date:logDate,exercise:log.dataset.log",app)
        self.assertIn("data-g225-cycle>",app)
        # Existing Life completion still calls the original recovery endpoint.
        self.assertIn('api(`/api/recovery/${recovery.id}/complete`',app)

if __name__=='__main__':unittest.main()
