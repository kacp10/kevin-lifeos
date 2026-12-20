"""Gift Planner: isolated SQLite fixtures and real JavaScript date/reminder logic."""
import ast
import datetime
import json
import logging
import re
import secrets
import shutil
import sqlite3
import subprocess
import types
import unittest
import urllib.parse
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

class GiftBackendTests(unittest.TestCase):
    def setUp(self):
        self.con = sqlite3.connect(':memory:')
        self.con.row_factory = sqlite3.Row
        self.con.executescript("""
          CREATE TABLE study_profile (key TEXT PRIMARY KEY,value TEXT);
          CREATE TABLE shopping(id INTEGER PRIMARY KEY AUTOINCREMENT,name TEXT,slots INTEGER DEFAULT 1,done INTEGER DEFAULT 0,created TEXT,sort_order INTEGER DEFAULT 0,bought_at TEXT DEFAULT '',cost INTEGER DEFAULT 0,method TEXT DEFAULT '',expense_id INTEGER,compra_id INTEGER,wishlist_dream_id INTEGER);
          CREATE TABLE expenses(id INTEGER PRIMARY KEY AUTOINCREMENT,name TEXT,amount INTEGER,method TEXT,kind TEXT,month TEXT,created TEXT);
          CREATE TABLE compras(id INTEGER PRIMARY KEY,abonado INTEGER DEFAULT 0);
          CREATE TABLE dreams(id INTEGER PRIMARY KEY,category TEXT,bought INTEGER);
          INSERT INTO study_profile VALUES('unrelated','keep');
          INSERT INTO shopping(name,sort_order) VALUES('Ordinary item',1);
        """)
        tree=ast.parse((ROOT/'app.py').read_text())
        nodes=[]
        for n in tree.body:
            if isinstance(n,ast.FunctionDef) and (n.name.startswith('gift_') or n.name in ('transaction','shopping_complete','shopping_unbuy','shopping_del')):
                if n.name!='transaction': n.decorator_list=[]
                nodes.append(n)
            if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id.startswith('GIFT_') for t in n.targets):
                nodes.append(n)
        self.request=types.SimpleNamespace(get_json=lambda **_:self.payload,json={})
        self.today='2026-12-19'
        self.ns=dict(db=lambda:self.con,request=self.request,jsonify=lambda **kw:kw,
                     todo_life_today=lambda:self.today,date=datetime.date,timedelta=datetime.timedelta,
                     json=json,re=re,secrets=secrets,urllib=urllib,contextmanager=contextmanager,
                     logger=logging.getLogger(__name__),to_int=lambda x:int(x or 0),
                     SHOPPING_CARD_ROUTES={},SHOPPING_CASH_METHODS={'Efectivo'},
                     _ensure_shopping_finance_schema=lambda c:None,_ensure_wishlist_shopping_link_schema=lambda c:None,
                     _ensure_shopping_order_schema=lambda c:None)
        exec(compile(ast.Module(body=nodes,type_ignores=[]),'app.py','exec'),self.ns)
    def tearDown(self): self.con.close()
    def doc(self): return self.ns['gift_doc'](self.con)
    def call(self,action,**kw):
        self.payload=dict(action=action,revision=self.doc()['revision'],**kw)
        return self.ns['gift_mutation']()
    def person(self,birthday='01-20',christmas=True):
        result=self.call('person',name='Friend',relationship='Friend',birthday=birthday,christmas=christmas,preferences='Books')
        self.assertTrue(result['ok'])
        return next(iter(result['gift']['people']))
    def plan(self,eid,year=2027,**kw):
        args=dict(event=eid,year=year,md='01-20',reminders=[30,15,7,1],budget=80000,
                  idea='Book',url='https://example.com/book',status='idea')
        args.update(kw)
        return self.call('plan',**args)
    def record(self,eid,year=2027):return self.doc()['records'][f'{eid}:{year}']
    def test_create_person_and_annual_events(self):
        pid=self.person()
        d=self.doc()
        self.assertEqual(set(d['events']),{pid+'_birthday',pid+'_christmas'})
        self.assertEqual(d['events'][pid+'_christmas']['md'],'12-24')
        self.assertEqual(d['records'],{})
        self.assertEqual(self.con.execute("SELECT value FROM study_profile WHERE key='unrelated'").fetchone()[0],'keep')
    def test_plan_and_idempotent_shopping(self):
        eid=self.person()+'_birthday'
        self.assertTrue(self.plan(eid)['ok'])
        revision=self.doc()['revision']
        first=self.call('shopping',event=eid,year=2027)
        self.assertTrue(first['ok'])
        sid=self.record(eid)['shopping_id']
        self.payload=dict(action='shopping',revision=revision,event=eid,year=2027)
        self.assertEqual(self.ns['gift_mutation']()[1],409)
        self.assertTrue(self.call('shopping',event=eid,year=2027)['ok'])
        self.assertEqual(self.record(eid)['shopping_id'],sid)
        self.assertEqual(self.con.execute('SELECT count(*) FROM shopping').fetchone()[0],2)
    def test_purchase_undo_and_history(self):
        eid=self.person()+'_birthday';self.plan(eid)
        self.call('shopping',event=eid,year=2027);sid=self.record(eid)['shopping_id']
        self.ns['gift_shopping_update'](self.con,sid,'bought','2027-01-12',75000)
        self.con.commit()
        self.assertEqual(self.record(eid)['status'],'purchased')
        self.assertEqual(self.record(eid)['actual_cost'],75000)
        self.ns['gift_shopping_update'](self.con,sid,'unbuy');self.con.commit()
        self.assertEqual(self.record(eid)['status'],'searching')
        self.ns['gift_shopping_update'](self.con,sid,'bought','2027-01-13',65000);self.con.commit()
        self.ns['gift_shopping_update'](self.con,sid,'delete');self.con.commit()
        self.assertEqual(self.record(eid)['status'],'purchased')
        self.assertEqual(self.record(eid)['actual_cost'],65000)
        self.assertIsNone(self.record(eid)['shopping_id'])
        self.today='2027-12-19'
        self.plan(eid,2028,idea='Another gift',budget=120000)
        self.assertEqual(self.record(eid,2027)['idea'],'Book')
        self.assertEqual(self.record(eid,2028)['status'],'idea')
    def test_real_shopping_route_syncs_without_second_expense(self):
        eid=self.person()+'_birthday';self.plan(eid)
        self.call('shopping',event=eid,year=2027);sid=self.record(eid)['shopping_id']
        self.today='2027-01-13'
        self.assertEqual(self.call('ack',event=eid,year=2027,stage='buy',day=self.today,done=True)[1],400)
        self.assertEqual(self.con.execute("SELECT count(*) FROM expenses").fetchone()[0],0)
        self.request.json=dict(id=sid,cost=75000,method='Efectivo',month='2027-01')
        self.assertTrue(self.ns['shopping_complete']()['ok'])
        self.assertEqual(self.con.execute("SELECT count(*) FROM expenses").fetchone()[0],1)
        self.assertEqual(self.record(eid)['status'],'purchased')
        self.request.json=dict(id=sid)
        self.assertTrue(self.ns['shopping_unbuy']()['ok'])
        self.assertEqual(self.con.execute("SELECT count(*) FROM expenses").fetchone()[0],0)
        self.assertEqual(self.record(eid)['status'],'searching')
        self.assertTrue(self.ns['shopping_del'](sid)['ok'])
        self.assertIsNone(self.record(eid)['shopping_id'])
    def test_ack_guards_and_undo(self):
        eid=self.person()+'_birthday';self.plan(eid)
        self.assertEqual(self.call('ack',event=eid,year=2027,stage='buy',day=self.today,done=True)[1],400)
        self.today='2027-01-13'
        self.assertTrue(self.call('ack',event=eid,year=2027,stage='buy',day=self.today,done=True)['ok'])
        self.assertEqual(self.record(eid)['status'],'purchased')
        self.assertTrue(self.call('ack',event=eid,year=2027,stage='buy',day=self.today,done=False)['ok'])
        self.assertEqual(self.record(eid)['status'],'searching')
        self.assertEqual(self.call('ack',event=eid,year=2027,stage='occasion',day=self.today,done=True)[1],400)
    def test_christmas_exact_dates_independent_checks_and_purchase_undo(self):
        self.today='2026-11-01'
        eid=self.person()+'_christmas'
        ack=lambda stage,done=True:self.call('ack',event=eid,year=2026,stage=stage,day=self.today,done=done)
        for day,stage in [('2026-11-05','christmas_1105'),('2026-11-20','christmas_1120'),('2026-11-30','christmas_1130')]:
            self.today=day
            self.assertTrue(ack(stage)['ok'])
        old=self.record(eid,2026)['acks'].copy()
        self.assertEqual(len(old),3)
        self.today='2026-12-06'
        self.assertEqual(ack('christmas_1205')[1],400)
        self.today='2026-12-10'
        self.assertTrue(ack('christmas_1210')['ok'])
        self.assertEqual(self.record(eid,2026)['status'],'purchased')
        self.assertTrue(ack('christmas_1210',False)['ok'])
        self.assertEqual(self.record(eid,2026)['status'],'searching')
        self.assertEqual(self.record(eid,2026)['acks'],old)
        self.today='2026-12-20'
        self.assertTrue(ack('christmas_1220')['ok'])
        self.today='2026-12-25'
        self.assertEqual(ack('christmas_1225')[1],400)
        self.assertEqual(self.doc()['events'][eid]['md'],'12-24')
        self.today='2026-12-26'
        self.assertEqual(ack('christmas_1225')[1],400)
        self.today='2027-11-05'
        self.assertTrue(self.call('ack',event=eid,year=2027,stage='christmas_1105',day=self.today,done=True)['ok'])
        self.assertEqual(self.record(eid,2026)['status'],'purchased')
        self.assertEqual(self.record(eid,2027)['status'],'searching')

    def test_christmas_current_saved_date_and_history_unchanged(self):
        eid=self.person()+'_christmas'
        self.plan(eid,2026,md='12-24',idea='Existing gift',budget=20000)
        before=self.record(eid,2026).copy()
        self.today='2026-12-24'
        self.assertEqual(self.call('ack',event=eid,year=2026,stage='christmas_1225',day=self.today,done=True)[1],400)
        self.assertEqual(self.record(eid,2026),before)
        self.today='2026-12-25'
        self.assertTrue(self.call('ack',event=eid,year=2026,stage='christmas_1225',day=self.today,done=True)['ok'])
        record=self.record(eid,2026)
        self.assertEqual(record['idea'],'Existing gift')
        self.assertEqual(record['budget'],20000)
        self.assertEqual(record['date'],'2026-12-24')
        self.assertEqual(record['status'],'idea')

    def test_generic_off_day_and_manual_purchased_guards(self):
        eid=self.person()+'_birthday';self.plan(eid)
        self.today='2027-01-14'
        self.assertEqual(self.call('ack',event=eid,year=2027,stage='buy',day=self.today,done=True)[1],400)
        self.today='2027-01-19'
        self.plan(eid,status='purchased')
        self.assertEqual(self.call('ack',event=eid,year=2027,stage='final',day=self.today,done=True)[1],400)
        self.today='2027-01-20'
        self.assertTrue(self.call('ack',event=eid,year=2027,stage='occasion',day=self.today,done=True)['ok'])
        self.assertEqual(self.record(eid)['status'],'purchased')
    def test_invalid_values_and_rollback(self):
        eid=self.person()+'_birthday'
        rev=self.doc()['revision']
        for kw in [dict(md='02-30'),dict(budget=-1),dict(url='javascript:alert(1)'),dict(reminders=[7,30,1,2])]:
            self.assertEqual(self.plan(eid,**kw)[1],400)
            self.assertEqual(self.doc()['revision'],rev)
        self.assertEqual(self.doc()['records'],{})
    def test_archive_and_special_date(self):
        pid=self.person('02-29',False)
        self.assertEqual(self.ns['gift_year_date']('02-29',2027),'2027-02-28')
        self.assertTrue(self.call('special',person=pid,label='Anniversary',md='04-05')['ok'])
        self.assertTrue(self.call('archive_person',id=pid,archived=True)['ok'])
        self.assertTrue(self.doc()['people'][pid]['archived'])
        self.assertEqual(len(self.doc()['events']),2)
        self.assertTrue(self.call('archive_person',id=pid,archived=False)['ok'])
    def test_unrelated_shopping_no_profile_write(self):
        self.ns['gift_shopping_update'](self.con,1,'bought','2026-12-19',10)
        self.assertEqual(self.con.execute("SELECT count(*) FROM study_profile").fetchone()[0],1)

