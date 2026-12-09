// Private game/runtime required; includes no game bytes.
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {createRuntime} from '../web/runtime/engine.mjs';
const read=p=>readFileSync(new URL('../'+p,import.meta.url));
const compat=process.argv.includes('--compat');
const profile=JSON.parse(read(`var/runtime/build${compat?'-compat':''}.json`)),wasm=await WebAssembly.compile(read(`var/runtime/${profile.artifact}`));
const images=profile.modules.map(m=>({name:m.image,bytes:read('var/game/'+m.image)}));
const bits=x=>{const b=new ArrayBuffer(4);new DataView(b).setFloat32(0,x,true);return new DataView(b).getUint32(0,true);};
const near=(a,b)=>assert.ok(Math.abs(a-b)<1e-5,`${a} != ${b}`);
const matrices=[];
const resolutions=[{width:1024,height:768},{width:1280,height:720},{width:1280,height:800}];
for(const resolution of resolutions){
 const {host:h,instance}=await createRuntime({wasm,profile,images,resolution});
 const out=h.alloc(64),cpu=instance.exports.wc3_cpu_pointer();
 const matrix=aspect=>{h.view.setUint32(cpu+4,out,true);h.call(0x027b66f0,[1.2,aspect,10,1000].map(bits));return Array.from({length:16},(_,i)=>h.view.getFloat32(h.base+out+i*4,true));};
 matrices.push({menu:matrix(resolution.width/resolution.height),world:matrix(resolution.width/resolution.height/.75),portrait:matrix(1)});
}
for(let i=1;i<matrices.length;i++){
 const aspect=resolutions[i].width/resolutions[i].height;
 for(const name of ['menu','world']){
  near(matrices[0][name][5],matrices[i][name][5]);
  near(matrices[i][name][0],matrices[i][name][5]/(name==='menu'?aspect:aspect/.75));
  near(matrices[0][name][0]/matrices[i][name][0],aspect/(4/3));
 }
 assert.deepEqual(matrices[0].portrait,matrices[i].portrait);
}
console.log(JSON.stringify({passed:true,verticalFovPreserved:true,horizontalViewGains:[4/3,1.2],portraitUnchanged:true,resolutions,matrices}));
