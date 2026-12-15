"""V226 Gym: data-quality checks, nutrition, plans, and additive schema.
No real database, USDA key, Flask server, or internet access is required.
Run: python -m unittest discover -s tests -p 'test_gym_v*.py' -v
"""
import ast
import json
import math
import os
import shutil
import sqlite3
import subprocess
import types
import unittest
import urllib.parse
import urllib.request
from pathlib import Path
from unittest.mock import patch
from test_gym_v225 import backend_functions

ROOT = Path(__file__).resolve().parents[1]


def food_functions():
    tree = ast.parse((ROOT / 'app.py').read_text(encoding='utf-8'))
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in {'gym_food_search_rows', 'gym_food_search'}]
    for n in nodes:
        n.decorator_list = []
    ns = dict(math=math, os=os, json=json, urllib=types.SimpleNamespace(parse=urllib.parse, request=urllib.request),
              request=types.SimpleNamespace(args={'q': 'hamburger'}), jsonify=lambda **x: x)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), 'app.py', 'exec'), ns)
    return ns


def food(protein=13, kcal=250, p_unit='G', e_unit='KCAL'):
    return {'fdcId': 123, 'description': 'Hamburger reference', 'foodNutrients': [
        {'nutrientNumber': '203', 'unitName': p_unit, 'value': protein},
        {'nutrientNumber': '208', 'unitName': e_unit, 'value': kcal},
    ]}


class GymV226BackendTests(unittest.TestCase):
    def test_partial_schema_and_warmup(self):
        con = sqlite3.connect(':memory:'); con.row_factory = sqlite3.Row
        try:
            con.executescript("CREATE TABLE gym_sets(id INTEGER PRIMARY KEY,date TEXT,exercise TEXT,weight REAL,reps INTEGER,created TEXT,rir INTEGER); INSERT INTO gym_sets VALUES(1,'2026-07-01','leg_ext',12,55,'legacy',NULL);")
            ns = backend_functions(con)
            old = tuple(con.execute('SELECT * FROM gym_sets').fetchone())
            ns['ensure_gym_rir_schema'](con); ns['ensure_gym_rir_schema'](con)
            self.assertEqual(tuple(con.execute('SELECT * FROM gym_sets WHERE id=1').fetchone()), old + (None,))
            ns['request'].json = {'date':'2026-12-14','exercise':'leg_ext','weight':20,'reps':12,'set_type':'warmup','rir':4}
            result = ns['gym_set_add'](); self.assertTrue(result['ok'])
            self.assertEqual(tuple(con.execute('SELECT set_type,rir FROM gym_sets WHERE id=?',(result['id'],)).fetchone()), ('warmup',4))
            ns['request'].json['set_type']='invalid'; self.assertEqual(ns['gym_set_add']()[1],400)
            self.assertEqual(con.execute('SELECT COUNT(*) FROM gym_sets').fetchone()[0],2)
        finally:
            con.close()

    def test_food_api_normalization_and_bad_units(self):
        fn=food_functions()['gym_food_search_rows']
        items=fn({'foods':[food(),food(100,23),food(10,150,e_unit='KJ'),food(10,150,p_unit='MG'),None,{'foodNutrients':None}]})
        self.assertEqual(len(items),1)
        self.assertEqual((items[0]['protein'],items[0]['kcal'],items[0]['portion']), (13,250,100))
        self.assertEqual(items[0]['fdcId'],123)
        self.assertEqual(fn({'foods':None}),[])

    def test_food_api_missing_key(self):
        ns=food_functions()
        with patch.dict(os.environ,{'USDA_FDC_API_KEY':''}):
            self.assertEqual(ns['gym_food_search']()[1],503)

    def test_food_api_mocked_request(self):
        ns=food_functions()
        calls=[]
        class Reply:
            def __enter__(self):return self
            def __exit__(self,*a):pass
            def read(self,n):return json.dumps({'foods':[food()]}).encode()
        def mock(req,timeout):
            calls.append((req.full_url,json.loads(req.data),timeout));return Reply()
        with patch.dict(os.environ,{'USDA_FDC_API_KEY':'test-key'}), patch('urllib.request.urlopen',mock):
            result=ns['gym_food_search']()
        self.assertEqual(result['foods'][0]['protein'],13)
        self.assertIn('api.nal.usda.gov/fdc/v1/foods/search',calls[0][0])
        self.assertEqual(calls[0][1]['query'],'hamburger')
        self.assertNotIn('test-key',json.dumps(result))


