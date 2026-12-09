"""A long-lived WASM call observes memory grown by its broker (no game data)."""
import asyncio
import tempfile
from pathlib import Path

from aiohttp import web
from playwright.async_api import async_playwright
if __package__:
    from .test_native_runtime import compile_fixture
else:
    from test_native_runtime import compile_fixture

ROOT = Path(__file__).resolve().parents[1]
WORKER = """
import {WarcraftHost} from '/runtime/host.mjs';
onmessage=async({data:{module,memory,cpu,control}})=>{
  const h=new WarcraftHost({memory}),imports=h.imports(),word=new Int32Array(control);
  imports.wc3.wc3_host_call=()=>{
    Atomics.store(word,0,0);postMessage({type:'grow'});
    while(Atomics.load(word,0)===0)if(Atomics.wait(word,0,0,10000)==='timed-out')throw Error('broker timed out');
  };
  try{
    const x=(await WebAssembly.instantiate(module,imports)).exports;
    h.exports=x;x.__stack_pointer.value=48*1048576;
    x.fixture_remote_growth(cpu,16);
    postMessage({type:'done',bytes:memory.buffer.byteLength});
  }catch(e){postMessage({type:'error',error:e.stack});}
};
"""
SCRIPT = """async()=>{
  const {WarcraftHost}=await import('/runtime/host.mjs');
  const memory=new WebAssembly.Memory({initial:1024,maximum:65536,shared:true}),h=new WarcraftHost({memory});
  const module=await WebAssembly.compileStreaming(fetch('/fixture.wasm'));
  const instance=await WebAssembly.instantiate(module,h.imports()),x=instance.exports;
  h.exports=x;h.instance=instance;x._initialize();if(!x.wc3_init(0x7fff0000))throw Error('init');h.attach(instance);
  const cpu=x.wc3_cpu_pointer(),control=new SharedArrayBuffer(4),word=new Int32Array(control),worker=new Worker('/worker.mjs',{type:'module'});
  let rounds=0;
  try{return await new Promise((resolve,reject)=>{
    const timer=setTimeout(()=>reject(Error('growth fixture timed out')),30000);
    worker.onerror=e=>{clearTimeout(timer);reject(Error(e.message));};
    worker.onmessage=({data})=>{
      if(data.type==='grow'){
        const size=4*1048576,pointer=x.wc3_guest_alloc(size);
        if(!pointer){clearTimeout(timer);reject(Error('allocation failed'));return;}
        h.view.setUint32(cpu,pointer+size-4096,true);rounds++;
        Atomics.store(word,0,1);Atomics.notify(word,0);
      }else{
        clearTimeout(timer);if(data.type==='error')reject(Error(data.error));else resolve({...data,rounds});
      }
    };
    worker.postMessage({module,memory,cpu,control});
  });}finally{worker.terminate();}
}"""


async def main():
    with tempfile.TemporaryDirectory(prefix='wc3-shared-growth-') as directory:
        module=Path(directory)/'fixture.wasm'
        compile_fixture(module)

        @web.middleware
        async def isolated(request, handler):
            response=await handler(request)
            response.headers['Cross-Origin-Opener-Policy']='same-origin'
            response.headers['Cross-Origin-Embedder-Policy']='require-corp'
            return response

        app=web.Application(middlewares=[isolated])
        async def page(request): return web.Response(text='<!doctype html><title>Shared memory growth</title>',content_type='text/html')
        async def wasm(request): return web.FileResponse(module)
        async def worker(request): return web.Response(text=WORKER,content_type='text/javascript')
        app.router.add_get('/',page);app.router.add_get('/fixture.wasm',wasm);app.router.add_get('/worker.mjs',worker)
        app.router.add_static('/runtime/',ROOT/'web/runtime')
        runner=web.AppRunner(app);await runner.setup()
        try:
            site=web.TCPSite(runner,'127.0.0.1',0);await site.start()
            url=f'http://127.0.0.1:{runner.addresses[0][1]}'
            async with async_playwright() as playwright:
                for name in ['chromium','webkit','firefox']:
                    browser=await getattr(playwright,name).launch()
                    try:
                        tab=await browser.new_page();await tab.goto(url)
                        result=await tab.evaluate(SCRIPT)
                        assert result['rounds']==16,result
                        print(name,result,flush=True)
                    finally: await browser.close()
        finally: await runner.cleanup()


if __name__=='__main__': asyncio.run(main())
