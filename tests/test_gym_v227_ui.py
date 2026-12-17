"""V227 Gym UI/steps regressions; no live database or browser required."""
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]

@unittest.skipUnless(shutil.which('node'),'Node is required')
class GymV227UITests(unittest.TestCase):
    def run_js(self, code):
        script=r"""
const vm=require('node:vm'),fs=require('node:fs'),assert=require('node:assert/strict');
const ctx=vm.createContext({assert,console,document:{addEventListener(){}},S:{profile:{},gym_sets:[]},hoyLocal:()=> '2026-12-17',getGym:()=>({}),getGymPrefs:()=>({}),exerciseMode:id=>id,hunterInternalIcon:id=>'<svg></svg>',esc:x=>String(x??''),MEASURES:[],EXERCISE_DB:{}});
vm.runInContext(fs.readFileSync(process.argv[1],'utf8'),ctx);
const app=fs.readFileSync(process.argv[2],'utf8');
vm.runInContext(app.slice(app.indexOf('function gymInputRow('),app.indexOf('function targetLabel(')),ctx);
vm.runInContext(process.argv[3],ctx);
"""
        r=subprocess.run([shutil.which('node'),'-e',script,str(ROOT/'static/gym_v225.js'),str(ROOT/'static/app.js'),code],capture_output=True,text=True,timeout=15)
        self.assertEqual(r.returncode,0,r.stderr)

    def test_walking_fallback_and_manual_precedence(self):
        self.run_js(r"""
const assertSteps=(row,value,est)=>{const old=JSON.stringify(row),r=g227stepInfo(row);assert.equal(r.value,value);assert.equal(r.estimated,est);assert.equal(JSON.stringify(row),old);};
assertSteps({walking:20},2000,true);
assertSteps({steps:4321,walking:20},4321,false);
assertSteps({steps:0,walking:20},0,false);
assertSteps({steps:null,walking:0},null,false);
assertSteps({activity:20},null,false);
assertSteps({walking:'',steps:''},null,false);
assertSteps({walking:-10},null,false);
assertSteps({walking:1441},null,false);
assert.match(g227stepLabel({walking:20}),/2000 walking steps \(estimate\)/);
""")

    def test_aggregate_excludes_unknown_and_counts_estimates(self):
        self.run_js(r"""
for(const [date,data] of [['2026-12-15',{walking:20}],['2026-12-16',{walking:20,steps:4000}],['2026-12-17',{activity:30}]])S.profile['gym225_recovery_'+date]=JSON.stringify({date,...data});
const old=JSON.stringify(S.profile),w=g225window('2026-12-15','2026-12-17');
assert.equal(w.steps,3000);assert.equal(w.stepsN,2);assert.equal(w.stepsEstimatedN,1);assert.equal(w.stepsEnteredN,1);
assert.match(g227windowStepsLabel(w),/1 estimated/);
assert.equal(JSON.stringify(S.profile),old);
""")

    def test_set_modes_preserve_optional_rir_and_work_default(self):
        self.run_js(r"""
for(const mode of ['weight_reps','bodyweight','reps','duration','duration_weight']){
 const h=gymInputRow(mode,0,0,10);
 assert.match(h,/class="set-fields"/);
 assert.match(h,/<option value="work" selected>Work<\/option>/);
 assert.match(h,/<option value="warmup">Warm-up<\/option>/);
 assert.match(h,/data-log=/);
 assert.match(h,/class="set-r"/);
 assert.equal(h.includes('class="set-rir"'),!mode.startsWith('duration'));
 if(!mode.startsWith('duration'))assert.match(h,/<option value="">—<\/option>/);
 assert.equal(h.includes('data-start-ex-timer'),mode.startsWith('duration'));
 assert.equal(h.includes('class="set-w'),!['reps','duration'].includes(mode));
}
assert.match(gymInputRow('weight_reps',3,20,12,true),/Extra/);
""")

    def test_goals_back_preserves_selected_date_without_saving(self):
        self.run_js(r"""
let opened=null,closed=0,captured='',controls={};
g225modal=(title,html)=>{captured=html;return {close:()=>closed++,body:{querySelector:q=>controls[q]??=( {})}}};
gym225OpenNutrition=date=>opened=date;
gym225NutritionGoals('2026-12-15');
assert.match(captured,/Back to nutrition/);assert.match(captured,/g225-action-pair/);
controls['[data-back]'].onclick();assert.equal(opened,'2026-12-15');assert.equal(closed,1);
assert.equal(Object.keys(S.profile).length,0);
""")

    def test_recovery_live_preview_and_manual_value(self):
        self.run_js(r"""
let controls={},captured='';
g225modal=(title,html)=>{captured=html;return {close(){},body:{querySelector:q=>controls[q]??=({value:'',addEventListener(type,fn){this[type]=fn;}})}}};
gym225OpenRecovery('2026-12-17');
assert.match(captured,/Walking \(min\)/);assert.match(captured,/Steps \(if known\)/);
controls['[name=walking]'].value='20';controls['[name=walking]'].input();
assert.match(controls['[data-step-preview]'].textContent,/2000 walking steps/);
controls['[name=steps]'].value='3900';controls['[name=steps]'].input();
assert.match(controls['[data-step-preview]'].textContent,/Entered steps take priority/);
assert.equal(Object.keys(S.profile).length,0);
""")

    def test_responsive_styles_scoped(self):
        css=(ROOT/'static/style.css').read_text()
        self.assertIn('.hunter-ex .set-live .set-fields { grid-column:1/3; grid-row:2; }',css)
        self.assertIn('.gym225-body .g225-date-tools',css)
        self.assertIn('.gym225-body .g225-action-pair',css)
        self.assertIn('.gym225-body .g225-steps-hint',css)

if __name__=='__main__': unittest.main()
