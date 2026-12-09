import test from 'node:test';
import assert from 'node:assert/strict';
import {FixedFunctionGL,GL} from '../web/runtime/graphics.mjs';

test('clock stretch leaves logical matrices, world and portrait projections unchanged',()=>{
  for(const [width,height] of [[1280,720],[1280,800],[1024,768]]){
    const r=Object.create(FixedFunctionGL.prototype),source=Float32Array.from({length:16},(_,i)=>i/8);
    r.bufferWidth=width;r.bufferHeight=height;r.matrices=new Map([[GL.PROJECTION,[source]]]);
    assert.equal(r._projection(),source);
    r.consoleClock(true);const stretched=r._projection(),k=width/(height*4/3);
    assert.equal(r._projection(),stretched,'Repeated draws reuse the transformed matrix');
    for(let i=0;i<16;i++)assert.ok(Math.abs(stretched[i]-(i%4===0?k*source[i]+(k-1)*source[i+3]:source[i]))<1e-5);
    assert.equal(r._matrix(GL.PROJECTION),source);
    r.consoleClock(false);assert.equal(r._projection(),source);
    r.consoleClock(true);const second=source.slice();second[12]=5;r.matrices.get(GL.PROJECTION)[0]=second;
    assert.notEqual(r._projection(),stretched,'A newly loaded projection invalidates the transformed one');
    assert.equal(source[12],1.5);
    r.consoleClock(false);assert.equal(r._projection(),second);
  }
});
