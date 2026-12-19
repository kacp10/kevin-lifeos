"""Regression tests for linked one-shot Life tasks and modal scroll isolation.
Runs with SQLite in memory, mock HTTP inputs and Node; no personal database.
"""
import ast
import datetime
import re
import shutil
import sqlite3
import subprocess
import types
import unittest
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

class TodoLifeBackendTests(unittest.TestCase):
    def setUp(self):
        self.con = sqlite3.connect(':memory:')
        self.con.row_factory = sqlite3.Row
        self.con.executescript("""
            CREATE TABLE todos(id INTEGER PRIMARY KEY AUTOINCREMENT, texto TEXT, done INTEGER DEFAULT 0, created TEXT, completed_at TEXT DEFAULT '');
            CREATE TABLE routine_extra(id INTEGER PRIMARY KEY AUTOINCREMENT, time TEXT, title TEXT, descr TEXT, weekday INTEGER DEFAULT -1, day TEXT DEFAULT '', habit TEXT DEFAULT '', scheduled INTEGER DEFAULT 0, effective_from TEXT DEFAULT '', weekdays_json TEXT DEFAULT '');
            CREATE TABLE routine_done(day TEXT, activity TEXT, note TEXT DEFAULT '', PRIMARY KEY(day,activity));
            CREATE TABLE habits(id INTEGER PRIMARY KEY, name TEXT);
            INSERT INTO todos(texto,done,created,completed_at) VALUES('Create Serum',0,'2026-12-18',''),('Old check',1,'2026-12-18','2026-12-18');
            INSERT INTO routine_extra(title,weekday) VALUES('Legacy',3);
            INSERT INTO routine_done(day,activity) VALUES('2026-12-17','extra_1');
            INSERT INTO habits VALUES(1,'Study');
        """)
        funcs = {'transaction','ensure_todo_life_schema','todo_life_date','todo_life_checks','todo_life_lock','todo_schedule','todo_toggle','todo_del','todo_clear_done','routine','routine_extra_del','routine_extra_update'}
        tree = ast.parse((ROOT/'app.py').read_text())
        nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in funcs]
        for n in nodes:
            if n.name != 'transaction': n.decorator_list = []
        self.today='2026-12-18'
        self.request=types.SimpleNamespace(json={},get_json=lambda **k:self.request.json)
        self.ns=dict(db=lambda:self.con,db_layer=types.SimpleNamespace(IS_PG=False),request=self.request,jsonify=lambda **x:x,
                     contextmanager=contextmanager,re=re,date=datetime.date,todo_life_today=lambda:self.today)
        exec(compile(ast.Module(body=nodes,type_ignores=[]),'app.py','exec'),self.ns)
        self.ns['ensure_todo_life_schema'](self.con)
        self.ns['ensure_todo_life_schema'](self.con)
    def tearDown(self): self.con.close()
    def call(self, name, payload=None,*args):
        self.request.json=payload or {}
        return self.ns[name](*args)
    def schedule(self,day='2026-12-18',**kw):
        return self.call('todo_schedule',dict(id=1,day=day,time='14:00',descr='Prepare a batch',habit='',**kw))
    def note(self):return self.con.execute('SELECT * FROM todos WHERE id=1').fetchone()
    def checks(self,eid):return self.ns['todo_life_checks'](self.con,eid)
    def test_migration_preserves_old_rows_and_unique_links(self):
        self.assertEqual(self.con.execute('SELECT title,todo_id FROM routine_extra WHERE id=1').fetchone()[:],('Legacy',None))
        self.assertEqual(self.checks(1),['2026-12-17'])
        self.assertEqual(self.note()['done'],0)
        self.schedule()
        with self.assertRaises(sqlite3.IntegrityError):
            self.con.execute("INSERT INTO routine_extra(title,todo_id) VALUES('Duplicate',1)")
        self.con.rollback()
    def test_schedule_retry_and_reschedule_keep_one_activity(self):
        first=self.schedule('2026-12-19')
        self.assertEqual(first['extra_id'],self.schedule('2026-12-20')['extra_id'])
        row=self.con.execute('SELECT * FROM routine_extra WHERE todo_id=1').fetchone()
        self.assertEqual((row['title'],row['day'],row['effective_from'],row['scheduled']),('Create Serum','2026-12-20','2026-12-20',0))
        self.assertEqual(self.note()['done'],0)
        self.assertEqual(self.checks(first['extra_id']),[])
        self.assertEqual(self.call('todo_toggle',{'id':1})[1],409)
    def test_invalid_date_time_and_future_completion(self):
        for day in ['2026-12-17','2026-02-30','garbage']:
            self.assertEqual(self.schedule(day)[1],400)
        self.assertEqual(self.call('todo_schedule',{'id':1,'day':self.today,'time':'25:11'})[1],400)
        eid=self.schedule('2026-12-19')['extra_id']
        for d in ['2026-12-18','2026-12-19']:
            self.assertEqual(self.call('routine',dict(day=d,activity=f'extra_{eid}',done=True))[1],400)
        self.assertEqual(self.note()['done'],0)
    def test_late_completion_retries_undo_after_retirement(self):
        eid=self.schedule()['extra_id']; self.today='2026-12-21'
        body=dict(day=self.today,activity=f'extra_{eid}',done=True)
        self.assertTrue(self.call('routine',body)['ok'])
        self.assertTrue(self.call('routine',body)['ok'])
        self.assertEqual(self.note()['done'],1)
        self.assertEqual(self.note()['completed_at'],self.today)
        self.assertEqual(self.checks(eid),[self.today])
        self.today='2026-12-22'
        self.assertEqual(self.call('routine',{**body,'day':self.today})[1],409)
        self.call('todo_clear_done')
        self.assertIsNone(self.note())
        self.assertEqual(self.checks(eid),['2026-12-21'])
        self.call('routine',{**body,'done':False})
        restored=self.con.execute("SELECT * FROM todos WHERE texto='Create Serum'").fetchone()
        self.assertEqual(restored['done'],0)
        self.assertNotEqual(restored['id'],1)
        self.assertEqual(self.con.execute('SELECT todo_id FROM routine_extra WHERE id=?',(eid,)).fetchone()[0],restored['id'])
        self.assertEqual(self.checks(eid),[])
    def test_removing_pending_life_preserves_note(self):
        eid=self.schedule()['extra_id']
        self.call('routine_extra_del',None,eid)
        self.assertEqual(self.note()['done'],0)
        self.assertIsNone(self.con.execute('SELECT 1 FROM routine_extra WHERE id=?',(eid,)).fetchone())
        self.assertEqual(self.call('routine',dict(day=self.today,activity=f'extra_{eid}',done=True))[1],409)
    def test_deleting_pending_note_cancels_activity(self):
        eid=self.schedule()['extra_id']
        self.call('todo_del',None,1)
        self.assertIsNone(self.note())
        self.assertIsNone(self.con.execute('SELECT 1 FROM routine_extra WHERE id=?',(eid,)).fetchone())
    def test_completed_history_protected(self):
        eid=self.schedule()['extra_id']
        self.call('routine',dict(day=self.today,activity=f'extra_{eid}',done=True))
        self.assertEqual(self.call('routine_extra_del',None,eid)[1],409)
        self.call('todo_del',None,1)
        self.assertEqual(self.checks(eid),[self.today])
        self.assertIsNotNone(self.con.execute('SELECT 1 FROM routine_extra WHERE id=?',(eid,)).fetchone())
    def test_legacy_todo_and_activity_toggle(self):
        self.assertTrue(self.call('todo_toggle',{'id':2})['ok'])
        self.assertEqual(self.con.execute('SELECT done FROM todos WHERE id=2').fetchone()[0],0)
        self.call('routine',{'day':'2026-12-17','activity':'extra_1'})
        self.assertEqual(self.checks(1),[])

