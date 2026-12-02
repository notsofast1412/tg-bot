"""Disposable Windows runner only: install the test package using Zephium's visible UI."""
import subprocess
try:import psutil
except ImportError:
 import sys
 subprocess.run([sys.executable,'-m','pip','install','psutil==7.1.3'],check=True)
 import psutil
import http.server,json,os,pathlib,queue,re,secrets,threading,time,sys
sys.stdout.reconfigure(encoding='utf-8')
from pywinauto import Desktop,mouse
from pywinauto.keyboard import send_keys
from paintwatch.platform import open_normal_browser
from paintwatch.store import Store
from paintwatch.bridge import BrowserBridge
from paintwatch.domain import parse_ref
from tempfile import TemporaryDirectory
dbdir=TemporaryDirectory()
store=Store(dbdir.name)
refs=[parse_ref("969829335","wb")]
store.add(refs,"","#arton")
store.configure({"monitor_browser":"zephium","monitoring":0,"parallelism":4,"check_timeout":30})
bridge=BrowserBridge(store,"qa-only-pairing")
bridge.start()
events=queue.Queue(); stages=queue.Queue()
class Handler(http.server.BaseHTTPRequestHandler):
 def do_GET(self):
  body=b'<!doctype html><title>QA local page</title><h1>PaintWatch fixture</h1>'
  if self.path=='/zephium-tab':
   body=b'<title>PW native close probe</title><h1>PaintWatch native tab</h1>'
  if self.path=='/stock-fixture':
   body='<meta charset=utf-8><main><h1>Аэрозольная краска для граффити фуксия, 2 штуки</h1><h2 class="mo-typography mo-typography_variant_title2 mo-typography_variable-weight_title2 mo-typography_variable mo-typography_colors_primary soldOutProduct--CtIDk">Нет в&nbsp;наличии</h2></main>'.encode()
  if self.path=='/qa-stage':
   try: body=stages.get_nowait().encode()
   except queue.Empty:body=b''
  self.send_response(200); self.send_header('Content-Type','text/html; charset=utf-8');self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
 def do_POST(self):
  msg=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
  events.put(msg); self.send_response(200);self.end_headers()
 def log_message(self,*args):pass
server=http.server.ThreadingHTTPServer(('127.0.0.1',18766),Handler);threading.Thread(target=server.serve_forever,daemon=True).start()
folder=pathlib.Path('test-package/extension-Zephium').resolve()
# Test-only entry point calls the packaged worker's real tab identification and close functions.
with (folder/'background.js').open('a',encoding='utf8') as f:
 f.write("""
const qaLog=v=>fetch('http://127.0.0.1:18766/qa-log',{method:'POST',body:JSON.stringify(v)});
const qaPath=u=>{try{const p=new URL(u);return p.origin+p.pathname;}catch{return String(u||'');}};
const qaTabs=async()=> (await chrome.tabs.query({})).map(t=>({id:t.id,url:qaPath(t.url),pending:qaPath(t.pendingUrl)}));
const originalClose=closeOwned;
closeOwned=async function(owned,...args){
 await qaLog({before:owned.id,expected:qaPath(owned.url),tabs:await qaTabs()});
 const result=await originalClose(owned,...args);
 await qaLog({after:owned.id,closed:result,tabs:await qaTabs()});
 return result;
};
(async()=>{
 await chrome.storage.local.set({key:'qa-only-pairing',enabled:true,autoCleanup:false});
 let done=false;
 setInterval(async()=>{
  if(done)return;
  const tab=(await chrome.tabs.query({})).find(t=>t.url==='http://127.0.0.1:18766/stock-fixture');
  if(!tab)return;
  await chrome.scripting.executeScript({target:{tabId:tab.id},files:['extractor.js']});
  const frames=await chrome.scripting.executeScript({target:{tabId:tab.id},func:()=>{
   const r=PaintWatchExtract.diagnose(document,{market:'wb',article:'969829335',variant:''});
   return {stock:r.wbStock, matched:r.matched};
  }});
  if(frames[0]?.result?.matched){done=true;await qaLog({fixture:frames[0].result});}
 },500);
 await qaLog('installed');tick();
})().catch(e=>qaLog(String(e)));
""")
desktop=Desktop(backend='uia')
def is_zeph(win):
 try:return 'zephium' in psutil.Process(win.process_id()).name().lower() or 'zephium' in win.window_text().lower()
 except psutil.Error:return False
