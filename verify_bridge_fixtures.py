import asyncio, queue, pathlib, tempfile, sys
sys.stdout.reconfigure(encoding='utf-8')
from unittest.mock import patch
from playwright.async_api import async_playwright
from paintwatch.store import Store
from paintwatch.bridge import BrowserBridge
from paintwatch.domain import parse_ref

async def main():
 with tempfile.TemporaryDirectory() as d:
  st=Store(d);st.configure({'monitor_browser':'zephium','monitoring':0,'parallelism':1,'check_timeout':50})
  refs=[parse_ref('2677299207','ozon'),parse_ref('1465812923','wb'),parse_ref('12345','wb')]
  st.add(refs,'','#arton')
  for product in st.products():st.request_single_check(product['id'])
  bridge=BrowserBridge(st,'dummy-browser-test');pending=queue.Queue()
  def launch(url,browser):
   assert browser=='zephium'
   pending.put(url)
  async with async_playwright() as p:
   folder=str(pathlib.Path('test-package/extension-Zephium').resolve())
   ctx=await p.chromium.launch_persistent_context(user_data_dir=str(pathlib.Path(d)/'profile'),channel='chromium',headless=True,ignore_default_args=['--disable-extensions'],args=['--no-sandbox','--enable-unsafe-extension-debugging',f'--disable-extensions-except={folder}',f'--load-extension={folder}'])
   try:
    w=ctx.service_workers[0] if ctx.service_workers else await ctx.wait_for_event('serviceworker',timeout=10000)
    print('Loaded worker',w.url,flush=True)
    assert 'ncfenelmdhpeekoobppeemhmlhgaopck' in w.url
    await ctx.route('https://www.ozon.ru/**',lambda r:r.fulfill(content_type='text/html; charset=utf-8',body='<h1>Краска Ozon</h1><div data-widget="webPrice"><div><span>655 ₽</span><span>с Ozon Картой</span></div><div>718 ₽ обычная цена</div></div>'))
    await ctx.route('https://www.wildberries.ru/**',lambda r:r.fulfill(content_type='text/html; charset=utf-8',body='<h1>Краска WB</h1><div class="price-block"><div><span class="mo-typography_colors_danger">350 ₽</span> с WB Кошельком</div><div>380 ₽ без WB Кошелька</div></div>'))
    bridge.start()
    with patch('paintwatch.bridge.open_normal_browser',launch):
     popup=await ctx.new_page()
     await popup.goto('chrome-extension://ncfenelmdhpeekoobppeemhmlhgaopck/popup.html')
     await popup.locator('#key').fill('dummy-browser-test')
     await popup.locator('#connect').click()
     await asyncio.sleep(.4)
     print('Connected through popup:',await popup.locator('#status').inner_text(),flush=True)
     native=[]
     for _ in range(3):
      stage=await asyncio.to_thread(pending.get,True,10)
      assert all(t.is_closed() for t in native), 'Old tab still present on next native launch'
      tab=await ctx.new_page();native.append(tab);await tab.goto(stage,wait_until="commit")
     for _ in range(150):
      if all(tab.is_closed() for tab in native):break
      await asyncio.sleep(.25)
     assert len(st.products()) == 3 and all(p['price'] for p in st.products())
     rows={p['market']:(p['price'],p['status']) for p in st.products()}
     print(rows,'temporary tabs closed:',[t.is_closed() for t in native],flush=True)
     print('Worker status:',await popup.locator('#status').inner_text(),flush=True)
     assert all(t.is_closed() for t in native) and rows['wb'][0]==35000 and rows['ozon'][0]==65500
   finally:
    bridge.close();await ctx.close()
asyncio.run(main())
