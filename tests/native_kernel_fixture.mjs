import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {WarcraftHost} from '../web/runtime/host.mjs';

// TLS, last error and uncontended critical sections run natively beside the
// guest CPU with exactly the JS imports' effect on the shared state; anything
// else (contention, unaligned sections, an unowned leave) still reaches JS.
const memory=new WebAssembly.Memory({initial:1024,maximum:65536,shared:true});
const host=new WarcraftHost({memory}),{instance}=await WebAssembly.instantiate(await readFile(process.argv[2]),host.imports()),x=instance.exports;
host.instance=instance;host.exports=x;x._initialize();
assert.equal(x.wc3_init(0x7fff0000),1);host.attach(instance);
const cpu=x.wc3_cpu_pointer(),stack=host.view.getUint32(cpu+16,true),reached=[];
for(const name of ['EnterCriticalSection','LeaveCriticalSection']){
  const handler=host.handlers.get('kernel32.dll!'+name),fn=handler.fn;
  handler.fn=args=>{reached.push(name);return name==='EnterCriticalSection'?0:fn(args);};
}
function call(name,args=[]){
  const id=(host.resolve('kernel32.dll',name)-0xf1000000)/16;
  host.view.setUint32(cpu+16,stack,true);host.w32(stack,0x123abc);args.forEach((v,i)=>host.w32(stack+4+i*4,v));
  x.fixture_import(cpu,id);
  assert.equal(host.view.getUint32(cpu+32,true),0x123abc);
  assert.equal(host.view.getUint32(cpu+16,true),stack+4+args.length*4,`${name} removes its stdcall arguments`);
  return host.view.getUint32(cpu,true);
}
const js=(name,...args)=>host.invoke('kernel32.dll',name,...args);
const slot=call('TlsGetValue',[0])===0&&host.handlers.get('kernel32.dll!TlsAlloc').fn([]);
assert.equal(call('TlsSetValue',[slot,0x1234]),1);assert.equal(host.tls.get(slot),0x1234,'JS sees the native value');
host.lastError=5;assert.equal(call('TlsGetValue',[slot]),0x1234);assert.equal(host.lastError,0,'TlsGetValue clears the last error');
assert.equal(call('TlsGetValue',[2000]),0);assert.equal(call('GetLastError'),87);assert.equal(host.lastError,87);
assert.equal(call('TlsSetValue',[slot+1,7]),0,'an unallocated index fails');assert.equal(host.lastError,87);
call('SetLastError',[1234]);assert.equal(host.lastError,1234);host.lastError=31;assert.equal(call('GetLastError'),31);
host.tls.delete(slot);assert.equal(call('TlsGetValue',[slot]),0,'a cleared value reads as zero');
const section=host.alloc(32),words=()=>[1,2,3,4].map(i=>host.i32(section+i*4));
host.handlers.get('kernel32.dll!InitializeCriticalSection').fn([section]);
call('EnterCriticalSection',[section]);assert.deepEqual(words(),[0,1,1,0]);
call('EnterCriticalSection',[section]);assert.deepEqual(words(),[1,2,1,0],'recursion');
call('LeaveCriticalSection',[section]);assert.deepEqual(words(),[0,1,1,0]);
call('LeaveCriticalSection',[section]);assert.deepEqual(words(),[-1,0,0,0],'released');
assert.deepEqual(reached,[],'uncontended sections never enter JS');
host.w32(section+12,7);call('EnterCriticalSection',[section]);assert.deepEqual(reached,['EnterCriticalSection'],'contention waits in JS');
host.w32(section+12,0);
assert.throws(()=>call('LeaveCriticalSection',[section]),/not owned/,'an unowned leave faults as before');
reached.length=0;const packed=host.alloc(32)+2;host.handlers.get('kernel32.dll!InitializeCriticalSection').fn([packed]);
call('EnterCriticalSection',[packed]);assert.deepEqual(reached,['EnterCriticalSection'],'unaligned sections stay broker objects');
assert.ok(host.calls.get('kernel32.dll!TlsGetValue')>=4,'native calls are counted');
assert.ok(!host.history.some(entry=>/Tls|LastError/.test(entry.name)),'TLS and last error never enter JS imports');
console.log('Native kernel imports passed');