def elements():
 result=[]
 for win in desktop.windows():
  if win.is_visible() and (is_zeph(win) or win.class_name() in ('#32768','#32770','Chrome_WidgetWin_1')):
   result+=[win]+win.descendants()
 return result
def click_named(terms,secs=7,optional=False):
 limit=time.monotonic()+secs
 while time.monotonic()<limit:
  els=elements()
  for name in terms:
   for el in els:
    if el.element_info.control_type not in ("Button","SplitButton","MenuItem","ListItem","Hyperlink"): continue
    if el.window_text().strip().lower().rstrip(' ↵')==name.lower().rstrip(' ↵') or (name=='Site information' and el.window_text().startswith('Site information,')):
     try:
      el.iface_invoke.Invoke()
     except Exception:
      try:el.click_input()
      except Exception:
       try:el.set_focus();send_keys('{ENTER}')
       except Exception:continue
     print('Clicked',name,flush=True);time.sleep(.7);return True
  time.sleep(.3)
 if optional:return False
 raise RuntimeError('Missing '+str(terms)+' visible: '+str([(x.element_info.control_type,x.window_text()[:65]) for x in elements() if x.window_text()][:170]))
open_normal_browser('http://127.0.0.1:18766/qa-home','zephium')
time.sleep(6)
for dialog in desktop.windows():
 if dialog.window_text()=='System Properties':
  dialog.type_keys('{ENTER}')
click_named(['Get started'],45)
click_named(['Skip setup'],12)
open_normal_browser('http://127.0.0.1:18766/qa-home','zephium')
time.sleep(2)
click_named(['Dismiss'],1,True)
if not click_named(['Manage extensions','Extensions…'],2,True):
 if click_named(['Site information','Site info','Utilities'],2,True):
  click_named(['Manage extensions','Extensions…'])
 else:
  top=next(w for w in desktop.windows() if is_zeph(w))
  r=top.rectangle();mouse.click(button='right',coords=(int((r.left+r.right)*.5),int((r.top+r.bottom)*.5)))
  click_named(['Manage Extensions…','Manage extensions','Extensions…'])
click_named(['Install from file'])
click_named(['Unpacked folder…','Unpacked folder...'])
time.sleep(1.5)
dialog=next(w for w in desktop.windows() if w.window_text()=='Select Folder')
field=next(x for x in dialog.descendants(control_type='Edit') if 'Folder' in x.window_text())
field.iface_value.SetValue(str(folder))
click_named(['Select Folder'])
if any(w.window_text()=='Select Folder' for w in desktop.windows()):click_named(['Select Folder'])
click_named(['Add'])
assert events.get(timeout=30)=='installed'
open_normal_browser('http://127.0.0.1:18766/qa-home','zephium')
time.sleep(2)
def sidebar():
 return [x.window_text() for x in elements() if x.element_info.control_type=='ListItem']
before=sidebar()
print('Initial sidebar:',before[:30],flush=True)
assert 'QA local page' in before

open_normal_browser('http://127.0.0.1:18766/stock-fixture','zephium')
end=time.monotonic()+25
while time.monotonic()<end:
 try:v=events.get(timeout=.5)
 except queue.Empty:continue
 if isinstance(v,dict) and 'fixture' in v:
  print('Reconstructed offer in Zephium:',v,flush=True)
  assert v['fixture']['matched']['kind']=='sold_out'
  break
else:raise AssertionError('No fixture result')
for prod in store.products():store.request_single_check(prod['id'])
end=time.monotonic()+100
while time.monotonic()<end:
 if bridge.status()['manual']==0 and bridge.status()['active']==0:break
 time.sleep(.5)
for r in store.products():print('Live WB:',r['article'],r['status'],r['issue'],r['price'],flush=True)
assert bridge.status()['manual']==0
