"""V225 regression tests: exercise the actual backend functions on an isolated
SQLite database, plus the actual frontend analytics in Node. No production writes.
Run: python -m unittest discover -s tests -p test_gym_v225.py -v
"""
import ast
import datetime
import math
import re
import shutil
import sqlite3
import subprocess
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def backend_functions(connection):
    tree = ast.parse((ROOT / 'app.py').read_text(encoding='utf-8'))
    names = {'ensure_gym_rir_schema', 'parse_gym_rir', 'gym_set_add', 'gym_set_del'}
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    for n in nodes:
        n.decorator_list = []
    namespace = dict(db_layer=types.SimpleNamespace(IS_PG=False), re=re, math=math,
                     date=datetime.date, datetime=datetime.datetime,
                     db=lambda: connection, request=types.SimpleNamespace(json={}),
                     jsonify=lambda **data: data)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(ROOT/'app.py'), 'exec'), namespace)
    return namespace


class GymV225SQLiteTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''CREATE TABLE gym_sets (
          id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT, exercise TEXT,
          weight REAL DEFAULT 0, reps INTEGER DEFAULT 0, created TEXT);
          INSERT INTO gym_sets VALUES (9,'2026-11-30','bench',40,10,'legacy');
          CREATE TABLE study_profile(key TEXT PRIMARY KEY,value TEXT);
          INSERT INTO study_profile VALUES ('gym_data','{"baseline":{"weight":75}}');''')
        self.fn = backend_functions(self.db)

    def tearDown(self):
        self.db.close()

    def add(self, **kw):
        self.fn['request'].json = dict(date='2026-12-04', exercise='bench', weight=42.5, reps=8, **kw)
        return self.fn['gym_set_add']()

    def test_schema_preserves_legacy_values_and_is_idempotent(self):
        before = tuple(self.db.execute('SELECT * FROM gym_sets').fetchone())
        self.fn['ensure_gym_rir_schema'](self.db)
        self.fn['ensure_gym_rir_schema'](self.db)
        after = tuple(self.db.execute('SELECT * FROM gym_sets').fetchone())
        self.assertEqual(after, before+(None,None))
        self.assertEqual(self.db.execute('SELECT value FROM study_profile').fetchone()[0], '{"baseline":{"weight":75}}')

    def test_legacy_payload_and_partial_schema_self_repair(self):
        result = self.add()
        self.assertTrue(result['ok'])
        self.assertIsNone(self.db.execute('SELECT rir FROM gym_sets WHERE id=?',(result['id'],)).fetchone()[0])

    def test_rir_zero_and_five(self):
        a, b = self.add(rir=0), self.add(rir=5)
        self.assertEqual([r[0] for r in self.db.execute('SELECT rir FROM gym_sets WHERE id IN (?,?) ORDER BY id',(a['id'],b['id']))], [0,5])

    def test_invalid_rir_never_inserts(self):
        for value in [-1,6,2.5,True,'NaN','2.0']:
            with self.subTest(value=value):
                self.assertEqual(self.add(rir=value)[1],400)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM gym_sets').fetchone()[0],1)

    def test_undo_only_deletes_requested_set(self):
        new=self.add(rir=2)
        self.fn['gym_set_del'](new['id'])
        self.assertEqual([r[0] for r in self.db.execute('SELECT id FROM gym_sets')],[9])

    def test_invalid_numeric_values_do_not_insert(self):
        for reps,weight in [(0,50),(10,float('inf')),(float('nan'),30)]:
            self.fn['request'].json=dict(exercise='bench',date='2026-12-04',reps=reps,weight=weight)
            self.assertEqual(self.fn['gym_set_add']()[1],400)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM gym_sets').fetchone()[0],1)

    def test_postgres_migration_statement_is_idempotent_form(self):
        # Contract test only: a live PostgreSQL instance is still required for integration validation.
        calls=[]
        mock=types.SimpleNamespace(execute=lambda sql: calls.append(sql),commit=lambda: calls.append('COMMIT'))
        self.fn['db_layer'].IS_PG=True
        self.fn['ensure_gym_rir_schema'](mock)
        self.assertEqual(calls,['ALTER TABLE gym_sets ADD COLUMN IF NOT EXISTS rir INTEGER DEFAULT NULL','ALTER TABLE gym_sets ADD COLUMN IF NOT EXISTS set_type TEXT DEFAULT NULL','COMMIT'])


@unittest.skipUnless(shutil.which('node'), 'Node is required for frontend arithmetic tests')
class GymV225FrontendTests(unittest.TestCase):
    def test_actual_module_calculations(self):
        source = r'''
