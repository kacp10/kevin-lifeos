"""Savings icon regression tests (no production DB, no browser required)."""
from pathlib import Path
import ast
import shutil
import sqlite3
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "static/app.js"
CSS = ROOT / "static/style.css"

class SavingsIconsTests(unittest.TestCase):
    def test_responsive_picker_and_scope(self):
        css=CSS.read_text(encoding="utf-8")
        js=APP.read_text(encoding="utf-8")
        self.assertIn(".modal-card .piggy-icon-gallery[hidden]{display:none!important}",css)
        self.assertIn("repeat(6,minmax(0,1fr))",css)
        self.assertIn("repeat(5,minmax(0,1fr))",css)
        self.assertIn("repeat(4,minmax(0,1fr))",css)
        self.assertIn("min-height:44px",css[css.index("/* V227 Savings"):])
        self.assertIn("onMount: mountPiggyIconPicker",js)
        self.assertIn("back.querySelectorAll('[data-i]')",js)
        self.assertIn("field.hidden=true",js)

    @unittest.skipUnless(shutil.which("node"), "Node.js required for JS logic tests")
    def test_picker_create_cancel_and_render(self):
        src=APP.read_text(encoding="utf-8")
        prefix=src[:src.index("/* ====== PIGGY BANKS")]
        registry="\n".join(line for line in prefix.splitlines() if
            line.startswith("const HUNTER_INTERNAL_ICON_PATHS =") or
            line.startswith("Object.assign(HUNTER_INTERNAL_ICON_PATHS") or
            line.startswith("function hunterInternalIcon("))
        legacy="\n".join(line for line in src.splitlines() if line.startswith("const WISH_ICON_TOKENS =") or line.startswith("const WISH_LEGACY_ICONS ="))
        section=src[src.index("/* ====== PIGGY BANKS"):src.index("/* ====== EXPENSE TRACKER")]
        harness=r"""
const assert=require('node:assert/strict');
const esc=s=>String(s??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;');
const fmt=n=>'$'+n;
const fmtFecha=s=>s;
const hoyLocal=()=> '2026-12-31';
const calls=[], handlers=[];
let S={piggy:[],piggy_moves:[]};
const cont={innerHTML:''};
const document={
  addEventListener:(type,fn)=>{if(type==='click')handlers.push(fn);},
  getElementById:id=>id==='piggyList'?cont:null,
  createElement:()=>createPicker()
};
function el(){return {attrs:{},events:{},hidden:true,innerHTML:'',
  setAttribute(k,v){this.attrs[k]=v;},
  addEventListener(k,fn){this.events[k]=fn;},
  focus(){this.focused=true;}
};}
function createPicker(){
  const trigger=el(),gallery=el(), preview=el();
  const choices=PIGGY_ICON_CHOICES.map(([key])=>Object.assign(el(),{dataset:{piggyIcon:key}}));
  gallery.querySelectorAll=()=>choices;
  gallery.contains=b=>choices.includes(b);
  return {trigger,gallery,preview,choices,innerHTML:'',
    querySelector:s=>({'.piggy-icon-trigger':trigger,'.piggy-icon-gallery':gallery,'.piggy-icon-preview':preview}[s])};
}
let mode='cancel',chosen='plane',amount='250000',name='Brazil';
async function modal(opts){
  assert.equal(opts.title,'New savings goal');
  assert.equal(opts.fields[2].type,'hidden');
  const hidden={value:opts.fields[2].value,insertAdjacentElement(_,picker){this.picker=picker}};
  opts.onMount({querySelector:()=>hidden});
  const p=hidden.picker;
  assert.equal(p.gallery.hidden,true);assert.equal(hidden.hidden,true);
  assert.equal(p.choices.length,30);
  assert.ok(p.choices.every(b=>hunterInternalIcon(b.dataset.piggyIcon).includes('<svg')));
  assert.ok(p.innerHTML.includes('aria-pressed="false"'));
  assert.equal(p.choices.filter(b=>b.attrs['aria-pressed']==='true').length,1);
  p.trigger.events.click();
  assert.equal(p.gallery.hidden,false);
  const choice=p.choices.find(b=>b.dataset.piggyIcon===chosen);
  if (choice) {
    p.gallery.events.click({target:{closest:()=>choice}});
    assert.equal(hidden.value,chosen);
    assert.equal(p.gallery.hidden,true);
    assert.equal(p.trigger.attrs['aria-expanded'],'false');
    assert.equal(p.trigger.focused,true);
    assert.ok(p.preview.innerHTML.includes('data-hunter-icon="'+chosen+'"'));
    assert.equal(p.choices.filter(b=>b.attrs['aria-pressed']==='true').length,1);
  } else {
    p.gallery.events.click({target:{closest:()=>({dataset:{piggyIcon:chosen}})}});
    assert.equal(hidden.value,'piggy-bank');
  }
  return mode==='cancel'?null:[amount,name,hidden.value];
}
async function api(url,{body}){
  calls.push({url,body});
  S.piggy.push({...body,id:S.piggy.length+1});
}
function toast(){}
function load(){S=JSON.parse(JSON.stringify(S));renderPiggy();}
"""
        tests=r"""
(async()=>{
  assert.equal(piggyIconName({icon:'🚨',name:'Emergency'}),'triangle-alert');
  assert.equal(piggyIconName({icon:'🐷',name:'Emergency fund'}),'triangle-alert');
  assert.equal(piggyIconName({icon:'piggy-bank',name:'Emergency fund'}),'piggy-bank');
  assert.equal(piggyIconName({icon:'✈️',name:'Trip'}),'plane');
  assert.equal(piggyIconName({icon:'i:38',name:'Trip'}),'plane');
  assert.equal(piggyIconName({icon:'<script>',name:'Other'}),'piggy-bank');
  const click=()=>handlers[0]({target:{id:'addPiggyBtn'}});
  await click();assert.equal(calls.length,0);
  mode='create';await click();
  assert.equal(calls.length,1);assert.deepEqual(calls[0].body,{name:'Brazil',icon:'plane',goal:250000,kind:'goal',started:'2026-12-31'});
  assert.ok(cont.innerHTML.includes('data-hunter-icon="plane"'));
  assert.ok(cont.innerHTML.includes('Brazil'));
  S.piggy_moves.push({piggy_id:1,amount:100000,day:'2026-12-31',id:1,note:'Deposit'});
  const prior=JSON.stringify(S.piggy_moves);
  amount='0';name='Free jar';chosen='wallet';await click();
  assert.equal(calls[1].body.kind,'free');assert.equal(calls[1].body.icon,'wallet');
  assert.ok(cont.innerHTML.includes('data-hunter-icon="wallet"'));
  assert.ok(cont.innerHTML.includes('$100000'));
  assert.equal(JSON.stringify(S.piggy_moves),prior);
  chosen='not-a-real-icon';name='Fallback';await click();
  assert.equal(calls[2].body.icon,'piggy-bank');
  console.log('Picker, legacy, cancellation, create, free jar, reload, history OK');
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
        result=subprocess.run(["node","-"],input=registry+"\n"+legacy+"\n"+harness+"\n"+section+"\n"+tests,
                              text=True,capture_output=True,encoding="utf-8")
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertIn("history OK",result.stdout)

    def test_existing_api_stores_icon_without_schema_change(self):
        # Execute the actual isolated route body against SQLite in memory,
        # not the application's database or startup/migration process.
        source=(ROOT/"app.py").read_text(encoding="utf-8")
        route=next(n for n in ast.parse(source).body if isinstance(n,ast.FunctionDef) and n.name=="piggy_new")
        route.decorator_list=[]
        from datetime import date
        from types import SimpleNamespace
        con=sqlite3.connect(":memory:")
        try:
            start=source.index("CREATE TABLE IF NOT EXISTS piggy (")
            end=source.index("CREATE TABLE IF NOT EXISTS shopping (",start)
            con.executescript(source[start:end])
            con.execute("INSERT INTO piggy (name,icon,goal) VALUES ('Old','🐷',777)")
            con.execute("INSERT INTO piggy_moves(piggy_id,amount,day) VALUES (1,123,'2026-12-01')")
            req=SimpleNamespace(json={"name":"Brazil","icon":"plane","goal":250000,"kind":"goal","started":"2026-12-31"})
            ns={"db":lambda:con,"request":req,"date":date,"jsonify":lambda **kw:kw}
            exec(compile(ast.Module(body=[route],type_ignores=[]),"<piggy_new>","exec"),ns)
            self.assertEqual(ns["piggy_new"](),{"ok":True})
            self.assertEqual(con.execute("SELECT name,icon,goal FROM piggy ORDER BY id").fetchall(),
                             [("Old","🐷",777),("Brazil","plane",250000)])
            self.assertEqual(con.execute("SELECT piggy_id,amount,day FROM piggy_moves").fetchall(),[(1,123,"2026-12-01")])
        finally:
            con.close()

if __name__=="__main__":
    unittest.main()
