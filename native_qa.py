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
events=queue.Queue(); stages=queue.Queue()
class Handler(http.server.BaseHTTPRequestHandler):
 def do_GET(self):
  body=b'<!doctype html><title>QA local page</title><h1>PaintWatch fixture</h1>'
  if self.path=='/zephium-tab':
   body=b'<title>PW native close probe</title><h1>PaintWatch native tab</h1>'
  if self.path=='/qa-stage':
   try: body=stages.get_nowait().encode()
   except queue.Empty:body=b''
  self.send_response(200); self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
 def do_POST(self):
  msg=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
  events.put(msg); self.send_response(200);self.end_headers()
 def log_message(self,*args):pass
server=http.server.ThreadingHTTPServer(('127.0.0.1',18765),Handler);threading.Thread(target=server.serve_forever,daemon=True).start()
folder=pathlib.Path('test-package/extension-Zephium').resolve()
# Test-only entry point calls the packaged worker's real tab identification and close functions.
with (folder/'background.js').open('a',encoding='utf8') as f:
 f.write("""
(async()=>{
 const send=value=>fetch(BASE+'/qa-log',{method:'POST',body:JSON.stringify(value)});
 await send('installed');
 for (let i=0;i<3;i++) {
   let stage='';
   while (!stage){stage=await(await fetch(BASE+'/qa-stage')).text();if(!stage)await pause(200);}
   const tab=await findDesktopTab(stage,Date.now()+15000);
   const owned={id:tab.id,stagingUrl:stage,key:'check_tab_'+tab.id};
   await chrome.storage.session.set({[owned.key]:owned});
   const done=await closeOwned(owned,owned.key);
   const after=await chrome.tabs.query({});
   await send({id:tab.id,done,absent:!after.some(t=>t.id===tab.id)});
 }
})().catch(e=>fetch(BASE+'/qa-log',{method:'POST',body:JSON.stringify(String(e))}));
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
open_normal_browser('http://127.0.0.1:18765/qa-home','zephium')
time.sleep(6)
for dialog in desktop.windows():
 if dialog.window_text()=='System Properties':
  dialog.type_keys('{ENTER}')
for attempt in range(30):
 windows=[w for w in desktop.windows() if is_zeph(w)]
 if windows:break
 time.sleep(1)
print('Top windows:',[(w.window_text(),w.class_name()) for w in desktop.windows()],flush=True)
top=windows[0]
top.set_focus()
send_keys('{ENTER}');time.sleep(1)
if not click_named(['Skip setup'],3,True):
 click_named(['Get started'],3,True)
 if not click_named(['Skip setup'],2,True):
  for _ in range(7):
   send_keys('{ENTER}');time.sleep(.5)
open_normal_browser('http://127.0.0.1:18765/qa-home','zephium')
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
for i in range(3):
 url=f"http://127.0.0.1:18765/zephium-tab#{int(time.time())+120}-{secrets.token_hex(16)}"
 stages.put(url);open_normal_browser(url,'zephium')
 result=events.get(timeout=30);print('Native result',i,result,flush=True)
 assert result['done'] and result['absent']
 for _ in range(10):
  items=[x.window_text() for x in elements() if x.element_info.control_type=='ListItem']
  if not any('PW native close probe' in name or 'завершение проверки' in name for name in items):break
  time.sleep(.4)
 assert any(name=='QA local page' for name in items), items[:12]
 assert not any('PW native close probe' in name or 'завершение проверки' in name for name in items),items[:12]
 print('Confirmed in Zephium sidebar',i,flush=True)
print('Three sequential Zephium tabs closed in the real host.',flush=True)
