"""Gym V227: rotation epoch, actual routine budgets, review data and UI.
No network and no production data. Uses the real exercise catalog and routines.
"""
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

@unittest.skipUnless(shutil.which("node"), "Node required")
class GymRotationTimeTests(unittest.TestCase):
    def run_node(self, code):
        script = r"""
const vm=require('node:vm'),fs=require('node:fs'),assert=require('node:assert/strict');
const app=fs.readFileSync(process.argv[1],'utf8'),gym=fs.readFileSync(process.argv[2],'utf8');
const db=app.slice(app.indexOf('const EXERCISE_DB ='),app.indexOf('let GYM_PLAN_SEL ='));
const block=app.slice(app.indexOf('function gymDateDiffDays('),app.indexOf('// V227: local line-art measurement'));
const prefs=app.slice(app.indexOf('function getGymPrefs()'),app.indexOf('let GYM_CELEBRATED_DATE'));
const ctx=vm.createContext({assert,console,document:{addEventListener(){}},S:{profile:{},gym_sets:[]},hoyLocal:()=> '2026-12-29',esc:String,api:async()=>({})});
vm.runInContext(db+';function exerciseMode(id){return EXERCISE_DB[id]?.mode||"weight_reps"};'+prefs+';'+block,ctx);
vm.runInContext(gym,ctx);(async()=>await vm.runInContext('(async()=>{'+process.argv[3]+'})()',ctx))().catch(e=>{console.error(e);process.exitCode=1});
"""
        proc = subprocess.run(["node", "-e", script, str(ROOT/"static/app.js"),
                               str(ROOT/"static/gym_v225.js"), code],
                              capture_output=True, text=True, timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_all_actual_plans_fit_and_shorter_have_meaningful_reductions(self):
        self.run_node(r"""
for(const routine of [PPL5_WORKOUT_PLAN,CLASSIC_WORKOUT_PLAN]){
 for(const [slot,plan] of Object.entries(routine)){
  if(plan.rest)continue;
  const m=g227smartMaster(+slot,plan,{}),old=JSON.stringify(m);
  const full=g227smartBuild(m,'original',{},hoyLocal(),{},[]);
  const results=['30','45','60'].map(mode=>g227smartBuild(m,mode,{},hoyLocal(),{},[]));
  for(const [i,s] of results.entries()){
   assert.ok(s.seconds<= [1800,2700,3600][i]);
   assert.ok(s.items.some(x=>x.essential));
   assert.ok(s.items.every(x=>x.count>=1&&x.count<=m.find(y=>y.orig===x.orig).count));
   assert.ok(s.items.filter(x=>!x.essential).every(x=>x.count>=2||m.find(y=>y.orig===x.orig).count===1));
  }
  const counts=results.map(s=>s.items.reduce((a,x)=>a+x.count,0));
  assert.ok(counts[0]<counts[1]&&counts[1]<=counts[2]);
  if(full.seconds<=3600)assert.deepEqual(results[2].items,full.items);
  assert.equal(JSON.stringify(m),old);
 }
}
""")

    def test_rotation_independent_from_review_stable_and_returns_to_base(self):
        self.run_node(r"""
const master=[{id:'leg_curl',orig:'leg_curl',count:3,group:'hamstrings',seconds:45,reps:'10',rest:75,essential:false}];
const history=['2026-10-01','2026-10-08','2026-10-15'].map(date=>({date,exercise:'leg_curl',weight:10,reps:10,set_type:'work'})).concat({date:'2026-10-15',exercise:'seated_curl',weight:10,reps:10,set_type:'work'});
const cfg={rotation:true,rotationStart:'2026-10-01'},prefs={blockStart:'2026-10-01',smartSlot:3};
const build=(date,c=cfg,p=prefs,g=false)=>g227smartBuild(master,'original',c,date,p,history,g);
assert.equal(build('2026-11-04').items[0].id,'leg_curl'); // day 34
const a=build('2026-11-05');assert.equal(a.items[0].id,'seated_curl');assert.equal(a.nextRotation,'2026-12-10');
// Even if time mode omitted this slot, the saved rotation choice is retained.
S.profile.gym225_plan_2026=JSON.stringify({date:'2026-11-05',smart:{...a,slot:3,items:[]}});
history.push({date:'2026-11-05',exercise:'seated_curl',weight:10,reps:10,set_type:'work'});
assert.equal(build('2026-11-20',cfg,{...prefs,blockStart:'2026-11-19'}).items[0].id,'seated_curl');
assert.equal(build('2026-12-10').items[0].id,'leg_curl');
assert.equal(build('2026-12-10',cfg,prefs,true).items[0].id,'seated_curl'); // pause new rotation
assert.equal(build('2026-12-10',{...cfg,favorites:['leg_curl']}).items[0].id,'leg_curl');
assert.equal(build('2026-12-10',{...cfg,rotation:false}).items[0].id,'leg_curl');
""")

    def test_review_preserves_legacy_rotation_epoch(self):
        self.run_node(r"""
S.profile.gym_prefs=JSON.stringify({blockStart:'2026-10-01'});
S.profile.gym225_smart_config=JSON.stringify({rotation:true,favorites:[]});
const p=getGymPrefs();p.blockStart='2026-12-29';await saveGymPrefs(p);
assert.equal(getGymPrefs().smartRotationStart,'2026-10-01');
assert.equal(getGymPrefs().blockStart,'2026-12-29');
assert.equal(g227smartAnchor(g227smartConfig(),getGymPrefs()),'2026-10-01');
""")

    def test_pause_does_not_freeze_new_rotation_until_next_interval(self):
        self.run_node(r"""
const master=[{id:'leg_curl',orig:'leg_curl',count:3,group:'hamstrings',seconds:45,reps:'10',rest:75,essential:false}];
const h=['2026-10-01','2026-10-08','2026-10-15'].map(date=>({date,exercise:'leg_curl',weight:10,reps:10,set_type:'work'})).concat({date:'2026-10-15',exercise:'seated_curl',weight:10,reps:10,set_type:'work'});
const cfg={rotation:true,rotationStart:'2026-10-01'},prefs={blockStart:'2026-10-01',smartSlot:3};
const paused=g227smartBuild(master,'original',cfg,'2026-11-06',prefs,h,true);
assert.equal(paused.items[0].id,'leg_curl');assert.ok(paused.rotationPaused);
S.profile.gym225_plan_paused=JSON.stringify({date:'2026-11-06',smart:{...paused,slot:3}});
h.push({date:'2026-11-06',exercise:'leg_curl',weight:10,reps:10,set_type:'work'});
const resumed=g227smartBuild(master,'original',cfg,'2026-11-07',prefs,h,false);
assert.equal(resumed.items[0].id,'seated_curl');
""")

    def test_block_excludes_old_warmups_future_and_unknown_is_not_stable(self):
        self.run_node(r"""
S.profile.gym_prefs=JSON.stringify({blockStart:'2026-12-01',routineMode:'ppl5'});
const add=(exercise,dates,rir,set_type='work',reps=10)=>dates.forEach(date=>S.gym_sets.push({exercise,date,weight:20,reps,rir,set_type}));
add('bench',['2026-11-15'],2);
add('bench',['2026-12-01','2026-12-08','2026-12-15'],null);
add('leg_curl',['2026-12-01','2026-12-08','2026-12-15'],2);
add('flyes',['2026-12-02'],2,'warmup');
add('db_press',['2026-12-30'],2);
add('leg_ext',['2026-12-02'],2,'work',55);
const a=gymBlockAnalysis();
assert.equal(a.sessions,3);assert.equal(a.stable.length,1);assert.equal(a.stable[0].id,'leg_curl');
assert.equal(a.insufficient.length,2);assert.equal(a.stalled.length,0);
assert.equal(suggestedBlockSwaps(a).length,0);
""")

    def test_rotation_same_interval_even_when_new_equivalent_appears(self):
        self.run_node(r"""
const master=[{id:'flyes',orig:'flyes',count:3,group:'chest',seconds:48,reps:'12',rest:60,essential:false}];
const h=['2026-10-01','2026-10-08','2026-10-15'].map(date=>({date,exercise:'flyes',weight:10,reps:10,set_type:'work'}))
 .concat({date:'2026-10-15',exercise:'cable_cross',weight:10,reps:10,set_type:'work'});
const cfg={rotation:true,rotationStart:'2026-10-01'},prefs={blockStart:'2026-10-01',smartSlot:1};
const a=g227smartBuild(master,'original',cfg,'2026-11-06',prefs,h);
assert.equal(a.items[0].id,'cable_cross');
S.profile.gym225_plan_first=JSON.stringify({date:'2026-11-06',smart:{...a,slot:1}});
h.push({date:'2026-11-06',exercise:'cable_cross',weight:10,reps:10,set_type:'work'},{date:'2026-11-10',exercise:'pec_deck',weight:10,reps:10,set_type:'work'});
assert.equal(g227smartBuild(master,'original',cfg,'2026-11-15',prefs,h).items[0].id,'cable_cross');
""")

    def test_review_actions_selection_guard_and_one_explicit_write(self):
        self.run_node(r"""
const keep={dataset:{blockAction:'keep'}},apply={dataset:{blockAction:'refresh'}},deload={dataset:{blockAction:'deload'}},hint={},closeX={},check={checked:false,dataset:{wd:'1',orig:'flyes',to:'pec_deck'}};
const back={classList:{add(){},remove(){}},remove(){},querySelector(sel){return {'.doc-x':closeX,'[data-block-action="refresh"]':apply,'[data-block-action="deload"]':deload,'.block-selection-hint':hint}[sel]},querySelectorAll(sel){if(sel==='[data-block-action]')return [keep,apply,deload];if(sel==='[data-block-swap]')return [check];if(sel==='[data-block-swap]:checked')return check.checked?[check]:[];return []}};
document.createElement=()=>back;document.body={appendChild(){}};
globalThis.requestAnimationFrame=f=>f();globalThis.setTimeout=()=>{};globalThis.hunterInternalIcon=()=>'';globalThis.toast=()=>{};globalThis.renderWorkout=()=>{};
gymBlockAnalysis=()=>({state:{weeks:1,length:6,start:hoyLocal()},sessions:0,since:hoyLocal(),today:hoyLocal(),improving:[],stable:[],stalled:[],insufficient:[]});
suggestedBlockSwaps=()=>[{wd:1,orig:'flyes',from:'flyes',to:'pec_deck'}];
let writes=0;api=async()=>{writes++;return {}};
openGymBlockReview();assert.ok(apply.disabled);
await apply.onclick();assert.equal(writes,0);
check.checked=true;check.onchange();assert.ok(!apply.disabled);
check.checked=false;check.onchange();assert.ok(apply.disabled);
check.checked=true;check.onchange();await apply.onclick();
assert.equal(writes,1);assert.equal(getGymPrefs().swaps['1_flyes'],'pec_deck');
""")

    def test_review_ui_has_disabled_selection_and_contrast_rules(self):
        js=(ROOT/"static/app.js").read_text()
        css=(ROOT/"static/style.css").read_text()
        block=js[js.index("function openGymBlockReview()"):js.index("// V227: local line-art measurement")]
        self.assertIn('data-block-action="refresh" disabled',block)
        self.assertIn("if(action==='refresh'&&!chosen.length)return",block)
        self.assertIn("data-block-swap data-wd=",block)
        self.assertIn("block-explanation",block)
        self.assertIn('.gym-block-card .block-actions>[data-block-action="refresh"]:not(:disabled)',css)
        self.assertIn(".gym-block-card .block-actions>button:disabled",css)

if __name__ == "__main__":
    unittest.main()