@unittest.skipUnless(shutil.which('node'),'Node required')
class TodoLifeFrontendTests(unittest.TestCase):
    def run_js(self,code):
        r=subprocess.run(['node','-e',code,str(ROOT/'static/app.js'),str(ROOT/'static/style.css')],capture_output=True,text=True,timeout=15)
        self.assertEqual(r.returncode,0,r.stderr)
    def test_carry_forward_and_schedule_modal(self):
        self.run_js(r"""
const fs=require('fs'),vm=require('vm'),assert=require('assert/strict');const src=fs.readFileSync(process.argv[1],'utf8');
const ctx=vm.createContext({assert,console,S:{routine_extra:[],todos:[],habits:[]},hoyLocal:()=> '2026-12-18',esc:String,hunterInternalIcon:()=>'',toast(){},load:async()=>{},modal:async()=>null,api:async()=>{throw Error('unexpected write')}});
vm.runInContext(src.slice(src.indexOf('function todoLifeActivity('),src.indexOf('function openTodoModal()')),ctx);
vm.runInContext(`
(async()=>{
const ex={id:9,todo_id:5,day:'2026-12-19'};
assert.equal(todoLifeVisible(ex,'2026-12-18',[],'2026-12-18'),false);
assert.equal(todoLifeVisible(ex,'2026-12-19',[],'2026-12-18'),true);
assert.equal(todoLifeVisible(ex,'2026-12-20',[],'2026-12-18'),false);
assert.equal(todoLifeVisible(ex,'2026-12-23',[],'2026-12-23'),true);
assert.equal(todoLifeVisible(ex,'2026-12-24',['2026-12-23|extra_9'],'2026-12-24'),false);
assert.equal(todoLifeVisible(ex,'2026-12-23',['2026-12-23|extra_9'],'2026-12-24'),true);
assert.equal(todoLifeDateValid('2026-02-30'),false);
await scheduleTodoLife({id:5,texto:'Create Serum'});
let captured;
modal=async cfg=>{assert.match(cfg.text,/Create Serum/);return ['2026-12-20','14:00','Prepare batch',''];};
api=async (url,opt)=>{captured={url,body:opt.body};};
await scheduleTodoLife({id:5,texto:'Create Serum'});
assert.equal(captured.url,'/api/todo/schedule');assert.equal(captured.body.day,'2026-12-20');
})().catch(e=>{console.error(e);throw e;});
`,ctx);
assert.match(src,/filter\(x=>\{if\(x.todo_id\)return false;const effective/);
""")
    def test_scroll_lock_nested_and_boundary(self):
        self.run_js(r"""
const fs=require('fs'),vm=require('vm'),assert=require('assert/strict');const src=fs.readFileSync(process.argv[1],'utf8'),css=fs.readFileSync(process.argv[2],'utf8');
const listeners={},classes=new Set();let dialogs=[],observer,restored;
function el(z,parent=null,scroll=false){return {nodeType:1,isConnected:true,parentElement:parent,scrollHeight:scroll?300:100,clientHeight:100,scrollTop:0,scrollWidth:100,clientWidth:100,scrollLeft:0,z,scroll,closest:()=>null,getClientRects:()=>[{}],contains(t){for(;t;t=t.parentElement)if(t===this)return true;return false;}}}
const root={classList:{add:k=>classes.add(k),remove:k=>classes.delete(k)},style:{setProperty(){},removeProperty(){}}};
const context=vm.createContext({document:{documentElement:root,body:{},querySelectorAll:()=>dialogs,addEventListener:(k,f)=>listeners[k]=f},window:{scrollX:0,scrollY:275,scrollTo:p=>restored=p},getComputedStyle:e=>({display:'block',zIndex:e.z,overflowY:e.scroll?'auto':'hidden',overflowX:'hidden'}),MutationObserver:class{constructor(f){observer=f}observe(){}},requestAnimationFrame:f=>f()});
vm.runInContext(src.slice(src.indexOf('(function installModalScrollIsolation()'),src.indexOf('/* ====== TO-DO LIST (bloc')),context);
const first=el(99,null,true), second=el(1000,null,true), background=el(0,null,true);
const event=(target,dy)=>{let prevented=false;listeners.wheel({target,deltaX:0,deltaY:dy,cancelable:true,preventDefault(){prevented=true;}});return prevented;};
dialogs=[first];observer();assert(classes.has('life-modal-scroll-locked'));assert(event(background,10));assert(!event(first,10));
first.scrollTop=200;assert(event(first,10));assert(!event(first,-10));
dialogs=[first,second];observer();assert(event(first,-10));assert(!event(second,10));dialogs=[first];observer();assert(classes.has('life-modal-scroll-locked'));
dialogs=[];observer();assert(!classes.has('life-modal-scroll-locked'));assert.equal(restored.top,275);
assert.match(css,/html\.life-modal-scroll-locked body[\s\S]*?position:fixed/);
""")

if __name__=='__main__':unittest.main()
