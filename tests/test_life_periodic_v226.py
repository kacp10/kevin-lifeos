"""Isolated Node tests of the exact Life periodic reminder functions in app.js."""
import pathlib
import shutil
import subprocess
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]

@unittest.skipUnless(shutil.which('node'), 'Node required')
class PeriodicLifeTests(unittest.TestCase):
    def run_js(self, body):
        src = (ROOT / 'static/app.js').read_text(encoding='utf-8')
        code = src[src.index('const LIFE_CHORES_START='):src.index('function lifeRoutinePlan(')]
        init = "const assert=require('node:assert/strict'); let S={profile:{},rdone:[],routine_extra:[]}; const HUNTER_ACTIVITY_ICONS={}; function hoyLocal(){return '2026-12-15';} function weekdayFromISO(d){return (new Date(d+'T00:00:00Z').getUTCDay()+6)%7;}"
        result = subprocess.run(['node', '-e', init+'\n'+code+'\n'+body], capture_output=True, text=True)
        self.assertEqual(result.returncode,0,result.stderr)

    def test_haircut_carry_until_done(self):
        self.run_js("const has=d=>lifePeriodicChores(d).some(x=>x.key==='haircut'); assert(has('2026-12-15'));assert(has('2026-12-16')); S.rdone=['2026-12-16|haircut']; assert(has('2026-12-16'));assert(!has('2026-12-17'));assert(has('2026-12-30')); S.rdone=[];assert(has('2026-12-17'));")

    def test_laundry_and_overlapping_due(self):
        self.run_js("const rule=LIFE_CHORE_DEFAULTS.laundry; const due=lifeChoreDue(rule,'2026-12-18'); const next=lifeChoreISO(lifeChoreDay(due)+9); assert(lifeChoreVisible(rule,next,[]));assert.equal(lifePeriodicChores(next).filter(x=>x.key==='laundry').length,1);assert(!lifeChoreVisible(rule,lifeChoreISO(lifeChoreDay(next)+1),[next]));")

    def test_bedroom_weekend(self):
        self.run_js("const has=d=>lifePeriodicChores(d).some(x=>x.key==='cleanbedroom'); assert(!has('2026-12-18'));assert(has('2026-12-19'));assert(has('2026-12-20'));assert(!has('2026-12-21'));assert(has('2026-12-26'));S.rdone=['2026-12-19|cleanbedroom'];assert(!has('2026-12-20'));assert(has('2026-12-26'));S.rdone=['2026-12-20|cleanbedroom'];assert(has('2026-12-20'));assert(has('2026-12-26'));")

    def test_edit_frequency_and_history(self):
        self.run_js("S.profile.life_periodic_chores_v226=JSON.stringify({haircut:[{from:'2026-12-17',anchor:'2026-12-18',mode:'interval',days:7}]}); const has=d=>lifePeriodicChores(d).some(x=>x.key==='haircut');assert(has('2026-12-16'));assert(!has('2026-12-17'));assert(has('2026-12-18'));S.rdone=['2026-12-18|haircut'];assert(!has('2026-12-24'));assert(has('2026-12-25'));assert.equal(lifeChoreRule('haircut','2026-12-16').mode,'semimonth');")

    def test_reuse_existing_bedroom(self):
        self.run_js("S.routine_extra=[{id:19,title:'Clean Room',weekday:5,time:'11:00',habit:''}];const a=lifePeriodicChores('2026-12-19').filter(x=>x.periodicKey==='cleanbedroom');assert.equal(a.length,1);assert.equal(a[0].key,'extra_19');assert.equal(a[0].t,'11:00');S.rdone=['2026-12-19|extra_19'];assert(!lifePeriodicChores('2026-12-20').some(x=>x.periodicKey==='cleanbedroom'));")

    def test_legacy_and_february(self):
        self.run_js("const rule=LIFE_CHORE_DEFAULTS.haircut;assert.equal(lifeChoreDue(rule,'2027-02-28'),'2027-02-28');assert.equal(lifeChoreDue(rule,'2028-02-29'),'2028-02-29');assert(!lifeChoreVisible(rule,'2026-11-16',[],true));assert(lifeChoreVisible(rule,'2026-11-15',[],true));assert(!lifePeriodicChores('2026-11-28').some(x=>x.key==='cleanbedroom'));")

    def test_frequency_save(self):
        self.run_js("let sent; const hunterInternalIcon=()=>'';const toast=()=>{};const load=async()=>{};const modal=async()=>['interval','7','2026-12-15'];const api=async(p,o)=>{sent=o.body;};(async()=>{await editLifeChoreFrequency('haircut');assert.equal(sent.key,'life_periodic_chores_v226');const saved=JSON.parse(sent.value);assert.equal(saved.haircut[0].days,7);assert.equal(saved.haircut[0].anchor,'2026-12-15');})().catch(e=>{console.error(e);process.exitCode=1;});")

if __name__ == '__main__': unittest.main()
