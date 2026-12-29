"""V227: ranked food search, catalog reuse and Life launcher cleanup (offline)."""
import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch
from test_gym_v226 import food_functions, food

ROOT = Path(__file__).resolve().parents[1]

class FoodRankingTests(unittest.TestCase):
    def test_fried_chicken_ranks_exact_and_simple_preparations_first(self):
        descriptions = [
            'Rice, fried, with chicken', 'Chicken, meatless, breaded, fried',
            'Chicken, meatless, breaded, fried', 'Chicken, fried, with potatoes, vegetable, frozen meal',
            'Chicken fillet sandwich, fried, on white bun', 'Chicken wing, fried, coated, from raw',
            'Chicken, fried', 'Fried chicken', 'Chicken breast, cooked, fried',
            'Chicken, roasted', 'Chicken thigh, fried'
        ]
        rows = [dict(food(20+i/10, 250), fdcId=i+1, description=name) for i,name in enumerate(descriptions)]
        ranked = food_functions()['gym_food_search_rows']({'foods':rows}, 'fried chicken')
        self.assertEqual(ranked[0]['name'], 'Fried chicken')
        self.assertEqual(len(ranked),len(rows)-2)
        self.assertEqual([f['name'] for f in ranked if f['closeMatch']], [
            'Fried chicken','Chicken breast, cooked, fried','Chicken thigh, fried','Chicken wing, fried, coated, from raw'])
        first = ranked[0]
        original = next(r for r in rows if r['fdcId']==first['fdcId'])
        self.assertEqual((first['protein'], first['kcal']), (original['foodNutrients'][0]['value'],250))
        self.assertEqual(first['portion'],100)
        self.assertIn(str(first['fdcId']),first['source'])

    def test_real_report_generic_before_offal_and_unrelated(self):
        # Descriptions from the user's real search; nutrition values are fixture values.
        descriptions = [
            'Chicken wing, fried, coated, from raw',
            'Chicken, broilers or fryers, giblets, cooked, fried',
            'Chicken, liver, all classes, cooked, pan-fried',
            'Chicken, broilers or fryers, meat only, cooked, fried',
            'Chicken, broilers or fryers, breast, meat only, cooked, fried',
            'Chicken, broilers or fryers, thigh, meat only, cooked, fried',
            'Chicken, NS as to part, fried, coated, skin / coating eaten',
            'Chicken, NS as to part, fried, coated, skin / coating not eaten',
            'Chicken, broilers or fryers, skin only, cooked, fried, flour',
            'POPEYES, Fried Chicken, Mild, Breast, meat and skin with breading',
            'Chicken, meatless, breaded, fried',
            'Fried broccoli','Dove, fried','Calamari, fried',
            'Chicken, broilers or fryers, drumstick, meat only, cooked, fried',
        ]
        raw=[dict(food(15+i/10,250),fdcId=i+1,description=name) for i,name in enumerate(descriptions)]
        ranked=food_functions()['gym_food_search_rows']({'foods':raw},'fried chicken')
        self.assertEqual(ranked[0]['fdcId'],7)
        self.assertEqual(ranked[0]['displayName'],'Fried chicken (skin/coating eaten)')
        self.assertEqual(ranked[0]['usdaDescription'],descriptions[6])
        self.assertEqual(ranked[0]['protein'],15.6)
        self.assertEqual(ranked[0]['matchGroup'],'generic')
        for idx in (2,3,9,10,11):
            self.assertFalse(next(x for x in ranked if x['fdcId']==idx)['closeMatch'],descriptions[idx-1])
        for idx in (12,13,14):
            self.assertNotIn(idx,[x['fdcId'] for x in ranked])
        self.assertEqual(next(x for x in ranked if x['fdcId']==5)['displayName'],'Fried chicken breast (meat only)')
        self.assertEqual(next(x for x in ranked if x['fdcId']==8)['displayName'],'Fried chicken (skin/coating not eaten)')
        # A deliberate request for liver remains valid.
        liver=food_functions()['gym_food_search_rows']({'foods':raw},'fried chicken liver')
        self.assertTrue(next(x for x in liver if x['fdcId']==3)['closeMatch'])

    def test_requested_composite_is_not_penalized(self):
        rows = [dict(food(), fdcId=i+1, description=n) for i,n in enumerate(
            ['Chicken, fried','Rice, fried, with chicken','Chicken sandwich','Fried rice, with chicken'])]
        ranked = food_functions()['gym_food_search_rows']({'foods':rows},'fried rice with chicken')
        self.assertEqual(ranked[0]['name'],'Fried rice, with chicken')
        self.assertTrue(ranked[0]['closeMatch'])
        self.assertFalse(next(f for f in ranked if f['name']=='Chicken, fried')['closeMatch'])

    def test_api_fetches_more_candidates_and_keeps_key_private(self):
        ns = food_functions()
        ns['request'].args = {'q':'fried chicken'}
        calls=[]
        class Reply:
            def __enter__(self): return self
            def __exit__(self,*args): pass
            def read(self,n):
                return json.dumps({'foods':[dict(food(),description='Rice, fried, with chicken'),
                    dict(food(),fdcId=456,description='Chicken, fried')]}).encode()
        def mock(req, timeout):
            calls.append(json.loads(req.data)); return Reply()
        with patch.dict(os.environ,{'USDA_FDC_API_KEY':'not-a-real-key'}), patch('urllib.request.urlopen',mock):
            r=ns['gym_food_search']()
        self.assertEqual(calls[0]['pageSize'],50)
        self.assertEqual(r['foods'][0]['name'],'Chicken, fried')
        self.assertNotIn('not-a-real-key',json.dumps(r))