const vm=require('node:vm'), fs=require('node:fs'), assert=require('node:assert/strict');
const context=vm.createContext({console,document:{addEventListener(){}},S:{profile:{},gym_sets:[]},
 hoyLocal:()=> '2026-12-04', getGym:()=>({}), getGymPrefs:()=>({}),
 weekKeyOf:d=>{const t=new Date(d+'T12:00:00Z');t.setUTCDate(t.getUTCDate()-(t.getUTCDay()+6)%7);return t.toISOString().slice(0,10)},
 exerciseMode:id=>({bench:'weight_reps',pullups:'bodyweight',plank:'duration'}[id]||'reps'),
 EXERCISE_DB:{bench:{grp:'chest',n:'Bench'},pullups:{grp:'back',n:'Pull-up'},plank:{grp:'abs',n:'Plank'}},
 MEASURES:[{key:'weight',label:'Weight',unit:'kg'},{key:'waist',label:'Waist',unit:'cm'}],
 activeWorkoutPlan:()=>({1:{list:[['bench',3]]},2:{list:[['pullups',3]]}}),effectiveExId:(w,id)=>id,
 assert});
vm.runInContext(fs.readFileSync(process.argv[1],'utf8'),context);
vm.runInContext(`
 const g={baseline:{date:'2026-11-20',weight:75,waist:83},entries:[{date:'2026-11-30',weight:76,waist:82}],weightLogs:[{date:'2026-11-30',weight:75.5},{date:'2026-12-01',weight:75.2},{date:'2026-12-02',weight:null}]};
 const w=gym225MeasureSeries('weight',g);assert.equal(w.length,3);assert.equal(w[1].value,75.5);assert.equal(w[2].value,75.2);
 assert.equal(g225weeks(w).at(-1).count,2);assert.equal(g225measureSignals([{date:'2026-11-30',value:75},{date:'2026-12-01',value:80}],'weight').flags.length,1);
 const p={routineMode:'ppl5',cycle225:{mode:'ppl5',slot:2,date:'2026-11-27',required:[{id:'bench',count:2}]}};
 const a=[{date:'2026-11-27',exercise:'bench'},{date:'2026-11-27',exercise:'bench'}];
 assert.equal(gym225CycleSlot('2026-11-27',p,a),2);assert.equal(gym225CycleSlot('2026-11-28',p,a),6);assert.equal(gym225CycleSlot('2026-12-03',p,a),3);assert.equal(gym225CycleSlot('2026-12-03',p,a.slice(1)),2);
 const rows=[{date:'2026-11-20',exercise:'bench',weight:40,reps:10,rir:null},{date:'2026-11-20',exercise:'bench',weight:40,reps:8,rir:0},{date:'2026-11-27',exercise:'bench',weight:42,reps:10,rir:2},{date:'2026-12-04',exercise:'bench',weight:45,reps:10,rir:3}];
 const sessions=g225exerciseSessions('bench',rows);assert.equal(sessions[0].volume,720);assert.equal(sessions[0].rir,0);assert.equal(sessions[0].known,1);assert.equal(g225exerciseTrend('bench',sessions),'insufficient');
 const mg=g225muscles('2026-11-01','2026-12-04',rows)[0];assert.equal(mg.sets,4);assert.equal(mg.known,3);assert.equal(mg.effective,3);assert.equal(mg.days,3);
 const t=g225nutritionTotal({meals:{Breakfast:{items:[{grams:100,protein:12.6,kcal:155},{grams:null,protein:5,kcal:100}],note:'unknown oil'}}});assert.equal(t.protein,12.6);assert.equal(t.kcal,155);assert.equal(t.unknown,1);assert.equal(t.notes,1);
 const assisted=g225exerciseSessions('pullups',[{exercise:'pullups',date:'2026-11-20',weight:-20,reps:8},{exercise:'pullups',date:'2026-11-27',weight:-10,reps:8}]);assert.equal(assisted[0].volume,null);assert.equal(g225compareSessions(assisted[0],assisted[1],'bodyweight'),null);
 assert.equal(g225recoveryAlert([{date:'2026-12-01',pain:'present'},{date:'2026-12-02',sleep:8}]).startsWith('Pain reported'),true);
 assert.equal(g225status(null,3),'insufficient');assert.equal(g225coach().priorities.length,3);
 `,context);
'''
        result = subprocess.run([shutil.which('node'), '-e', source, str(ROOT/'static/gym_v225.js')], capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode,0,result.stderr)


if __name__ == '__main__':
    unittest.main()
