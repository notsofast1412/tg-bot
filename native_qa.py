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
refs=[parse_ref("29220626","wb"),parse_ref("2677299207","ozon"),parse_ref("27415615","wb"),parse_ref("196525150","ozon")]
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
  if self.path=='/qa-stage':
   try: body=stages.get_nowait().encode()
   except queue.Empty:body=b''
  if self.path=='/personal':body='<meta charset=utf-8><title>PaintWatch — завершение проверки</title>'.encode()
  self.send_response(200); self.send_header('Content-Type','text/html; charset=utf-8'); self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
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
(async()=>{
 await chrome.storage.local.set({key:'qa-only-pairing',enabled:true,autoCleanup:false});
 await qaLog('installed');tick();
})().catch(e=>qaLog(String(e)));
""")
with (folder/'close.js').open('r+',encoding='utf8') as f:
 original=f.read(); f.seek(0)
 f.write("if (location.hash.startsWith('#1700000000-')) { if(location.hash.endsWith('0')) document.title=''; } else {"+original+"}")
with (folder/'background.js').open('a',encoding='utf8') as f:
 f.write("setInterval(async()=>{\n  const tabs=await chrome.tabs.query({});\n  for(const t of tabs){\n   const m=/^http:\\/\\/127\\.0\\.0\\.1:18766\\/legacy\\/(1700000000-[0-9a-f]{32})$/.exec(t.url||'');\n   if(m){ await chrome.tabs.update(t.id,{url:chrome.runtime.getURL('close.html')+'#'+m[1]}); await qaLog({legacy:m[1]}); }\n  }\n },500);")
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
 return [x.window_text() for w in desktop.windows() if is_zeph(w) for g in w.descendants(title='Open tabs') for x in g.descendants(control_type='ListItem')]
before=sidebar()
print('Initial sidebar:',before[:30],flush=True)
assert 'QA local page' in before

for turn in range(3):
 store.configure({"cooldown_ozon":0,"cooldown_wb":0})
 for prod in store.products():store.request_single_check(prod['id'])
 deadline=time.monotonic()+100
 while time.monotonic()<deadline:
  s=bridge.status()
  if s['manual']==0 and s['zephium_outstanding']==0 and sorted(sidebar())==sorted(before):break
  time.sleep(.5)
 print('Round',turn+1,'native sidebar',sidebar(),'outstanding',bridge.status()['zephium_outstanding'],flush=True)
 print('Results',[(p['article'],p['status']) for p in store.products()],flush=True)
 assert bridge.status()['manual']==0 and bridge.status()['zephium_outstanding']==0 and sorted(sidebar())==sorted(before)
# Also recover finish pages after worker restart, without relying on saved browser tab IDs.
from paintwatch.platform import zephium_executable
markers=[f'{int(time.time())}-{secrets.token_hex(16)}' for _ in range(16)]
with store.db() as db:
 db.executemany('insert into zephium_tabs values(?,?)',[(m,'orphan') for m in markers])
for i in range(0,len(markers),4):
 subprocess.Popen([str(zephium_executable()),*[f'http://127.0.0.1:18765/zephium-finish/{m}' for m in markers[i:i+4]]]).wait(timeout=10)
 time.sleep(.4)
deadline=time.monotonic()+40
while time.monotonic()<deadline and bridge.status()['zephium_outstanding']:
 time.sleep(.5)
print('Orphan reservations',bridge.status()['zephium_outstanding'],'sidebar',sidebar(),flush=True)
assert bridge.status()['zephium_outstanding']==0
assert sorted(before)==sorted(sidebar())

legacy=[f"1700000000-{i:032x}" for i in range(8)]
# Open an ordinary personal page with the same title so a title-only fix would fail.
open_normal_browser('http://127.0.0.1:18766/personal','zephium')
personal_titles=['PaintWatch — завершение проверки','127.0.0.1:18766/personal']
deadline=time.monotonic()+12
while time.monotonic()<deadline:
 if 'PaintWatch — завершение проверки' in sidebar():break
 time.sleep(.4)
print('Personal baseline',sidebar(),flush=True)
assert any(x in personal_titles for x in sidebar())
for i in range(0,8,4):
 subprocess.Popen([str(zephium_executable()),*[f'http://127.0.0.1:18766/legacy/{m}' for m in legacy[i:i+4]]]).wait(timeout=10)
 time.sleep(.4)
seen=set()
deadline=time.monotonic()+45
while time.monotonic()<deadline:
 try:
  e=events.get(timeout=.5)
  if isinstance(e,dict) and 'legacy' in e: seen.add(e['legacy'])
 except queue.Empty:pass
 if seen==set(legacy) and any(sorted(sidebar())==sorted(before+[title]) for title in personal_titles):break
print('Legacy pages injected',len(seen),'final sidebar',sidebar(),flush=True)
assert seen==set(legacy)
assert any(sorted(sidebar())==sorted(before+[title]) for title in personal_titles)
