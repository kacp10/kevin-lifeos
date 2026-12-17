"""V227 catalog localization: no mutation of stored food or meal snapshots."""
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
@unittest.skipUnless(shutil.which('node'),'Node is required')
class NutritionEnglishTests(unittest.TestCase):
    def run_js(self, code):
        script=r"""
const vm=require('node:vm'),fs=require('node:fs'),assert=require('node:assert/strict');
const ctx=vm.createContext({assert,console,document:{addEventListener(){}},S:{profile:{},gym_sets:[]},hoyLocal:()=> '2026-12-17',esc:x=>String(x??''),hunterInternalIcon:()=>'',getGym:()=>({}),getGymPrefs:()=>({}),EXERCISE_DB:{}});
vm.runInContext(fs.readFileSync(process.argv[1],'utf8'),ctx);vm.runInContext(process.argv[2],ctx);
"""
        r=subprocess.run([shutil.which('node'),'-e',script,str(ROOT/'static/gym_v225.js'),code],capture_output=True,text=True,timeout=15)
        self.assertEqual(r.returncode,0,r.stderr)

    def test_default_labels_and_search(self):
        self.run_js(r"""
assert.equal(g227foodLabel('Arroz blanco cocido'),'Cooked white rice');
assert.equal(g227foodLabel('Huevo revuelto'),'Scrambled egg');
assert.equal(g227foodLabel('Sandwich jamón y queso'),'Ham and cheese sandwich');
assert.equal(g227foodLabel('Custom food'),'Custom food');
assert.equal(g226category({name:'Papaya',category:'Grains & starches'}),'Fruit');
assert.equal(g226category({name:'Cooked green beans'}),'Vegetables');
assert.ok(g227foodMatches({name:'Cooked white rice'},'arroz'));
assert.ok(g227foodMatches({name:'Arroz blanco cocido'},'rice'));
assert.ok(g227foodMatches({name:'Cooked green beans'},'habichuela'));
assert.ok(g227foodMatches({name:'Colombian flaky bread'},'pan hojaldrado'));
for(const x of [...G225_FOODS,...G226_EXTRA]) assert.ok(Object.hasOwn(G227_FOOD_LABELS,g226name(x.name)),x.name);
""")

    def test_replacement_and_deduplication_preserve_history(self):
        self.run_js(r"""
const raw=[{id:'w',name:'Pan integral',protein:13,kcal:247,portion:30},{id:'usw',name:'Bread, whole wheat',protein:12.3,kcal:254,portion:100},{id:'k',name:'Kidney beans, NFS',protein:8.06,kcal:177,portion:100},{id:'b',name:'Bread, white',protein:9.43,kcal:267,portion:100},{id:'other',name:'Kidney beans, red',protein:8,kcal:127,portion:100}];
S.profile.gym225_foods=JSON.stringify(raw);
const saved=S.profile.gym225_foods,rows=g225catalog(),whole=rows.filter(x=>g227foodKey(x.name)==='whole-wheat bread');
assert.equal(whole.length,1);assert.equal(whole[0].id,'usw');
assert.equal(rows.find(x=>x.id==='v227_green_beans').protein,1.89);assert.equal(rows.find(x=>x.id==='v227_green_beans').kcal,35);
const bread=rows.find(x=>x.id==='v227_flaky_bread');assert.equal(bread.referenceEstimate,true);assert.equal(bread.kcal,406);
assert.ok(rows.some(x=>x.id==='other'));assert.ok(!rows.some(x=>x.id==='k'||x.id==='b'));
assert.equal(S.profile.gym225_foods,saved);
const day={meals:{Lunch:{items:[{...raw[2],grams:100},{...raw[3],grams:100}]}}},old=JSON.stringify(day);
const total=g225nutritionTotal(day);assert.equal(total.kcal,444);assert.ok(Math.abs(total.protein-17.49)<1e-9);assert.equal(JSON.stringify(day),old);
assert.match(g227referenceLabel(day.meals.Lunch.items[0]),/previous reference/);
S.profile.gym225_foods=JSON.stringify(rows);const second=g225catalog();assert.equal(second.length,rows.length);
assert.equal(second.filter(x=>g227foodKey(x.name)==='whole-wheat bread').length,1);
""")

    def test_audit_keeps_spanish_and_english_corrections(self):
        self.run_js(r"""
const old={name:'Pollo sudado',protein:100,kcal:23,portion:100};
assert.equal(g226food(old).protein,27.3);
assert.equal(g226food({...old,name:'Stewed chicken'}).protein,27.3);
S.profile.gym225_food_audit=JSON.stringify({[g226signature(old)]:{protein:25,kcal:170,source:'User confirmed correction'}});
assert.equal(g226food({...old,name:'Stewed chicken'}).protein,25);
assert.equal(g226food(old).protein,25);
const logged=g227newFoodSnapshot(g226food(old));assert.equal(logged.name,'Stewed chicken');assert.equal(logged.protein,25);assert.equal(logged.grams,100);
assert.equal(old.name,'Pollo sudado');
""")

    def test_catalog_displays_english_without_changing_raw(self):
        self.run_js(r"""
let controls={},html='';g225modal=(title,body)=>{html=body;return {close(){},body:{querySelector:q=>controls[q]??=({value:'',innerHTML:''})}}};
gym225Catalog('2026-12-17');
assert.match(controls['[data-catalog]'].innerHTML,/Cooked white rice/);
assert.match(controls['[data-catalog]'].innerHTML,/Boiled egg/);
assert.doesNotMatch(controls['[data-catalog]'].innerHTML,/Arroz blanco cocido|Huevo cocido/);
controls['[name=search]'].value='arroz';controls['[name=search]'].oninput();
assert.match(controls['[data-catalog]'].innerHTML,/Cooked white rice/);
assert.equal(Object.keys(S.profile).length,0);
""")
if __name__=='__main__':unittest.main()