@unittest.skipUnless(shutil.which('node'),'Node required')
class FoodAndLifeUITests(unittest.TestCase):
    def run_node(self, script, name):
        result=subprocess.run(['node','-e',script,str(ROOT/'static'/name)], text=True,capture_output=True,timeout=15)
        self.assertEqual(result.returncode,0,result.stderr)

    def test_aliases_catalog_reuse_and_remote_dedup(self):
        self.run_node(r"""
const vm=require('node:vm'),fs=require('node:fs'),assert=require('node:assert/strict');
const c=vm.createContext({assert,console,document:{addEventListener(){}},S:{profile:{},gym_sets:[]},hoyLocal:()=> '2026-12-19',esc:x=>String(x??''),hunterInternalIcon:()=>'',getGym:()=>({}),getGymPrefs:()=>({}),EXERCISE_DB:{}});
vm.runInContext(fs.readFileSync(process.argv[1],'utf8'),c);
vm.runInContext(`
for(const [a,b] of [['Pollo frito','fried chicken'],['Huevo revuelto','scrambled egg'],['Habichuela','green beans'],['Carne molida','ground beef'],['Pan integral','whole wheat bread'],['Papa frita','french fries'],['JAMÓN','ham'],['fried chicken','fried chicken']])assert.equal(g227searchQuery(a),b);
const saved=[{id:'existing',name:'Fried chicken',protein:21,kcal:220,portion:150,fdcId:10},{id:'a',name:'Chicken breast, grilled',protein:31,kcal:165,portion:100}];
const snapshot=JSON.stringify(saved);
assert.equal(g227localFoodSearch(saved,'Pollo frito')[0].id,'existing');
const remote=[{fdcId:10,name:'Chicken fried',protein:22,kcal:221},{fdcId:11,name:'Chicken, fried',protein:21,kcal:220},{fdcId:12,name:'Fried chicken thigh',protein:22,kcal:250,closeMatch:true},{fdcId:13,name:'Fried chicken thigh',protein:22,kcal:251}];
assert.equal(g227externalFoodSearch(remote,saved).length,1);
assert.equal(g227externalFoodSearch(remote,saved)[0].fdcId,12);
assert.equal(JSON.stringify(saved),snapshot);
`,c);
""",'gym_v225.js')

    def test_modal_shows_local_first_and_chooses_correct_result(self):
        self.run_node(r"""
const vm=require('node:vm'),fs=require('node:fs'),assert=require('node:assert/strict');
const c=vm.createContext({assert,console,document:{addEventListener(){}},S:{profile:{},gym_sets:[]},hoyLocal:()=> '2026-12-19',esc:x=>String(x??''),hunterInternalIcon:()=>'',getGym:()=>({}),getGymPrefs:()=>({}),EXERCISE_DB:{}});
vm.runInContext(fs.readFileSync(process.argv[1],'utf8'),c);
(async()=>await vm.runInContext(`(async()=>{
const fields={},catalog=[{id:'existing',name:'Fried chicken',protein:21,kcal:220,portion:150}];
let selected=null,imported=null,closed=0,endpoint='';
g225catalog=()=>catalog;
g225modal=()=>({back:{isConnected:true},body:{querySelector:q=>fields[q]??={value:'',innerHTML:''}},close(){closed++}});
g226EditFood=(_date,_parent,f,imp)=>{if(imp)imported=f;};
globalThis.api=async url=>{endpoint=url;return {foods:[{fdcId:1,name:'Rice, fried, with chicken',protein:10,kcal:180,closeMatch:false},{fdcId:2,name:'Chicken breast, fried',displayName:'Fried chicken breast',usdaDescription:'Chicken breast, fried',protein:25,kcal:220,closeMatch:true,matchGroup:'breast'}]}};
g226SearchFood('2026-12-19',{},item=>selected=item);
fields['[name=query]']={value:'pollo frito'};
await fields['[data-food-search]'].onsubmit({preventDefault(){}});
const out=fields['[data-results]'];
assert.match(endpoint,/fried%20chicken$/);
assert.ok(out.innerHTML.indexOf('Your catalog')<out.innerHTML.indexOf('Best matches'));
assert.ok(out.innerHTML.indexOf('Fried chicken breast')<out.innerHTML.indexOf('Rice, fried, with chicken'));
out.onclick({target:{closest:q=>q==='[data-result]'?{dataset:{result:'1'}}:null}});
assert.equal(imported.fdcId,2);assert.equal(imported.usdaDescription,'Chicken breast, fried');assert.equal(imported.displayName,'Fried chicken breast');
g226SearchFood('2026-12-19',{},item=>selected=item);
await fields['[data-food-search]'].onsubmit({preventDefault(){}});
out.onclick({target:{closest:q=>q==='[data-local]'?{dataset:{local:'0'}}:null}});
assert.equal(selected.id,'existing');
assert.equal(selected.portion,150);
globalThis.api=async()=>({foods:[
 ...Array.from({length:5},(_,i)=>({fdcId:10+i,name:'Generic reference '+i,displayName:'Generic preparation '+i,protein:20,kcal:240,closeMatch:true,matchGroup:'generic'})),
 ...['breast','thigh','drumstick','wing'].map((cut,i)=>({fdcId:30+i,name:'Chicken '+cut+', fried',displayName:'Fried chicken '+cut,protein:20,kcal:240,closeMatch:true,matchGroup:cut}))
]});
g226SearchFood('2026-12-19',{},item=>selected=item);
await fields['[data-food-search]'].onsubmit({preventDefault(){}});
const firstFive=out.innerHTML.split('<details')[0];
for(const cut of ['breast','thigh','drumstick','wing'])assert.ok(firstFive.includes('Fried chicken '+cut));
assert.ok(!firstFive.includes('Generic preparation 1'));
globalThis.api=async()=>{throw Error('offline')};
g226SearchFood('2026-12-19',{},item=>selected=item);
await fields['[data-food-search]'].onsubmit({preventDefault(){}});
assert.match(out.innerHTML,/Your catalog/);
assert.match(out.innerHTML,/USDA search unavailable/);
})()`,c))().catch(e=>{console.error(e);process.exit(1)});
""",'gym_v225.js')

    def test_life_no_weekly_trainer_and_only_home_launcher(self):
        self.run_node(r"""
const fs=require('fs'),vm=require('vm'),assert=require('assert/strict');
const src=fs.readFileSync(process.argv[1],'utf8'),buttons={};
let removed=false;
const home={after(b){buttons[b.id]=b;},parentElement:{classList:{add(){}}}};
const document={getElementById:id=>id==='openTodoBtn'?home:id==='lifeGiftPlannerBtn'?{remove(){removed=true;}}:buttons[id],querySelector:()=>({classList:{remove(){}}}),createElement:()=>({})};
const S={routine_extra:[],rdone:[],profile:{gym_data:JSON.stringify({start:'2026-12-11',trainerCheckins:[{date:'2026-12-11'}]})}};
const c=vm.createContext({S,console,assert,document,hunterInternalIcon:()=>'',HUNTER_ACTIVITY_ICONS:{},isLifeRestDate:()=>false,lifeShiftForDate:()=>'libre',actividadesDelDia:()=>({rest:false,acts:[],msg:''}),recoveryPending:()=>[],applyLifeActivityOverride:a=>a,effTime:(_k,_iso,t)=>t,horaOrden:()=>0,esc:String});
vm.runInContext(src.slice(src.indexOf('function lifeVacationState()'),src.indexOf('// Work week uses Colombia time')),c);
vm.runInContext(src.slice(src.indexOf('const LIFE_CHORES_START='),src.indexOf('function renderRoutineDay()')),c);
vm.runInContext(`
mountGiftButtons();mountGiftButtons();
assert.ok(document.getElementById('homeGiftPlannerBtn'));
const plan=lifeRoutinePlan('2026-12-18',4).lista;
assert.ok(!plan.some(a=>a.key==='gymtrainercheck'));
assert.ok(plan.some(a=>a.key==='gymmeasure'));
assert.equal(JSON.parse(S.profile.gym_data).trainerCheckins.length,1);
`,c);
assert.ok(removed);assert.deepEqual(Object.keys(buttons),['homeGiftPlannerBtn']);
assert.match(src,/lista\.push\(\.\.\.giftLifeRows\(iso\)\)/);
""",'app.js')

if __name__=='__main__':unittest.main()