@unittest.skipUnless(shutil.which('node'),'Node required')
class GiftFrontendTests(unittest.TestCase):
    def test_calendar_and_reminders(self):
        js=r"""
const fs=require('fs'),vm=require('vm'),assert=require('assert/strict');
const src=fs.readFileSync(process.argv[1],'utf8');
const c=vm.createContext({assert,S:{profile:{}},hoyLocal:()=> '2026-12-19',esc:String});
vm.runInContext(src.slice(src.indexOf("const GIFT_PROFILE_KEY="),src.indexOf("function lifeRoutinePlan(")),c);
vm.runInContext(`
const ev={id:'p_birthday',person:'p',type:'birthday',label:'Birthday',md:'01-20',created:'2026-12-19',reminders:[30,15,7,1]};
const doc={people:{p:{id:'p',name:'Friend'}},events:{p_birthday:ev},records:{}};
const rows=d=>giftLifeRows(d,doc,d);
assert.equal(rows('2026-12-20').length,0);
assert.equal(rows('2026-12-21')[0].gift.stage,'ideas');
assert.equal(rows('2027-01-05')[0].gift.stage,'review');
assert.equal(rows('2027-01-13')[0].gift.stage,'buy');
assert.equal(rows('2027-01-14').length,0);
assert.equal(rows('2027-01-19')[0].gift.stage,'final');
assert.equal(rows('2027-01-20')[0].gift.stage,'occasion');
assert.equal(rows('2027-01-21').length,0);
doc.records['p_birthday:2027']={status:'purchased',acks:{buy:'2027-01-13'}};
assert.equal(rows('2027-01-13')[0].gift.done,true);
assert.equal(rows('2027-01-14').length,0);
assert.equal(rows('2027-01-20')[0].gift.stage,'occasion');
assert.equal(rows('2027-01-21').length,0);
assert.equal(rows('2027-12-21')[0].gift.year,2028);
assert.equal(rows('2027-12-21')[0].gift.stage,'ideas');
assert.equal(giftAnnualDate('02-29',2027),'2027-02-28');
assert.equal(giftAnnualDate('02-29',2028),'2028-02-29');
assert(!giftValidMD('02-30'));
doc.people.p.archived=true;assert.equal(rows('2027-01-13').length,0);
const x={id:'p_christmas',person:'p',type:'christmas',label:'Christmas',md:'12-24',created:'2026-11-01',reminders:[30,15,7,1]};
const xd={people:{p:{id:'p',name:'Friend'}},events:{p_christmas:x},records:{}};
const xr=d=>giftLifeRows(d,xd,d);
const scheduled=['11-05','11-20','11-30','12-05','12-10','12-20','12-25'];
for(let n=Date.parse('2026-11-01');n<=Date.parse('2027-01-31');n+=86400000){
  const d=new Date(n).toISOString().slice(0,10);
  assert.equal(xr(d).length,d.startsWith('2026')&&scheduled.includes(d.slice(5))?1:0,d);
}
assert.equal(xr('2026-12-20')[0].gift.stage,'christmas_1220');
assert.equal(xr('2026-12-25')[0].gift.stage,'christmas_1225');
assert.equal(xr('2026-12-24').length,0);
xd.records['p_christmas:2026']={status:'searching',acks:{christmas_1120:'2026-11-20'}};
assert.equal(xr('2026-11-20')[0].gift.done,true);
assert.equal(xr('2026-11-30')[0].gift.done,false);
xd.records['p_christmas:2026'].status='purchased';
assert.equal(xr('2026-12-20').length,0);
assert.equal(xr('2026-12-25').length,0);
assert.equal(xr('2027-11-05')[0].gift.year,2027);
xd.records['p_christmas:2026'].status='delivered';
assert.equal(xr('2026-12-10').length,0);
xd.records['p_christmas:2026'].status='skipped';
assert.equal(xr('2026-12-25').length,0);
xd.records['p_christmas:2026'].status='searching';
assert.equal(xr('2027-01-01').length,0);
assert.equal(giftOccurrences(xd,'2027-01-01').length,2,'Gift Planner list remains as before');

`,c);
"""
        r=subprocess.run(['node','-e',js,str(ROOT/'static/app.js')],capture_output=True,text=True,timeout=15)
        self.assertEqual(r.returncode,0,r.stderr)
    def test_ui_wiring(self):
        src=(ROOT/'static/app.js').read_text()
        css=(ROOT/'static/style.css').read_text()
        for marker in ['mountGiftButtons();','lista.push(...giftLifeRows(iso));','data-gift-event=','lockClose:true','giftCheck(c)','!a.gift']:
            self.assertIn(marker,src)
        self.assertIn('.gift-card.modal-card',css)
        self.assertIn('min-height:44px',css)

if __name__=='__main__': unittest.main()