@unittest.skipUnless(shutil.which('node'), 'Node is required')
class GymV226FrontendTests(unittest.TestCase):
    def check(self, code):
        script=r'''
const vm=require('node:vm'),fs=require('node:fs'),assert=require('node:assert/strict');
const ctx=vm.createContext({assert,console,document:{addEventListener(){}},S:{profile:{},gym_sets:[]},hoyLocal:()=> '2026-12-14',getGym:()=>({}),getGymPrefs:()=>({}),weekKeyOf:d=>{const t=new Date(d+'T12:00:00Z');t.setUTCDate(t.getUTCDate()-(t.getUTCDay()+6)%7);return t.toISOString().slice(0,10)},exerciseMode:id=>id==='plank'?'duration':id==='pullups'?'bodyweight':'weight_reps',EXERCISE_DB:{bench:{grp:'chest',n:'Bench'},leg_ext:{grp:'quads',n:'Leg Extension'},pullups:{grp:'back',n:'Pull-up'},plank:{grp:'abs',n:'Plank'},curl:{grp:'biceps',n:'Curl'}},activeWorkoutPlan:()=>({1:{list:[['bench',3],['leg_ext',3]]}}),effectiveExId:(w,id)=>id,MEASURES:[{key:'weight',unit:'kg',label:'Weight'},{key:'waist',unit:'cm',label:'Waist'}]});
vm.runInContext(fs.readFileSync(process.argv[1],'utf8'),ctx);vm.runInContext(process.argv[2],ctx);
'''
        result=subprocess.run([shutil.which('node'),'-e',script,str(ROOT/'static/gym_v225.js'),code],capture_output=True,text=True,timeout=20)
        self.assertEqual(result.returncode,0,result.stderr)

    def test_historical_food_corrections_keep_raw_data(self):
        self.check(r'''
const raw={meals:{Breakfast:{items:[{name:'Pollo sudado',protein:100,kcal:23,grams:100},{name:'Huevo revuelto',protein:100,kcal:100,grams:50},{name:'Carne de cerdo frita',protein:100,kcal:100,grams:150}]}}};
const saved=JSON.stringify(raw),t=g225nutritionTotal(raw);assert.equal(JSON.stringify(raw),saved);assert.equal(t.corrected,3);assert.equal(t.review,false);assert.ok(Math.abs(t.protein-(27.3+5+44.04))<1e-9);assert.equal(t.kcal,545.5);assert.equal(t.complete,false);
const legitimate={name:'Pollo sudado',protein:25,kcal:170};assert.equal(g226food(legitimate).protein,25);
const unknown={name:'unknown',protein:100,kcal:23,grams:100};assert.equal(g225nutritionTotal({meals:{Lunch:{items:[unknown]}}}).invalid,1);
''')

    def test_complete_and_partial_days(self):
        self.check(r'''
const meal={complete:true,items:[{name:'Egg',grams:100,protein:12.6,kcal:155}]};const day={meals:{Breakfast:meal,Lunch:meal,Dinner:meal}};
assert.equal(g225nutritionTotal(day).complete,true);assert.equal(g225nutritionTotal({meals:{Breakfast:meal}}).complete,false);assert.equal(g225nutritionTotal({meals:{Breakfast:{...meal,items:[{...meal.items[0],grams:null}]},Lunch:meal,Dinner:meal}}).complete,false);
const high={meals:{Breakfast:{complete:true,items:[{name:'Egg',grams:3000,protein:12.6,kcal:155}]},Lunch:meal,Dinner:meal}};assert.equal(g225nutritionTotal(high).review,true);assert.equal(g225nutritionTotal(high).complete,false);
''')

    def test_catalog_groups_and_idempotent_expansion(self):
        self.check(r'''
S.profile.gym225_foods=JSON.stringify([{id:'custom1',name:'Manzana',protein:0.3,kcal:52,portion:100},{id:'custom2',name:'Pollo sudado',protein:100,kcal:23,portion:100}]);
const rows=g225catalog();assert.equal(rows.filter(x=>g226name(x.name)==='manzana').length,1);assert.equal(rows.find(x=>x.id==='custom2').protein,27.3);assert.equal(g226category(rows.find(x=>x.id==='custom1')),'Fruit');assert.ok(rows.some(x=>g226category(x)==='Vegetables'));assert.ok(rows.some(x=>g226category(x)==='Breakfast'));assert.equal(g225catalog().length,rows.length);
''')

    def test_comparability_and_recovery_not_pr(self):
        self.check(r'''
const make=(id,date,reps,weight,rir)=>({id,exercise:'bench',date,reps,weight,rir,set_type:'work'});let s=[make(1,'2026-11-01',10,50,2),make(2,'2026-11-08',8,50,2),make(3,'2026-11-15',9,50,2)];let sessions=g225exerciseSessions('bench',s);assert.equal(g226performance('bench',sessions),'recovering performance');assert.equal(g225compareSessions(sessions[0],sessions[1],'weight_reps'),-.2);assert.equal(g225compareSessions(sessions[0],{rows:[{...s[1],rir:5}]},'weight_reps'),null);assert.equal(g225compareSessions(sessions[0],{rows:[{...s[1],rir:null}]},'weight_reps'),null);assert.equal(g225compareSessions(sessions[0],{rows:[s[1],s[1]]},'weight_reps'),null);
s.push(make(4,'2026-11-22',11,50,2));assert.equal(g226performance('bench',g225exerciseSessions('bench',s)),'new comparable best');
''')

    def test_flagged_pr_warmups_and_zero_groups(self):
        self.check(r'''
const bad={id:1,exercise:'leg_ext',date:'2026-12-14',reps:55,weight:12};const good={id:2,exercise:'leg_ext',date:'2026-12-14',reps:15,weight:55,rir:2,set_type:'work'};const warm={id:3,exercise:'leg_ext',date:'2026-12-14',reps:12,weight:10,rir:0,set_type:'warmup'};
S.gym_sets=[bad,good,warm];assert.equal(g225exerciseSessions('leg_ext')[0].reps,15);const groups=g225muscles('2026-12-01','2026-12-14');const q=groups.find(x=>x.group==='quads');assert.equal(q.sets,1);assert.equal(q.effective,1);assert.equal(q.warmups,1);assert.equal(q.review,1);assert.equal(groups.find(x=>x.group==='biceps').sets,0);assert.equal(S.gym_sets.length,3);S.profile.gym225_set_confirm_1=JSON.stringify({signature:JSON.stringify([bad.exercise,bad.date,bad.weight,bad.reps])});assert.equal(g225exerciseSessions('leg_ext')[0].reps,55);
''')

    def test_measurement_time_and_confirmation(self):
        self.check(r'''
const a={date:'2026-12-01',value:75},b={date:'2026-12-02',value:80},far={date:'2026-12-14',value:78};assert.deepEqual(Array.from(g225measureSignals([a,b],'weight').flags),['2026-12-02']);assert.equal(g225measureSignals([a,far],'weight').flags.length,0);S.profile.gym225_measure_confirm_weight_2026_12_02='{}';S.profile['gym225_measure_confirm_weight_'+b.date]=JSON.stringify({pair:[JSON.stringify([a,b])]});assert.equal(g225measureSignals([a,b],'weight').flags.length,0);assert.equal(g225measureSignals([a,{...b,value:81}],'weight').flags.length,1);
''')

    def test_plan_compliance_does_not_invent_history(self):
        self.check(r'''
S.gym_sets=[{id:1,exercise:'bench',date:'2026-12-14',weight:40,reps:10,set_type:'work'},{id:2,exercise:'bench',date:'2026-12-14',weight:10,reps:10,set_type:'warmup'}];assert.equal(g226compliance('2026-12-01','2026-12-14').plans,0);S.profile['gym225_plan_2026-12-14']=JSON.stringify({date:'2026-12-14',items:[{id:'bench',count:3,group:'chest'},{id:'leg_ext',count:2,group:'quads'}]});const p=g226compliance('2026-12-01','2026-12-14');assert.equal(p.plans,1);assert.equal(p.ex.bench.actual,1);assert.equal(p.ex.bench.planned,3);assert.equal(p.groups.quads.actual,0);assert.equal(p.groups.quads.planned,2);
''')


if __name__=='__main__': unittest.main()
